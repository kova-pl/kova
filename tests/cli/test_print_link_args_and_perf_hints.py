import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BUILD = Path(os.environ.get("KOVA_BUILD_DIR", ROOT / "build")).resolve()
WINDOWS = os.name == "nt"
KOVA = "kova.exe" if WINDOWS else "kova"



def _split_windows_link_args(text: str) -> list[str]:
    """Parse a space-separated Windows CRT command line (CommandLineToArgvW rules)."""
    args = []
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        buf = []
        in_quotes = False
        while i < n:
            ch = text[i]
            if ch == "\\":
                slashes = 0
                while i < n and text[i] == "\\":
                    slashes += 1
                    i += 1
                if i < n and text[i] == '"':
                    buf.append("\\" * (slashes // 2))
                    if slashes % 2 == 1:
                        buf.append('"')
                        i += 1
                    else:
                        in_quotes = not in_quotes
                        i += 1
                else:
                    buf.append("\\" * slashes)
            elif ch == '"':
                in_quotes = not in_quotes
                i += 1
            elif ch in " \t\r\n" and not in_quotes:
                break
            else:
                buf.append(ch)
                i += 1
        args.append("".join(buf))
    return args


class CliTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="kova-cli-")
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name).resolve()

    @classmethod
    def run_command(cls, argv, *, cwd, env=None):
        proc = subprocess.run(argv, cwd=cwd, env=env, text=True, capture_output=True, timeout=180)
        if proc.returncode:
            raise AssertionError(f"{argv} exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}")
        return proc.stdout

    def write(self, name, source):
        path = self.work / name
        path.write_text(source, encoding="utf-8")
        return path


