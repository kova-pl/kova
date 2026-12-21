"""End-to-end tests for M22-A1 Parallel DAG Zero-KIR Build Pipeline (`kova_query_build`)."""

import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


def _clean_env(cache_dir: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
    env.update(
        KOVA_CACHE_DIR=str(cache_dir),
        KEEL_GLOBAL_CACHE_DIR=str(cache_dir),
        KEEL_SOURCE_ROOT=str(ROOT),
        KEEL_INSTALLED_ROOT=str(ROOT),
        KEEL_STD_DIR=str(ROOT / "std"),
        KOVA_STD_DIR=str(ROOT / "std"),
        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        KOVA_ZERO_KIR="1",
        KOVA_ZERO_KIR_TRACE="1",
    )
    env.update(extra)
    return env


def _parse_trace(stderr: str) -> dict[str, str]:
    for line in stderr.splitlines():
        if line.startswith("[zero-kir] "):
            out: dict[str, str] = {}
            for tok in line[len("[zero-kir] "):].split():
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    out[k] = v
            return out
    return {}


class M22ZeroKirBuildTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="m22a1-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()

    def _make_multipkg_project(self, priv_val: int = 10) -> Path:
        proj = self.root / "multipkg"
        (proj / "src" / "pkg0").mkdir(parents=True)
        (proj / "src" / "pkg1").mkdir(parents=True)

        (proj / "mod.kova").write_text(
            'Mod {\n'
            '    name: "multipkg",\n'
            '    version: "0.1.0",\n'
            '    paths: ["src", "mod.kova"],\n'
            '}\n'
        )
        # Multi-file package `bench.pkg0` discovered via short alias `import pkg0` -> `src/pkg0/pkg0.kova`
        (proj / "src" / "pkg0" / "pkg0.kova").write_text(
            "package bench.pkg0\n"
            f"fn priv_secret() -> i64 {{ let base: i64 = {priv_val}; return base }}\n"
            "pub fn compute0() -> i64 {\n"
            "    let a: i64 = 10\n"
            "    return a + priv_secret() + extra0_bias()\n"
            "}\n"
        )
        (proj / "src" / "pkg0" / "extra.kova").write_text(
            "package bench.pkg0\n"
            "pub fn extra0_bias() -> i64 { return 5 }\n"
        )
        (proj / "src" / "pkg1" / "pkg1.kova").write_text(
            "package bench.pkg1\n"
            "pub fn compute1() -> i64 { let k: i64 = 5; return k * 2 + 7 }\n"
        )
        (proj / "src" / "main.kova").write_text(
            "package bench.app\n"
            "import pkg0\n"
            "import pkg1\n"
            "fn main() -> i64 {\n"
            "    return compute0() + compute1()\n"
            "}\n"
        )
        return proj

    def test_generic_consumer_tracks_transitive_return_layout(self):
        proj = self._make_multipkg_project()
        src = proj / "src"
        (src / "pkg1" / "pkg1.kova").write_text(
            "package bench.pkg1\n"
            "import pkg0\n"
            "pub fn read[T](item: T) -> i64 { let cursor = make_cursor(); return cursor.value }\n"
        )
        (src / "main.kova").write_text(
            "package bench.app\n"
            "import pkg1\n"
            "fn main() -> i64 { return read[i64](0) }\n"
        )
        env = _clean_env(self.cache)
        # Only the indirect provider changes. The specialization in the entry
        # package must switch from an indirect return to a register return.
        for fields, values in (("a: i64, b: i64,", "a: 1, b: 2,"), ("", "")):
            (src / "pkg0" / "pkg0.kova").write_text(
                "package bench.pkg0\n"
                f"pub struct Cursor {{ {fields} pub value: i64 }}\n"
                f"pub fn make_cursor() -> Cursor {{ return Cursor {{ {values} value: 42 }} }}\n"
            )
            result = subprocess.run(
                [str(KOVA), "run", str(proj)], cwd=self.root, env=env,
                text=True, capture_output=True, timeout=240,
            )
            self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
            self.assertEqual(_parse_trace(result.stderr)["recomputed"], "3", result.stderr)

    def test_multipkg_build_red_green_cutoff_jit_run_and_emit_cbpir(self):
        proj = self._make_multipkg_project(priv_val=10)
        env = _clean_env(self.cache)
        out_bin = self.root / "app_debug"
        cbpir_out = self.root / "app.cbpir"

        # 1. Cold build + --emit-cbpir (10 + 10 + 5 + 5*2 + 7 = 42)
        cold = subprocess.run(
            [str(KOVA), "build", str(proj), "-o", str(out_bin), "--emit-cbpir", str(cbpir_out)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(cold.returncode, 0, cold.stdout + cold.stderr)
        self.assertTrue(out_bin.exists())
        trace1 = _parse_trace(cold.stderr)
        self.assertEqual(trace1.get("cmd"), "build", cold.stderr)
        self.assertEqual(int(trace1["recomputed"]), 3, cold.stderr)
        self.assertEqual(int(trace1["green"]), 0, cold.stderr)
        self.assertEqual(int(trace1["cas_misses"]), 3, cold.stderr)

        run1 = subprocess.run([str(out_bin)], cwd=self.root, capture_output=True, timeout=15)
        self.assertEqual(run1.returncode, 42)

        # Verify emitted CBPIR v1 binary header (magic "CBPR", version 1, >= 64 bytes)
        self.assertTrue(cbpir_out.exists())
        blob1 = cbpir_out.read_bytes()
        self.assertGreaterEqual(len(blob1), 64)
        magic, version = struct.unpack_from("<4sH", blob1, 0)
        self.assertEqual(magic, b"CBPR")
        self.assertEqual(version, 1)

        # 2. No-op rebuild: all 3 packages GREEN, 3 BuildCas .o hits, 0 misses, bit-identical CBPIR!
        cbpir_out2 = self.root / "app2.cbpir"
        noop = subprocess.run(
            [str(KOVA), "build", str(proj), "-o", str(out_bin), f"--emit-cbpir={cbpir_out2}"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(noop.returncode, 0, noop.stdout + noop.stderr)
        trace2 = _parse_trace(noop.stderr)
        self.assertEqual(int(trace2["recomputed"]), 0, noop.stderr)
        self.assertEqual(int(trace2["green"]), 3, noop.stderr)
        self.assertEqual(int(trace2["cas_hits"]), 3, noop.stderr)
        self.assertEqual(int(trace2["cas_misses"]), 0, noop.stderr)
        self.assertEqual(blob1, cbpir_out2.read_bytes(), "CBPIR output must be byte-identical across runs")

        # 3. Private edit in pkg0 -> Red-Green Early Cutoff!
        # Only bench.pkg0 recomputes & misses CAS; bench.pkg1 AND bench.app stay GREEN and reuse cached .o!
        (proj / "src" / "pkg0" / "pkg0.kova").write_text(
            "package bench.pkg0\n"
            "fn priv_secret() -> i64 { let base: i64 = 23; return base }\n"
            "pub fn compute0() -> i64 {\n"
            "    let a: i64 = 10\n"
            "    return a + priv_secret() + extra0_bias()\n"
            "}\n"
        )
        inc = subprocess.run(
            [str(KOVA), "build", str(proj), "-o", str(out_bin)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(inc.returncode, 0, inc.stdout + inc.stderr)
        trace3 = _parse_trace(inc.stderr)
        self.assertEqual(int(trace3["recomputed"]), 1, inc.stderr)
        self.assertEqual(int(trace3["green"]), 2, inc.stderr)
        self.assertEqual(int(trace3["cas_hits"]), 2, inc.stderr)
        self.assertEqual(int(trace3["cas_misses"]), 1, inc.stderr)

        run2 = subprocess.run([str(out_bin)], cwd=self.root, capture_output=True, timeout=15)
        self.assertEqual(run2.returncode, 55)  # 10 + 23 + 5 + 17 = 55

        # 4. Debug `kova run` via ORC JITLink (reuses all 3 cached .o files directly!)
        jit_run = subprocess.run(
            [str(KOVA), "run", str(proj)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(jit_run.returncode, 55, jit_run.stdout + jit_run.stderr)
        trace_jit = _parse_trace(jit_run.stderr)
        self.assertEqual(trace_jit.get("cmd"), "run", jit_run.stderr)
        self.assertEqual(int(trace_jit["recomputed"]), 0, jit_run.stderr)
        self.assertEqual(int(trace_jit["green"]), 3, jit_run.stderr)
        self.assertIn(trace_jit.get("mode"), ("jit", "native"), jit_run.stderr)

        # 5. Release `-O2` static link build produces working standalone binary with separate BuildCas key
        rel_bin = self.root / "app_release"
        rel = subprocess.run(
            [str(KOVA), "build", str(proj), "-O2", "-o", str(rel_bin)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(rel.returncode, 0, rel.stdout + rel.stderr)
        run_rel = subprocess.run([str(rel_bin)], cwd=self.root, capture_output=True, timeout=15)
        self.assertEqual(run_rel.returncode, 55)

    def test_custom_mod_kova_paths_and_check_emit_cbpir(self):
        proj = self.root / "custom_paths"
        (proj / "packages" / "mathlib").mkdir(parents=True)
        (proj / "mod.kova").write_text(
            'Mod {\n'
            '    name: "custom_paths",\n'
            '    paths: ["packages", "mod.kova"],\n'
            '}\n'
        )
        (proj / "packages" / "mathlib" / "mathlib.kova").write_text(
            "package custom.mathlib\n"
            "pub fn triple_eleven() -> i64 { let v: i64 = 11; return v * 3 }\n"
        )
        (proj / "packages" / "main.kova").write_text(
            "package custom.app\n"
            "import mathlib\n"
            "fn main() -> i64 { return triple_eleven() }\n"
        )

        env = _clean_env(self.cache)
        cbpir_path = self.root / "custom.cbpir"
        chk = subprocess.run(
            [str(KOVA), "check", str(proj), "--emit-cbpir", str(cbpir_path)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        self.assertTrue(cbpir_path.exists())
        self.assertEqual(cbpir_path.read_bytes()[:4], b"CBPR")

        # Also verify `kova run` works on the custom `paths: ["packages", "mod.kova"]` layout!
        run = subprocess.run(
            [str(KOVA), "run", str(proj)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(run.returncode, 33, run.stdout + run.stderr)

    def test_project_extension_siblings_do_not_create_import_cycles(self):
        proj = self.root / "extensions"
        ui = proj / "x" / "ui"
        ui.mkdir(parents=True)
        (proj / "mod.kova").write_text('Mod { name: "extensions", paths: ["x"] }\n')
        (ui / "foo.kova").write_text(
            "package x.ui.foo\nimport x.ui.core.{value}\npub fn answer() -> i64 { return value() }\n"
        )
        (ui / "core.kova").write_text(
            "package x.ui\npub fn value() -> i64 { return bias() }\n"
        )
        (ui / "extra.kova").write_text("package x.ui\nfn bias() -> i64 { return 42 }\n")
        (ui / "controls.kova").write_text(
            "package x.ui\nimport x.ui.panel.{panel}\npub fn control() -> i64 { return panel() }\n"
        )
        (ui / "panel.kova").write_text(
            "package x.ui.panel\nimport x.ui.{value}\npub fn panel() -> i64 { return value() }\n"
        )
        (ui / "unused.kova").write_text(
            "package x.ui.unused\nimport main\nfn unused() -> i64 { return missing() }\n"
        )
        env = _clean_env(self.cache)
        for module, name in (("x.ui.foo", "answer"), ("x.ui", "value")):
            (proj / "main.kova").write_text(
                f"package main\nimport {module}.{{{name}}}\nfn main() -> i64 {{ return {name}() - 42 }}\n"
            )
            for command in ("check", "run"):
                with self.subTest(module=module, command=command):
                    result = subprocess.run(
                        [str(KOVA), command, "main.kova"], cwd=proj, env=env,
                        capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_mod_build_script_selects_executable_and_test(self):
        proj = self.root / "scripted"
        (proj / "cmd").mkdir(parents=True)
        (proj / "mod.kova").write_text(
            'import std.build.{Build}\n'
            'Mod { name: "scripted", version: "0.1.0", paths: ["cmd", "mod.kova"] }\n'
            'pub fn build(mut b: Build) -> void {\n'
            '    let tool = b.add_exe("tool", b.path("cmd/tool.kova"))\n'
            '    b.install_artifact(tool)\n'
            '    let tests = b.add_test("checks", b.path("cmd/checks.kova"))\n'
            '}\n'
        )
        (proj / "cmd/tool.kova").write_text("package tool\nfn main() -> i64 { return 42 }\n")
        (proj / "cmd/checks.kova").write_text(
            'package checks\n@test("project target")\nfn test_selected() { assert(true) }\n'
        )
        env = _clean_env(self.cache)
        output = self.root / ("tool.exe" if os.name == "nt" else "tool")
        for args in (["build", ".", "-o", str(output)], ["test", "."]):
            result = subprocess.run(
                [str(KOVA), *args], cwd=proj, env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("[zero-kir]", result.stderr)
        self.assertIn("[PASS] test_selected", result.stdout + result.stderr)
        self.assertEqual(subprocess.run([str(output)], cwd=proj, timeout=10).returncode, 42)

    def test_cyclic_import_rejected_with_e0152(self):
        proj = self.root / "cyclic"
        (proj / "src").mkdir(parents=True)
        (proj / "mod.kova").write_text('Mod { name: "cyclic", paths: ["src"] }\n')
        (proj / "src" / "a.kova").write_text("package cyc.a\nimport cyc.b\npub fn fa() -> i64 { return fb() }\n")
        (proj / "src" / "b.kova").write_text("package cyc.b\nimport cyc.a\npub fn fb() -> i64 { return fa() }\n")
        (proj / "src" / "main.kova").write_text("package cyc.main\nimport cyc.a\nfn main() -> i64 { return fa() }\n")

        env = _clean_env(self.cache)
        res = subprocess.run(
            [str(KOVA), "check", str(proj)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("E0152", res.stderr)

    def test_green_generic_provider_hydration_and_new_downstream_instantiation(self):
        """Regression test for `has_gen_export` cache hydration fix:
        1. Unchanged generic-exporting upstream packages (including transitive chains)
           stay GREEN on No-op and downstream Private-Edit builds.
        2. Editing a downstream package to introduce a brand-new generic instantiation
           (and std.collections `Vec[NewStruct]`) hydrates upstream templates on-demand
           and compiles/runs accurately."""
        proj = self.root / "gen_chain"
        (proj / "src" / "gbase").mkdir(parents=True)
        (proj / "src" / "gmid").mkdir(parents=True)
        (proj / "mod.kova").write_text('Mod { name: "gen_chain", paths: ["src", "mod.kova"] }\n')
        (proj / "src" / "gbase" / "gbase.kova").write_text(
            "package gen.base\n"
            "pub fn identity[T](v: T) -> T { return v }\n"
        )
        (proj / "src" / "gmid" / "gmid.kova").write_text(
            "package gen.mid\n"
            "import gbase\n"
            "pub fn bounce[T](v: T) -> T { return identity[T](v) }\n"
        )
        (proj / "src" / "main.kova").write_text(
            "package gen.app\n"
            "import gmid\n"
            "import std.collections.{Vec}\n"
            "fn main() -> i64 {\n"
            "    let mut v: Vec[i64] = Vec[i64].new()\n"
            "    v.push(bounce[i64](41))\n"
            "    let r = v[0]\n"
            "    v.drop()\n"
            "    return r\n"
            "}\n"
        )

        env = _clean_env(self.cache)
        out_bin = self.root / "gen_app"

        # 1. Cold build
        cold = subprocess.run(
            [str(KOVA), "build", str(proj), "-o", str(out_bin)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=90,
        )
        self.assertEqual(cold.returncode, 0, cold.stdout + cold.stderr)
        t_cold = _parse_trace(cold.stderr)
        total_pkgs = int(t_cold["pkgs"])
        self.assertGreaterEqual(total_pkgs, 4, cold.stderr)
        self.assertEqual(int(t_cold["recomputed"]), total_pkgs, cold.stderr)
        self.assertEqual(subprocess.run([str(out_bin)], capture_output=True, timeout=15).returncode, 41)

        # 2. No-op build (fastpath AND DAG hydration with KEEL_NOOP_FASTPATH=0):
        # ALL packages including generic providers `gen.base`, `gen.mid`, `std.collections` stay GREEN!
        noop_fp = subprocess.run(
            [str(KOVA), "build", str(proj), "-o", str(out_bin)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(noop_fp.returncode, 0, noop_fp.stdout + noop_fp.stderr)
        t_fp = _parse_trace(noop_fp.stderr)
        self.assertEqual(int(t_fp["recomputed"]), 0, noop_fp.stderr)
        self.assertEqual(int(t_fp["green"]), total_pkgs, noop_fp.stderr)

        noop_dag = subprocess.run(
            [str(KOVA), "build", str(proj), "-o", str(out_bin)],
            cwd=self.root, env={**env, "KEEL_NOOP_FASTPATH": "0"}, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(noop_dag.returncode, 0, noop_dag.stdout + noop_dag.stderr)
        t_dag = _parse_trace(noop_dag.stderr)
        self.assertEqual(int(t_dag["recomputed"]), 0, noop_dag.stderr)
        self.assertEqual(int(t_dag["green"]), total_pkgs, noop_dag.stderr)

        # 3. Downstream edit adding brand-new generic instantiations `bounce[NewPair]` AND `Vec[NewPair]`
        # while ALL upstream generic providers (`gen.base`, `gen.mid`, `std.*`) remain GREEN!
        (proj / "src" / "main.kova").write_text(
            "package gen.app\n"
            "import gmid\n"
            "import std.collections.{Vec}\n"
            "struct NewPair { a: i64, b: i64 }\n"
            "fn main() -> i64 {\n"
            "    let p = bounce[NewPair](NewPair { a: 20, b: 22 })\n"
            "    let mut v: Vec[NewPair] = Vec[NewPair].new()\n"
            "    v.push(p)\n"
            "    let got = v[0]\n"
            "    v.drop()\n"
            "    return got.a + got.b\n"
            "}\n"
        )
        inc = subprocess.run(
            [str(KOVA), "build", str(proj), "-o", str(out_bin)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=90,
        )
        self.assertEqual(inc.returncode, 0, inc.stdout + inc.stderr)
        t_inc = _parse_trace(inc.stderr)
        self.assertEqual(int(t_inc["recomputed"]), 1, inc.stderr)
        self.assertEqual(int(t_inc["green"]), total_pkgs - 1, inc.stderr)
        self.assertEqual(int(t_inc["cas_misses"]), 1, inc.stderr)
        self.assertEqual(subprocess.run([str(out_bin)], capture_output=True, timeout=15).returncode, 42)

    def test_noop_fastpath_direct_and_llvm_and_invalidation(self):
        """Top-level build-manifest No-op fastpath works uniformly for --backend=direct and LLVM,
        and invalidates on same-size edits and newly added sibling files."""
        proj = self._make_multipkg_project(priv_val=10)
        env = _clean_env(self.cache)
        for backend in ("direct", "llvm"):
            out_bin = self.root / f"app_{backend}"
            r1 = subprocess.run(
                [str(KOVA), "build", f"--backend={backend}", str(proj), "-o", str(out_bin)],
                cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
            )
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            self.assertEqual(subprocess.run([str(out_bin)], capture_output=True, timeout=15).returncode, 42)
            mtime1 = out_bin.stat().st_mtime_ns

            # No-op hits manifest fastpath without relinking (identical binary mtime)
            r2 = subprocess.run(
                [str(KOVA), "build", f"--backend={backend}", str(proj), "-o", str(out_bin)],
                cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
            )
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            t2 = _parse_trace(r2.stderr)
            self.assertEqual(int(t2["recomputed"]), 0, r2.stderr)
            self.assertEqual(int(t2["green"]), 3, r2.stderr)
            self.assertEqual(out_bin.stat().st_mtime_ns, mtime1)

        # Same-byte-length edit (10 -> 19) immediately invalidates manifest via racy-clean content hash
        (proj / "src" / "pkg0" / "pkg0.kova").write_text(
            "package bench.pkg0\n"
            "fn priv_secret() -> i64 { let base: i64 = 19; return base }\n"
            "pub fn compute0() -> i64 {\n"
            "    let a: i64 = 10\n"
            "    return a + priv_secret() + extra0_bias()\n"
            "}\n"
        )
        out_dir = self.root / "app_direct"
        r3 = subprocess.run(
            [str(KOVA), "build", "--backend=direct", str(proj), "-o", str(out_dir)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        t3 = _parse_trace(r3.stderr)
        self.assertEqual(int(t3["recomputed"]), 1, r3.stderr)
        self.assertEqual(int(t3["green"]), 2, r3.stderr)
        self.assertEqual(subprocess.run([str(out_dir)], capture_output=True, timeout=15).returncode, 51)


    def test_cache_clean_reclaims_all_m22_directories(self):
        proj = self._make_multipkg_project(priv_val=10)
        env = _clean_env(self.cache)
        out_bin = self.root / "app_clean"
        build = subprocess.run(
            [str(KOVA), "build", str(proj), "-o", str(out_bin)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)

        # Also seed a custom top-level m22-* directory to verify dynamic discovery.
        custom = self.cache / "m22-custom" / "sub" / "artifact.bin"
        custom.parent.mkdir(parents=True, exist_ok=True)
        custom.write_bytes(b"custom-m22-artifact")

        before = sorted(p.name for p in self.cache.glob("m22-*") if p.is_dir())
        self.assertTrue(before, "expected m22-* cache directories before cache clean")
        self.assertIn("m22-custom", before)

        clean = subprocess.run(
            [str(KOVA), "cache", "clean", "--global-cache-dir", str(self.cache)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)

        remaining = sorted(p.name for p in self.cache.glob("m22-*"))
        self.assertEqual(remaining, [], f"m22-* caches remained after cache clean: {remaining}")

    def test_cache_gc_preserves_fresh_m22_and_reclaims_by_age_and_lru(self):
        proj = self._make_multipkg_project(priv_val=10)
        env = _clean_env(self.cache)
        out_bin = self.root / "app_gc"
        cold = subprocess.run(
            [str(KOVA), "build", str(proj), "-o", str(out_bin)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(cold.returncode, 0, cold.stdout + cold.stderr)

        custom_dir = self.cache / "m22-custom"
        custom_dir.mkdir(parents=True, exist_ok=True)
        old_file = custom_dir / "old.bin"
        fresh_file = custom_dir / "fresh.bin"
        old_file.write_bytes(b"o" * 256)
        fresh_file.write_bytes(b"f" * 256)
        now = time.time()
        os.utime(old_file, (now - 7200, now - 7200))
        os.utime(fresh_file, (now, now))

        # Seed a valid AC v2 record referencing a live CAS blob plus an orphan CAS blob.
        ref_digest = "a" * 64
        orphan_digest = "b" * 64
        ac_digest = "c" * 64
        ref_payload = b"referenced-cas-blob-payload"
        ref_blob = self.cache / "cas" / ref_digest[:2] / ref_digest
        ref_blob.parent.mkdir(parents=True, exist_ok=True)
        ref_blob.write_bytes(ref_payload)
        orphan_blob = self.cache / "cas" / orphan_digest[:2] / orphan_digest
        orphan_blob.parent.mkdir(parents=True, exist_ok=True)
        orphan_blob.write_bytes(b"orphan-cas-blob-payload")
        ac_record = self.cache / "ac" / ac_digest[:2] / ac_digest
        ac_record.parent.mkdir(parents=True, exist_ok=True)
        ac_record.write_text(
            f"keel.action.v2\n-\t-\n{ref_digest}\tartifact\t{len(ref_payload)}\n",
            encoding="utf-8",
        )
        os.utime(ref_blob, (now, now))
        os.utime(orphan_blob, (now, now))
        os.utime(ac_record, (now, now))

        # 1. Under budget and without --max-age, GC must NOT purge unmanifested m22-* entries
        #    and must preserve referenced CAS blobs while reclaiming orphan CAS blobs.
        gc_keep = subprocess.run(
            [str(KOVA), "cache", "gc", "--global-cache-dir", str(self.cache),
             "--max-bytes", "10G", "--min-free-bytes", "0"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(gc_keep.returncode, 0, gc_keep.stdout + gc_keep.stderr)
        self.assertTrue(fresh_file.exists(), "fresh m22-* artifact must survive non-pressured GC")
        self.assertTrue(old_file.exists(), "m22-* artifact must not be purged by zero-reference")
        self.assertTrue(ac_record.exists(), "valid AC record must survive non-pressured GC")
        self.assertTrue(ref_blob.exists(), "CAS blob referenced by valid AC record must survive GC")
        self.assertFalse(orphan_blob.exists(), "unreferenced orphan CAS blob must be reclaimed by GC")

        noop = subprocess.run(
            [str(KOVA), "build", str(proj), "-o", str(out_bin)],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(noop.returncode, 0, noop.stdout + noop.stderr)
        trace = _parse_trace(noop.stderr)
        self.assertEqual(int(trace["recomputed"]), 0, noop.stderr)
        self.assertEqual(int(trace["green"]), 3, noop.stderr)

        # 2. Age-based eviction via --max-age reclaims only expired m22-* entries.
        os.utime(old_file, (now - 7200, now - 7200))
        os.utime(fresh_file, (now, now))
        gc_age = subprocess.run(
            [str(KOVA), "cache", "gc", "--global-cache-dir", str(self.cache),
             "--max-bytes", "10G", "--min-free-bytes", "0", "--max-age", "1h"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(gc_age.returncode, 0, gc_age.stdout + gc_age.stderr)
        self.assertFalse(old_file.exists(), "expired m22-* artifact must be reclaimed by --max-age")
        self.assertTrue(fresh_file.exists(), "fresh m22-* artifact must survive --max-age")
        self.assertTrue(ref_blob.exists(), "CAS blob referenced by fresh AC record must survive --max-age")

        # 2b. --max-age=0 must evict even same-second entries.
        zero_age_cache = self.root / "zero_age_cache"
        zero_age_file = zero_age_cache / "m22-zero" / "now.bin"
        zero_age_file.parent.mkdir(parents=True)
        zero_age_file.write_bytes(b"fresh-same-second")
        gc_zero = subprocess.run(
            [str(KOVA), "cache", "gc", "--global-cache-dir", str(zero_age_cache),
             "--max-bytes", "10G", "--min-free-bytes", "0", "--max-age", "0"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(gc_zero.returncode, 0, gc_zero.stdout + gc_zero.stderr)
        self.assertFalse(zero_age_file.exists(), "--max-age=0 must evict same-second m22-* artifacts")

        # 3. Size-pressure LRU eviction reclaims oldest m22-* entries first until target-bytes.
        lru_cache = self.root / "lru_cache"
        lru_dir = lru_cache / "m22-lru"
        lru_dir.mkdir(parents=True)
        oldest = lru_dir / "oldest.bin"
        middle = lru_dir / "middle.bin"
        newest = lru_dir / "newest.bin"
        for f, age_s in ((oldest, 300), (middle, 200), (newest, 10)):
            f.write_bytes(b"x" * 4096)
            os.utime(f, (now - age_s, now - age_s))

        gc_lru = subprocess.run(
            [str(KOVA), "cache", "gc", "--global-cache-dir", str(lru_cache),
             "--max-bytes", "10000", "--target-bytes", "5000", "--min-free-bytes", "0"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(gc_lru.returncode, 0, gc_lru.stdout + gc_lru.stderr)
        self.assertFalse(oldest.exists(), "oldest m22-* artifact should be evicted first")
        self.assertFalse(middle.exists(), "second-oldest m22-* artifact should be evicted to reach target")
        self.assertTrue(newest.exists(), "newest m22-* artifact should be retained under target-bytes")

if __name__ == "__main__":
    unittest.main()
