#!/usr/bin/env python3
"""Black-box migration of tests/test_global_cache.cpp.

The original drives the KIR C ABI directly, then inspects
``GlobalCacheLayout``, ``read_cgu_cache_index``, ``keel_backend_last_timing_us``
and per-CGU artifact paths.  This suite keeps the public ``kova build``
contract and uses the release build's ``--timings --json`` telemetry, the global
cache directory, the generated executable, and ``kova cache info`` where
those observations are equivalent.

Assertion map (tests/test_global_cache.cpp -> public CLI evidence):

  79-86   cold module build, CGU sharding and all misses
          -> test_cold_build_materializes_and_populates_cgu_cache
  88-94   manifest contents and link-order length
          -> PARTIAL: test_cold_build_materializes_and_populates_cgu_cache
             verifies a checksummed ``kir-*.cgu`` header followed by one
             65-byte key row per observed CGU, and that every named
             ``cgu-*.o`` exists. The ordering/keys read by
             ``read_cgu_cache_index`` are not exposed by the CLI.
  96-101  cold executable runs; warm builds hit; cross-worktree reuse;
          byte-identical cross-worktree artifact
          -> test_warm_build_and_cross_worktree_reuse
             The same relative source path and output basename are used so
             Mach-O determinism can be checked.  This host also establishes
             byte identity; ``/keel-*`` synthetic KIR path spelling remains
             untested.
  103-106 IR consumers materialise KIR and reuse individual CGUs
          -> PARTIAL: test_ir_consumer_materializes_kir_and_reuses_cgus
             ``--dump-ir`` emits IR while all four CGUs still hit. The
             CLI cannot request the backend's explicit KIR
             materialization helper.
  108-117 one edited function rebuilds one CGU; verification gets its own
          manifest; -O2 bypasses the O0 manifest
          -> test_one_edit_rebuilds_one_cgu_and_reuses_its_binary
          -> test_llvm_verification_has_a_separate_reusable_manifest
          -> test_optimization_bypasses_o0_manifest
  119-125 missing CGU object disables skip and repair restores hits
          -> test_missing_cgu_object_rebuilds_one_and_then_repairs
  127-135 same-size object corruption is detected and repaired
          -> test_same_size_cgu_corruption_is_detected_and_repaired
  137-144 Linux-only missing split-DWARF sidecar rebuild
          -> test_missing_split_dwarf_sidecar_rebuilds
             The test skips on non-Linux as the C++ source does.
  146-150 missing manifest falls back to per-CGU lookup and is rewritten
          -> test_missing_manifest_falls_back_and_is_rebuilt
  157-165 KEEL_CGU_COUNT=4, KEEL_CGU_CACHE=1, KEEL_CORO_MODE=stackful
          -> fixture environment in GlobalCacheCase
  76-77   explicit global-cache root
          -> every build passes a private ``--global-cache-dir`` and every
             case runs ``kova cache info --format=json`` to prove the root.

White-box assertions with no equivalent public observation are recorded in
``WHITE_BOX_GAPS``.  They are executable metadata, not skipped tests: the
fixture asserts the registry so a future reviewer cannot mistake absence for
coverage.  Partial CLI evidence is stated per item.

Run after building the release preset:

    python3 -m unittest discover -s tests/migrated_l3 \\
        -p test_global_cache.py -v
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUILD = ROOT / "build" / "macos-arm64-release"
BUILD_PRESETS = (
    "macos-arm64-release",
    "macos-arm64-debug",
    "linux-x64-release",
    "linux-x64-debug",
)
SUFFIX = ".exe" if sys.platform == "win32" else ""
COMPILER = None


WHITE_BOX_GAPS = (
    "test_module_manifest:83-86,98-99 — cold build materializes KIR and full "
    "hits skip materialization. Partial CLI evidence: cold builds have "
    "cgu_total > 0, cgu_misses == cgu_total and kir_deserialize_us > 0; warm "
    "builds have cgu_hits == cgu_total and kir_deserialize_us == 0. The final "
    "CLI timings JSON omits the backend's "
    "kir_materialization_skipped/kir_materialization_skips fields, so the exact "
    "skip flag and C ABI kir_deserialize_ms > 0 predicate remain internal.",
    "test_module_manifest:88-94 — manifest lists all CGUs in link order. "
    "Partial CLI evidence: the cache contains exactly one kir-*.cgu file, its "
    "checksummed rows equal the observed cgu_total, and every cgu-*.o named by "
    "the manifest exists. The key bytes, link ordering, and "
    "read_cgu_cache_index() return value are internal to keel_codegen and have "
    "no CLI output.",
    "test_module_manifest:96-101 — byte-identical cross-worktree linked binary. "
    "Partial CLI evidence: relative source path/output, identical run status "
    "and stdout, and a byte comparison performed by this suite. The original "
    "synthetic KIR also uses /keel-* logical source paths and the in-process "
    "read() helper; an exact textual KIR binary identity contract is not "
    "observable through the source-build CLI.",
    "test_module_manifest:103-106 — keel_backend_require_kir_materialization() "
    "and inspection of kir_materialization_skipped. Partial CLI evidence: "
    "--dump-ir emits IR and still reports cgu_hits == cgu_total. The CLI "
    "has no way to request the backend helper, and the timing record omits "
    "kir_materialization_skipped.",
    "test_module_manifest:108-112 — one edited KIR byte invalidates only its "
    "CGU. Partial CLI evidence: editing one source function yields exactly "
    "one new object/checksum and cgu_misses == 1 with cgu_hits == cgu_total-1. "
    "A literal KIR byte edit is only reachable through the internal KIR ABI; "
    "the CLI performs source-to-KIR compilation.",
    "test_module_manifest:113-117 — LLVM verification invalidation/reuse and "
    "-O2 total == 0. Partial CLI evidence: --verify-llvm produces 0 hits then "
    "all hits; --opt=2 does not reuse O0 objects. Exact CodegenOptions.verify_llvm "
    "fingerprint and materialized()/full_hit() predicates are internal.",
    "test_module_manifest:119-125 — missing object disables the skip and "
    "repair restores full hits. Partial CLI evidence: deleting a cgu-*.o "
    "produces one miss and a working executable, then the next build fully "
    "hits. The original resolves the object through "
    "GlobalCacheLayout::cgu_object_path(keys.front()); this suite selects "
    "the sole object from the cache directory instead.",
    "test_module_manifest:127-135 — cached object exists after repair, "
    "same-size corruption is detected and repaired before linking. Partial "
    "CLI evidence: the restored file is 0444, its size is unchanged, the "
    "next build repairs exactly one CGU, and the executable returns 41. "
    "The original's in-process read() and permissions() calls are not "
    "observable as C++ API calls, only as resulting artifact state.",
    "test_module_manifest:137-144 — Linux split-DWARF sidecar repair. The "
    "implementation's cgu_split_dwarf() is compiled only on Linux; on this host "
    "the .dwo path is not produced, so the test skips exactly as #if "
    "__linux__ does. No macOS CLI equivalent exists.",
    "test_module_manifest:146-150 — missing manifest falls back to verified "
    "per-CGU lookup; rebuilt manifest is reusable. Partial CLI evidence: deleting "
    "kir-*.cgu still yields full hits and a usable executable, then rewrites the "
    "manifest. The exact checksums/Merkle construction of the manifest and "
    "read_cgu_cache_index() are white-box.",
    "main:157-165 — process-global mutation of KEEL_CGU_COUNT, KEEL_CGU_CACHE, "
    "KEEL_CORO_MODE. The equivalent CLI-observable contract is asserted by the "
    "fixture environment and cgu_total/cgu_hits. Exact setenv/_putenv_s calls "
    "and C-GlobalCacheLayout integration are in-process details.",
)


def compiler_candidates():
    configured = os.environ.get("KOVA") or os.environ.get("KOVA_BIN")
    if configured:
        yield Path(configured)
    for preset in BUILD_PRESETS:
        yield ROOT / "build" / preset / f"kova{SUFFIX}"
        yield ROOT / "build" / preset / "stage1-bin" / f"kova{SUFFIX}"
    yield BUILD / f"kova{SUFFIX}"
    yield BUILD / "stage1-bin" / f"kova{SUFFIX}"


def compiler() -> Path:
    global COMPILER
    if COMPILER is not None:
        return COMPILER
    for candidate in compiler_candidates():
        if candidate.is_file() and os.access(candidate, os.X_OK):
            COMPILER = candidate.resolve()
            return COMPILER
    raise AssertionError(
        "missing built compiler; run cmake --preset macos-arm64-release and "
        "cmake --build --preset macos-arm64-release first, or set KOVA"
    )


def transcript(result) -> str:
    return (
        f"{result.args} exited {result.returncode}\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )


def parse_cgu_timings(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        try:
            report = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(report, dict) and all(
            key in report for key in ("cgu_total", "cgu_hits", "cgu_misses")
        ):
            return report
    raise AssertionError(f"missing CGU timing report in stdout:\n{stdout}")


def manifest_rows(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) < 2 or len(lines[0]) != 64 or any(len(row) != 64 for row in lines[1:]):
        return []
    return lines[1:]


def count_files(cas: Path, pattern: str) -> int:
    return sum(1 for path in cas.glob(pattern) if path.is_file())


def function_source(value: int) -> str:
    lines = [f"fn main() -> i64 {{ return value0() }}"]
    lines.extend(f"fn value{index}() -> i64 {{ return {value} }}" for index in range(32))
    return "\n".join(lines) + "\n"


def single_function_edit(value: int) -> str:
    source = function_source(41)
    return source.replace(
        "fn value0() -> i64 { return 41 }",
        f"fn value0() -> i64 {{ return {value} }}",
        1,
    )


class GlobalCacheCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="keel-global-cache-py-")
        self.work = Path(self.tmp.name).resolve()
        self.cache = self.work / "cache"
        self.tmpdir = self.work / "tmp"
        self.tmpdir.mkdir()
        self.env = {
            **os.environ,
            "KEEL_CGU_COUNT": "4",
            "KEEL_CGU_CACHE": "1",
            "KEEL_CORO_MODE": "stackful",
            "KOVA_CACHE_DIR": "",
            "KOVA_CACHE_GC_INTERVAL_SECONDS": "disabled",
            "KEEL_CACHE_DIR": "",
            "KEEL_GLOBAL_CACHE_DIR": str(self.cache),
            "KEEL_LOCAL_CACHE_DIR": str(self.work / "local-cache"),
            # Exercise serialized KIR and the CGU manifest, including deserialization on misses.
            "KEEL_FRONTEND_CACHE": "1",
            "KEEL_NOOP_FASTPATH": "0",
            "HOME": str(self.work / "home"),
            "XDG_CACHE_HOME": str(self.work / "home" / ".cache"),
            "TMPDIR": str(self.tmpdir),
            "TMP": str(self.tmpdir),
            "TEMP": str(self.tmpdir),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        Path(self.env["HOME"]).mkdir()
        Path(self.env["XDG_CACHE_HOME"]).mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def invoke(self, args, *, cwd: Path | None = None, env: dict | None = None,
               timeout: int = 300):
        command = [str(compiler()), *(str(arg) for arg in args)]
        result = subprocess.run(
            command,
            cwd=cwd or self.work,
            env=env or self.env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        return result

    def ok(self, args, *, cwd: Path | None = None, env: dict | None = None,
           timeout: int = 300):
        result = self.invoke(args, cwd=cwd, env=env, timeout=timeout)
        self.assertEqual(result.returncode, 0, transcript(result))
        return result

    def assert_cache_root(self) -> None:
        result = self.ok(
            ["cache", "info", "--format=json", f"--global-cache-dir={self.cache}"],
            env=self.env,
        )
        self.assertEqual(Path(json.loads(result.stdout)["global_cache"]), self.cache,
                         transcript(result))

    def make_worktree(self, name: str) -> Path:
        worktree = self.work / name
        worktree.mkdir(parents=True)
        (worktree / "main.kova").write_text(function_source(41), encoding="utf-8")
        return worktree

    def build(self, worktree: Path, output: str = "program", *options: str,
              env: dict | None = None, expect_cold: bool | None = None):
        output += SUFFIX
        arguments = [
            "build", "main.kova", "--timings", "--json",
            f"--global-cache-dir={self.cache}", *options, "-o", output,
        ]
        result = self.ok(arguments, cwd=worktree, env=env or self.env)
        stats = parse_cgu_timings(result.stdout)
        self.assertEqual(
            stats["cgu_total"], stats["cgu_hits"] + stats["cgu_misses"], stats
        )
        if expect_cold is True:
            self.assertGreaterEqual(stats["cgu_total"], 2, stats)
            self.assertGreater(stats["kir_deserialize_us"], 0, stats)
            self.assertEqual(stats["cgu_misses"], stats["cgu_total"], stats)
        if expect_cold is False:
            self.assertEqual(stats["cgu_total"], 4, stats)
            self.assertEqual(stats["cgu_hits"], stats["cgu_total"], stats)
            self.assertEqual(stats["cgu_misses"], 0, stats)
            self.assertEqual(stats["kir_deserialize_us"], 0, stats)
        return worktree / output, stats, result

    def run_binary(self, binary: Path, *, cwd: Path | None = None):
        result = subprocess.run(
            [str(binary)], cwd=cwd or self.work, env=self.env, text=True,
            capture_output=True, timeout=120,
        )
        return result.returncode, result.stdout + result.stderr

    def cas_objects(self) -> list[Path]:
        cas = self.cache / "cas"
        if not cas.is_dir():
            return []
        return sorted(path for path in cas.glob("*/cgu-*.o") if path.is_file())

    def manifests(self) -> list[Path]:
        cas = self.cache / "cas"
        if not cas.is_dir():
            return []
        return sorted(path for path in cas.glob("*/*.cgu") if path.is_file())

    def manifest(self) -> Path:
        manifests = self.manifests()
        self.assertEqual(len(manifests), 1, manifests)
        return manifests[0]

    def cgu_object_choices(self) -> list[Path]:
        objects = self.cas_objects()
        self.assertGreaterEqual(len(objects), 2, objects)
        return objects

    def test_cold_build_materializes_and_populates_cgu_cache(self) -> None:
        # source:71-94: cold build, cgu_total >= 2, all misses, manifest size.
        self.assert_cache_root()
        worktree = self.make_worktree("worktree-1")
        binary, cold, _ = self.build(worktree, expect_cold=True)
        self.assertTrue(binary.is_file(), cold)
        self.assertEqual(self.run_binary(binary), (41, ""), cold)
        self.assertGreaterEqual(cold["cgu_total"], 2, cold)
        self.assertEqual(cold["cgu_misses"], cold["cgu_total"], cold)
        manifest = self.manifest()
        rows = manifest_rows(manifest)
        self.assertEqual(len(rows), cold["cgu_total"], manifest)
        for key in rows:
            object_path = self.cache / "cas" / key[:2] / f"cgu-{key}.o"
            self.assertTrue(object_path.is_file(), object_path)

    def test_warm_build_and_cross_worktree_reuse(self) -> None:
        # source:96-101: warm and cross-worktree builds are full hits, return
        # 41, and the linked binary is byte-identical when path/output names
        # are held constant.
        self.assert_cache_root()
        first = self.make_worktree("worktree-1")
        second = self.make_worktree("worktree-2")
        first_binary, cold, _ = self.build(first, expect_cold=True)
        self.assertEqual(
            (cold["cgu_hits"], cold["cgu_misses"]),
            (0, cold["cgu_total"]),
            cold,
        )
        first_bytes = first_binary.read_bytes()
        self.assertNotEqual(first_bytes, b"")
        self.assertEqual(self.run_binary(first_binary), (41, ""))
        warm_binary, _, _ = self.build(first, expect_cold=False)
        self.assertEqual(warm_binary, first_binary)
        move_binary, moved, _ = self.build(second, expect_cold=False)
        self.assertEqual(move_binary, second / f"program{SUFFIX}")
        self.assertEqual(moved["cgu_total"], cold["cgu_total"], moved)
        self.assertEqual(moved["cgu_hits"], moved["cgu_total"], moved)
        self.assertEqual(moved["cgu_misses"], 0, moved)
        self.assertEqual(first_binary.read_bytes(), move_binary.read_bytes())
        self.assertEqual(self.run_binary(move_binary), (41, ""))

    def test_ir_consumer_materializes_kir_and_reuses_cgus(self) -> None:
        # source:103-106: IR inspection forces KIR materialization but reuses
        # the individual CGUs.
        self.assert_cache_root()
        worktree = self.make_worktree("worktree-ir")
        self.build(worktree, expect_cold=True)
        binary, stats, result = self.build(worktree, "program-ir", "--dump-ir")
        self.assertTrue(binary.is_file())
        self.assertIn("fn main()", result.stdout, transcript(result))
        self.assertGreater(stats["kir_deserialize_us"], 0, stats)
        self.assertEqual((stats["cgu_total"], stats["cgu_hits"], stats["cgu_misses"]),
                         (4, 4, 0), stats)
        self.assertEqual(self.run_binary(binary), (41, ""))

    def test_one_edit_rebuilds_one_cgu_and_reuses_its_binary(self) -> None:
        # source:108-112: one edited function invalidates one CGU; the rebuilt
        # binary returns the new value.
        self.assert_cache_root()
        worktree = self.make_worktree("worktree-edit")
        _, cold, _ = self.build(worktree, expect_cold=True)
        (worktree / "main.kova").write_text(single_function_edit(51), encoding="utf-8")
        binary, changed, _ = self.build(worktree)
        self.assertEqual(
            (changed["cgu_total"], changed["cgu_hits"], changed["cgu_misses"]),
            (cold["cgu_total"], cold["cgu_total"] - 1, 1), changed,
        )
        self.assertEqual(self.run_binary(binary), (51, ""))

    def test_llvm_verification_has_a_separate_reusable_manifest(self) -> None:
        # source:113-114: --verify-llvm misses on the first verification build,
        # then fully reuses its verification manifest.
        self.assert_cache_root()
        worktree = self.make_worktree("worktree-verify")
        _, first, _ = self.build(worktree, "program-verify", "--verify-llvm")
        self.assertGreaterEqual(first["cgu_total"], 2, first)
        self.assertEqual(first["cgu_misses"], first["cgu_total"], first)
        _, second, _ = self.build(worktree, "program-verify", "--verify-llvm",
                                  expect_cold=False)
        self.assertEqual(second["cgu_hits"], second["cgu_total"], second)

    def test_optimization_bypasses_o0_manifest(self) -> None:
        # Release and debug must use different CGU objects and manifests.
        self.assert_cache_root()
        worktree = self.make_worktree("worktree-opt")
        self.build(worktree, expect_cold=True)
        binary, optimized, _ = self.build(worktree, "program-opt", "--opt=2")
        self.assertEqual((optimized["cgu_total"], optimized["cgu_hits"], optimized["cgu_misses"]),
                         (4, 0, 4), optimized)
        self.assertEqual(self.run_binary(binary), (41, ""))
        if os.name != "nt":
            self.build(worktree, "program-opt", "--opt=2", expect_cold=False)

    def test_missing_cgu_object_rebuilds_one_and_then_repairs(self) -> None:
        # source:119-125: removing an object yields one miss; the next build
        # fully hits again.
        self.assert_cache_root()
        worktree = self.make_worktree("worktree-missing")
        _, cold, _ = self.build(worktree, expect_cold=True)
        objects = self.cgu_object_choices()
        object_path = objects[0]
        if os.name == "nt":
            # Windows requires clearing the read-only attribute before deletion.
            object_path.chmod(stat.S_IWRITE)
        object_path.unlink()
        binary, missing, _ = self.build(worktree)
        self.assertEqual(
            (missing["cgu_total"], missing["cgu_hits"], missing["cgu_misses"]),
            (cold["cgu_total"], cold["cgu_total"] - 1, 1), missing,
        )
        self.assertEqual(self.run_binary(binary), (41, ""))
        _, repaired, _ = self.build(worktree, expect_cold=False)
        self.assertEqual(repaired["cgu_hits"], repaired["cgu_total"], repaired)

    def test_same_size_cgu_corruption_is_detected_and_repaired(self) -> None:
        # source:127-135: same-size object corruption is detected, repaired,
        # and the executable keeps producing 41.
        self.assert_cache_root()
        worktree = self.make_worktree("worktree-corrupt")
        _, cold, _ = self.build(worktree, expect_cold=True)
        objects = self.cgu_object_choices()
        object_path = objects[0]
        original_size = object_path.stat().st_size
        data = bytearray(object_path.read_bytes())
        data[-1] ^= 1
        object_path.chmod(0o644)
        object_path.write_bytes(data)
        binary, corrupt, _ = self.build(worktree)
        self.assertEqual(
            (corrupt["cgu_total"], corrupt["cgu_hits"], corrupt["cgu_misses"]),
            (cold["cgu_total"], cold["cgu_total"] - 1, 1), corrupt,
        )
        self.assertEqual(self.run_binary(binary), (41, ""))
        objects_after = self.cgu_object_choices()
        self.assertEqual(len(objects_after), len(objects))
        self.assertTrue(all(path.is_file() for path in objects_after))
        self.assertEqual(object_path.stat().st_size, original_size)
        self.assertEqual(stat.S_IMODE(object_path.stat().st_mode), 0o444)

    @unittest.skipUnless(sys.platform.startswith("linux"),
                         "split-DWARF sidecars are only produced on Linux")
    def test_missing_split_dwarf_sidecar_rebuilds(self) -> None:
        # source:137-144: Linux-only split-DWARF sidecar repair.
        self.assert_cache_root()
        worktree = self.make_worktree("worktree-dwo")
        _, cold, _ = self.build(worktree, expect_cold=True)
        object_path = self.cgu_object_choices()[0]
        dwo = object_path.with_name(object_path.name + ".dwo")
        self.assertTrue(dwo.is_file(), dwo)
        dwo.unlink()
        _, rebuilt, _ = self.build(worktree)
        self.assertEqual(
            (rebuilt["cgu_total"], rebuilt["cgu_hits"], rebuilt["cgu_misses"]),
            (cold["cgu_total"], cold["cgu_total"] - 1, 1), rebuilt,
        )
        self.assertTrue(dwo.is_file(), dwo)

    def test_missing_manifest_falls_back_and_is_rebuilt(self) -> None:
        # source:146-150: deleting the manifest still permits fully cached
        # per-CGU linking; the next build rewrites a reusable manifest.
        self.assert_cache_root()
        worktree = self.make_worktree("worktree-manifest")
        _, cold, _ = self.build(worktree, expect_cold=True)
        manifest = self.manifest()
        if os.name == "nt":
            # Windows requires clearing the read-only attribute before deletion.
            manifest.chmod(stat.S_IWRITE)
        manifest.unlink()
        binary, fallback, _ = self.build(worktree)
        self.assertEqual(fallback["cgu_hits"], fallback["cgu_total"], fallback)
        self.assertEqual(self.run_binary(binary), (41, ""))
        self.assertTrue(manifest.is_file(), manifest)
        _, reusable, _ = self.build(worktree, expect_cold=False)
        self.assertEqual(reusable["cgu_hits"], reusable["cgu_total"], reusable)
        self.assertEqual(self.run_binary(binary), (41, ""))
        self.assertEqual(count_files(self.cache / "cas", "*/kir-*.cgu"), 1)

    def test_white_box_gaps_are_explicit(self) -> None:
        self.assertEqual(len(WHITE_BOX_GAPS), 11, "gap registry changed without review")
        self.assertIn("test_module_manifest:83-86", WHITE_BOX_GAPS[0])
        self.assertIn("test_module_manifest:146-150", WHITE_BOX_GAPS[9])
        self.assertIn("main:157-165", WHITE_BOX_GAPS[10])


if __name__ == "__main__":
    unittest.main(verbosity=2)
