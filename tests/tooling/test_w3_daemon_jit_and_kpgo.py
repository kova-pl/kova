#!/usr/bin/env python3
"""Track W3 verification suite:
1. KHP2 rev-3 C runtime + 64-slot SeqCst hazard-pointer atomic dispatch (via kova_hotpatch_v2)
2. KOVA_DAEMON_ALLOW_REPLACE=0 fail-closed enforcement & exact daemon status integer pid
3. kpgo_inspect exact integer JSON fields in `kova pgo inspect --format=json` and `--against --format=json`
4. R11 CTJ1 retirement (zero CTJ1 references in compiler/, live CTJ2 protocol)
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_CLI_BIN", os.environ.get("KOVA_BIN", "/tmp/bld-w3-runtime/kova")))
BUILD_DIR = Path(os.environ.get("KOVA_BUILD_DIR", "/tmp/bld-w3-runtime"))
BACKEND_RSP = os.environ.get("KOVA_BACKEND_RSP", str(BUILD_DIR / "keel_backend_libs.rsp"))


def _clean_env(cache_dir: Path, **extra: str) -> dict[str, str]:
    env = os.environ.copy()
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_GLOBAL_CACHE_DIR"] = str(cache_dir)
    env["KOVA_DAEMON"] = "0"
    env["KEEL_NO_CACHE"] = "1"
    if Path(BACKEND_RSP).is_file():
        env["KOVA_BACKEND_RSP"] = BACKEND_RSP
    env.update(extra)
    return env


class W3RuntimeDaemonJitKpgoTests(unittest.TestCase):
    def test_ctj1_refs_zero_and_ctj2_present(self) -> None:
        pat_ctj1 = re.compile(r"\bCTJ1\b")
        pat_ctj2 = re.compile(r"\bCTJ2\b")
        ctj1_hits: list[str] = []
        ctj2_hits = 0
        for p in (ROOT / "compiler").rglob("*.kova"):
            txt = p.read_text(encoding="utf-8", errors="replace")
            if pat_ctj1.search(txt):
                ctj1_hits.append(str(p.relative_to(ROOT)))
            if pat_ctj2.search(txt):
                ctj2_hits += 1
        self.assertEqual(ctj1_hits, [], f"Legacy CTJ1 references remain in compiler/: {ctj1_hits}")
        self.assertGreater(ctj2_hits, 0, "Expected live CTJ2 references in compiler/")

        # Also run scripts/check_v2_ratchets.py in baseline mode and confirm R11 ctj1_refs == 0.
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "check_v2_ratchets.py"), "--mode", "baseline", "--json"],
            cwd=str(ROOT),
            text=True,
            capture_output=True,
            timeout=60,
        )
        # Baseline mode may report debt on other ratchets, so parse JSON directly.
        self.assertTrue(proc.stdout.strip(), f"empty ratchet output: {proc.stderr}")
        data = json.loads(proc.stdout)
        r11 = next(r for r in data.get("ratchets", data.get("results", [])) if r.get("id") == "R11")
        self.assertEqual(r11["metrics"]["ctj1_refs"], 0, f"R11 ctj1_refs != 0: {r11}")
        self.assertGreater(r11["metrics"]["ctj2_refs"], 0, f"R11 ctj2_refs == 0: {r11}")

    def test_ct_jit_zero_raw_posix_externs(self) -> None:
        banned = (
            "pipe", "poll", "fork", "dup2", "close", "execv", "_exit",
            "read", "write", "waitpid", "kill", "usleep", "open",
        )
        pat = re.compile(r'extern\s+"C"\s+fn\s+(' + "|".join(banned) + r')\s*\(')
        hits: list[str] = []
        for p in (ROOT / "compiler" / "ct_jit").rglob("*.kova"):
            for lineno, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if pat.search(line):
                    hits.append(f"{p.relative_to(ROOT)}:{lineno}: {line.strip()}")
        self.assertEqual(hits, [], f"Raw POSIX externs found in compiler/ct_jit/: {hits}")

    def test_khp2_rev3_c_runtime_end_to_end(self) -> None:
        bin_path = BUILD_DIR / "kova_hotpatch_v2"
        if not bin_path.is_file():
            self.skipTest(f"kova_hotpatch_v2 not built at {bin_path}")
        proc = subprocess.run([str(bin_path)], text=True, capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 0, f"kova_hotpatch_v2 failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("KHP2-rev3", proc.stdout)
        self.assertIn("torn=0", proc.stdout)
        self.assertIn("token_exhaust+drain OK", proc.stdout)

    def test_daemon_allow_replace_zero_fails_closed_and_status_pid(self) -> None:
        if not KOVA_BIN.is_file():
            self.skipTest(f"Kova binary not found at {KOVA_BIN}")
        with tempfile.TemporaryDirectory(prefix="kova-w3-dmn-") as td:
            td_path = Path(td)
            cache = td_path / "cache"
            sock = td_path / "d.sock"
            src = td_path / "hello.kova"
            src.write_text("fn main() -> i32 { return 0 }\n", encoding="utf-8")

            # 1. With KOVA_DAEMON_ALLOW_REPLACE=0 and no running daemon, check --daemon MUST fail closed
            #    and MUST NOT spawn a replacement daemon socket or process.
            env_no_rep = _clean_env(
                cache,
                KOVA_DAEMON="1",
                KOVA_DAEMON_SOCK=str(sock),
                KOVA_DAEMON_ALLOW_REPLACE="0",
            )
            res = subprocess.run(
                [str(KOVA_BIN), "check", str(src)],
                cwd=str(td_path),
                env=env_no_rep,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(res.returncode, 0, "Expected fail-closed when KOVA_DAEMON_ALLOW_REPLACE=0")
            self.assertIn("KOVA_DAEMON_ALLOW_REPLACE=0", res.stderr)
            self.assertFalse(sock.exists(), "Daemon socket MUST NOT be spawned when KOVA_DAEMON_ALLOW_REPLACE=0")

            # 2. Verify `daemon status --json` reports exact positive integer pid when running.
            env_srv = _clean_env(cache, KOVA_DAEMON_SOCK=str(sock), KOVA_DAEMON_IDLE_SECS="30")
            try:
                start = subprocess.run(
                    [str(KOVA_BIN), "daemon", "start", "--socket", str(sock), "--idle-secs", "30", "--json"],
                    cwd=str(td_path),
                    env=env_srv,
                    text=True,
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual(start.returncode, 0, f"daemon start failed: {start.stderr}")
                st = subprocess.run(
                    [str(KOVA_BIN), "daemon", "status", "--socket", str(sock), "--json"],
                    cwd=str(td_path),
                    env=env_srv,
                    text=True,
                    capture_output=True,
                    timeout=20,
                )
                self.assertEqual(st.returncode, 0, f"daemon status failed: {st.stderr}")
                doc = json.loads(st.stdout)
                self.assertTrue(doc.get("running"), doc)
                self.assertIsInstance(doc.get("pid"), int, doc)
                self.assertGreater(doc["pid"], 1, doc)
                # Confirm reported pid is actually alive.
                os.kill(doc["pid"], 0)
            finally:
                subprocess.run(
                    [str(KOVA_BIN), "daemon", "stop", "--socket", str(sock), "--json"],
                    cwd=str(td_path),
                    env=env_srv,
                    text=True,
                    capture_output=True,
                    timeout=20,
                )

    def test_kpgo_inspect_exact_integer_json_fields(self) -> None:
        if not KOVA_BIN.is_file():
            self.skipTest(f"Kova binary not found at {KOVA_BIN}")
        required_int_fields = (
            "functions",
            "matched_fns",
            "matched_entries",
            "matched_edges",
            "total_entry_mass",
            "hot_mass_matched",
            "hot_mass_total",
            "lost_entry_mass",
        )
        with tempfile.TemporaryDirectory(prefix="kova-w3-kpgo-") as td:
            td_path = Path(td)
            cache = td_path / "cache"
            env = _clean_env(cache)
            src = td_path / "workload.kova"
            src.write_text(
                "fn hot(n: i64) -> i64 {\n"
                "    let mut s: i64 = 0\n"
                "    let mut i: i64 = 0\n"
                "    while i < n { s += i; i += 1 }\n"
                "    return s\n"
                "}\n"
                "fn main() -> i32 {\n"
                "    let v = hot(100)\n"
                "    return if v == 4950 { 0 } else { 1 }\n"
                "}\n",
                encoding="utf-8",
            )
            exe = td_path / "workload"
            prof_path = td_path / "workload.kpgo"
            bld = subprocess.run(
                [str(KOVA_BIN), "build", str(src), "--obs=train", "-o", str(exe)],
                cwd=str(td_path),
                env=env,
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(bld.returncode, 0, f"pgo train build failed:\n{bld.stdout}\n{bld.stderr}")
            run_env = env.copy()
            run_env["KOVA_PGO_OUT"] = str(prof_path)
            run = subprocess.run([str(exe)], cwd=str(td_path), env=run_env, text=True, capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0, f"workload failed:\n{run.stdout}\n{run.stderr}")
            self.assertTrue(prof_path.is_file(), f"expected profile written at {prof_path}")

            # 1. `kova pgo inspect PROFILE --format=json`
            insp = subprocess.run(
                [str(KOVA_BIN), "pgo", "inspect", str(prof_path), "--format=json"],
                cwd=str(td_path),
                env=env,
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(insp.returncode, 0, f"pgo inspect failed:\n{insp.stdout}\n{insp.stderr}")
            doc1 = json.loads(insp.stdout)
            self.assertEqual(doc1.get("schema"), "kova.kpgo-inspect.v2")
            for k in required_int_fields:
                self.assertIn(k, doc1, f"missing {k} in inspect JSON: {doc1.keys()}")
                self.assertIsInstance(doc1[k], int, f"{k} must be exact int, got {doc1[k]!r}")
                self.assertNotIsInstance(doc1[k], bool)
            self.assertGreater(doc1["functions"], 0, doc1)
            self.assertGreater(doc1["total_entry_mass"], 0, doc1)
            self.assertEqual(doc1["hot_mass_total"], doc1["total_entry_mass"], doc1)
            self.assertEqual(doc1["lost_entry_mass"], 0, doc1)
            self.assertFalse(doc1["profile_partial"], doc1)
            self.assertIn("profile_partial", doc1)
            self.assertIsInstance(doc1["profile_partial"], bool)

            # 2. `kova pgo inspect PROFILE --against SOURCE --format=json`
            against = subprocess.run(
                [str(KOVA_BIN), "pgo", "inspect", str(prof_path), "--against", str(src), "--format=json"],
                cwd=str(td_path),
                env=env,
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(against.returncode, 0, f"pgo inspect --against failed:\n{against.stdout}\n{against.stderr}")
            doc2 = json.loads(against.stdout)
            self.assertEqual(doc2.get("schema"), "kova.kpgo-match.v2")
            for k in required_int_fields:
                self.assertIn(k, doc2, f"missing {k} in inspect --against JSON: {doc2.keys()}")
                self.assertIsInstance(doc2[k], int, f"{k} must be exact int, got {doc2[k]!r}")
                self.assertNotIsInstance(doc2[k], bool)
            self.assertIn("profile_partial", doc2)
            self.assertIsInstance(doc2["profile_partial"], bool)
            self.assertGreater(doc2["matched_fns"], 0, doc2)
            self.assertGreater(doc2["matched_entries"], 0, doc2)
            self.assertGreater(doc2["matched_edges"], 0, doc2)
            self.assertEqual(doc2["hot_mass_total"], doc2["total_entry_mass"])
            self.assertGreater(doc2["hot_mass_matched"], 0, doc2)
            self.assertLessEqual(doc2["hot_mass_matched"], doc2["hot_mass_total"])
            self.assertEqual(doc2["lost_entry_mass"], 0, doc2)
            self.assertFalse(doc2["profile_partial"], doc2)
            self.assertIn("matched_edges", doc2["overall"])
            self.assertIsInstance(doc2["overall"]["matched_edges"], int)

    def test_thin_client_allow_replace_zero_fails_closed(self) -> None:
        thin_bin = BUILD_DIR / "kova-thin"
        if not thin_bin.is_file():
            self.skipTest(f"kova-thin not built at {thin_bin}")
        with tempfile.TemporaryDirectory(prefix="kova-w3-thin-") as td:
            td_path = Path(td)
            cache = td_path / "cache"
            sock = td_path / "missing.sock"
            src = td_path / "hello.kova"
            src.write_text("fn main() -> i32 { return 0 }\n", encoding="utf-8")
            env = _clean_env(
                cache,
                KOVA_CORE_BIN=str(KOVA_BIN),
                KOVA_DAEMON="1",
                KOVA_DAEMON_SOCK=str(sock),
                KOVA_DAEMON_ALLOW_REPLACE="0",
            )
            res = subprocess.run(
                [str(thin_bin), "check", str(src)],
                cwd=str(td_path),
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(res.returncode, 0, f"thin client bypassed KOVA_DAEMON_ALLOW_REPLACE=0: {res.stdout} {res.stderr}")
            self.assertIn("KOVA_DAEMON_ALLOW_REPLACE=0", res.stderr)
            self.assertFalse(sock.exists(), "thin client MUST NOT spawn daemon socket when KOVA_DAEMON_ALLOW_REPLACE=0")

    def test_kpgo_inspect_exact_u64_above_2_pow_53(self) -> None:
        if not KOVA_BIN.is_file():
            self.skipTest(f"Kova binary not found at {KOVA_BIN}")
        exact_count = (1 << 53) + 1234567  # 9007199255975559 — rounds in IEEE-754 f64!
        self.assertNotEqual(int(float(exact_count)), exact_count)
        with tempfile.TemporaryDirectory(prefix="kova-w3-kpgo53-") as td:
            td_path = Path(td)
            env = _clean_env(td_path / "cache")
            helper = td_path / "high_mass.kova"
            helper.write_text(
                "import stage1.pgo.kpgo_codec_v2.{Profile, Function, Site, Target}\n"
                "import stage1.pgo.kpgo_inspect.{profile_summary}\n"
                "import stage1.pir.cbpir_pgo_hash.{Frame, pgo_digest}\n"
                "fn main() -> i32 {\n"
                "    let d = pgo_digest(\"build\")\n"
                "    let mut p = Profile.create(Target { triple: \"arm64-apple-darwin\", abi: \"1\", pointer_bytes: 8, compatibility: \"\" }, \"\")\n"
                "    defer p.destroy()\n"
                "    p.functions.push(Function { pkg: \"app\", symbol: \"big_hot\", signature: d, cfg: d, sym_hash: d, first: 0, count: 1 })\n"
                "    let f = Frame.start(\"\")\n"
                "    defer f.drop()\n"
                f"    let exact: u64 = {exact_count}u64\n"
                "    f.number(exact, 8)\n"
                "    p.sites.push(Site { function: 0, ordinal: 0, kind: 1, source: 1, quality: 0, shape: \"0123456789abcdef\", observations: exact, lost: 0, payload: f.snapshot() })\n"
                "    println(profile_summary(p, 1, |s: String| { return \"\\\"\" + s + \"\\\"\" }))\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            exe = td_path / "high_mass"
            bld = subprocess.run([str(KOVA_BIN), "build", str(helper), "-o", str(exe)],
                                 cwd=str(ROOT), env=env, text=True, capture_output=True, timeout=120)
            self.assertEqual(bld.returncode, 0, f"high_mass build failed:\n{bld.stdout}\n{bld.stderr}")
            run = subprocess.run([str(exe)], cwd=str(td_path), env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0, f"high_mass run failed:\n{run.stdout}\n{run.stderr}")
            doc = json.loads(run.stdout)
            self.assertEqual(doc["total_entry_mass"], exact_count, doc)
            self.assertEqual(doc["hot_mass_total"], exact_count, doc)
            self.assertEqual(doc["lost_entry_mass"], 0, doc)
            self.assertFalse(doc["profile_partial"], doc)


if __name__ == "__main__":
    unittest.main()
