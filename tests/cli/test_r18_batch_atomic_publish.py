"""Cross-process atomic publish regressions for host_test_runner staging and image manifests."""

import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()

HARNESS_SOURCE = """package r18_batch_atomic_publish_harness

import stage1.host_test_runner.{
    host_test_batch_plan, host_test_cached_image, host_test_image_key,
    host_test_image_path, host_test_manifest_path, host_test_record_image,
    host_test_stage_batch,
}
import stage1.storage.vec.{DomainVec}
import std.text.{parse_i64}

extern "C" fn keel_env_get(name: String) -> String
extern "C" fn keel_read_file(path: String) -> String

fn env_or_default_i64(name: String, fallback: i64) -> i64 {
    let raw = unsafe { keel_env_get(name) }
    if raw == "" { return fallback }
    return parse_i64(raw) ?? { fallback }
}

fn run_stage() -> i64 {
    let cache = unsafe { keel_env_get("R18_CACHE") }
    let src_a = unsafe { keel_read_file(keel_env_get("R18_SRC_A")) }
    let src_b = unsafe { keel_read_file(keel_env_get("R18_SRC_B")) }
    let iters = env_or_default_i64("R18_ITERS", 1)
    let inputs = DomainVec[String].new()
    let sources = DomainVec[String].new()
    defer { inputs.drop(); sources.drop() }
    inputs.push("tests/alpha_test.kova")
    inputs.push("tests/beta_test.kova")
    sources.push(src_a)
    sources.push(src_b)
    let plan = host_test_batch_plan(inputs, sources)
    if !plan.eligible {
        println("ERR:batch plan ineligible")
        return 1
    }
    let mut last_root = ""
    let mut last_agg = ""
    let mut i = 0
    while i < iters {
        let staging = host_test_stage_batch(cache, inputs, plan, sources) catch error {
            println("ERR:" + error)
            return 1
        }
        last_root = staging.root
        last_agg = staging.aggregate_path
        i += 1
    }
    println("ROOT=" + last_root)
    println("AGG=" + last_agg)
    return 0
}

fn run_record_manifest() -> i64 {
    let root = unsafe { keel_env_get("R18_ROOT") }
    let source = unsafe { keel_env_get("R18_SOURCE") }
    let image = host_test_image_path(root)
    let variant_a = unsafe { keel_env_get("R18_VARIANT") }
    let variant_b = unsafe { keel_env_get("R18_VARIANT_ALT") }
    let iters = env_or_default_i64("R18_ITERS", 1)
    let mut i = 0
    while i < iters {
        let variant = if variant_b != "" && (i % 2) == 1 { variant_b } else { variant_a }
        host_test_record_image(root, source, image, variant) catch error {
            println("ERR:" + error)
            return 1
        }
        i += 1
    }
    println("IMAGE=" + image)
    println("MANIFEST=" + host_test_manifest_path(root))
    println("KEY_A=" + host_test_image_key(root, source, variant_a))
    if variant_b != "" {
        println("KEY_B=" + host_test_image_key(root, source, variant_b))
    }
    return 0
}

fn run_cached_image() -> i64 {
    let root = unsafe { keel_env_get("R18_ROOT") }
    let source = unsafe { keel_env_get("R18_SOURCE") }
    let variant = unsafe { keel_env_get("R18_VARIANT") }
    let hit = host_test_cached_image(root, source, variant)
    println("HIT=" + hit)
    return 0
}

fn main() -> i64 {
    let mode = unsafe { keel_env_get("R18_MODE") }
    if mode == "stage" { return run_stage() }
    if mode == "record_manifest" { return run_record_manifest() }
    if mode == "cached_image" { return run_cached_image() }
    println("ERR:unknown mode " + mode)
    return 2
}
"""

EXPECTED_AGGREGATE = (
    "// generated persistent test batch\n"
    "package keel.test.batch.alpha_test\n\n"
    "import alpha_test\n"
    "import beta_test\n"
)


def make_test_source(pkg: str, filler_lines: int = 0) -> str:
    lines = [f"package {pkg}", ""]
    if filler_lines > 0:
        payload = "x" * 96
        for i in range(filler_lines):
            lines.append(f"// filler-{pkg}-{i:05d}-{payload}")
        lines.append("")
    lines.append(f'@test("{pkg}")')
    lines.append("fn case() {}")
    return "\n".join(lines) + "\n"


