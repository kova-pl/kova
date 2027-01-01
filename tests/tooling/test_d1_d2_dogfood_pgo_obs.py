"""Self-PGO and opt-in compiler telemetry, independent of application OBS mode."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
PHASES = {"parse", "resolve", "hir", "verify", "pir", "llvm", "direct_native",
          "link", "io", "wait_lock"}

PGO_FIXTURE = r"""
import stage1.pir.pgo_catalog.{PGO_HEADER_BYTES, pgo_known_site, pgo_read_header, pgo_write_header}
import stage1.pir.pgo_plan.{backend_pgo_plan}
import stage1.pir.cbpir_pgo.{PgoFunction, PgoCatalog, CbpirPgoSite, pgo_symbol_hash}
import stage1.pir.cbpir_pgo_plan.{CbpirPgoPlan, PgoEvidence}
import stage1.pir.cbpir_pgo_hash.{pgo_digest}
import stage1.pgo.kpgo_codec_v2.{Profile, Target, kpgo_encode_v2}
import stage1.opt.compiler_pgo_layout.{native_linker, native_pgo_order, native_order_args}
import stage1.storage.vec.{DomainVec}
import std.text.{byte_slice}

fn check() -> Result[void, String] {
    let target = Target { triple: "arm64", abi: "abi", compatibility: pgo_digest("abi"), pointer_bytes: 8 }
    let p = Profile.create(target, pgo_digest("compiler"))
    defer p.destroy()
    let wire = kpgo_encode_v2(p)?
    let h = pgo_read_header(wire)?
    let header = pgo_write_header(h)?
    assert(PGO_HEADER_BYTES == 160 && header.len() == 160 && h.size == wire.len())
    assert(header == byte_slice(wire, 0, 160))
    assert(pgo_write_header(pgo_read_header(header)?)? == header)
    assert(pgo_read_header(byte_slice(header, 0, 159)).is_err())
    assert(pgo_read_header(byte_slice(header, 0, 159) + "X").is_err())

    let cat = PgoCatalog { functions: DomainVec[PgoFunction].new(), sites: DomainVec[CbpirPgoSite].new(),
        permutation: DomainVec[u32].new(), digest: "image", counters: 6 }
    defer cat.destroy()
    cat.functions.push(PgoFunction { id: 0, pkg: "app", symbol: "hot", signature: "", cfg: "",
        sym_hash: pgo_symbol_hash("hot"), first: 0, count: 6, text_bytes: 8, flags: 0 })
    let plan = CbpirPgoPlan.create(cat.digest)
    defer plan.destroy()
    assert(!pgo_known_site(0) && !pgo_known_site(7))
    for i in 0..6 {
        let kind = builtin.lossy_to[u8](i + 1)
        assert(pgo_known_site(kind))
        let site = CbpirPgoSite { function_index: 0, ordinal: builtin.lossy_to[u32](i), kind: kind,
            pod_local_inst: 0, subsite: 0, edge_count: 1, shape_hash: "", key: "",
            counter_offset: builtin.lossy_to[u32](i), permutation_start: 0 }
        cat.sites.push(site)
        plan.counts.push(200)
        plan.evidence.push(PgoEvidence { site: site, source: 1, quality: 0, observations: 200,
            lost: 0, first: i, count: 1, target_offset: 0, target_count: 0, absent: false })
    }
    let backend = backend_pgo_plan(cat, plan, 0xffffffff)?
    defer backend.placements.drop()
    assert(backend.image_mode() == 2)
    backend.placements.push(backend.placements.index_get(0))
    for triple in ["arm64-apple-darwin", "x86_64-linux-musl", "x86_64-windows-msvc"] {
        let linker = native_linker(triple, true)
        let order = native_pgo_order(cat, backend.placements, triple, linker)
        defer order.ordered_symbols.drop()
        let args = DomainVec[String].new()
        defer args.drop()
        native_order_args(args, linker, "hot list", true)
        if triple == "arm64-apple-darwin" {
            assert(order.contents == "_hot\n" && args.len() == 4)
            assert(args.index_get(0) == "-Xlinker" && args.index_get(1) == "-order_file")
            assert(args.index_get(2) == "-Xlinker" && args.index_get(3) == "hot list")
        } else if triple == "x86_64-linux-musl" {
            assert(order.contents == "hot\n" && args.len() == 2)
            assert(args.index_get(0) == "-Xlinker" && args.index_get(1) == "--symbol-ordering-file=hot list")
        } else {
            assert(order.contents == "hot\n" && args.len() == 1 && args.index_get(0) == "/ORDER:@hot list")
        }
    }
    return Ok(void)
}

