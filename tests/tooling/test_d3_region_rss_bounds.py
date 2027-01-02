"""D3 ownership checks. Set KOVA_BIN and KOVA_BASELINE_BIN for compiler parity."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
COMPILER = ROOT / "compiler"
CANDIDATE = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
BASELINE = os.environ.get("KOVA_BASELINE_BIN")


def function(source, name):
    start = source.index(f"fn {name}(")
    return source[start:source.index("\n}", start)]


class RegionOwnership(unittest.TestCase):
    def test_worker_budgets(self):
        llvm = (COMPILER / "llvm_lower_cgu.kova").read_text()
        build = (COMPILER / "kova_query_build.kova").read_text()
        budget = function(llvm, "lil_worker_pass_budget")
        self.assertIn("KOVA_CGU_ARENA_MIB", budget)
        self.assertIn("REGION_BUDGET_PASS / 2", budget)
        self.assertIn("REGION_BUDGET_PASS / 1048576", budget)
        open_pass = function(llvm, "lil_open_worker_pass")
        self.assertIn("ArenaMgr.try_create(capacity)", open_pass)
        self.assertIn("floor_ceiling + REGION_BUDGET_PASS", open_pass)
        self.assertIn("lil_check_worker_budget(limit, input_bytes, ticket)", open_pass)
        publish = function(llvm, "lil_run_publishes")
        self.assertIn("keel_rt_host_file_size(work.object)", publish)
        self.assertIn("keel_remove_file(path)", publish)
        self.assertLess(publish.index("scratch.check()"), publish.index("publish_fn("))
        for source, worker in (
            (build, "qbuild_run_shard_worker"),
            (llvm, "lil_run_lookups"),
            (llvm, "lil_run_shards"),
            (llvm, "lil_run_publishes"),
        ):
            with self.subTest(worker=worker):
                body = function(source, worker)
                self.assertNotIn("try_unbounded(", body)
                self.assertIn("let budget = lil_worker_pass_budget()", body)
                self.assertIn("lil_open_worker_pass(budget, ticket,", body)
                self.assertIn("arena.destroy()", body)

    def test_generation_lifetimes(self):
        dag = (COMPILER / "kova_query_dag.kova").read_text()
        retry = function(dag, "dag_lower_with_templates")
        loop = retry[retry.index("while "):retry.rindex("\n    }")]
        self.assertLess(loop.index("ScopeArena.new_package"), loop.index("with (mem: attempt.mgr())"))
        self.assertIn("if !added && shared.scope_frontend", loop)
        self.assertLess(loop.index("attempt.into_raw()"), loop.index("return hir"))
        self.assertLess(loop.index("hir.destroy()"), loop.index("attempt.close()"))
        self.assertNotIn("continue", loop)
        self.assertIn("ScopeArena.new_pass", loop)
        emit = function(dag, "dag_exec_backend_job")
        self.assertNotIn("append_bytes(", emit)
        self.assertLess(emit.index("cbpir_region.close()"), emit.index("query_hash_bytes_fnv64(blob)"))
        pir = (COMPILER / "pir/hir_to_cbpir.kova").read_text()
        for name in ("h2c_regular_body", "h2c_emit_function_pods"):
            self.assertIn("with (mem: scratch.mgr()) { PodBuilder.create(", function(pir, name))

    @unittest.skipUnless(CANDIDATE.is_file(), "set KOVA_BIN to a built compiler")
    def test_hydrated_templates_and_wire_bytes(self):
        with tempfile.TemporaryDirectory(prefix="kova-d3-") as directory:
            root = Path(directory)
            project = root / "chain"
            src = project / "src"
            (src / "base").mkdir(parents=True)
            (src / "mid").mkdir()
            (project / "mod.kova").write_text('Mod { name: "chain", paths: ["src"] }\n')
            (src / "base/base.kova").write_text(
                "package base\npub fn identity[T](v: T) -> T { return v }\n"
            )
            (src / "mid/mid.kova").write_text(
                "package mid\nimport base\npub fn bounce[T](v: T) -> T { return identity[T](v) }\n"
            )
            main = src / "main.kova"
            header = "package app\nimport mid\n"
            binary = root / "app"
            blob = root / "app.bpir"

            def compile_app(compiler, cache, expected):
                env = dict(os.environ, KOVA_CGU_JOBS="2", KOVA_ZERO_KIR_TRACE="1",
                           KOVA_CACHE_DIR=str(cache), KOVA_GLOBAL_CACHE_DIR=str(cache),
                           KOVA_NOOP_FASTPATH="0", KOVA_NO_CACHE="0")
                blob.unlink(missing_ok=True)
                result = subprocess.run(
                    [compiler, "build", project, "--emit-cbpir", blob, "-o", binary],
                    cwd=root, env=env, text=True, capture_output=True, timeout=240,
                )
                self.assertEqual(result.returncode, 0, result.stderr[-3000:])
                self.assertEqual(subprocess.run([binary], timeout=15).returncode, expected)
                self.assertGreater(blob.stat().st_size, 0)
                return blob.read_bytes(), result.stderr

            main.write_text(header + "fn main() -> i64 { return bounce[i64](41) }\n")
            compile_app(CANDIDATE, root / "warm", 41)
            # A new type needs both green providers, including the transitive callee.
            main.write_text(header + """struct Pair { a: i64, b: i64 }