def parse_kv(stdout: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" in line:
            key, val = line.split("=", 1)
            values[key.strip()] = val.strip()
    return values


def atomic_replace_text(path: Path, text: str) -> None:
    tmp = path.with_name(f".py-seed-{os.getpid()}-{time.monotonic_ns()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class BatchAtomicPublishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not COMPILER.is_file():
            raise AssertionError(f"Set KOVA_BIN to a Stage-1 compiler ({COMPILER})")
        cls._build_dir = tempfile.TemporaryDirectory(prefix="kova-r18-harness-")
        cls.build_root = Path(cls._build_dir.name).resolve()
        cls.env = dict(
            os.environ,
            KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
        )
        if os.name == "nt":
            cls.env["PATH"] = str(COMPILER.parent) + os.pathsep + cls.env.get("PATH", "")
        response = COMPILER.with_name("keel_backend_libs.rsp")
        if response.is_file():
            cls.env["KEEL_BACKEND_RSP"] = str(response)

        src = cls.build_root / "harness.kova"
        src.write_text(HARNESS_SOURCE, encoding="utf-8")
        cls.harness = cls.build_root / f"harness{EXE}"
        result = subprocess.run(
            [str(COMPILER), "build", str(src), "-o", str(cls.harness), "-O0"],
            cwd=cls.build_root,
            env=cls.env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        if result.returncode != 0 or not cls.harness.is_file():
            raise AssertionError(
                f"Failed to build R18 harness:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "_build_dir"):
            cls._build_dir.cleanup()

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory(prefix="kova-r18-case-")
        self.addCleanup(td.cleanup)
        self.work = Path(td.name).resolve()

    def run_harness(self, extra_env: dict[str, str], *, expect_ok: bool = True) -> subprocess.CompletedProcess:
        env = dict(self.env)
        env.update(extra_env)
        res = subprocess.run(
            [str(self.harness)],
            cwd=self.work,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if expect_ok:
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
        else:
            self.assertNotEqual(res.returncode, 0, f"expected failure, got stdout={res.stdout}\nstderr={res.stderr}")
        return res

    def spawn_harness(self, extra_env: dict[str, str]) -> subprocess.Popen:
        env = dict(self.env)
        env.update(extra_env)
        return subprocess.Popen(
            [str(self.harness)],
            cwd=self.work,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def assert_no_leftover_files(self, root: Path, expected_relpaths: set[str]) -> None:
        actual: set[str] = set()
        for dirpath, _, filenames in os.walk(root):
            for fname in filenames:
                rel = (Path(dirpath) / fname).relative_to(root).as_posix()
                actual.add(rel)
        self.assertEqual(
            actual,
            expected_relpaths,
            f"Unexpected or leftover temporary files under {root}: extra={actual - expected_relpaths}, missing={expected_relpaths - actual}",
        )

    def write_inputs(self, src_a_text: str, src_b_text: str) -> tuple[Path, Path]:
        src_a = self.work / "in_alpha.kova"
        src_b = self.work / "in_beta.kova"
        src_a.write_text(src_a_text, encoding="utf-8")
        src_b.write_text(src_b_text, encoding="utf-8")
        return src_a, src_b

    def test_first_repeat_and_failure_preserves_old_content(self) -> None:
        src_a_text = make_test_source("suite_alpha", filler_lines=8)
        src_b_text = make_test_source("suite_beta", filler_lines=8)
        src_a, src_b = self.write_inputs(src_a_text, src_b_text)
        cache = self.work / "cache"
        cache.mkdir()

        # 1. First publish creates batch_test.kova and both module .kova files.
        res1 = self.run_harness({
            "R18_MODE": "stage",
            "R18_CACHE": str(cache),
            "R18_SRC_A": str(src_a),
            "R18_SRC_B": str(src_b),
            "R18_ITERS": "1",
        })
        kv1 = parse_kv(res1.stdout)
        batch_root = Path(kv1["ROOT"])
        agg_path = Path(kv1["AGG"])
        alpha_path = batch_root / "alpha_test.kova"
        beta_path = batch_root / "beta_test.kova"

        self.assertEqual(agg_path.read_text(encoding="utf-8"), EXPECTED_AGGREGATE)
        self.assertEqual(alpha_path.read_text(encoding="utf-8"), src_a_text)
        self.assertEqual(beta_path.read_text(encoding="utf-8"), src_b_text)
        self.assert_no_leftover_files(batch_root, {"batch_test.kova", "alpha_test.kova", "beta_test.kova"})

        # 2. Repeat publish with identical content skips rewriting (inode & mtime unchanged).
        before_stats = {
            p.name: (p.stat().st_ino, p.stat().st_mtime_ns)
            for p in (agg_path, alpha_path, beta_path)
        }
        res2 = self.run_harness({
            "R18_MODE": "stage",
            "R18_CACHE": str(cache),
            "R18_SRC_A": str(src_a),
            "R18_SRC_B": str(src_b),
            "R18_ITERS": "1",
        })
        self.assertEqual(parse_kv(res2.stdout)["ROOT"], str(batch_root))
        after_stats = {
            p.name: (p.stat().st_ino, p.stat().st_mtime_ns)
            for p in (agg_path, alpha_path, beta_path)
        }
        self.assertEqual(after_stats, before_stats, "identical staged files should skip rewrite")

        # 3. Record valid manifest and verify cached image hit.
        images_dir = batch_root / "images"
        images_dir.mkdir(exist_ok=True)
        image_path = images_dir / f"batch_test{EXE}"
        image_path.write_bytes(b"fake-test-image-binary-payload")

        rec1 = self.run_harness({
            "R18_MODE": "record_manifest",
            "R18_ROOT": str(batch_root),
            "R18_SOURCE": str(agg_path),
            "R18_VARIANT": "v1",
            "R18_ITERS": "1",
        })
        rec_kv = parse_kv(rec1.stdout)
        manifest_path = Path(rec_kv["MANIFEST"])
        old_manifest = manifest_path.read_text(encoding="utf-8")
        lines = old_manifest.splitlines()
        self.assertEqual(len(lines), 4, old_manifest)
        self.assertEqual(lines[0], rec_kv["KEY_A"])
        self.assertEqual(lines[3], rec_kv["IMAGE"])

        hit1 = self.run_harness({
            "R18_MODE": "cached_image",
            "R18_ROOT": str(batch_root),
            "R18_SOURCE": str(agg_path),
            "R18_VARIANT": "v1",
        })
        self.assertEqual(parse_kv(hit1.stdout)["HIT"], str(image_path))

        # 4. Missing parent directory fails cleanly when recording manifest.
        missing_root = self.work / "does-not-exist"
        self.run_harness(
            {
                "R18_MODE": "record_manifest",
                "R18_ROOT": str(missing_root),
                "R18_SOURCE": str(agg_path),
                "R18_VARIANT": "v1",
                "R18_ITERS": "1",
            },
            expect_ok=False,
        )

        # 5. Failure on read-only directory preserves existing staged source and manifest intact.
        if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
            old_alpha = "// preserved-old-alpha-sentinel\n"
            atomic_replace_text(alpha_path, old_alpha)
            orig_mode = stat.S_IMODE(batch_root.stat().st_mode)
            try:
                os.chmod(batch_root, 0o555)
                fail_stage = self.run_harness(
                    {
                        "R18_MODE": "stage",
                        "R18_CACHE": str(cache),
                        "R18_SRC_A": str(src_a),
                        "R18_SRC_B": str(src_b),
                        "R18_ITERS": "1",
                    },
                    expect_ok=False,
                )
                self.assertIn("ERR:", fail_stage.stdout)
                self.assertEqual(alpha_path.read_text(encoding="utf-8"), old_alpha)

                fail_manifest = self.run_harness(
                    {
                        "R18_MODE": "record_manifest",
                        "R18_ROOT": str(batch_root),
                        "R18_SOURCE": str(agg_path),
                        "R18_VARIANT": "v2",
                        "R18_ITERS": "1",
                    },
                    expect_ok=False,
                )
                self.assertIn("ERR:", fail_manifest.stdout)
                self.assertEqual(manifest_path.read_text(encoding="utf-8"), old_manifest)
            finally:
                os.chmod(batch_root, orig_mode)

        self.assert_no_leftover_files(
            batch_root,
            {
                "batch_test.kova",
                "alpha_test.kova",
                "beta_test.kova",
                "image.manifest",
                f"images/batch_test{EXE}",
            },
        )

    def test_concurrent_processes_shared_inputs_and_cache(self) -> None:
        src_a_text = make_test_source("shared_alpha", filler_lines=600)
        src_b_text = make_test_source("shared_beta", filler_lines=600)
        src_a, src_b = self.write_inputs(src_a_text, src_b_text)
        cache = self.work / "shared-cache"
        cache.mkdir()

        procs = [
            self.spawn_harness({
                "R18_MODE": "stage",
                "R18_CACHE": str(cache),
                "R18_SRC_A": str(src_a),
                "R18_SRC_B": str(src_b),
                "R18_ITERS": "6",
            })
            for _ in range(4)
        ]

        roots: set[str] = set()
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, f"stdout={stdout}\nstderr={stderr}")
            roots.add(parse_kv(stdout)["ROOT"])

        self.assertEqual(len(roots), 1, f"all processes must derive the same batch root: {roots}")
        batch_root = Path(next(iter(roots)))
        self.assertEqual((batch_root / "batch_test.kova").read_text(encoding="utf-8"), EXPECTED_AGGREGATE)
        self.assertEqual((batch_root / "alpha_test.kova").read_text(encoding="utf-8"), src_a_text)
        self.assertEqual((batch_root / "beta_test.kova").read_text(encoding="utf-8"), src_b_text)
        self.assert_no_leftover_files(batch_root, {"batch_test.kova", "alpha_test.kova", "beta_test.kova"})

    def test_large_batch_repeated_publish_and_concurrent_read(self) -> None:
        # > 256 KB per staged module to force multi-chunk OS writes.
        src_a_text = make_test_source("large_alpha", filler_lines=2800)
        src_b_text = make_test_source("large_beta", filler_lines=2800)
        self.assertGreater(len(src_a_text.encode("utf-8")), 256 * 1024)
        self.assertGreater(len(src_b_text.encode("utf-8")), 256 * 1024)

        src_a, src_b = self.write_inputs(src_a_text, src_b_text)
        cache = self.work / "large-cache"
        cache.mkdir()

        # Initial stage to discover the content-keyed batch root.
        init = self.run_harness({
            "R18_MODE": "stage",
            "R18_CACHE": str(cache),
            "R18_SRC_A": str(src_a),
            "R18_SRC_B": str(src_b),
            "R18_ITERS": "1",
        })
        batch_root = Path(parse_kv(init.stdout)["ROOT"])
        agg_path = batch_root / "batch_test.kova"
        alpha_path = batch_root / "alpha_test.kova"
        beta_path = batch_root / "beta_test.kova"

        old_agg = "// old-aggregate-sentinel-complete\n"
        old_alpha = "// old-alpha-sentinel-complete\n" + ("// pad-a\n" * 512)
        old_beta = "// old-beta-sentinel-complete\n" + ("// pad-b\n" * 512)

        valid_map = {
            agg_path: {old_agg, EXPECTED_AGGREGATE},
            alpha_path: {old_alpha, src_a_text},
            beta_path: {old_beta, src_b_text},
        }

        stop = threading.Event()
        reader_errors: list[str] = []
        reads = 0

        def reader() -> None:
            nonlocal reads
            while not stop.is_set():
                for target, allowed in valid_map.items():
                    try:
                        content = target.read_text(encoding="utf-8")
                    except FileNotFoundError:
                        reader_errors.append(f"{target.name} disappeared during atomic publish")
                        stop.set()
                        return
                    reads += 1
                    if content not in allowed:
                        reader_errors.append(
                            f"torn read on {target.name}: len={len(content)} prefix={content[:64]!r}"
                        )
                        stop.set()
                        return

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            for _ in range(8):
                # Atomically swap in complete older sentinels so every worker must republish.
                atomic_replace_text(agg_path, old_agg)
                atomic_replace_text(alpha_path, old_alpha)
                atomic_replace_text(beta_path, old_beta)

                procs = [
                    self.spawn_harness({
                        "R18_MODE": "stage",
                        "R18_CACHE": str(cache),
                        "R18_SRC_A": str(src_a),
                        "R18_SRC_B": str(src_b),
                        "R18_ITERS": "1",
                    })
                    for _ in range(2)
                ]
                for proc in procs:
                    stdout, stderr = proc.communicate(timeout=120)
                    self.assertEqual(proc.returncode, 0, f"stdout={stdout}\nstderr={stderr}")
        finally:
            stop.set()
            thread.join(timeout=10)

        self.assertEqual(reader_errors, [], "\n".join(reader_errors))
        self.assertGreater(reads, 0)
        self.assertEqual(agg_path.read_text(encoding="utf-8"), EXPECTED_AGGREGATE)
        self.assertEqual(alpha_path.read_text(encoding="utf-8"), src_a_text)
        self.assertEqual(beta_path.read_text(encoding="utf-8"), src_b_text)
        self.assert_no_leftover_files(batch_root, {"batch_test.kova", "alpha_test.kova", "beta_test.kova"})

    def test_concurrent_alternating_valid_manifests(self) -> None:
        batch_root = self.work / "manifest-race"
        images_dir = batch_root / "images"
        images_dir.mkdir(parents=True)
        agg_path = batch_root / "batch_test.kova"
        agg_path.write_text(EXPECTED_AGGREGATE, encoding="utf-8")
        image_path = images_dir / f"batch_test{EXE}"
        image_path.write_bytes(b"manifest-race-image-payload")

        # Seed valid manifests for both variants and capture exact expected 4-line payloads.
        res_a = self.run_harness({
            "R18_MODE": "record_manifest",
            "R18_ROOT": str(batch_root),
            "R18_SOURCE": str(agg_path),
            "R18_VARIANT": "variant-alpha",
            "R18_ITERS": "1",
        })
        manifest_path = Path(parse_kv(res_a.stdout)["MANIFEST"])
        manifest_a = manifest_path.read_text(encoding="utf-8")

        self.run_harness({
            "R18_MODE": "record_manifest",
            "R18_ROOT": str(batch_root),
            "R18_SOURCE": str(agg_path),
            "R18_VARIANT": "variant-beta",
            "R18_ITERS": "1",
        })
        manifest_b = manifest_path.read_text(encoding="utf-8")
        self.assertNotEqual(manifest_a, manifest_b)
        self.assertEqual(len(manifest_a.splitlines()), 4)
        self.assertEqual(len(manifest_b.splitlines()), 4)

        allowed = {manifest_a, manifest_b}
        stop = threading.Event()
        reader_errors: list[str] = []
        observed: set[str] = set()
        reads = 0

        def reader() -> None:
            nonlocal reads
            while not stop.is_set():
                try:
                    content = manifest_path.read_text(encoding="utf-8")
                except FileNotFoundError:
                    reader_errors.append("image.manifest disappeared during atomic publish")
                    stop.set()
                    return
                reads += 1
                if content not in allowed:
                    reader_errors.append(f"torn manifest read: {content!r}")
                    stop.set()
                    return
                observed.add(content)

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            procs = [
                self.spawn_harness({
                    "R18_MODE": "record_manifest",
                    "R18_ROOT": str(batch_root),
                    "R18_SOURCE": str(agg_path),
                    "R18_VARIANT": "variant-alpha",
                    "R18_VARIANT_ALT": "variant-beta",
                    "R18_ITERS": "40",
                }),
                self.spawn_harness({
                    "R18_MODE": "record_manifest",
                    "R18_ROOT": str(batch_root),
                    "R18_SOURCE": str(agg_path),
                    "R18_VARIANT": "variant-beta",
                    "R18_VARIANT_ALT": "variant-alpha",
                    "R18_ITERS": "40",
                }),
            ]
            for proc in procs:
                stdout, stderr = proc.communicate(timeout=120)
                self.assertEqual(proc.returncode, 0, f"stdout={stdout}\nstderr={stderr}")
        finally:
            stop.set()
            thread.join(timeout=10)

        self.assertEqual(reader_errors, [], "\n".join(reader_errors))
        self.assertGreater(reads, 0)
        final_manifest = manifest_path.read_text(encoding="utf-8")
        self.assertIn(final_manifest, allowed)

        # Confirm host_test_cached_image validates whichever valid manifest won last.
        final_variant = "variant-alpha" if final_manifest == manifest_a else "variant-beta"
        other_variant = "variant-beta" if final_variant == "variant-alpha" else "variant-alpha"
        hit_win = self.run_harness({
            "R18_MODE": "cached_image",
            "R18_ROOT": str(batch_root),
            "R18_SOURCE": str(agg_path),
            "R18_VARIANT": final_variant,
        })
        self.assertEqual(parse_kv(hit_win.stdout)["HIT"], str(image_path))
        hit_other = self.run_harness({
            "R18_MODE": "cached_image",
            "R18_ROOT": str(batch_root),
            "R18_SOURCE": str(agg_path),
            "R18_VARIANT": other_variant,
        })
        self.assertEqual(parse_kv(hit_other.stdout)["HIT"], "")

        self.assert_no_leftover_files(
            batch_root,
            {"batch_test.kova", "image.manifest", f"images/batch_test{EXE}"},
        )


if __name__ == "__main__":
    unittest.main()