class LinkArgsTest(CliTest):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory(prefix="kova-sdk-test-")
        cls.addClassCleanup(directory.cleanup)
        work = Path(directory.name).resolve()
        dist = work / "dist"
        cls.env = os.environ.copy()
        for name in ("KEEL_RT_LIB", "KEEL_WASM_RUNTIME_DIR", "KEEL_BACKEND_RSP",
                     "KEEL_INSTALLED_ROOT", "KOVA_BOOTSTRAP_WITHOUT_RT_CORE"):
            cls.env.pop(name, None)
        package_env = dict(cls.env, KOVA_DIST_DIR=str(dist), KOVA_SKIP_SYSROOT_STUBS="1",
                           KOVA_SPLIT_DEBUGINFO="0")
        if WINDOWS:
            package = ["pwsh", "-File", ROOT / "scripts/package_release.ps1"]
        else:
            package = ["bash", ROOT / "scripts/package_release.sh"]
        log = work / "package.log"
        with log.open("w", encoding="utf-8") as stream:
            proc = subprocess.run([*package, BUILD, "0.5.0"], cwd=work, env=package_env,
                                  stdout=stream, stderr=subprocess.STDOUT, timeout=300)
        if proc.returncode:
            tail = "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-80:])
            raise AssertionError(f"SDK packaging failed\n{tail}")
        extension = ".zip" if WINDOWS else ".tar.gz"
        archive, = dist.glob(f"kova-v*{extension}")
        shutil.unpack_archive(archive, work)
        cls.sdk = work / archive.name.removesuffix(extension)
        cls.compiler = cls.sdk / "bin" / KOVA

    def kova(self, *args, compiler=None):
        return self.run_command([compiler or self.compiler, *args], cwd=self.work, env=self.env)

    @unittest.skipIf(WINDOWS, "POSIX shell quoting and literal backslashes require Unix paths")
    def test_plain_link_args_quote_shell_metacharacters(self):
        for name in (r"sdk\backslash", "sdk'$;[meta]"):
            with self.subTest(name=name):
                sdk = self.work / name
                shutil.copytree(self.sdk, sdk)
                compiler = sdk / "bin" / KOVA
                plain = self.kova("print-link-args", compiler=compiler)
                args = json.loads(self.kova("print-link-args", "--json", compiler=compiler))["args"]
                self.assertTrue(any(name in arg for arg in args))
                self.assertEqual(_split_windows_link_args(plain) if WINDOWS else shlex.split(plain), args)

    def test_export_only_object_links_in_c_host(self):
        obj = self.work / "exports.o"
        source = ROOT / "tests/fixtures/c_abi_shared_lib.kova"
        self.kova("build", source, "--emit-obj", "--export-only", "-o", obj)
        c_file = self.write("host.c", """#include <kova/runtime/rt_wait_core.h>
#include <stdint.h>

int64_t keel_fib_runtime(int64_t);

int main(void) {
    keel_wait_slot_core_t slot = {0};
    if (!keel_wait_core_init(&slot, 1, 2, 3)) return 1;
    if (keel_wait_core_state(&slot, 1, 2, 3) != KEEL_WAIT_CORE_IDLE) return 2;
    return keel_fib_runtime(10) == 89 ? 0 : 3;
}
""")
        plain = self.kova("print-link-args")
        info = json.loads(self.kova("print-link-args", "--emit-obj-runtime", "--json"))
        args = info["args"]
        self.assertEqual(shlex.split(plain), args)
        self.assertEqual(json.loads(self.kova("print-link-args", f"--target={info['target']}", "--json")), info)
        self.assertFalse(any("--start-group" in arg for arg in args))
        archives = [Path(arg) for arg in args if arg.endswith(".a")]
        self.assertEqual([path.name for path in archives], ["libkova_rt.a", "libkova_crypto_rt.a"])
        self.assertTrue(all(path.is_file() and path.parent == self.sdk / "lib" for path in archives))
        self.assertFalse((self.sdk / "lib/libkova_rt_core.a").exists())

        exe = self.work / ("host.exe" if WINDOWS else "host")
        if WINDOWS:
            c_obj = self.work / "host.obj"
            self.run_command(["cl", "/nologo", "/c", "/I" + str(self.sdk / "include"), c_file,
                              "/Fo" + str(c_obj)], cwd=self.work)
            self.run_command(["link.exe", "/out:" + str(exe), c_obj, obj, *args], cwd=self.work)
        else:
            self.run_command(["sh", "-c", 'cc -I"$1" "$2" "$3" $("$4" print-link-args) -o "$5"',
                              "link", self.sdk / "include", c_file, obj, self.compiler, exe],
                             cwd=self.work, env=self.env)
        self.run_command([exe], cwd=self.work)

    def test_wasm_isolated_with_legacy_fallback(self):
        lib = self.sdk / "lib"
        self.assertFalse(list(lib.glob("*_wasm*.a")))
        self.assertFalse(list(lib.glob("*_wasip2.a")))
        legacy = self.work / "legacy sdk"
        shutil.copytree(self.sdk, legacy)
        for arch in ("wasm32", "wasm64"):
            archives = sorted((lib / arch).glob("*.a"))
            self.assertTrue(archives, f"missing {arch} SDK archives")
            for archive in archives:
                (legacy / "lib" / arch / archive.name).rename(legacy / "lib" / archive.name)
            (legacy / "lib" / arch).rmdir()
        source = self.write("wasm.kova", "fn main() -> i64 { return 42 }\n")
        for sdk in (self.sdk, legacy):
            compiler = sdk / "bin" / KOVA
            for arch in ("wasm32", "wasm64"):
                with self.subTest(sdk=sdk.name, arch=arch):
                    target = f"--target={arch}-unknown-unknown"
                    info = json.loads(self.kova("print-link-args", target, "--json", compiler=compiler))
                    archives = [Path(arg) for arg in info["args"] if arg.endswith(".a")]
                    expected = lib / arch if sdk == self.sdk else legacy / "lib"
                    self.assertTrue(archives)
                    self.assertTrue(all(path.is_file() and path.parent == expected for path in archives))
                    output = self.work / f"{sdk.name}-{arch}.wasm"
                    self.kova("build", source, target, "-o", output, compiler=compiler)
                    self.assertEqual(output.read_bytes()[:4], b"\0asm")