fn main() -> i32 {
    check() catch err { println(err); return 1 }
    return 0
}
"""


class Dogfood(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="self-pgo-", dir=os.getenv("KOVA_TEST_TMPDIR"))
        self.addCleanup(work.cleanup)
        self.work = Path(work.name).resolve()
        self.env = dict(os.environ, KOVA_DAEMON="0", KOVA_CGU_JOBS="2", KOVA_INSTALLED_ROOT=str(ROOT),
                        KOVA_LOCAL_CACHE_DIR=str(self.work / "local"))
        self.env.pop("KOVA_OBS_RING_DIR", None)
        self.src = self.work / "main.kova"
        self.src.write_text('fn main() { println("ok") }\n')
        self.exe = self.work / "app"
        self.profile = self.work / "timings.json"

    def invoke(self, *args, fails=False):
        result = subprocess.run(args, cwd=self.work, env=self.env, capture_output=True,
                                text=True, timeout=270)
        self.assertEqual(result.returncode != 0, fails, result.stderr[-2500:] + result.stdout[-500:])
        return result

    def compile(self, *flags, fails=False):
        return self.invoke(KOVA, "build", self.src, "--global-cache-dir", self.work / "cache",
                           *flags, "-o", self.exe, fails=fails)

    def test_profile(self):
        self.compile("--backend=llvm", "--profile-obs=timings.json")
        self.assertEqual(self.invoke(self.exe).stdout, "ok\n")
        report = json.loads(self.profile.read_text())
        self.assertGreater(report["wall_ns"], 0)
        self.assertGreaterEqual(report["unknown"], 0)
        self.assertEqual(sum(report["phases"].values()) + report["unknown"], report["wall_ns"])
        self.assertTrue({"llvm", "link", "resolve"} <= report["phases"].keys())
        self.assertTrue(all(ns > 0 for ns in report["phases"].values()))
        self.assertEqual(set(report["missing"]), PHASES - report["phases"].keys())
        self.assertLessEqual(report["phases"].keys(), PHASES)

    def timed_build(self):
        result = self.compile("--backend=llvm", "--profile-obs=timings.json", "--timings", "--json")
        return next(json.loads(line) for line in result.stdout.splitlines()
                    if line.startswith('{"schema":"keel.build-timings.v1"'))

    def test_serial_codegen_path(self):
        self.env.update(KOVA_CGU_JOBS="1", KOVA_QUERY_JOBS="1", KOVA_CGU_COUNT="8")
        functions = [f"fn f{i}(x: i64) -> i64 {{ return x + {i} }}" for i in range(256)]
        calls = [f"    x = f{i}(x)" for i in range(256)]
        self.src.write_text("\n".join(functions + ["fn main() {", "    let mut x: i64 = 0"] +
                                       calls + ["    assert(x == 32640)", "}"]))
        timings = self.timed_build()
        report = json.loads(self.profile.read_text())
        self.assertGreater(timings["cgu_misses"], 1)
        self.assertEqual(report["codegen_spans"], timings["cgu_misses"])
        self.assertGreater(report["phases"]["llvm"], 0)
        self.assertEqual(sum(report["phases"].values()) + report["unknown"], report["wall_ns"])

    def test_run_excludes_child_and_preserves_exit(self):
        self.src.write_text("import std.time.{Duration, sleep}\n"
                            "fn main() -> i32 { sleep(Duration.from_millis(600)); return 7 }\n")
        start = time.monotonic_ns()
        result = self.invoke(KOVA, "run", self.src, "--profile-obs=timings.json", fails=True)
        elapsed = time.monotonic_ns() - start
        self.assertEqual(result.returncode, 7, result.stderr)
        report = json.loads(self.profile.read_text())
        self.assertGreaterEqual(elapsed - report["wall_ns"], 500_000_000)
        self.assertIn("link", report["phases"])

    def test_profile_root_noop_tracks_source_membership(self):
        (self.work / "mod.kova").write_text('Mod { name: "app", paths: ["."] }\n')
        self.src.write_text("package app\nfn main() {}\n")
        self.assertFalse(self.timed_build()["noop_fastpath"])
        for _ in range(2):
            self.assertTrue(self.timed_build()["noop_fastpath"])
            self.assertNotIn("resolve", json.loads(self.profile.read_text())["phases"])
        added = self.work / "added.kova"
        added.write_text("package app\nfn added() {}\n")
        self.assertFalse(self.timed_build()["noop_fastpath"])
        added.unlink()
        self.assertFalse(self.timed_build()["noop_fastpath"])

    def test_default_off(self):
        self.compile()
        self.assertFalse(self.profile.exists())
        self.assertFalse(list(self.work.glob("*.kbnd")))
        # An absent file alone cannot detect an unconditional clock read.
        cas = (ROOT / "compiler/kova_query_build_cas.kova").read_text()
        for name, operation in [("kova_obs_mono_ns", "keel_monotonic_now_ns"),
                                ("kova_obs_phase_begin", "kova_obs_emit"),
                                ("kova_obs_cache_stat", "kova_obs_emit")]:
            body = cas.split("fn " + name + "(", 1)[1].split("\n}", 1)[0]
            self.assertLess(body.index("if !kova_obs_recording()"), body.index(operation))
        path = (ROOT / "compiler/obs_compiler_path.kova").read_text()
        self.assertRegex(path, r"if !enabled \{ return 0 \}\s+return unsafe \{ keel_monotonic_now_ns")

    def test_flight_and_validation(self):
        self.compile("--obs-flight=recordings", "--obs-slow-ms=9999999")
        self.assertFalse(list((self.work / "recordings").glob("*.kbnd")))
        self.compile("--obs-flight=recordings", "--obs-slow-ms=0", "--obs-pressure-percent=95")
        bundle, = (self.work / "recordings").glob("*.kbnd")
        self.assertEqual(bundle.read_bytes()[:4], b"KBND")
        for flag in ("--obs-pressure-percent=101", "--obs-slow-ms=-1", "--profile-obs=", "--obs-flight="):
            with self.subTest(flag=flag):
                self.assertIn(flag.split("=")[0], self.compile(flag, fails=True).stderr)
        self.compile("--profile-obs=main.kova", fails=True)
        self.assertTrue(self.src.read_text().startswith("fn main"))

    def test_profile_preserves_pgo_input_before_report(self):
        source = self.work / "input.kpgo"
        source.write_bytes(b"KPGO sentinel")
        result = self.compile("--pgo-use=input.kpgo", "--pgo-report=report.json",
                              f"--profile-obs={source}", fails=True)
        self.assertIn("profile aliases PGO input", result.stderr)
        self.assertEqual(source.read_bytes(), b"KPGO sentinel")
        self.assertFalse((self.work / "report.json").exists())

    def test_profile_preserves_running_compiler(self):
        compiler = Path(shutil.copy2(KOVA, self.work / KOVA.name))
        before = compiler.stat()
        result = self.invoke(compiler, "build", self.src, f"--profile-obs={compiler}",
                             "-o", self.exe, fails=True)
        self.assertIn("profile aliases", result.stderr)
        self.assertEqual(compiler.stat().st_ino, before.st_ino)
        self.assertEqual(compiler.stat().st_size, before.st_size)

    def test_profile_preserves_project_metadata(self):
        manifest = self.work / "mod.kova"
        manifest.write_text('Mod { name: "app", paths: ["."] }\n')
        self.compile()
        for file in (manifest, self.work / "kova.lock"):
            with self.subTest(file=file.name):
                if file != manifest:
                    file.write_text("lock sentinel")
                before = file.read_bytes()
                result = self.compile(f"--profile-obs={file.name}", fails=True)
                self.assertIn("profile aliases " + file.name, result.stderr)
                self.assertEqual(file.read_bytes(), before)

    def test_profile_preserves_import_on_cache_hit(self):
        (self.work / "mod.kova").write_text('Mod { name: "app", paths: ["src"] }\n')
        src = self.work / "src"
        src.mkdir()
        self.src = src / "main.kova"
        self.src.write_text("package app\nimport helper.{answer}\nfn main() { assert(answer() == 42) }\n")
        helper = src / "helper.kova"
        contents = "package helper\npub fn answer() -> i64 { return 42 }\n"
        helper.write_text(contents)
        self.compile()
        result = self.compile("--profile-obs=src/helper.kova", fails=True)
        self.assertIn("profile aliases", result.stderr)
        self.assertEqual(helper.read_text(), contents)

    def test_external_order_file(self):
        order = self.work / "hot symbols.order"
        order.write_text("_hot\n" if sys.platform == "darwin" else "hot\n")
        flag = f"--pgo-order-file={order}"
        result = self.invoke(KOVA, "print-link-args", "--json", flag)
        args = json.loads(result.stdout)["args"]
        if sys.platform == "darwin":
            expected = ["-Xlinker", "-order_file", "-Xlinker", str(order)]
        elif os.name == "nt":
            expected = ["/ORDER:@" + str(order)]
        else:
            expected = ["-Xlinker", "--symbol-ordering-file=" + str(order)]
        i = args.index(expected[0])
        self.assertEqual(args[i:i + len(expected)], expected)
        self.invoke(KOVA, "print-link-args", flag, flag, fails=True)
        order.unlink()
        self.invoke(KOVA, "print-link-args", flag, fails=True)

    def test_wire_plan_and_order_files(self):
        self.src.write_text(PGO_FIXTURE)
        self.compile("--opt=0")
        self.invoke(self.exe)

    def configure_graph(self):
        module = ROOT / "cmake/KovaSelfPGO.cmake"
        (self.work / "CMakeLists.txt").write_text(f"""
