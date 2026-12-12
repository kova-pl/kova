"""Exercise dev-cache behavior through the public compiler commands."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def cache_payload(path):
    frame, payload = path.read_bytes().split(b"\n", 1)
    magic, length, _checksum = frame.split(b"\t")
    if magic != b"keel.cache.v2" or int(length) != len(payload):
        raise ValueError(f"invalid cache frame: {path}")
    return payload


def cache_frame(relative, payload):
    checksum = hashlib.sha256(relative.as_posix().encode() + b"\n" + payload).hexdigest()
    return f"keel.cache.v2\t{len(payload)}\t{checksum}\n".encode() + payload


class LiveDevCache(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.source = self.work / "main.kova"
        self.source.write_text("fn main() -> i64 { return 0 }\n")

    def invoke(self, *args, status=0, **overrides):
        env = {**os.environ, "KOVA_COMPILER_DEV": "", "KOVA_DEV_CACHE_MAX_BYTES": "",
               "KOVA_STD_DIR": str(ROOT / "std"), "KEEL_STD_DIR": str(ROOT / "std"),
               "KEEL_SOURCE_ROOT": str(ROOT),
               "KOVA_CACHE_DIR": str(self.work / "global"),
               "KEEL_GLOBAL_CACHE_DIR": str(self.work / "global"),
               "KEEL_CACHE_DIR": str(self.work / "global"), **overrides}
        result = subprocess.run([str(COMPILER), *args], cwd=self.work, env=env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def frontend_project(self, source):
        project = self.work / "project"
        (project / "src").mkdir(parents=True)
        (project / "mod.kova").write_text('Mod {name: "live_cache", version: "0.1.0", paths: ["src"]}\n')
        (project / "src" / "main.kova").write_text("package live_cache\n" + source)
        return str(project)

    def test_cli_mode_overrides_environment(self):
        result = self.invoke("check", self.source.name, status=2, KOVA_COMPILER_DEV="invalid")
        self.assertIn("invalid --compiler-dev mode", result.stderr)
        self.invoke("check", self.source.name, "--compiler-dev=off", KOVA_COMPILER_DEV="invalid")
        result = self.invoke("check", self.source.name, status=2, KOVA_COMPILER_DEV="canary",
                             KOVA_DEV_CACHE_MAX_BYTES="1")
        self.assertIn("below 64 MiB", result.stderr)
        self.invoke("build", self.source.name, "--compiler-dev=on", "--dev-cache-max-bytes=67108864")

    def test_compile_baseline_reports_measured_wall_time(self):
        result = self.invoke("build", self.source.name, "--timings", "--json")
        timing = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(timing["baseline"], {
            "schema_version": 1, "trajectory": "compile", "reason": "NOT_RECORDED",
            "wall_ns": timing["total_wall_us"] * 1000,
        })
        self.assertTrue(timing["spans"])

    def test_frontend_reuses_the_dev_pass_fingerprint(self):
        project = self.frontend_project("fn main() -> i64 { return 0 }\n")
        cmd = ("build", project, "-o", str(self.work / "program"))
        env = {"KEEL_NOOP_FASTPATH": "0", "KEEL_FRONTEND_CACHE": "1", "KEEL_DEBUG_FRONTEND": "1"}
        first = self.invoke(*cmd, "--compiler-dev=fast", **env)
        self.assertIn("frontend pass fingerprint active", first.stderr)
        second = self.invoke(*cmd, "--compiler-dev=fast", **env)
        self.assertIn("whole-program frontend cache hit", second.stderr)
        ordinary = self.invoke(*cmd, **env)
        self.assertNotIn("whole-program frontend cache hit", ordinary.stderr)

    def test_frontend_reloads_a_framed_comptime_result(self):
        project = self.frontend_project("comptime fn value() -> i64 { return 13 }\n"
                                       "const ANSWER = comptime value()\nfn main() -> i64 { return ANSWER }\n")
        output = self.work / ("program.exe" if os.name == "nt" else "program")
        cmd = ("build", project, "--compiler-dev=lean-disk", "-o", str(output))
        env = {"KEEL_NOOP_FASTPATH": "0", "KEEL_FRONTEND_CACHE": "1", "KEEL_DEBUG_FRONTEND": "1"}
        cold = self.invoke(*cmd, **env)
        self.assertIn("frontend pass fingerprint active", cold.stderr)
        frame, = (self.work / "global" / "frontend-v1" / "kir").glob("*/*.kir")
        before = frame.read_bytes()
        self.assertEqual(int.from_bytes(before[8:16], "little"), 2)
        self.assertEqual(int.from_bytes(before[16:24], "little"), len(before) - 24)
        warm = self.invoke(*cmd, **env)
        self.assertIn("verified cached comptime frame", warm.stderr)
        self.assertIn("whole-program frontend cache hit", warm.stderr)
        self.assertEqual(subprocess.run([output], check=False).returncode, 13)

        broken = frame.with_suffix(".replacement")
        broken.write_bytes(before[:8] + (3).to_bytes(8, "little") + before[16:])
        if os.name == "nt":
            frame.chmod(0o600)
        broken.replace(frame)
        recovered = self.invoke(*cmd, **env)
        self.assertNotIn("whole-program frontend cache hit", recovered.stderr)
        self.assertEqual(frame.read_bytes(), before)

    def test_concurrent_wasm_builds_publish_each_chunk_once(self):
        app = self.work / "app"
        shutil.copytree(ROOT / "tests/wasm/fixtures/layered", app)

        def build(output):
            return self.invoke("build", str(app), "--release", "--target=wasm32-unknown-unknown",
                               "--wasm-chunks=layered", "-o", output, KEEL_DEBUG_WASM_CACHE="1",
                               KEEL_NOOP_FASTPATH="0").stderr.splitlines()

        with ThreadPoolExecutor(max_workers=2) as executor:
            logs = list(executor.map(build, ("out-a", "out-b")))
        for package in ("std.json", "scores"):
            self.assertEqual(sum(log.count(f"[wasm-cache] miss {package}") for log in logs), 1, logs)
            self.assertEqual(sum(log.count(f"[wasm-cache] hit {package}") for log in logs), 1, logs)

    def test_canary_recomputes_and_replaces_a_misrouted_wasm_chunk(self):
        app = self.work / "app"
        shutil.copytree(ROOT / "tests/wasm/fixtures/layered", app)
        output = self.work / "out"
        cmd = ("build", str(app), "--release", "--target=wasm32-unknown-unknown",
               "--wasm-chunks=layered", "-o", str(output))
        self.invoke(*cmd)
        imports = json.loads((output / "importmap.json").read_text())["imports"]
        scores = next(output / name for key, name in imports.items() if key.startswith("keel:scores@"))
        expected = scores.read_bytes()
        root = self.work / "global"
        actions = {}
        for action in (root / "ac").glob("*/*"):
            payload = cache_payload(action)
            row = payload.decode().splitlines()[2].split("\t")
            if row[1] == "chunk.wasm":
                digest = row[0]
                actions[action] = (payload, (root / "cas" / digest[:2] / digest).read_bytes())
        target = next(path for path, (_, data) in actions.items() if data == expected)
        other = next(payload for payload, data in actions.values() if data != expected)
        replacement = target.with_suffix(".replacement")
        replacement.write_bytes(cache_frame(target.relative_to(root), other))
        if os.name == "nt":
            target.chmod(0o600)
        replacement.replace(target)

        checked = self.invoke(*cmd, "--compiler-dev=canary", KEEL_DEBUG_FRONTEND="1", KOVA_DEV_CANARY_SAMPLE_BPS="10000")
        self.assertIn("canary replaced mismatched WASM chunk scores", checked.stderr)
        self.assertEqual(scores.read_bytes(), expected)
        self.assertEqual(cache_payload(target), actions[target][0])

    def test_cache_verify_enforces_wire_ratchet(self):
        lock = ROOT / "contracts/wire_ratchet.lock"
        candidate = self.work / "wire-candidate.lock"
        original = lock.read_text()
        verify = ("cache", "verify", "--wire-ratchet-lock", str(lock),
                  "--wire-ratchet-candidate", str(candidate))
        candidate.write_text(original)
        self.invoke(*verify)
        candidate.write_text(original + "0x0107 mir_op NewOpcode 1007 core active\n")
        rejected = self.invoke(*verify, status=2)
        self.assertIn("wire ratchet violation 106", rejected.stderr)
        self.invoke(*verify, "--update-wire-ratchet")
        candidate.write_text(original.replace("ConstInt 1001", "ConstInt 1010"))
        rejected = self.invoke(*verify, "--update-wire-ratchet", status=2)
        self.assertIn("wire ratchet violation 103", rejected.stderr)

    def test_cache_gc_audits_retained_action_roots(self):
        def cached(area, digest, data):
            path = self.work / "global" / area / digest[:2] / digest
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return path

        digest = "a" * 64
        blob = cached("cas", digest, b"data")
        orphan = cached("cas", "b" * 64, b"orphan")
        record = f"keel.action.v2\n-\t-\n{digest}\tartifact\t4\n".encode()
        cached("ac", "c" * 64, record)
        for old in (blob, orphan):
            os.utime(old, (1000000000, 1000000000))

        result = self.invoke("cache", "gc", "--max-age=1m", "--json")
        audit = json.loads(result.stdout)
        self.assertEqual(audit["total_bytes"], len(record) + 4)
        self.assertEqual(audit["pinned_inode_bytes"], 4)
        self.assertEqual(audit["cas_count"], 1)
        self.assertTrue(blob.is_file())
        self.assertFalse(orphan.exists())

    def test_native_link_mirror_reads_a_verified_range(self):
        root = self.work / "global"
        mirror = self.work / "mirror"
        output = self.work / ("program.exe" if os.name == "nt" else "program")
        cmd = ("build", self.source.name, "-o", str(output))
        options = {"KEEL_NOOP_FASTPATH": "0", "KEEL_DEBUG_FRONTEND": "1", "KOVA_CAS_MIRROR": str(mirror),
                   "KOVA_CAS_MIRROR_DOMAIN": "ci", "KOVA_CAS_MIRROR_RTT_MS": "0", "KOVA_CAS_MIRROR_MBPS": "10000"}
        self.invoke(*cmd, **options)
        record, = list((root / "link-actions-v2").glob("*/*"))
        digest = json.loads(cache_payload(record))["binary"]
        local = root / "cas" / digest[:2] / digest
        binary = local.read_bytes()
        bundle_id = "e" * 64
        domain = mirror / "domains" / "ci"
        bundle = domain / "bundles" / f"{bundle_id}.pack"
        index = domain / "ranges" / digest[:2] / digest
        bundle.parent.mkdir(parents=True)
        index.parent.mkdir(parents=True)
        payload = b"prefix" + binary + b"suffix"
        bundle.write_bytes(payload)
        index.write_text(f"{bundle_id}\t{len(payload)}\t6\t{len(binary)}\n")

        local.unlink()
        output.unlink()
        fetched = self.invoke(*cmd, **options)
        self.assertIn("range mirror link artifact hit", fetched.stderr)
        self.assertEqual(output.read_bytes(), binary)
        self.assertFalse(local.exists())

        for override in ({"KOVA_CAS_MIRROR_DOMAIN": "quarantine"}, {"KOVA_CAS_MIRROR_RTT_MS": "1000000"}, {}):
            if not override:
                bundle.write_bytes(b"prefix" + bytes(len(binary)) + b"suffix")
            if local.exists():
                local.unlink()
            output.unlink()
            fallback = self.invoke(*cmd, **{**options, **override})
            self.assertNotIn("range mirror link artifact hit", fallback.stderr)
            self.assertTrue(local.exists())


if __name__ == "__main__":
    unittest.main()