class PerfHintsTest(CliTest):
    def lint(self, source, *args):
        return self.run_command([BUILD / KOVA, "lint", source, "--no-baseline", *args], cwd=self.work)

    def warnings(self, source, *args):
        if "--format=agent" not in args:
            return json.loads(self.lint(source, *args))["warnings"]
        warnings = []
        for page in range(1, 100):
            output = self.lint(source, *args, f"--diagnostic-page={page}")
            self.assertLessEqual(len(output.encode()), 1024)
            *items, summary = map(json.loads, output.splitlines())
            self.assertEqual(summary["schema"], "kova.agent/1")
            self.assertEqual(summary["total_errors"], 0)
            warnings.extend(items)
            if summary["complete"]:
                return warnings
        self.fail("lint pagination did not terminate")

    def test_scoped_update_preserves_imported_perf_acknowledgment(self):
        imported = self.write("shared.kova", """package shared
struct Huge { words: [20]i64 }
@hot
pub fn consume(value: Huge) -> i64 { return value.words[0] }
""")
        main = self.write("main.kova", "import shared\nfn main() -> i64 { return 0 }\n")
        baseline = self.work / "baseline.json"
        common = ["--perf-hints", f"--baseline={baseline}"]
        self.run_command([BUILD / KOVA, "lint", imported, *common, "--ack-all", "--reason=test"], cwd=self.work)
        before = json.loads(baseline.read_text(encoding="utf-8"))["entries"]
        self.assertTrue(any(entry["rule"] == "W_PERF_LARGE_PARAM" for entry in before))
        result = json.loads(self.run_command([BUILD / KOVA, "lint", main, *common, "--format=json", "--show-acked"], cwd=self.work))
        self.assertEqual(result["stale_baseline_count"], 0)
        self.run_command([BUILD / KOVA, "lint", main, *common, "--update-baseline"], cwd=self.work)
        self.assertEqual(json.loads(baseline.read_text(encoding="utf-8"))["entries"], before)

    def test_large_copies_in_hot_contexts_are_opt_in(self):
        source = self.write("large.kova", """struct Huge { words: [70]i64 }
struct Boundary { words: [16]i64 }

fn take(value: Huge) -> i64 { return value.words[0] }
fn identity(value: Huge) -> Huge { return value }
fn boundary(value: Boundary) -> Boundary { return value }

@hot
pub fn hot(value: Huge) -> Huge {
    return identity(value)
}

@no_alloc
fn inspect(value: Huge) -> i64 { return value.words[0] }

pub fn exercise(value: Huge, exact: Boundary, addr: i64) -> i64 {
    let cold = take(value)
    let mut result = cold
    for i in 0..3 {
        result += take(identity(value))
        let same = boundary(exact)
        unsafe {
            ptr_store[Huge](addr, i, value)
            let loaded = ptr_load[Huge](addr, i)
            result += loaded.words[0] + same.words[0]
        }
    }
    return result + inspect(value)
}
""")
        default = self.warnings(source, "--format=json")
        self.assertFalse([item for item in default if item["code"].startswith("KOV-PERF-")])
        findings = [item for item in self.warnings(source, "--perf-hints", "--format=agent")
                    if item["code"].startswith("KOV-PERF-")]
        self.assertEqual({item["code"] for item in findings}, {"KOV-PERF-001", "KOV-PERF-002", "KOV-PERF-003"})
        self.assertTrue(all(item["id"] and item["col"] > 0 and item["file"].endswith(source.name)
                            for item in findings))
        by_line = source.read_text(encoding="utf-8").splitlines()
        reported = [by_line[item["line"] - 1].strip() for item in findings]
        for fragment in ("fn hot(", "fn inspect(", "take(identity(", "ptr_store[Huge]", "ptr_load[Huge]"):
            self.assertTrue(any(fragment in line for line in reported), reported)
        self.assertFalse(any("let cold" in line or "boundary(" in line for line in reported), reported)
        self.assertTrue(all("560 bytes" in item["message"] and item["ai_hint"] for item in findings))
        self.assertIn("[hint: Pass a ref", self.lint(source, "--perf-hints", "--ai-hints"))

    def test_deferred_call_inside_loop_is_hot(self):
        directory = Path("long_component_" * 4) / "diagnostics"
        (self.work / directory).mkdir(parents=True)
        source = self.write(directory / "obs_readonly_router.kova", """struct Huge { words: [20]i64 }
fn consume(value: Huge) -> void { }
pub fn exercise(value: Huge) -> void {
    for i in 0..3 {
        defer consume(value)
    }
}
""")
        findings = self.warnings(source, "--perf-hints", "--format=agent")
        item = next(item for item in findings if item["code"] == "KOV-PERF-001" and item["line"] == 5)
        self.assertEqual(item["file"].replace("\\", "/"), "…/diagnostics/obs_readonly_router.kova")

    def test_sixty_four_byte_copies_only_trigger_the_parameter_rule(self):
        source = self.write("small.kova", """struct Small { words: [8]i64 }

@hot
fn roundtrip(value: Small) -> Small { return value }

pub fn exercise(value: Small, addr: i64) -> i64 {
    let mut result = 0
    for i in 0..3 {
        unsafe {
            ptr_store[Small](addr, i, roundtrip(value))
            let loaded = ptr_load[Small](addr, i)
            result += loaded.words[0]
        }
    }
    return result
}
""")
        warnings = self.warnings(source, "--perf-hints", "--format=agent")
        self.assertCountEqual([item["code"] for item in warnings], ["W1207", "W1207"])

    def test_default_lint_warns_on_sixty_four_byte_parameter(self):
        source = self.write("boundary.kova", """struct Boundary { words: [8]i64 }
fn consume(value: Boundary) -> i64 { return value.words[0] }
""")
        proc = subprocess.run([BUILD / KOVA, "lint", source, "--no-baseline", "--deny-warnings", "--format=json"],
                              cwd=self.work, text=True, capture_output=True, timeout=180)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        warnings = json.loads(proc.stdout)["warnings"]
        self.assertTrue(any(item["code"] == "W1207" and "64 bytes" in item["message"] for item in warnings), warnings)


if __name__ == "__main__":
    unittest.main()
