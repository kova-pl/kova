"""CLI tests for Kova 0.5.3 Agent DX (KOV-1587 TypedHole + KOV-1589 CAS kova patch).

Run with:
    KOVA_BIN=/path/to/kova python3 -B -m unittest tests/cli/test_agent_dx_patch_holes.py
or:
    python3 -B tests/cli/test_agent_dx_patch_holes.py /path/to/kova
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]


def resolve_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return Path(env_bin).resolve(strict=True)
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        candidate = Path(sys.argv[1])
        if candidate.is_file():
            return candidate.resolve(strict=True)
    for rel in ("build/local-dev/kova", "build/kova"):
        cand = REPO_ROOT / rel
        if cand.is_file():
            return cand.resolve(strict=True)
    raise RuntimeError("KOVA_BIN not set and no built kova binary found")


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_ndjson(stdout: str) -> tuple[list[dict], dict]:
    lines = [line for line in stdout.split("\n") if line]
    assert lines, f"empty NDJSON output: {stdout!r}"
    assert len(stdout.encode("utf-8")) <= 1024, f"agent output exceeded 1024B: {len(stdout.encode('utf-8'))}"
    objs = [json.loads(line) for line in lines]
    return objs[:-1], objs[-1]


class AgentDxPatchAndHolesTests(unittest.TestCase):
    kova: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="kova-053-dx-")
        self.dir = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, name: str, content: str, newline: str = "\n") -> Path:
        path = self.dir / name
        with open(path, "w", encoding="utf-8", newline=newline) as fh:
            fh.write(content)
        return path

    def run_kova(self, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.kova), *args],
            cwd=self.dir,
            text=True,
            capture_output=True,
            timeout=timeout,
        )

    # ── KOV-1587: HIR::TypedHole JSON & Agent Reporting ─────────────────────

    def test_typed_holes_check_json_and_agent_format(self) -> None:
        src = self.write(
            "holes.kova",
            "package holes_dx\n"
            "pub fn score(x: i64) -> i64 {\n"
            '    return std.todo("implement scoring")\n'
            "}\n"
            "pub fn label(prefix: String) -> String {\n"
            '    let tag = "v1"\n'
            '    std.todo("build label")\n'
            "}\n"
            "pub fn clean(v: i64) -> i64 { return v + 1 }\n",
        )

        for flag in ("--json", "--format=json"):
            res = self.run_kova("check", flag, str(src))
            self.assertEqual(res.returncode, 0, (flag, res.stdout, res.stderr))
            payload = json.loads(res.stdout)
            self.assertIn("typed_holes", payload)
            self.assertIn("targets", payload)
            target_holes = payload["targets"][0]["typed_holes"]
            self.assertEqual(len(payload["typed_holes"]), 2, payload)
            self.assertEqual(payload["typed_holes"], target_holes, payload)

            by_sym = {h["symbol"]: h for h in target_holes}
            self.assertEqual(set(by_sym.keys()), {"score", "label"})

            score_h = by_sym["score"]
            self.assertEqual(score_h["kind"], "typed_hole_todo")
            self.assertEqual(score_h["expected_type"], "i64")
            self.assertEqual(score_h["message"], "implement scoring")
            self.assertGreater(score_h["line"], 0)
            self.assertGreater(score_h["col"], 0)
            self.assertTrue(score_h["location"].endswith(f":{score_h['line']}:{score_h['col']}"))
            self.assertTrue(any("x: i64" in b for b in score_h["local_bindings"]), score_h)

            label_h = by_sym["label"]
            self.assertEqual(label_h["expected_type"], "String")
            self.assertEqual(label_h["message"], "build label")
            self.assertTrue(any("tag: String" in b for b in label_h["local_bindings"]), label_h)

        agent_res = self.run_kova("check", "--format=agent", str(src))
        self.assertEqual(agent_res.returncode, 0, (agent_res.stdout, agent_res.stderr))
        records, summary = parse_ndjson(agent_res.stdout)
        self.assertEqual(summary["schema"], "kova.agent/1")
        self.assertTrue(summary["ok"])
        self.assertTrue(summary["success"])
        self.assertFalse(summary["clean"])
        self.assertEqual(summary["total_errors"], 0)
        self.assertEqual(summary["warning_count"], 2)
        self.assertTrue(
            all(
                r.get("code") == "E0242"
                and r.get("sev") == "warn"
                and r.get("typed_hole") is True
                and r.get("symbol") in {"score", "label"}
                and r.get("expected_type") in {"i64", "String"}
                for r in records
            ),
            records,
        )

    def test_clean_file_has_no_typed_holes(self) -> None:
        src = self.write("clean.kova", "pub fn ok(x: i64) -> i64 { return x }\n")
        res = self.run_kova("check", "--json", str(src))
        self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
        payload = json.loads(res.stdout)
        self.assertEqual(payload["typed_holes"], [])
        self.assertEqual(payload["targets"][0]["typed_holes"], [])

        agent_res = self.run_kova("check", "--format=agent", str(src))
        self.assertEqual(agent_res.returncode, 0, (agent_res.stdout, agent_res.stderr))
        records, summary = parse_ndjson(agent_res.stdout)
        self.assertEqual(records, [])
        self.assertTrue(summary["clean"])
        self.assertEqual(summary["warning_count"], 0)

    # ── KOV-1589: Entity-Level CAS `kova patch` MVP ─────────────────────────

    def test_patch_happy_path_fn_and_crlf_normalization(self) -> None:
        fn_old = "pub fn add(a: i64, b: i64) -> i64 {\n    return a + b\n}"
        fn_other = "pub fn keep() -> i64 { return 7 }"
        src = self.write("math.kova", f"package math_dx\n{fn_old}\n{fn_other}\n")
        repl = self.write("repl_add.kova", "pub fn add(a: i64, b: i64) -> i64 {\r\n    return a + b + 1\r\n}\r\n", newline="")

        res = self.run_kova(
            "patch", str(src),
            "--symbol", "add",
            "--expected-sha256", sha256_hex(fn_old).upper(),
            "--replacement-file", str(repl),
            "--json",
        )
        self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
        payload = json.loads(res.stdout)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["applied"])
        self.assertFalse(payload["rolled_back"])
        self.assertEqual(payload["status"], "patched")
        self.assertEqual(payload["kind"], "fn")
        self.assertEqual(payload["symbol"], "add")
        self.assertEqual(payload["previous_sha256"], sha256_hex(fn_old))

        raw = src.read_bytes()
        self.assertNotIn(b"\r", raw)
        text = raw.decode("utf-8")
        self.assertIn("return a + b + 1", text)
        self.assertIn(fn_other, text)
        self.assertNotIn("return a + b\n", text)

        chk = self.run_kova("check", str(src))
        self.assertEqual(chk.returncode, 0, (chk.stdout, chk.stderr))

    def test_patch_struct_enum_trait_and_impl_entities(self) -> None:
        s_old = "pub struct Point { x: i64, y: i64 }"
        e_old = "pub enum Axis { X, Y }"
        t_old = "pub trait Norm { fn norm(self) -> i64 }"
        i_old = "impl Point {\n    pub fn sum(self) -> i64 { return self.x + self.y }\n}"
        ti_old = "impl Norm for Point {\n    fn norm(self) -> i64 { return self.x }\n}"
        src = self.write("entities.kova", f"package ent\n{s_old}\n{e_old}\n{t_old}\n{i_old}\n{ti_old}\n")

        cases = [
            ("Point", s_old, "pub struct Point { x: i64, y: i64, z: i64 }", "struct"),
            ("Axis", e_old, "pub enum Axis { X, Y, Z }", "enum"),
            ("Norm", t_old, "pub trait Norm { fn norm(self) -> i64; fn zero(self) -> bool }", "trait"),
            ("impl Point", i_old, "impl Point {\n    pub fn sum(self) -> i64 { return self.x + self.y + self.z }\n}", "impl"),
            ("impl Norm for Point", ti_old, "impl Norm for Point {\n    fn norm(self) -> i64 { return self.x + self.z }\n    fn zero(self) -> bool { return self.x == 0 }\n}", "impl"),
        ]
        for idx, (sym, old, new, expected_kind) in enumerate(cases):
            repl = self.write(f"repl_{idx}.kova", new)
            res = self.run_kova(
                "patch", str(src),
                "--symbol", sym,
                "--expected-sha256", sha256_hex(old),
                "--replacement-file", str(repl),
                "--json",
            )
            self.assertEqual(res.returncode, 0, (sym, res.stdout, res.stderr))
            payload = json.loads(res.stdout)
            self.assertEqual(payload["kind"], expected_kind, payload)
            self.assertEqual(payload["symbol"], sym, payload)
            self.assertTrue(payload["applied"], payload)

        chk = self.run_kova("check", str(src))
        self.assertEqual(chk.returncode, 0, (chk.stdout, chk.stderr))

    def test_patch_stale_hash_rejection_leaves_file_untouched(self) -> None:
        fn_old = "pub fn f() -> i64 { return 1 }"
        orig = f"package stale\n{fn_old}\n"
        src = self.write("stale.kova", orig)
        repl = self.write("repl_stale.kova", "pub fn f() -> i64 { return 2 }")

        res = self.run_kova(
            "patch", str(src),
            "--symbol", "f",
            "--expected-sha256", "0" * 64,
            "--replacement-file", str(repl),
            "--json",
        )
        self.assertEqual(res.returncode, 1, (res.stdout, res.stderr))
        payload = json.loads(res.stdout)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["applied"])
        self.assertEqual(payload["status"], "hash_mismatch")
        self.assertEqual(payload["actual_sha256"], sha256_hex(fn_old))
        self.assertEqual(src.read_text(encoding="utf-8"), orig)

    def test_patch_missing_and_ambiguous_symbol_rejection(self) -> None:
        orig = "pub fn dup() -> i64 { return 1 }\npub fn dup() -> i64 { return 2 }\n"
        src = self.write("ambig.kova", orig)
        repl = self.write("repl_ambig.kova", "pub fn dup() -> i64 { return 3 }")

        missing = self.run_kova(
            "patch", str(src),
            "--symbol", "nonexistent",
            "--expected-sha256", "0" * 64,
            "--replacement-file", str(repl),
            "--json",
        )
        self.assertEqual(missing.returncode, 1, (missing.stdout, missing.stderr))
        self.assertEqual(json.loads(missing.stdout)["status"], "symbol_not_found")
        self.assertEqual(src.read_text(encoding="utf-8"), orig)

        ambig = self.run_kova(
            "patch", str(src),
            "--symbol", "dup",
            "--expected-sha256", "0" * 64,
            "--replacement-file", str(repl),
            "--json",
        )
        self.assertEqual(ambig.returncode, 1, (ambig.stdout, ambig.stderr))
        ambig_payload = json.loads(ambig.stdout)
        self.assertEqual(ambig_payload["status"], "ambiguous_symbol")
        self.assertEqual(len(ambig_payload["matches"]), 2)
        self.assertEqual(src.read_text(encoding="utf-8"), orig)

    def test_patch_dry_run_does_not_modify_file(self) -> None:
        fn_old = "pub fn dry() -> i64 { return 10 }"
        orig = f"package dry_dx\n{fn_old}\n"
        src = self.write("dry.kova", orig)
        repl_ok = self.write("dry_ok.kova", "pub fn dry() -> i64 { return 20 }")

        res = self.run_kova(
            "patch", str(src),
            "--symbol", "dry",
            "--expected-sha256", sha256_hex(fn_old),
            "--replacement-file", str(repl_ok),
            "--dry-run",
            "--json",
        )
        self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
        payload = json.loads(res.stdout)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["dry_run"])
        self.assertFalse(payload["applied"])
        self.assertEqual(payload["status"], "dry_run_ok")
        self.assertEqual(src.read_text(encoding="utf-8"), orig)

        repl_bad = self.write("dry_bad.kova", "pub fn dry( -> i64 {")
        bad_res = self.run_kova(
            "patch", str(src),
            "--symbol", "dry",
            "--expected-sha256", sha256_hex(fn_old),
            "--replacement-file", str(repl_bad),
            "--dry-run",
            "--json",
        )
        self.assertEqual(bad_res.returncode, 1, (bad_res.stdout, bad_res.stderr))
        self.assertEqual(json.loads(bad_res.stdout)["status"], "validation_failed")
        self.assertEqual(src.read_text(encoding="utf-8"), orig)

    def test_patch_prewrite_validation_rejects_broken_replacement(self) -> None:
        fn_old = "pub fn safe() -> i64 { return 42 }"
        orig = f"package rb\n{fn_old}\n"
        src = self.write("rb.kova", orig)
        repl_bad = self.write("rb_bad.kova", "pub fn safe( -> i64 { return }")

        res = self.run_kova(
            "patch", str(src),
            "--symbol", "safe",
            "--expected-sha256", sha256_hex(fn_old),
            "--replacement-file", str(repl_bad),
            "--json",
        )
        self.assertEqual(res.returncode, 1, (res.stdout, res.stderr))
        payload = json.loads(res.stdout)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["applied"])
        # Pre-write validation rejects the candidate before publication.
        self.assertFalse(payload["rolled_back"])
        self.assertEqual(payload["status"], "validation_failed")
        self.assertEqual(src.read_text(encoding="utf-8"), orig)

        # Explicit --no-verify bypasses local syntax validation.
        bypass = self.run_kova(
            "patch", str(src),
            "--symbol", "safe",
            "--expected-sha256", sha256_hex(fn_old),
            "--replacement-file", str(repl_bad),
            "--no-verify",
            "--json",
        )
        self.assertEqual(bypass.returncode, 0, (bypass.stdout, bypass.stderr))
        self.assertTrue(json.loads(bypass.stdout)["applied"])
        self.assertIn("pub fn safe( -> i64", src.read_text(encoding="utf-8"))

    def test_patch_chained_new_sha256_without_trailing_newline_and_crlf_neighbor(self) -> None:
        fn_old = "pub fn last() -> i64 { return 1 }"
        src = self.write("chain.kova", f"package ch\n{fn_old}", newline="")
        repl1 = self.write("chain_r1.kova", "pub fn last() -> i64 { return 2 }\n", newline="")
        repl2 = self.write("chain_r2.kova", "pub fn last() -> i64 { return 3 }\n", newline="")

        p1 = self.run_kova(
            "patch", str(src),
            "--symbol", "last",
            "--expected-sha256", sha256_hex(fn_old),
            "--replacement-file", str(repl1),
            "--json",
        )
        self.assertEqual(p1.returncode, 0, (p1.stdout, p1.stderr))
        j1 = json.loads(p1.stdout)
        self.assertEqual(j1["new_sha256"], sha256_hex("pub fn last() -> i64 { return 2 }"))

        # Chain directly using returned new_sha256 without re-hashing manually.
        p2 = self.run_kova(
            "patch", str(src),
            "--symbol", "last",
            "--expected-sha256", j1["new_sha256"],
            "--replacement-file", str(repl2),
            "--json",
        )
        self.assertEqual(p2.returncode, 0, (p2.stdout, p2.stderr))
        j2 = json.loads(p2.stdout)
        self.assertEqual(j2["previous_sha256"], j1["new_sha256"])
        self.assertEqual(j2["new_sha256"], sha256_hex("pub fn last() -> i64 { return 3 }"))
        self.assertIn("return 3", src.read_text(encoding="utf-8"))

        # CRLF immediately following declaration must not defeat trailing-LF trimming.
        crlf_old = "pub fn first() -> i64 { return 10 }"
        crlf_src = self.write("crlf_chain.kova", f"package ch2\r\n{crlf_old}\r\npub fn second() -> i64 {{ return 20 }}\r\n", newline="")
        crlf_r1 = self.write("crlf_r1.kova", "pub fn first() -> i64 { return 11 }\n", newline="")
        c1 = self.run_kova(
            "patch", str(crlf_src),
            "--symbol", "first",
            "--expected-sha256", sha256_hex(crlf_old),
            "--replacement-file", str(crlf_r1),
            "--json",
        )
        self.assertEqual(c1.returncode, 0, (c1.stdout, c1.stderr))
        jc1 = json.loads(c1.stdout)
        self.assertEqual(jc1["new_sha256"], sha256_hex("pub fn first() -> i64 { return 11 }"))
        self.assertNotIn("return 11 }\n\r\npub fn second", crlf_src.read_bytes().decode("utf-8"))

    def test_patch_chained_rename_with_leading_doc_comment(self) -> None:
        old_fn = "pub fn before_rename() -> i64 { return 5 }"
        src = self.write("rename_chain.kova", f"package ren\n{old_fn}\n")
        renamed_decl = "pub fn after_rename() -> i64 { return 6 }"
        repl1 = self.write("ren_r1.kova", f"/// Renamed helper.\n{renamed_decl}\n")
        repl2 = self.write("ren_r2.kova", "pub fn after_rename() -> i64 { return 7 }\n")

        p1 = self.run_kova(
            "patch", str(src),
            "--symbol", "before_rename",
            "--expected-sha256", sha256_hex(old_fn),
            "--replacement-file", str(repl1),
            "--json",
        )
        self.assertEqual(p1.returncode, 0, (p1.stdout, p1.stderr))
        j1 = json.loads(p1.stdout)
        self.assertEqual(j1["new_sha256"], sha256_hex(renamed_decl))

        p2 = self.run_kova(
            "patch", str(src),
            "--symbol", "after_rename",
            "--expected-sha256", j1["new_sha256"],
            "--replacement-file", str(repl2),
            "--json",
        )
        self.assertEqual(p2.returncode, 0, (p2.stdout, p2.stderr))
        j2 = json.loads(p2.stdout)
        self.assertEqual(j2["previous_sha256"], j1["new_sha256"])
        self.assertEqual(j2["new_sha256"], sha256_hex("pub fn after_rename() -> i64 { return 7 }"))
        self.assertIn("/// Renamed helper.", src.read_text(encoding="utf-8"))
        self.assertIn("return 7", src.read_text(encoding="utf-8"))

    def test_patch_concurrent_different_entities_never_silently_lost(self) -> None:
        fn_a = "pub fn alpha() -> i64 { return 1 }"
        fn_b = "pub fn beta() -> i64 { return 2 }"
        src = self.write("race.kova", f"package race_dx\n{fn_a}\n{fn_b}\n")
        repl_a = self.write("race_a.kova", "pub fn alpha() -> i64 { return 101 }")
        repl_b = self.write("race_b.kova", "pub fn beta() -> i64 { return 202 }")

        pa = subprocess.Popen(
            [str(self.kova), "patch", str(src), "--symbol", "alpha",
             "--expected-sha256", sha256_hex(fn_a), "--replacement-file", str(repl_a), "--json"],
            cwd=self.dir, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        pb = subprocess.Popen(
            [str(self.kova), "patch", str(src), "--symbol", "beta",
             "--expected-sha256", sha256_hex(fn_b), "--replacement-file", str(repl_b), "--json"],
            cwd=self.dir, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        out_a, err_a = pa.communicate(timeout=30)
        out_b, err_b = pb.communicate(timeout=30)
        text = src.read_text(encoding="utf-8")
        # Every patch returning 0 MUST be present in the final file (no silent overwrite).
        self.assertTrue(pa.returncode == 0 or pb.returncode == 0, ((pa.returncode, out_a, err_a), (pb.returncode, out_b, err_b)))
        if pa.returncode == 0:
            self.assertIn("return 101", text, (out_a, out_b, text))
        else:
            self.assertIn(json.loads(out_a)["status"], {"cas_conflict", "hash_mismatch"}, out_a)
        if pb.returncode == 0:
            self.assertIn("return 202", text, (out_a, out_b, text))
        else:
            self.assertIn(json.loads(out_b)["status"], {"cas_conflict", "hash_mismatch"}, out_b)

    def test_typed_holes_enum_ctor_and_unary_operands(self) -> None:
        src = self.write(
            "nested_holes.kova",
            "package nested_dx\n"
            "pub fn maybe_hole() -> Option[i64] {\n"
            '    return Some(std.todo("option payload"))\n'
            "}\n"
            "pub fn neg_hole() -> bool {\n"
            '    return !std.todo("negated hole")\n'
            "}\n",
        )
        res = self.run_kova("check", "--json", str(src))
        self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
        payload = json.loads(res.stdout)
        by_sym = {h["symbol"]: h for h in payload["typed_holes"]}
        self.assertEqual(set(by_sym.keys()), {"maybe_hole", "neg_hole"}, payload)
        self.assertEqual(by_sym["maybe_hole"]["message"], "option payload")
        self.assertEqual(by_sym["neg_hole"]["message"], "negated hole")

        agent_res = self.run_kova("check", "--format=agent", str(src))
        self.assertEqual(agent_res.returncode, 0, (agent_res.stdout, agent_res.stderr))
        records, summary = parse_ndjson(agent_res.stdout)
        self.assertFalse(summary["clean"])
        self.assertEqual(summary["warning_count"], 2, (records, summary))
        self.assertEqual({r.get("symbol") for r in records}, {"maybe_hole", "neg_hole"}, records)

    def test_typed_holes_sibling_file_in_agent_format(self) -> None:
        pkg_dir = self.dir / "multi_pkg"
        pkg_dir.mkdir()
        entry = pkg_dir / "entry.kova"
        sibling = pkg_dir / "sibling.kova"
        entry.write_text("package multi_dx\npub fn main() -> i64 { return helper() }\n", encoding="utf-8")
        sibling.write_text('package multi_dx\npub fn helper() -> i64 { return std.todo("sibling hole") }\n', encoding="utf-8")

        json_res = self.run_kova("check", "--json", str(entry))
        self.assertEqual(json_res.returncode, 0, (json_res.stdout, json_res.stderr))
        payload = json.loads(json_res.stdout)
        self.assertEqual(len(payload["typed_holes"]), 1, payload)
        self.assertEqual(payload["typed_holes"][0]["symbol"], "helper")
        self.assertEqual(payload["typed_holes"][0]["message"], "sibling hole")
        self.assertIn("sibling.kova", payload["typed_holes"][0]["file"])

        agent_res = self.run_kova("check", "--format=agent", str(entry))
        self.assertEqual(agent_res.returncode, 0, (agent_res.stdout, agent_res.stderr))
        records, summary = parse_ndjson(agent_res.stdout)
        self.assertTrue(summary["ok"], summary)
        self.assertFalse(summary["clean"], (records, summary))
        self.assertEqual(summary["warning_count"], 1, (records, summary))
        self.assertEqual(records[0]["code"], "E0242")
        self.assertIs(records[0]["typed_hole"], True)
        self.assertEqual(records[0]["symbol"], "helper")
        self.assertIn("sibling.kova", records[0]["loc"])

    def test_patch_invalid_sha256_usage_error(self) -> None:
        src = self.write("usage.kova", "pub fn u() -> i64 { return 0 }\n")
        repl = self.write("usage_repl.kova", "pub fn u() -> i64 { return 1 }")
        res = self.run_kova(
            "patch", str(src),
            "--symbol", "u",
            "--expected-sha256", "not-a-sha",
            "--replacement-file", str(repl),
            "--json",
        )
        self.assertEqual(res.returncode, 2, (res.stdout, res.stderr))
        self.assertEqual(json.loads(res.stdout)["status"], "invalid_sha256")


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        os.environ["KOVA_BIN"] = sys.argv.pop(1)
    unittest.main()