fn main() -> i64 {
    let pair = bounce[Pair](Pair { a: 20, b: 22 })
    let add = |x: i64| { return x + pair.b }
    return add(pair.a)
}
""")
            warm, trace = compile_app(CANDIDATE, root / "warm", 42)
            self.assertRegex(trace, r"\brecomputed=1\b")
            green = re.search(r"\bgreen=(\d+)", trace)
            self.assertIsNotNone(green, trace[-1000:])
            self.assertGreaterEqual(int(green[1]), 2)
            cold, _ = compile_app(CANDIDATE, root / "cold", 42)
            self.assertEqual(warm, cold)
            if BASELINE:
                reference, _ = compile_app(Path(BASELINE).resolve(), root / "reference", 42)
                self.assertEqual(cold, reference)

    @unittest.skipUnless(CANDIDATE.is_file(), "set KOVA_BIN to a built compiler")
    def test_low_budget_parallel_cgu_overrun_and_recovery(self):
        def write_fixture(project, per_shard, branchy, expected):
            src = project / "src"
            src.mkdir(parents=True)
            (project / "mod.kova").write_text('Mod { name: "budget", paths: ["src"] }\n')
            for shard in range(2):
                lines = ["package budget"]
                start = shard * per_shard
                for idx in range(start, start + per_shard):
                    if branchy:
                        body = "\n".join(
                            f"    let v{k} = (x + {k}) * (y ^ {k + 3}); "
                            f"if v{k} > {k * 10} {{ acc += v{k} }} else {{ acc -= v{k} }}"
                            for k in range(1, 10)
                        )
                        lines.append(
                            f"fn helper_{idx}(x: i64, y: i64) -> i64 {{\n"
                            f"    let mut acc = {idx}\n{body}\n    return acc\n}}"
                        )
                    else:
                        expr = " + ".join(f"(x + {k}) * (y ^ {k + 3})" for k in range(1, 25))
                        lines.append(
                            f"fn helper_{idx}(x: i64, y: i64) -> i64 {{ "
                            f"let mut acc = {idx}; acc += {expr}; return acc }}"
                        )
                (src / f"shard_{shard}.kova").write_text("\n".join(lines) + "\n")
            calls = " + ".join(f"(helper_{idx}(1, 2) & 1)" for idx in range(0, per_shard * 2, 10))
            (src / "main.kova").write_text(
                f"package budget\nfn main() -> i64 {{ let _mix = {calls}; return {expected} + (_mix & 0) }}\n"
            )

        def run_build(root, project, cache, binary, backend, budget_mib=None, emit_cbpir=None):
            env = dict(
                os.environ,
                KOVA_CGU_JOBS="2",
                KOVA_CGU_COUNT="2",
                KOVA_CGU_MODE="consistent-hash",
                KOVA_CACHE_DIR=str(cache),
                KOVA_GLOBAL_CACHE_DIR=str(cache),
                KOVA_NOOP_FASTPATH="0",
                KOVA_NO_CACHE="0",
            )
            env.pop("KOVA_CGU_ARENA_MIB", None)
            if budget_mib is not None:
                env["KOVA_CGU_ARENA_MIB"] = str(budget_mib)
            cmd = [CANDIDATE, "build", project, f"--backend={backend}", "-o", binary]
            if emit_cbpir is not None:
                cmd.extend(["--emit-cbpir", emit_cbpir])
            return subprocess.run(cmd, cwd=root, env=env, text=True, capture_output=True, timeout=60)

        with tempfile.TemporaryDirectory(prefix="kova-d3-budget-") as directory:
            root = Path(directory)
            large_project = root / "large"
            write_fixture(large_project, per_shard=120, branchy=False, expected=42)
            for backend in ("llvm", "direct"):
                with self.subTest(case="admission", backend=backend):
                    cache = root / f"cache-large-{backend}"
                    binary = root / f"app-large-{backend}"
                    blob = root / f"large-{backend}.bpir"
                    failed = run_build(
                        root, large_project, cache, binary, backend, budget_mib=1, emit_cbpir=blob
                    )
                    self.assertGreater(failed.returncode, 0, failed.stderr[-2000:])
                    self.assertLess(failed.returncode, 128, failed.stderr[-2000:])
                    self.assertNotEqual(failed.returncode, 101, failed.stderr[-2000:])
                    self.assertGreater(blob.stat().st_size, 1048576)
                    match = re.search(
                        r"CGU arena budget exceeded for worker ticket \d+: (\d+) bytes exceed 1048576 \(KOVA_CGU_ARENA_MIB\)",
                        failed.stderr,
                    )
                    self.assertIsNotNone(match, failed.stderr[-2000:])
                    self.assertEqual(int(match[1]), blob.stat().st_size)

                    recovered = run_build(root, large_project, cache, binary, backend)
                    self.assertEqual(recovered.returncode, 0, recovered.stderr[-3000:])
                    self.assertEqual(subprocess.run([binary], timeout=15).returncode, 42)

            scratch_project = root / "scratch"
            write_fixture(scratch_project, per_shard=15, branchy=True, expected=43)
            with self.subTest(case="post_work_scratch", backend="direct"):
                cache = root / "cache-scratch-direct"
                binary = root / "app-scratch-direct"
                blob = root / "scratch.bpir"
                failed = run_build(
                    root, scratch_project, cache, binary, "direct", budget_mib=1, emit_cbpir=blob
                )
                self.assertGreater(failed.returncode, 0, failed.stderr[-2000:])
                self.assertLess(failed.returncode, 128, failed.stderr[-2000:])
                self.assertNotEqual(failed.returncode, 101, failed.stderr[-2000:])
                self.assertLess(blob.stat().st_size, 1048576)
                match = re.search(
                    r"CGU arena budget exceeded for worker ticket \d+: (\d+) bytes exceed 1048576 \(KOVA_CGU_ARENA_MIB\)",
                    failed.stderr,
                )
                self.assertIsNotNone(match, failed.stderr[-2000:])
                self.assertGreater(int(match[1]), 1048576)

                recovered = run_build(root, scratch_project, cache, binary, "direct")
                self.assertEqual(recovered.returncode, 0, recovered.stderr[-3000:])
                self.assertEqual(subprocess.run([binary], timeout=15).returncode, 43)


if __name__ == "__main__":
    unittest.main()
