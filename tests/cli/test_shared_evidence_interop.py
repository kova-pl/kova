#!/usr/bin/env python3
"""Shared Evidence Interoperability Fixtures & Compatibility Tests (KOV-1827 / RFC 0012).

Verifies item-by-item fidelity across Query (#936), Verify (#930 + #953),
Sim (#928), and OBS (#939) over CLI human output, JSON output, and Agent summary
for all 8 RFC 0012 evidence categories, anchored on KOV-1817 (#953).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = ROOT / "tests/fixtures/shared_evidence/v1/evidence_interop_v1.json"
OBS_CONTRACT_FIXTURE = ROOT / "tests/fixtures/obs_runtime_contract.json"


def find_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    for rel in (
        "build/local-dev/kova",
        "build/macos-arm64-release/stage1-bin/kova",
        "build/macos-arm64-release/kova",
        "build/linux-x64-release/stage1-bin/kova",
        "build/linux-x64-release/kova",
        "build/kova",
        "build/kova.exe",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return cand
    raise FileNotFoundError("Could not locate compiled `kova` binary; set KOVA_BIN")


def find_z3_bin() -> str | None:
    z3_env = os.environ.get("Z3_BIN")
    if z3_env and shutil.which(z3_env):
        return shutil.which(z3_env)
    return shutil.which("z3")


def path_without_z3() -> str:
    raw = os.environ.get("PATH", "")
    kept: list[str] = []
    for entry in raw.split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if not cleaned:
            continue
        try:
            p = Path(cleaned)
            if (p / "z3").is_file() or (p / "z3.exe").is_file():
                continue
        except OSError:
            pass
        kept.append(entry)
    return os.pathsep.join(kept)


def compute_verify_receipt_digest(doc: dict) -> str:
    s = doc["summary"]
    payload = (
        f"receipt_integrity:v1\nverdict={doc['verdict']}\nstatus={doc['status']}\n"
        f"exit_code={doc['exit_code']}\nfunctions={s['functions']}\ngoals_total={s['goals_total']}\n"
        f"goals_proved={s['goals_proved']}\ngoals_failed={s['goals_failed']}\n"
        f"goals_timeout={s['goals_timeout']}\ngoals_unknown={s['goals_unknown']}\n"
        f"goals_unsupported={s['goals_unsupported']}\ngoals_emitted={s['goals_emitted']}\n"
        f"goals_infra_error={s['goals_infra_error']}\nskipped_targets={s['skipped_targets']}\n"
        f"trusted_premise_count={s['trusted_premise_count']}\n"
        f"builtin_assume_count={s['builtin_assume_count']}\n"
        f"invalidation_digest={doc['invalidation']['invalidation_digest']}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_kobs_v2_recording(
    *,
    worker_id: int = 7,
    slot_count: int = 8,
    next_seq: int = 2,
    dropped_events: int = 0,
    events: list[tuple[int, int, int, int, int, int, int]] | None = None,
) -> bytes:
    """Build a valid deterministic KOBS v2.0 binary ring recording.

    Header layout (128 bytes):
      0..4   magic "KOBS" (0x53424f4b)
      4..6   major=2 (u16 LE)
      6..8   header_bytes=128 (u16 LE)
      8..12  identity: machine=1 (u16), kind=2 (u8), id_len=16 (u8)
      12..16 registry_version=2 (u32 LE)
      16..24 text_rva=0 (u64 LE)
      24..56 build_id (16 non-zero bytes + 16 zero pad)
      56..64 ticks_per_second=1_000_000_000 (u64 LE)
      64..72 next_seq (u64 LE)
      72..80 origin_ticks=1000 (u64 LE)
      80..88 origin_unix_ns=1700000000000000000 (u64 LE)
      88..104 run_id (16 bytes)
      104..108 worker_id=7 (u32 LE)
      108..112 slot_count (u32 LE)
      112..120 dropped_events (u64 LE)
      120..122 slot_bytes=32 (u16 LE)
      122..124 clock_kind=1 (u16 LE)
      124..128 flags=1 (u32 LE)
    Each slot (32 bytes): <IHHIIQQ -> (delta, kind, flags, task_id, loc_id, arg0, arg1)
    """
    buf = bytearray(128 + slot_count * 32)
    struct.pack_into("<4sHH", buf, 0, b"KOBS", 2, 128)
    struct.pack_into("<HBB", buf, 8, 1, 2, 16)
    struct.pack_into("<I", buf, 12, 2)
    struct.pack_into("<Q", buf, 16, 0)
    buf[24:40] = bytes(range(0x11, 0x21))
    struct.pack_into("<Q", buf, 56, 1_000_000_000)
    struct.pack_into("<Q", buf, 64, next_seq)
    struct.pack_into("<Q", buf, 72, 1000)
    struct.pack_into("<Q", buf, 80, 1_700_000_000_000_000_000)
    buf[88:104] = bytes(range(0xA1, 0xB1))
    struct.pack_into("<IIQHHI", buf, 104, worker_id, slot_count, dropped_events, 32, 1, 1)

    first_seq = (next_seq - slot_count + 1) if next_seq >= slot_count else 0
    retained = next_seq - first_seq
    if events is not None and retained > 0:
        last_delta = 0
        for idx in range(retained):
            seq = first_seq + idx
            at = 128 + (seq % slot_count) * 32
            if idx < len(events):
                ev = events[idx]
                last_delta = ev[0]
            else:
                last_delta += 10
                # Benign time/marker slot (kind=0x1001 poll_begin) with monotonic timestamp.
                ev = (last_delta, 0x1001, 0, 1, 0, 0, 0)
            struct.pack_into("<IHHIIQQ", buf, at, *ev)
    return bytes(buf)


def find_query_index(kova_bin: Path, name: str) -> Path:
    exe = kova_bin.resolve()
    for base in (kova_bin.parent, exe.parent, exe.parent.parent):
        cand = base / "index" / name
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"Could not locate {name} beside {kova_bin}")


def copy_kova_with_deps(kova_bin: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    binary = dest_dir / kova_bin.name
    shutil.copy2(kova_bin, binary)
    for dep in kova_bin.resolve().parent.glob("*"):
        if (dep.suffix in (".dll", ".dylib") or ".so" in dep.suffixes) and dep.is_file():
            shutil.copy2(dep, dest_dir / dep.name)
    return binary


def parse_agent_ndjson(raw: str) -> tuple[list[dict], dict]:
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    assert lines, f"Expected non-empty agent NDJSON, got: {raw!r}"
    objs = [json.loads(ln) for ln in lines]
    return objs[:-1], objs[-1]


class TestSharedEvidenceInterop(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.z3 = find_z3_bin()
        cls.fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        cls.obs_contract = json.loads(OBS_CONTRACT_FIXTURE.read_text(encoding="utf-8"))
        cls.proved_file = ROOT / "tests/verify/proved_kernels.kova"
        cls.disproved_file = ROOT / "tests/verify/disproved_bugs.kova"

    def run_kova(
        self,
        args: list[str],
        *,
        cwd: Path = ROOT,
        binary: Path | None = None,
        env_override: dict[str, str] | None = None,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KEEL_STD_DIR"] = str(ROOT / "std")
        env["KEEL_INSTALLED_ROOT"] = str(ROOT)
        if env_override is not None:
            env.update(env_override)
        return subprocess.run(
            [str(binary or self.kova), *args],
            cwd=cwd,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
        )

    def assert_verify_surfaces(
        self,
        base_args: list[str],
        *,
        expected_verdict: str,
        expected_status: str,
        expected_class: str,
        expected_exit: int,
        expected_proved: bool,
        env_override: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], dict, dict]:
        """Run `kova verify` across CLI human, JSON, and Agent summary and cross-check."""
        r_human = self.run_kova(["verify", *base_args], env_override=env_override)
        r_json = self.run_kova(["verify", "--json", *base_args], env_override=env_override)
        r_agent = self.run_kova(["verify", "--format=agent", *base_args], env_override=env_override)

        self.assertEqual(r_human.returncode, expected_exit, f"human stdout={r_human.stdout}\nstderr={r_human.stderr}")
        self.assertEqual(r_json.returncode, expected_exit, f"json stdout={r_json.stdout}\nstderr={r_json.stderr}")
        self.assertEqual(r_agent.returncode, expected_exit, f"agent stdout={r_agent.stdout}\nstderr={r_agent.stderr}")

        jdoc = json.loads(r_json.stdout)
        adoc = json.loads(r_agent.stdout)

        # Cross-surface identity & honesty parity.
        self.assertEqual(jdoc["schema"], "kova.verify.v1")
        self.assertEqual(adoc["schema"], "kova.verify.agent.v1")
        self.assertEqual(adoc["evidence_schema"], "kova.evidence.v1")

        self.assertEqual(jdoc["verdict"], expected_verdict)
        self.assertEqual(adoc["verdict"], expected_verdict)
        self.assertEqual(jdoc["status"], expected_status)
        self.assertEqual(adoc["status"], expected_status)
        self.assertEqual(adoc["evidence_class"], expected_class)
        self.assertEqual(jdoc["exit_code"], expected_exit)
        self.assertEqual(adoc["exit_code"], expected_exit)
        self.assertIs(adoc["proved"], expected_proved)
        self.assertIs(adoc["ok"], expected_exit == 0)
        self.assertEqual(jdoc["summary"], adoc["summary"])
        self.assertEqual(jdoc["invalidation"]["invalidation_digest"], adoc["invalidation_digest"])
        self.assertEqual(jdoc["receipt_digest"], adoc["receipt_digest"])

        human_all = r_human.stdout + r_human.stderr
        self.assertIn(expected_verdict, human_all)
        if not expected_proved:
            self.assertNotIn("kova verify: PROVED", human_all)
            self.assertNotEqual(jdoc["status"], "proved")
            self.assertNotEqual(adoc["status"], "proved")
            self.assertIs(adoc["proved"], False)

        # Also verify `--format=json` matches `--json` identically.
        r_fmt_json = self.run_kova(["verify", "--format=json", *base_args], env_override=env_override)
        self.assertEqual(r_fmt_json.returncode, expected_exit)
        fjdoc = json.loads(r_fmt_json.stdout)
        self.assertEqual(fjdoc["verdict"], jdoc["verdict"])
        self.assertEqual(fjdoc["status"], jdoc["status"])
        self.assertEqual(fjdoc["receipt_digest"], jdoc["receipt_digest"])

        return r_human, jdoc, adoc

    # ── Fixture Integrity & Schema Anchors ───────────────────────────────────

    def test_00_versioned_fixture_schema_and_anchor_completeness(self) -> None:
        fx = self.fixture
        self.assertEqual(fx["schema"], "kova.evidence.interop.v1")
        self.assertEqual(fx["version"], 1)
        self.assertEqual(fx["anchor_baseline"]["issue"], "KOV-1817")
        self.assertEqual(fx["anchor_baseline"]["pr"], 953)
        for cat in (
            "zero_target",
            "partial_coverage",
            "timeout",
            "counterexample",
            "stale",
            "dropped_events_degraded",
            "tool_error",
            "positive_and_non_upgrade_anchors",
        ):
            self.assertIn(cat, fx["categories"])
        for forbidden in ("unknown", "partial", "timeout", "stale", "sim"):
            self.assertIn(forbidden, fx["forbidden_upgrades_to_proved"])

    # ── Category 1: Zero-Target (KOV-1817 Anchor + Query + OBS) ──────────────

    def test_01_zero_target_never_claims_proved_across_verify_query_obs(self) -> None:
        spec = self.fixture["categories"]["zero_target"]
        va = spec["verify_anchor_kov1817"]
        env_no_z3 = {"PATH": path_without_z3(), "Z3_BIN": ""}

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 1a. Verify: no-contracts file (KOV-1817 anchor)
            plain = tdir / "plain.kova"
            plain.write_text(
                "package plain_zero\n"
                "pub fn add(a: i64, b: i64) -> i64 { return a + b }\n",
                encoding="utf-8",
                newline="\n",
            )
            h, j, a = self.assert_verify_surfaces(
                ["--emit-only", str(plain)],
                expected_verdict=va["verdict"],
                expected_status=va["status"],
                expected_class=va["evidence_class"],
                expected_exit=va["exit_code"],
                expected_proved=False,
                env_override=env_no_z3,
            )
            self.assertEqual(j["summary"]["goals_total"], 0)
            self.assertEqual(j["summary"]["goals_proved"], 0)
            self.assertNotIn("PROVED", h.stdout)

            # 1b. Verify: --filter zero-match (KOV-1817 anchor)
            h_f, j_f, a_f = self.assert_verify_surfaces(
                ["--emit-only", "--filter", "no_matching_target_*", str(self.proved_file)],
                expected_verdict=va["verdict"],
                expected_status=va["status"],
                expected_class=va["evidence_class"],
                expected_exit=va["exit_code"],
                expected_proved=False,
                env_override=env_no_z3,
            )
            self.assertEqual(j_f["summary"]["functions"], 0)
            self.assertEqual(j_f["summary"]["goals_total"], 0)
            self.assertNotIn("PROVED", h_f.stdout)

            # 1c. Verify: uninstantiated generic only (KOV-1817 anchor)
            gen = tdir / "uninst_gen.kova"
            gen.write_text(
                "package uninst_gen\n"
                "@requires(n >= 0 && n <= 100)\n"
                "@ensures(res => res == n + 1)\n"
                "pub fn generic_inc[T](_tag: T, n: i64) -> i64 { return n + 1 }\n",
                encoding="utf-8",
                newline="\n",
            )
            h_g, j_g, a_g = self.assert_verify_surfaces(
                ["--emit-only", str(gen)],
                expected_verdict=va["verdict"],
                expected_status=va["status"],
                expected_class=va["evidence_class"],
                expected_exit=va["exit_code"],
                expected_proved=False,
                env_override=env_no_z3,
            )
            self.assertIn("[SKIPPED]", h_g.stdout)
            self.assertEqual(j_g["summary"]["skipped_targets"], 1)
            self.assertEqual(a_g["skipped"][0]["function"], "generic_inc")
            self.assertEqual(a_g["skipped"][0]["reason"], "uninstantiated_generic")

            # 1d. Query: zero-match across human, JSON v2/v3, and Agent
            miss_key = "NoSuchSharedEvidenceSymbolXYZ"
            q_human = self.run_kova(["query", miss_key])
            q_json2 = self.run_kova(["query", miss_key, "--json"])
            q_json3 = self.run_kova(["query", miss_key, "--json", "--schema=3"])
            q_agent = self.run_kova(["query", miss_key, "--format=agent"])
            for r in (q_human, q_json2, q_json3, q_agent):
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn("PROVED", r.stdout)
                self.assertNotIn('"proved"', r.stdout)
            self.assertIn("No results for", q_human.stdout)
            self.assertIn("No results for", q_agent.stdout)
            self.assertEqual(json.loads(q_json2.stdout)["results"], [])
            self.assertEqual(json.loads(q_json3.stdout)["results"], [])

            # 1e. OBS: empty .kobs with 0 matching memory slots -> partial/low/no_matching_slots
            empty_kobs = tdir / "empty.kobs"
            empty_kobs.write_bytes(build_kobs_v2_recording(slot_count=8, next_seq=0, dropped_events=0, events=[]))
            for fmt in ("text", "json", "agent"):
                obs_r = self.run_kova(
                    ["obs", "memory", "--capture", f"file:{empty_kobs}", "--symbols", "off", "--format", fmt]
                )
                self.assertEqual(obs_r.returncode, 0, f"fmt={fmt} stderr={obs_r.stderr}")
                self.assertNotIn("complete", obs_r.stdout)
                self.assertNotIn("PROVED", obs_r.stdout)
                self.assertIn("partial", obs_r.stdout)
                self.assertIn("no_matching_slots", obs_r.stdout)
                if fmt != "text":
                    card = json.loads(obs_r.stdout)
                    self.assertEqual(card["coverage"], "partial")
                    self.assertEqual(card["confidence"], "low")
                    self.assertEqual(card["evidence"], ["no_matching_slots"])

    # ── Category 2: Partial Coverage (KOV-1817 Anchor + OBS) ─────────────────

    def test_02_partial_coverage_traceable_never_flattened_to_proved(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        spec = self.fixture["categories"]["partial_coverage"]
        va = spec["verify_anchor_kov1817"]

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 2a. Proved concrete fn + uninstantiated generic -> PARTIAL (exit 10)
            p_gen = tdir / "partial_generic.kova"
            p_gen.write_text(
                "package partial_gen\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn ok_inc(x: i64) -> i64 { return x + 1 }\n"
                "@requires(n >= 0 && n <= 100)\n"
                "@ensures(res => res == n + 1)\n"
                "pub fn uninst_gen[T](_tag: T, n: i64) -> i64 { return n + 1 }\n",
                encoding="utf-8",
                newline="\n",
            )
            h_g, j_g, a_g = self.assert_verify_surfaces(
                ["--solver", self.z3, str(p_gen)],
                expected_verdict=va["verdict"],
                expected_status=va["status"],
                expected_class=va["evidence_class"],
                expected_exit=va["exit_code"],
                expected_proved=False,
            )
            for tok in va["human_must_contain"]:
                self.assertIn(tok, h_g.stdout)
            self.assertGreaterEqual(j_g["summary"]["goals_proved"], 1)
            self.assertEqual(j_g["summary"]["skipped_targets"], 1)
            for field in va["json_required_skip_fields"]:
                self.assertIn(field, j_g["skipped_targets"][0])
            for field in va["agent_required_skip_fields"]:
                self.assertIn(field, a_g["skipped"][0])
            self.assertEqual(j_g["skipped_targets"][0]["function"], "uninst_gen")
            self.assertEqual(j_g["skipped_targets"][0]["reason"], "uninstantiated_generic")
            self.assertEqual(a_g["skipped"][0]["function"], "uninst_gen")
            self.assertEqual(a_g["skipped"][0]["reason"], "uninstantiated_generic")

            # 2b. Proved concrete fn + unsupported concrete fn -> PARTIAL (exit 10)
            p_unsup = tdir / "partial_unsup.kova"
            p_unsup.write_text(
                "package partial_unsup\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn ok_inc(x: i64) -> i64 { return x + 1 }\n"
                "@ensures(res => res > builtin.size_of[i64]())\n"
                "pub fn unsup_fn() -> i64 { return 16 }\n",
                encoding="utf-8",
                newline="\n",
            )
            h_u, j_u, a_u = self.assert_verify_surfaces(
                ["--solver", self.z3, str(p_unsup)],
                expected_verdict=va["verdict"],
                expected_status=va["status"],
                expected_class=va["evidence_class"],
                expected_exit=va["exit_code"],
                expected_proved=False,
            )
            self.assertIn("[SKIPPED]", h_u.stdout)
            self.assertEqual(j_u["summary"]["goals_unsupported"], 1)
            self.assertEqual(j_u["skipped_targets"][0]["reason"], "unsupported")
            self.assertEqual(a_u["skipped"][0]["reason"], "unsupported")
            self.assertEqual(a_u["skipped"][0]["function"], "unsup_fn")

        # 2c. OBS partial envelope anchor check
        partial_case = next(
            c for c in self.obs_contract["valid_cases"]
            if c["id"] == "valid_partial_result_envelope_per_shard_entity_consistent"
        )
        self.assertEqual(partial_case["payload"]["status"], spec["obs"]["partial_result_status"])
        self.assertIn(spec["obs"]["missing_symbols_marker"], partial_case["payload"]["coverage"]["missing"])
        masquerade = next(
            c for c in self.obs_contract["invalid_cases"]
            if c["id"] == "reject_silent_missing_ok_masquerade"
        )
        self.assertEqual(masquerade["expected_reject_code"], spec["obs"]["reject_ok_with_gaps_code"])

    # ── Category 3: Timeout (Verify CLI / JSON / Agent) ──────────────────────

    def test_03_timeout_preserved_distinctly_across_all_surfaces(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        spec = self.fixture["categories"]["timeout"]["verify"]
        with tempfile.TemporaryDirectory() as tmp:
            p_to = Path(tmp) / "timeout_mul.kova"
            p_to.write_text(
                "package timeout_mul\n"
                "@requires(a > 1000000000 && b > 1000000000 && c > 1000000000 && d > 1000000000)\n"
                "@requires(a < 2000000000 && b < 2000000000 && c < 2000000000 && d < 2000000000)\n"
                "@ensures(res => res != 1311768467463790321)\n"
                "pub fn hard_factor(a: u64, b: u64, c: u64, d: u64) -> u64 {\n"
                "    let p1 = a * b\n"
                "    let p2 = c * d\n"
                "    return p1 * p2\n"
                "}\n",
                encoding="utf-8",
                newline="\n",
            )
            # A wall-clock deadline can expire on different goals in each run.
            # Keep the live deadline check, then compare receipts with a fixed
            # Z3 work budget so all three invocations have the same evidence.
            live = self.run_kova(["verify", "--json", "--solver", self.z3,
                                  "--timeout-ms", "1", str(p_to)])
            self.assertEqual(live.returncode, spec["exit_code"], live.stdout + live.stderr)
            deadline = json.loads(live.stdout)
            self.assertEqual(deadline["verdict"], spec["verdict"])
            self.assertGreaterEqual(deadline["summary"]["goals_timeout"], 1)

            h, j, a = self.assert_verify_surfaces(
                ["--solver", self.z3, "--rlimit", "1", str(p_to)],
                expected_verdict=spec["verdict"],
                expected_status=spec["status"],
                expected_class=spec["evidence_class"],
                expected_exit=spec["exit_code"],
                expected_proved=False,
            )
            for tok in spec["human_must_contain"]:
                self.assertIn(tok, h.stdout)
            for forbidden in spec["human_must_not_contain"]:
                self.assertNotIn(forbidden, h.stdout)
            self.assertGreaterEqual(j["summary"]["goals_timeout"], 1)
            self.assertTrue(any(r["status"] == spec["goal_status"] for r in j["results"]))
            self.assertGreaterEqual(len(a["timeouts"]), 1)
            for field in spec["agent_required_timeout_fields"]:
                self.assertIn(field, a["timeouts"][0])
            self.assertEqual(a["timeouts"][0]["function"], "hard_factor")

    # ── Category 4: Counterexample Witness (Verify + Sim + Query) ────────────

    def test_04_counterexample_witness_preserved_across_verify_sim_query(self) -> None:
        spec = self.fixture["categories"]["counterexample"]

        # 4a. Verify counterexample witness across CLI human, JSON, Agent
        if self.z3:
            vspec = spec["verify"]
            h, j, a = self.assert_verify_surfaces(
                ["--solver", self.z3, "--fn", "buggy_add_overflow", str(self.disproved_file)],
                expected_verdict=vspec["verdict"],
                expected_status=vspec["status"],
                expected_class=vspec["evidence_class"],
                expected_exit=vspec["exit_code"],
                expected_proved=False,
            )
            for tok in vspec["human_must_contain"]:
                self.assertIn(tok, h.stdout)
            failed_results = [r for r in j["results"] if r["status"] == vspec["goal_status"]]
            self.assertGreaterEqual(len(failed_results), 1)
            self.assertGreaterEqual(len(failed_results[0]["counterexample"]), 1)
            self.assertGreaterEqual(len(a["counterexamples"]), 1)
            ce0 = a["counterexamples"][0]
            for field in vspec["agent_required_ce_fields"]:
                self.assertIn(field, ce0)
            self.assertGreaterEqual(len(ce0["bindings"]), 1)
            self.assertEqual(ce0["bindings"], failed_results[0]["counterexample"])

        # 4b. Sim counterexample witness (`trace_hash` + `--replay sim-v1:...`) across CLI, JSON, Agent
        # Includes prior stderr noise AND a multi-step (>96 B) schedule witness to prove
        # agent summaries never drop or clamp `--replay` tokens.
        sspec = spec["sim"]
        with tempfile.TemporaryDirectory() as tmp:
            sim_test = Path(tmp) / "sim_ce_test.kova"
            sim_test.write_text(
                "import std.bytes.{Bytes}\n"
                "import std.testing.sim.{DecisionLog, DecisionLogView, ScheduleShrinker, CLOCK_ADVANCE}\n"
                "fn replay(candidate: i64, ctx: i64, outcome: i64) -> i32 {\n"
                "    let log = DecisionLogView.from_replay(candidate)\n"
                "    let mut hits: i64 = 0\n"
                "    for i in 0..log.len() {\n"
                "        if log.payload_byte(i, 0) == Some(165) {\n"
                "            hits += 1\n"
                "        }\n"
                "    }\n"
                "    if hits >= 4 {\n"
                "        ScheduleShrinker.report_failure(outcome, 71, 902)\n"
                "    }\n"
                "    return 1\n"
                "}\n"
                '@test("sim counterexample witness")\n'
                "fn sim_ce_witness() -> void {\n"
                '    eprintln("diag: running simulation seed=1")\n'
                "    let log = DecisionLog.new()\n"
                "    defer log.destroy()\n"
                "    assert(log.push(CLOCK_ADVANCE, 0, 100))\n"
                "    for _ in 0..4 {\n"
                "        let mut bytes = Bytes.try_with_capacity(2) catch { assert(false) return }\n"
                "        defer bytes.drop()\n"
                "        bytes.push_byte(165) catch { assert(false) return }\n"
                "        bytes.push_byte(1) catch { assert(false) return }\n"
                "        assert(log.push_payload(7, mut bytes))\n"
                "    }\n"
                "    if let Some(failure) = ScheduleShrinker.shrink(log, 71, 902, replay, 0) {\n"
                "        failure.destroy()\n"
                "        assert(false)\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
                newline="\n",
            )
            expected_token = "sim-v1:71:902:12,7,0,165.12,7,0,165.12,7,0,165.12,7,0,165"
            sim_human = self.run_kova(["test", "--sim", "--seed=1", str(sim_test)], cwd=sim_test.parent)
            sim_json = self.run_kova(["test", "--sim", "--seed=1", "--json", str(sim_test)], cwd=sim_test.parent)
            sim_agent = self.run_kova(["test", "--sim", "--seed=1", "--format=agent", str(sim_test)], cwd=sim_test.parent)

            self.assertNotEqual(sim_human.returncode, 0)
            self.assertNotEqual(sim_json.returncode, 0)
            self.assertNotEqual(sim_agent.returncode, 0)

            for tok in sspec["witness_tokens"]:
                self.assertIn(tok, sim_human.stderr)
            self.assertIn(expected_token, sim_human.stderr)

            sj = json.loads(sim_json.stdout)
            self.assertEqual(sj["status"], sspec["json_status"])
            self.assertIs(sj["success"], sspec["json_success"])
            self.assertEqual(sj["evidence_class"], "simulation")
            self.assertIn(expected_token, sj["data"]["stderr"])
            self.assertIn("trace_hash=", sj["data"]["stderr"])

            agent_recs, agent_sum = parse_agent_ndjson(sim_agent.stdout)
            self.assertEqual(agent_sum["schema"], sspec["agent_schema"])
            self.assertIs(agent_sum["ok"], sspec["agent_ok"])
            self.assertGreaterEqual(len(agent_recs), 1)
            sim_notes = [rec.get("note", "") for rec in agent_recs]
            self.assertTrue(
                any(expected_token in note and "…" not in note and len(note) > 96 for note in sim_notes),
                f"Sim Agent summary dropped or truncated >96B replay witness in note: {agent_recs}",
            )

            # 4b-prop. Property counterexample witness (`property failed trace_hash=... --replay prop-v1:...`)
            # with prior stderr noise; full >96 B witness must survive intact in `note`.
            prop_test = Path(tmp) / "prop_ce_test.kova"
            prop_test.write_text(
                "import std.testing.snapshot.prop.{check_property, PropCtx}\n"
                "fn always_fails(ctx: PropCtx) -> bool {\n"
                "    let _ = ctx.gen_int_range(0, 100)\n"
                "    return false\n"
                "}\n"
                '@test("property counterexample witness")\n'
                "fn prop_ce_witness() -> void {\n"
                '    eprintln("diag: running property seed=99")\n'
                "    let res = check_property(99, 10, 50, always_fails) catch { assert(false) return }\n"
                "    match res {\n"
                "        Some(_) => { assert(false) },\n"
                "        None => {},\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
                newline="\n",
            )
            expected_prop_token = "prop-v1:99:0:99.100,0."
            prop_agent = self.run_kova(["test", "--format=agent", str(prop_test)], cwd=prop_test.parent)
            self.assertNotEqual(prop_agent.returncode, 0)
            prop_recs, prop_sum = parse_agent_ndjson(prop_agent.stdout)
            self.assertEqual(prop_sum["schema"], sspec["agent_schema"])
            self.assertIs(prop_sum["ok"], False)
            self.assertGreaterEqual(len(prop_recs), 1)
            prop_notes = [rec.get("note", "") for rec in prop_recs]
            self.assertTrue(
                any(
                    note.startswith("property failed trace_hash=")
                    and f"--replay {expected_prop_token}" in note
                    and "…" not in note
                    and len(note) > 96
                    for note in prop_notes
                ),
                f"Property Agent summary dropped or truncated replay witness in note: {prop_recs}",
            )

        # 4c. Query surface for Sim symbols across human, JSON v2/v3, and Agent
        for sym in spec["query"]["sim_symbols"]:
            q_h = self.run_kova(["query", sym])
            q_j = self.run_kova(["query", sym, "--json", "--schema=3"])
            q_a = self.run_kova(["query", sym, "--format=agent"])
            for r in (q_h, q_j, q_a):
                self.assertEqual(r.returncode, 0, f"sym={sym} stderr={r.stderr}")
                self.assertNotIn("PROVED", r.stdout)
            qdoc = json.loads(q_j.stdout)
            self.assertEqual(qdoc["schema_version"], 3)
            self.assertGreaterEqual(len(qdoc["results"]), 1)
            self.assertEqual(qdoc["results"][0]["symbol"], sym)

    # ── Category 5: Stale / Dependency Changed (Verify + Query + OBS) ────────

    def test_05_stale_and_dependency_drift_across_verify_query_obs(self) -> None:
        spec = self.fixture["categories"]["stale"]

        # 5a. Verify upstream dependency drift & config drift -> STALE (exit 11) across CLI/JSON/Agent
        if self.z3:
            vspec = spec["verify"]
            with tempfile.TemporaryDirectory() as tmp:
                tdir = Path(tmp)
                dep = tdir / "dep_mod.kova"
                dep.write_text("package dep_mod\npub const OFFSET: i64 = 1\n", encoding="utf-8", newline="\n")
                tgt = tdir / "tgt_mod.kova"
                tgt.write_text(
                    "package tgt_mod\n"
                    "import dep_mod.{OFFSET}\n"
                    "@requires(x >= 0 && x <= 100)\n"
                    "@ensures(res => res == x + OFFSET)\n"
                    "pub fn bump(x: i64) -> i64 { return x + OFFSET }\n",
                    encoding="utf-8",
                    newline="\n",
                )
                receipt = tdir / "bump.receipt.json"
                r_emit = self.run_kova([
                    "verify", "--json", "--solver", self.z3,
                    "--emit-receipt", str(receipt), str(tgt),
                ])
                self.assertEqual(r_emit.returncode, 0, r_emit.stderr)

                # Fresh check -> PROVED (exit 0) across CLI/JSON/Agent
                _, jf, af = self.assert_verify_surfaces(
                    ["--solver", self.z3, "--check-receipt", str(receipt), str(tgt)],
                    expected_verdict="PROVED",
                    expected_status="proved",
                    expected_class="proof",
                    expected_exit=0,
                    expected_proved=True,
                )
                self.assertTrue(jf["receipt_fresh"])
                self.assertTrue(af["receipt_fresh"])

                # Config drift -> STALE (exit 11) across CLI/JSON/Agent
                hc, jc, ac = self.assert_verify_surfaces(
                    ["--solver", self.z3, "--assertion-profile", "strict", "--check-receipt", str(receipt), str(tgt)],
                    expected_verdict=vspec["verdict"],
                    expected_status=vspec["status"],
                    expected_class=vspec["evidence_class"],
                    expected_exit=vspec["exit_code"],
                    expected_proved=False,
                )
                self.assertFalse(jc["receipt_fresh"])
                self.assertFalse(ac["receipt_fresh"])
                self.assertTrue(any(vspec["config_drift_reason_token"] in m for m in ac["stale_reasons"]))
                for tok in vspec["human_must_contain"]:
                    self.assertIn(tok, hc.stdout)

                # Dependency drift (target untouched!) -> STALE (exit 11) across CLI/JSON/Agent
                dep.write_text("package dep_mod\npub const OFFSET: i64 = 2\n", encoding="utf-8", newline="\n")
                hd, jd, ad = self.assert_verify_surfaces(
                    ["--solver", self.z3, "--check-receipt", str(receipt), str(tgt)],
                    expected_verdict=vspec["verdict"],
                    expected_status=vspec["status"],
                    expected_class=vspec["evidence_class"],
                    expected_exit=vspec["exit_code"],
                    expected_proved=False,
                )
                self.assertFalse(jd["receipt_fresh"])
                self.assertFalse(ad["receipt_fresh"])
                self.assertTrue(any(vspec["dependency_drift_reason_token"] in m for m in jd["stale_reasons"]))
                self.assertTrue(any(vspec["dependency_drift_reason_token"] in m for m in ad["stale_reasons"]))
                for tok in vspec["human_must_contain"]:
                    self.assertIn(tok, hd.stdout)

        # 5b. Query stale / incompatible index -> exit 1, ok=False across CLI/JSON v2/v3/Agent
        qspec = spec["query"]
        orig_index = find_query_index(self.kova, "std_query.index").read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = copy_kova_with_deps(self.kova, root / "bin")
            idx_path = root / "index" / "std_query.index"
            idx_path.parent.mkdir(parents=True)
            # Corrupt fingerprint so the index is stale/incompatible with this compiler.
            stale_bytes = orig_index.replace(b'"fingerprint":"', b'"fingerprint":"0000', 1)[:-4] + b"\n]}\n"
            idx_path.write_bytes(stale_bytes)
            missing = str(root / "absent")
            iso_env = {
                "KOVA_STD_DIR": missing,
                "KEEL_STD_DIR": missing,
                "KEEL_INSTALLED_ROOT": missing,
                "KOVA_SOURCE_ROOT": missing,
            }
            qh = self.run_kova(["query", "Vec"], cwd=root, binary=binary, env_override=iso_env)
            qj2 = self.run_kova(["query", "Vec", "--json"], cwd=root, binary=binary, env_override=iso_env)
            qj3 = self.run_kova(["query", "Vec", "--json", "--schema=3"], cwd=root, binary=binary, env_override=iso_env)
            qa = self.run_kova(["query", "Vec", "--format=agent"], cwd=root, binary=binary, env_override=iso_env)
            for r in (qh, qj2, qj3, qa):
                self.assertEqual(r.returncode, qspec["exit_code"], f"stdout={r.stdout}\nstderr={r.stderr}")
            for tok in qspec["error_must_contain"]:
                self.assertIn(tok, qh.stderr)
                self.assertIn(tok, qa.stderr)
            for r, schema_ver in ((qj2, 2), (qj3, 3)):
                doc = json.loads(r.stdout)
                self.assertEqual(doc["schema_version"], schema_ver)
                self.assertIs(doc["ok"], qspec["json_ok"])
                for tok in qspec["error_must_contain"]:
                    self.assertIn(tok, doc["error"])

        # 5c. OBS stale generation fixture anchor
        stale_case = next(c for c in self.obs_contract["invalid_cases"] if c["id"] == "reject_stale_generation")
        self.assertEqual(stale_case["expected_outcome"], spec["obs"]["stale_generation_outcome"])

    # ── Category 6: Dropped Events & Observation Quality Degradation (OBS) ───

    def test_06_obs_dropped_events_and_ring_wrap_degraded_across_cli_json_agent(self) -> None:
        spec = self.fixture["categories"]["dropped_events_degraded"]["obs_kobs_dropped"]
        # Memory borrow + release events for arena=1, ledger=2, 4096 bytes
        mem_events = [
            (10, 0x2001, 0, 1, 0x80000010, (1 << 32) | 2, 4096),
            (20, 0x2004, 0, 1, 0x80000010, (1 << 32) | 2, 4096),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cases = [
                (
                    "clean_no_drops",
                    build_kobs_v2_recording(slot_count=8, next_seq=2, dropped_events=0, events=mem_events),
                    0,
                    spec["clean_no_drops"],
                ),
                (
                    "dropped_events_gt_zero",
                    build_kobs_v2_recording(slot_count=8, next_seq=2, dropped_events=7, events=mem_events),
                    7,
                    spec["dropped_events_gt_zero"],
                ),
                (
                    "ring_wrap_first_seq_gt_zero",
                    # slot_count=8, next_seq=11 => first_seq = 11 - 8 + 1 = 4, even when dropped_events == 0!
                    build_kobs_v2_recording(slot_count=8, next_seq=11, dropped_events=0, events=mem_events),
                    4,
                    spec["ring_wrap_first_seq_gt_zero"],
                ),
                (
                    "merged_clean_no_drops",
                    # Merged KOVA_OBS_DUMP_ON_EXIT recording: worker_id=UINT32_MAX, next_seq==slot_count,
                    # slot 0 reserved for TIME_EPOCH => first_seq=1, dropped_events=0 => MUST stay clean (lost=0)!
                    build_kobs_v2_recording(
                        worker_id=0xFFFFFFFF, slot_count=8, next_seq=8, dropped_events=0, events=mem_events
                    ),
                    0,
                    spec["merged_clean_no_drops"],
                ),
                (
                    "merged_dropped_events_gt_zero",
                    # Merged recording with cumulative drops recorded in dropped_events > 0 => degraded!
                    build_kobs_v2_recording(
                        worker_id=0xFFFFFFFF, slot_count=8, next_seq=8, dropped_events=5, events=mem_events
                    ),
                    5,
                    spec["merged_dropped_events_gt_zero"],
                ),
            ]
            for name, payload, expected_lost, exp in cases:
                with self.subTest(case=name):
                    kobs = tdir / f"{name}.kobs"
                    kobs.write_bytes(payload)

                    # 6a. `kova obs inspect` across CLI text, JSON, and Agent
                    ih = self.run_kova(["obs", "inspect", str(kobs), "--format", "text"])
                    ij = self.run_kova(["obs", "inspect", str(kobs), "--format", "json"])
                    ia = self.run_kova(["obs", "inspect", str(kobs), "--format", "agent"])
                    for r in (ih, ij, ia):
                        self.assertEqual(r.returncode, 0, f"{name} stderr={r.stderr}")
                        self.assertNotIn("PROVED", r.stdout)
                        self.assertNotIn('"proved"', r.stdout)

                    self.assertIn(f"lost={expected_lost}", ih.stdout)
                    self.assertIn(f"coverage={exp['coverage']}", ih.stdout)
                    self.assertIn(f"confidence={exp['confidence']}", ih.stdout)
                    self.assertIn(f"degraded={str(exp['degraded']).lower()}", ih.stdout)

                    ij_doc = json.loads(ij.stdout)
                    ia_doc = json.loads(ia.stdout)
                    self.assertEqual(ia_doc["schema"], "kova.obs.inspect.agent.v1")
                    for doc in (ij_doc, ia_doc):
                        self.assertEqual(doc["lost"], expected_lost)
                        self.assertEqual(doc["coverage"], exp["coverage"])
                        self.assertEqual(doc["confidence"], exp["confidence"])
                        self.assertIs(doc["degraded"], exp["degraded"])

                    # 6b. `kova obs memory` card across CLI text, JSON, and Agent
                    for fmt in ("text", "json", "agent"):
                        cm = self.run_kova(
                            ["obs", "memory", "--capture", f"file:{kobs}", "--symbols", "off", "--format", fmt]
                        )
                        self.assertEqual(cm.returncode, 0, f"{name}/{fmt} stderr={cm.stderr}")
                        if exp["degraded"]:
                            for forbidden in exp["must_not_claim"]:
                                self.assertNotIn(forbidden, cm.stdout)
                        self.assertIn(exp["coverage"], cm.stdout)
                        self.assertIn(exp["confidence"], cm.stdout)
                        if fmt != "text":
                            card = json.loads(cm.stdout)
                            self.assertEqual(card["lost"], expected_lost)
                            self.assertEqual(card["coverage"], exp["coverage"])
                            self.assertEqual(card["confidence"], exp["confidence"])
                        else:
                            self.assertIn(f"lost={expected_lost}", cm.stdout)

        # 6c. Verify RFC-0031 SliceSink & SimLedgerSink drop-accounting fields exist in std/obs
        slice_src = (ROOT / "std/obs/sinks/slice_sink.kova").read_text(encoding="utf-8")
        ledger_src = (ROOT / "std/obs/sinks/sim_ledger_sink.kova").read_text(encoding="utf-8")
        rfc31_spec = self.fixture["categories"]["dropped_events_degraded"]["obs_rfc31_capsule"]
        self.assertIn(rfc31_spec["schema"], slice_src)
        self.assertIn(rfc31_spec["header_drop_field"], slice_src)
        self.assertIn(rfc31_spec["sim_ledger_drop_field"], ledger_src)

    # ── Category 7: Tool / Solver Error Distinct from Proved & Disproved ─────

    def test_07_tool_and_solver_errors_distinct_from_proved_and_disproved(self) -> None:
        spec = self.fixture["categories"]["tool_error"]
        vspec = spec["verify"]

        # 7a. Verify: nonexistent solver -> INFRA_ERROR (exit 2) across CLI, JSON, Agent
        h1, j1, a1 = self.assert_verify_surfaces(
            ["--solver", "nonexistent_z3_shared_evidence_1827", str(self.proved_file)],
            expected_verdict=vspec["verdict"],
            expected_status=vspec["status"],
            expected_class=vspec["evidence_class"],
            expected_exit=vspec["exit_code"],
            expected_proved=False,
        )
        self.assertNotIn(j1["status"], vspec["distinct_from_statuses"])
        self.assertNotIn(a1["status"], vspec["distinct_from_statuses"])
        self.assertIn("nonexistent_z3_shared_evidence_1827", j1["error"])
        self.assertIn("nonexistent_z3_shared_evidence_1827", a1["error"])
        self.assertIn("INFRA_ERROR", h1.stderr)

        # 7b. Verify: crashing solver binary (exits 1 with crash stderr) -> INFRA_ERROR (exit 2),
        #     distinct from FAILED/disproved and PROVED!
        if os.name != "nt":
            with tempfile.TemporaryDirectory() as tmp:
                fake_solver = Path(tmp) / "crashing_z3.sh"
                fake_solver.write_text(
                    "#!/bin/sh\n"
                    'if [ "$1" = "--version" ]; then echo "Z3 version 4.13.0-fake"; exit 0; fi\n'
                    'echo "fatal solver segfault simulation" >&2\n'
                    "exit 1\n",
                    encoding="utf-8",
                    newline="\n",
                )
                fake_solver.chmod(fake_solver.stat().st_mode | stat.S_IXUSR)
                h2, j2, a2 = self.assert_verify_surfaces(
                    ["--solver", str(fake_solver), "--fn", "clamp_i32", str(self.proved_file)],
                    expected_verdict=vspec["verdict"],
                    expected_status=vspec["status"],
                    expected_class=vspec["evidence_class"],
                    expected_exit=vspec["exit_code"],
                    expected_proved=False,
                )
                self.assertGreaterEqual(j2["summary"]["goals_infra_error"], 1)
                self.assertEqual(j2["summary"]["goals_proved"], 0)
                self.assertEqual(j2["summary"]["goals_failed"], 0)
                self.assertIn("fatal solver segfault simulation", a2.get("error", ""))
                self.assertIn("INFRA_ERROR", h2.stdout)

        # 7c. Verify: conflicting format flags rejected cleanly with exit 2
        r_conflict = self.run_kova(["verify", "--json", "--format=agent", str(self.proved_file)])
        self.assertEqual(r_conflict.returncode, 2)
        self.assertIn("cannot be combined", r_conflict.stderr)

        # 7d. Query: usage error -> exit 2, ok=False
        for flags in (("--bad",), ("--limit=0",)):
            qj = self.run_kova(["query", "Vec", *flags, "--json"])
            self.assertEqual(qj.returncode, spec["query"]["usage_error_exit_code"])
            doc = json.loads(qj.stdout)
            self.assertIs(doc["ok"], spec["query"]["json_ok"])
            self.assertTrue(doc["error"])

        # 7e. OBS: corrupt .kobs capture & missing --symbols on obs verify -> non-zero error
        with tempfile.TemporaryDirectory() as tmp:
            bad_kobs = Path(tmp) / "corrupt.kobs"
            bad_kobs.write_bytes(b"NOT_A_KOBS_FILE")
            for fmt in ("text", "json", "agent"):
                obs_err = self.run_kova(["obs", "inspect", str(bad_kobs), "--format", fmt])
                self.assertNotEqual(obs_err.returncode, 0)
                self.assertNotIn("PROVED", obs_err.stdout + obs_err.stderr)
                self.assertNotIn("verified", obs_err.stdout + obs_err.stderr)
            obs_no_sym = self.run_kova(["obs", "verify", str(bad_kobs)])
            self.assertNotEqual(obs_no_sym.returncode, 0)

    # ── Category 8: Legacy Enum Compatibility & No-Upgrade Invariant ─────────

    def test_08_legacy_enum_compat_and_strict_no_upgrade_invariant(self) -> None:
        # 8a. Fixture-level invariant: NO forbidden status may ever have may_claim_proved=True
        forbidden_set = set(self.fixture["forbidden_upgrades_to_proved"])
        for row in self.fixture["legacy_enum_compatibility"]:
            if row["legacy"].lower() in forbidden_set or row["canonical_status"].lower() in forbidden_set:
                self.assertIs(
                    row["may_claim_proved"],
                    False,
                    f"Forbidden non-proof enum {row} must never claim proved!",
                )
            if row["may_claim_proved"]:
                self.assertIn(row["legacy"], ("proved", "PROVED", "proof"))
                self.assertEqual(row["evidence_class"], "proof")

        # 8b. Sim pass MUST NEVER upgrade to proved across CLI human, JSON, and Agent
        sim_spec = self.fixture["categories"]["positive_and_non_upgrade_anchors"]["sim_pass"]
        with tempfile.TemporaryDirectory() as tmp:
            sim_ok = Path(tmp) / "sim_pass_test.kova"
            sim_ok.write_text(
                "import std.testing.sim.{SimUniverse}\n"
                "import std.time.{Duration}\n"
                '@test("sim pass is simulation not proof")\n'
                "fn sim_pass_only() -> void {\n"
                "    let sim = SimUniverse.new(42, Duration.from_ms(5))\n"
                "    defer sim.destroy()\n"
                "    let n0 = sim.spawn_node() ?? { assert(false) return }\n"
                "    let n1 = sim.spawn_node() ?? { assert(false) return }\n"
                "    assert(sim.send(n0, n1, Duration.from_ms(1), Duration.from_ms(0), 99))\n"
                "    assert(sim.run_until_idle() >= 0)\n"
                "}\n",
                encoding="utf-8",
                newline="\n",
            )
            sh = self.run_kova(["test", "--sim", "--seed=42", str(sim_ok)], cwd=sim_ok.parent)
            sj = self.run_kova(["test", "--sim", "--seed=42", "--json", str(sim_ok)], cwd=sim_ok.parent)
            sa = self.run_kova(["test", "--sim", "--seed=42", "--format=agent", str(sim_ok)], cwd=sim_ok.parent)
            self.assertEqual(sh.returncode, 0, sh.stderr)
            self.assertEqual(sj.returncode, 0, sj.stderr)
            self.assertEqual(sa.returncode, 0, sa.stderr)
            for out in (sh.stdout + sh.stderr, sj.stdout + sj.stderr, sa.stdout + sa.stderr):
                self.assertNotIn("PROVED", out)
                self.assertNotIn('"proved"', out)
            sj_doc = json.loads(sj.stdout)
            self.assertEqual(sj_doc["status"], sim_spec["json_status"])
            self.assertIs(sj_doc["success"], sim_spec["json_success"])
            self.assertEqual(sj_doc["evidence_class"], "simulation")
            _, sa_sum = parse_agent_ndjson(sa.stdout)
            self.assertEqual(sa_sum["schema"], sim_spec["agent_schema"])
            self.assertIs(sa_sum["ok"], sim_spec["agent_ok"])
            self.assertNotIn("proved", sa_sum)

        # 8c. Verify positive anchors: PROVED vs PREMISED vs NOT_CHECKED vs UNKNOWN
        #     + Anti-upgrade receipt forgery rejection for ALL forbidden legacy/canonical enums!
        if not self.z3:
            self.skipTest("z3 not installed in environment")

        anchors = self.fixture["categories"]["positive_and_non_upgrade_anchors"]
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # NOT_CHECKED (export-only)
            self.assert_verify_surfaces(
                ["--emit-only", "--fn", "clamp_i32", str(self.proved_file)],
                expected_verdict=anchors["verify_not_checked"]["verdict"],
                expected_status=anchors["verify_not_checked"]["status"],
                expected_class=anchors["verify_not_checked"]["evidence_class"],
                expected_exit=anchors["verify_not_checked"]["exit_code"],
                expected_proved=False,
            )

            # PROVED (pure proof, zero premises, zero skips)
            rec_path = tdir / "proved.receipt.json"
            self.assert_verify_surfaces(
                ["--solver", self.z3, "--fn", "clamp_i32", "--emit-receipt", str(rec_path), str(self.proved_file)],
                expected_verdict=anchors["verify_proved"]["verdict"],
                expected_status=anchors["verify_proved"]["status"],
                expected_class=anchors["verify_proved"]["evidence_class"],
                expected_exit=anchors["verify_proved"]["exit_code"],
                expected_proved=True,
            )

            # PREMISED (@trusted_premise -> NEVER proved!)
            tp_file = tdir / "premised.kova"
            tp_file.write_text(
                "package prem_interop\n"
                "@ensures(res => res > 0)\n"
                "pub fn with_tp(x: i64) -> i64 {\n"
                '    unsafe { @trusted_premise(x > 0, reason: "ffi invariant") }\n'
                "    return x\n"
                "}\n",
                encoding="utf-8",
                newline="\n",
            )
            self.assert_verify_surfaces(
                ["--solver", self.z3, str(tp_file)],
                expected_verdict=anchors["verify_premised"]["verdict"],
                expected_status=anchors["verify_premised"]["status"],
                expected_class=anchors["verify_premised"]["evidence_class"],
                expected_exit=anchors["verify_premised"]["exit_code"],
                expected_proved=False,
            )

            # UNKNOWN (all-unsupported -> NEVER proved!)
            unk_file = tdir / "only_unsup.kova"
            unk_file.write_text(
                "package unk_interop\n"
                "@ensures(res => res > builtin.size_of[i64]())\n"
                "pub fn unsup_only() -> i64 { return 16 }\n",
                encoding="utf-8",
                newline="\n",
            )
            self.assert_verify_surfaces(
                ["--solver", self.z3, str(unk_file)],
                expected_verdict="UNKNOWN",
                expected_status="unknown",
                expected_class="incomplete",
                expected_exit=10,
                expected_proved=False,
            )

            # Receipt anti-upgrade: NO forbidden/legacy non-reusable enum can pass `--check-receipt` as PROVED!
            base_rec = json.loads(rec_path.read_text(encoding="utf-8"))
            for bad_enum in ("unknown", "partial", "timeout", "stale", "sim", "disproved", "failed", "solver_error", "pass"):
                forged = json.loads(json.dumps(base_rec))
                forged["verdict"] = bad_enum.upper()
                forged["status"] = bad_enum
                forged["exit_code"] = 0
                forged.pop("framework_digest", None)
                forged.pop("framework_model", None)
                forged["receipt_digest"] = compute_verify_receipt_digest(forged)
                fpath = tdir / f"forged_{bad_enum}.receipt.json"
                fpath.write_text(json.dumps(forged), encoding="utf-8", newline="\n")
                with self.subTest(forged_enum=bad_enum):
                    _, jf, af = self.assert_verify_surfaces(
                        ["--solver", self.z3, "--fn", "clamp_i32", "--check-receipt", str(fpath), str(self.proved_file)],
                        expected_verdict="STALE",
                        expected_status="stale",
                        expected_class="stale",
                        expected_exit=11,
                        expected_proved=False,
                    )
                    self.assertFalse(jf["receipt_fresh"])
                    self.assertFalse(af["receipt_fresh"])

        # 8d. OBS runtime contract no-upgrade guard check (compiler source & conformance test parity)
        obs_env_src = (ROOT / "compiler/obs_runtime_contract_envelope.kova").read_text(encoding="utf-8")
        self.assertIn("non_proof_evidence_cannot_claim_proof_stage", obs_env_src)


if __name__ == "__main__":
    unittest.main()
