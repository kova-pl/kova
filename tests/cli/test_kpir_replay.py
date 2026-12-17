"""Exercise persisted PIR with a fresh compiler process for every request."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import tempfile

from test_direct_x86_64_pir_diff import CompilerTest


class KpirReplay(CompilerTest):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=self.directory)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = self.root / "cache"
        self.compiler_env = dict(
            self.env, KEEL_GLOBAL_CACHE_DIR=str(self.cache),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled", KEEL_NOOP_FASTPATH="0",
            KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="1", KEEL_NO_CACHE="0",
            KOVA_KPIR_REPLAY="1", KOVA_KPIR_TRACE="1",
        )

    def build(self, cwd, expect, *flags, result=42, **variables):
        output = cwd / ("program.exe" if os.name == "nt" else "program")
        output.unlink(missing_ok=True)
        proc = subprocess.run(
            [self.compiler, "build", "main.kova", *flags, "-o", output],
            cwd=cwd, env=dict(self.compiler_env, **variables), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertRegex(proc.stdout, rf"kova kpir replay (?:{expect}) pods=[1-9]", proc.stdout)
        if variables.get("KOVA_PIR_TIMINGS") == "1":
            for phase in ("lookup", "capture", "forms", "frontend", "projection", "readers",
                          "body_keys", "compatibility", "target", "journal"):
                self.assertRegex(proc.stdout, rf"kova pir timing {phase} us=\d+")
        else:
            self.assertNotIn("kova pir timing ", proc.stdout)
        if result is not None:
            if "kova kpir replay restored" in proc.stdout:
                self.assertIn("kova kpir backend restored pods=", proc.stdout)
            else:
                self.assertNotIn("kova kpir backend restored", proc.stdout)
            self.command(output, status=result)
        return output.read_bytes()

    def snapshot(self):
        image, = (self.cache / "kpir").glob("*.kpir")
        return image

    def test_new_process_and_relocated_entry(self):
        for name in ("a", "b"):
            location = self.root / name
            location.mkdir()
            (location / "main.kova").write_text("fn main() -> i64 { return 42 }\n")
        a, b = self.root / "a", self.root / "b"
        self.build(a, "miss", KOVA_PIR_TIMINGS="1")
        image = self.snapshot()
        before = image.stat()
        self.build(a, "restored")
        self.build(b, "restored")
        self.build(b, "disabled", KEEL_NO_CACHE="1")
        self.build(b, "disabled", KEEL_CGU_CACHE="0")
        self.assertEqual(image.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(image.stat().st_ino, before.st_ino)
        (b / "main.kova").write_text("fn main() -> i64 { return 43 }\n")
        self.build(b, "miss", result=43)
        self.build(b, "restored", result=43)

    def test_reject_corruption_version_and_valid_unrelated_image(self):
        source = self.root / "main.kova"
        source.write_text("fn main() -> i64 { return 41 }\n")
        self.build(self.root, "miss", result=41)
        other = self.snapshot()
        source.write_text("fn main() -> i64 { return 42 }\n")
        self.build(self.root, "miss")
        image, = set((self.cache / "kpir").glob("*.kpir")) - {other}
        valid = image.read_bytes()
        for bad in (valid[:8], valid[:4] + b"\x01" + valid[5:],
                    valid[:-1] + bytes([valid[-1] ^ 1]), other.read_bytes()):
            image.write_bytes(bad)
            self.build(self.root, "rejected")
            self.assertEqual(image.read_bytes(), valid)
            self.build(self.root, "restored")

    def test_disabled_query_memo_still_publishes_read_evidence(self):
        (self.root / "main.kova").write_text(
            "import declared.{VALUE}\nfn main() -> i64 { return VALUE }\n")
        (self.root / "declared.kova").write_text(
            "package declared\npub const VALUE: i64 = 42\n")
        self.build(self.root, "miss", KOVA_QUERY_CACHE="0")
        self.build(self.root, "restored", KOVA_QUERY_CACHE="1")

    def test_transitive_change(self):
        (self.root / "main.kova").write_text(
            "import reader.{read_value}\nfn main() -> i64 { return read_value() }\n")
        (self.root / "reader.kova").write_text(
            "package reader\nimport declared.{VALUE}\npub fn read_value() -> i64 { return VALUE }\n")
        dep = self.root / "declared.kova"
        dep.write_text("package declared\npub const VALUE: i64 = 42\n")
        self.build(self.root, "miss")
        self.build(self.root, "restored")
        image = self.snapshot()
        old = image.read_bytes()
        dep.write_text("package declared\npub const VALUE: i64 = 43\n")
        self.build(self.root, "rejected", result=43)
        self.assertNotEqual(image.read_bytes(), old)
        self.build(self.root, "restored", result=43)

    def test_previously_safe_call_now_suspends(self):
        (self.root / "main.kova").write_text("""import reader.{read_value}