cmake_minimum_required(VERSION 3.20)
project(kova NONE)
set_property(GLOBAL PROPERTY JOB_POOLS keel_stage1_compile=1)
set(_keel_compiler_only ON)
set(_keel_stage1_bootstrap_env "${{CMAKE_COMMAND}}" -E env)
set(_keel_public_alias "{KOVA.as_posix()}")
set(_kova_query_root "{ROOT.as_posix()}")
set(KEEL_BOOTSTRAP_BACKEND_RSP "${{CMAKE_BINARY_DIR}}/backend.rsp")
add_custom_target(kova)
include("{module.as_posix()}")
""")
        if os.name == "posix":
            import fcntl
            for slot in (1, 2):
                lock = open(f"/tmp/kova-s1-slot{slot}.lock", "a")
                self.addCleanup(lock.close)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    continue
            else:
                fcntl.flock(lock, fcntl.LOCK_EX)
        self.invoke("cmake", "-S", ".", "-B", "out", "-G", "Ninja")
        return (self.work / "out/build.ninja").read_text(), KOVA

    def test_self_pgo_graph(self):
        # Prefer the actual project when configured with the opt-in module.
        binary = KOVA.parent.parent if KOVA.parent.name == "stage1-bin" else KOVA.parent
        ninja = binary / "build.ninja"
        graph = ninja.read_text() if ninja.exists() else ""
        base = binary / KOVA.name
        module = ROOT / "cmake/KovaSelfPGO.cmake"
        if str(module) not in graph or ninja.stat().st_mtime_ns < module.stat().st_mtime_ns:
            graph, base = self.configure_graph()
        prev = "kova"
        for stage in ("runtime_train", "train", "collect", "merge", "runtime_use", "opt", "verify"):
            target = "kova_pgo_" + stage
            self.assertRegex(graph, rf"(?m)^build {target}: phony .*\b{prev}\b")
            rule = graph.split("build CMakeFiles/" + target + " ", 1)[1].split("\n\n", 1)[0]
            self.assertIn("pool = keel_stage1_compile", rule)
            if stage.startswith("runtime_") or stage in ("train", "opt"):
                self.assertIn("KOVA_DEBUG_STATIC_RT=1", rule)
            if stage.startswith("runtime_"):
                self.assertRegex(rule, r"KOVA_RT_LIB=.*kova_rt\.(?:a|lib).*--build")
                self.assertNotIn("kova-pgo-train", rule)
            if stage == "opt":
                command = re.search(r"COMMAND = (.+)", rule)[1]
                self.assertEqual(Path(re.search(r"(\S+) build ", command)[1]).resolve(), base)
                self.assertIn("--pgo-use=", command)
                self.assertNotIn("kova-pgo-train", command)
            prev = target


if __name__ == "__main__":
    unittest.main()