fn main() -> i64 {
    let values: [3]i64 = [0, 42, 2]
    let view = values[1..3]
    read_value()
    return view[0]
}
""")
        dep = self.root / "reader.kova"
        dep.write_text("package reader\npub fn read_value() {}\n")
        self.build(self.root, "miss")
        self.build(self.root, "restored")
        image = self.snapshot()
        good = image.read_bytes()
        dep.write_text('package reader\nextern "C" fn keel_coro_yield()\n'
                       '@io\npub fn read_value() { unsafe { keel_coro_yield() } }\n')
        failed = subprocess.run(
            [self.compiler, "build", "main.kova", "-o", "bad"], cwd=self.root,
            env=self.compiler_env, text=True, capture_output=True, timeout=120)
        self.assertGreater(failed.returncode, 0)
        self.assertIn("E0912", failed.stdout + failed.stderr)
        self.assertNotIn("kova kpir replay restored", failed.stdout + failed.stderr)
        self.assertFalse((self.root / "bad").exists())
        self.assertEqual(image.read_bytes(), good)

    def test_concurrent_same_locator_different_dependencies(self):
        # Every process has the same entry path and bytes. Each dependency
        # has a different value. The last publisher must not decide codegen.
        roots = []
        for value in range(41, 45):
            root = self.root / str(value)
            root.mkdir()
            (root / "main.kova").write_text(
                "import declared.{VALUE}\nfn main() -> i64 { return VALUE }\n")
            (root / "declared.kova").write_text(
                f"package declared\npub const VALUE: i64 = {value}\n")
            roots.append(root)

        def compile_entry(root):
            self.build(root, "miss|rejected|restored", result=int(root.name))

        self.build(roots[0], "miss", result=41)
        with ThreadPoolExecutor(max_workers=len(roots)) as pool:
            list(pool.map(compile_entry, roots))
            self.snapshot().write_bytes(b"broken")
            list(pool.map(compile_entry, roots[::-1]))
        # Only a complete wire image from one of our four writers can exist.
        self.assertEqual(self.snapshot().read_bytes()[:6], b"KPIR\x02\x00")
        self.build(roots[0], "rejected|restored", result=41)
        self.build(roots[0], "restored", result=41)

    def test_target_and_optimization_are_distinct(self):
        (self.root / "main.kova").write_text("fn main() -> i64 { return 42 }\n")
        self.build(self.root, "miss", "--opt=0")
        self.build(self.root, "miss", "--opt=2")
        self.build(self.root, "restored", "--opt=0")
        for target in ("x86_64-unknown-linux-gnu", "x86_64-pc-windows-msvc"):
            flags = ("--backend=direct-strict", "--emit-obj", "--target=" + target)
            first = self.build(self.root, "miss", *flags, result=None)
            second = self.build(self.root, "restored", *flags, result=None)
            self.assertEqual(first, second)
        self.assertEqual(len(list((self.cache / "kpir").glob("*.kpir"))), 4)

    def test_reader_index_and_replay_sidecar_parity(self):
        src = self.root / "src"
        src.mkdir()
        (self.root / "mod.kova").write_text('Mod { name: "parity", paths: ["src"] }\n')
        declared = src / "declared.kova"
        declared.write_text("package declared\npub const VALUE: i64 = 42\n")
        (src / "reader.kova").write_text(
            "package reader\nimport declared.{VALUE}\npub fn read_value() -> i64 { return VALUE }\n"
        )
        (src / "main.kova").write_text(
            "import reader.{read_value}\nfn main() -> i64 { return read_value() }\n"
        )

        def run_build(replay_flag, expected_status):
            out = self.root / "parity"
            out.unlink(missing_ok=True)
            env = dict(self.compiler_env, KOVA_KPIR_REPLAY=replay_flag, KEEL_CGU_MODE="per-module")
            proc = subprocess.run(
                [self.compiler, "build", ".", "--opt=0", "-o", out],
                cwd=self.root, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout)
            self.command(out, status=expected_status)
            return out.read_bytes(), proc.stdout

        idx_first, _ = run_build("0", 42)
        kpri_files = list((self.cache / "kpir").glob("*.kpri"))
        self.assertGreaterEqual(len(kpri_files), 1)
        self.assertEqual(list((self.cache / "kpir").glob("*.kpir")), [])
        self.assertEqual(kpri_files[0].read_bytes()[:6], b"KPRI\x01\x00")

        rep_first, rep_log = run_build("1", 42)
        kpir_files = list((self.cache / "kpir").glob("*.kpir"))
        self.assertGreaterEqual(len(kpir_files), 1)
        self.assertEqual(kpir_files[0].read_bytes()[:6], b"KPIR\x02\x00")
        self.assertIn("kova kpir replay miss", rep_log)
        self.assertLess(sum(p.stat().st_size for p in kpri_files), sum(p.stat().st_size for p in kpir_files))
        self.assertEqual(idx_first, rep_first)

        _, rep_warm_log = run_build("1", 42)
        self.assertIn("kova kpir replay restored", rep_warm_log)

        declared.write_text("package declared\npub const VALUE: i64 = 43\n")
        idx_changed, idx_changed_log = run_build("0", 43)
        rep_changed, rep_changed_log = run_build("1", 43)
        self.assertRegex(idx_changed_log, r"kova kpir invalidated [^\n]*read_value\n")
        self.assertIn("kova kpir replay rejected", rep_changed_log)
        self.assertEqual(idx_changed, rep_changed)
