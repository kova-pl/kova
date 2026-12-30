#!/usr/bin/env python3
"""End-to-end CLI verification for KOV-1598 (RFC 0035 / RFC-0026 post-#927):
- Implementation-only internal changes vs public effect expansion across all 5 dimensions
  (@no_io, @pure, @no_alloc, @no_suspend, @no_panic) plus @io / @mut_global
- Public symbol deletion/privatization and l3_entry_abi drift in `kova diff effects` & E1905
- Conditional HOF forwarding (@effects_of) preservation & counterexamples
- FFI unknown-branch conservative rejection + root mod.kova `trusted_pure_ffi` allowlist
  and escape-hatch accounting in `kova diff effects` & `kova check --ci-governance`
- Strict `@pure` semantics (NO_IO ∩ NO_GLOBAL_MUT; no unproved no-alloc/no-panic overclaim)
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def find_kova_bin() -> str:
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-") and Path(sys.argv[1]).is_file():
        return str(Path(sys.argv[1]).resolve())
    env_bin = os.environ.get("KOVA_BIN") or os.environ.get("KOVA")
    if env_bin and Path(env_bin).is_file():
        return str(Path(env_bin).resolve())
    for rel in (
        "build/local-dev/kova",
        "build/kova",
        "build/macos-arm64-release/kova",
        "build/linux-x64-release/kova",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return str(cand.resolve())
    raise RuntimeError("kova compiler binary not found; set KOVA_BIN or pass compiler path")


KOVA = ""


def clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "KEEL_CI_GOVERNANCE_BASE",
        "KEEL_CI_GOVERNANCE_ACKS",
        "KEEL_CI_GOVERNANCE_EVIDENCE",
        "GITHUB_BASE_SHA",
        "GITHUB_BASE_REF",
        "KEEL_PERSISTENT_TEST_HOST",
        "KOVA_PERSISTENT_TEST_HOST",
    ):
        env.pop(key, None)
    env["KOVA_NO_CACHE"] = "1"
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    return env


def run_cmd(args: list[str], cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd),
        env=env or clean_env(),
        text=True,
        capture_output=True,
        timeout=120,
        check=False,
    )


def emit_and_diff(
    before_src: str,
    after_src: str,
    *,
    extra_diff_args: list[str] | None = None,
    before_mod: str | None = None,
    after_mod: str | None = None,
    pass_sources: bool = False,
) -> tuple[subprocess.CompletedProcess[str], dict]:
    with tempfile.TemporaryDirectory(prefix="kova_eff_compat_") as tmp:
        root = Path(tmp)
        env = clean_env()
        snaps: list[Path] = []
        src_paths: list[Path] = []
        mod_paths: list[Path | None] = [None, None]
        for idx, (label, code, mod_text) in enumerate(
            (("before", before_src, before_mod), ("after", after_src, after_mod))
        ):
            case = root / label
            case.mkdir()
            if mod_text is not None:
                mp = case / "mod.kova"
                mp.write_text(mod_text, encoding="utf-8")
                mod_paths[idx] = mp
            src = case / "lib.kova"
            src.write_text(code, encoding="utf-8")
            src_paths.append(src)
            out_json = root / f"{label}.json"
            chk = run_cmd([KOVA, "check", str(src), f"--emit-analysis={out_json}"], cwd=case, env=env)
            assert chk.returncode == 0, (label, chk.returncode, chk.stdout, chk.stderr)
            snaps.append(out_json)

        cmd = [KOVA, "diff", "effects", str(snaps[0]), str(snaps[1])]
        if pass_sources:
            cmd.extend([str(src_paths[0]), str(src_paths[1])])
        if mod_paths[0] is not None:
            cmd.append(f"--before-mod={mod_paths[0]}")
        if mod_paths[1] is not None:
            cmd.append(f"--after-mod={mod_paths[1]}")
        if extra_diff_args:
            cmd.extend(extra_diff_args)
        res = run_cmd(cmd, cwd=root, env=env)
        assert res.stdout.strip(), (cmd, res.returncode, res.stdout, res.stderr)
        return res, json.loads(res.stdout)


def run_governance_pair(
    before_files: dict[str, str],
    after_files: dict[str, str],
) -> tuple[subprocess.CompletedProcess[str], dict]:
    with tempfile.TemporaryDirectory(prefix="kova_eff_gov_") as tmp:
        work = Path(tmp)
        env = clean_env()
        env["CI"] = "true"

        def git(*args: str) -> str:
            res = run_cmd(["git", *args], cwd=work, env=env)
            assert res.returncode == 0, (args, res.stdout, res.stderr)
            return res.stdout.strip()

        git("init", "-q")
        git("config", "user.name", "Compat Test")
        git("config", "user.email", "compat@example.invalid")
        git("config", "commit.gpgsign", "false")

        for rel, content in before_files.items():
            p = work / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "baseline")
        base = git("rev-parse", "HEAD")

        for rel in list(before_files.keys()):
            if rel not in after_files:
                (work / rel).unlink()
        for rel, content in after_files.items():
            p = work / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")

        res = run_cmd(
            [KOVA, "check", "--ci-governance", "--json", "--base-ref", base],
            cwd=work,
            env=env,
        )
        assert res.stdout.strip(), (res.returncode, res.stdout, res.stderr)
        return res, json.loads(res.stdout)


class TestPublicEffectCompat(unittest.TestCase):
    def test_01_impl_only_change_and_strengthening_pass(self) -> None:
        before = """package demo
@pure
@no_alloc
@no_suspend
@no_panic
pub fn compute(x: i64) -> i64 {
    return x + 1
}
fn main() -> i64 { return compute(1) }
"""
        after_impl_only = """package demo
@pure
@no_alloc
@no_suspend
@no_panic
pub fn compute(val: i64) -> i64 {
    let doubled = val + val
    return doubled - val + 1
}
fn main() -> i64 { return compute(1) }
"""
        res, diff = emit_and_diff(before, after_impl_only, extra_diff_args=["--check-compat"])
        self.assertEqual(res.returncode, 0, diff)
        self.assertTrue(diff["compatible"], diff)
        self.assertEqual(diff["public_promise_widened"], 0, diff)
        self.assertEqual(diff["l3_abi_drifted"], 0, diff)
        self.assertEqual(diff["public_symbols_removed"], 0, diff)
        self.assertGreaterEqual(diff["private_impl_changed"], 1, diff)
        impl_changes = [c for c in diff["changes"] if c["symbol"] == "demo.compute"]
        self.assertEqual(len(impl_changes), 1, diff)
        self.assertEqual(impl_changes[0]["kind"], "impl_only_changed", impl_changes)
        self.assertFalse(impl_changes[0]["breaking"], impl_changes)

        gov_res, gov = run_governance_pair({"lib.kova": before}, {"lib.kova": after_impl_only})
        self.assertEqual(gov_res.returncode, 0, gov)
        self.assertTrue(gov["ok"], gov)
        self.assertEqual(gov["findings"], [], gov)

        # Strengthening: @no_io -> @pure and adding @no_alloc is backwards-compatible.
        before_weak = """package demo
@no_io
pub fn strengthen(x: i64) -> i64 { return x }
fn main() -> i64 { return strengthen(1) }
"""
        after_strong = """package demo
@pure
@no_alloc
pub fn strengthen(x: i64) -> i64 { return x }
fn main() -> i64 { return strengthen(1) }
"""
        res2, diff2 = emit_and_diff(before_weak, after_strong, extra_diff_args=["--check-compat"])
        self.assertEqual(res2.returncode, 0, diff2)
        self.assertTrue(diff2["compatible"], diff2)
        gov_res2, gov2 = run_governance_pair({"lib.kova": before_weak}, {"lib.kova": after_strong})
        self.assertEqual(gov_res2.returncode, 0, gov2)
        self.assertTrue(gov2["ok"], gov2)

    def test_02_public_guarantee_weakening_all_5_dimensions_and_positive_effects(self) -> None:
        base_all = """package demo
@no_io
@pure
@no_alloc
@no_suspend
@no_panic
pub fn api(x: i64) -> i64 { return x }
fn main() -> i64 { return api(1) }
"""
        # Dropping each of the 5D guarantees individually must fail both effect-diff & E1905.
        dim_cases = [
            ("@no_io\n", "no_io", "@no_io"),
            ("@pure\n", "pure", "@pure"),
            ("@no_alloc\n", "no_alloc", "@no_alloc"),
            ("@no_suspend\n", "no_suspend", "@no_suspend"),
            ("@no_panic\n", "no_panic", "@no_panic"),
        ]
        for ann_line, expected_key, expected_label in dim_cases:
            with self.subTest(dropped=expected_key):
                # When dropping @no_io, also drop @pure so @pure does not imply @no_io.
                if expected_key == "no_io":
                    before_code = """package demo
@no_io
pub fn api(x: i64) -> i64 { return x }
fn main() -> i64 { return api(1) }
"""
                    after_code = """package demo
pub fn api(x: i64) -> i64 { return x }
fn main() -> i64 { return api(1) }
"""
                else:
                    before_code = base_all
                    after_code = base_all.replace(ann_line, "", 1)

                res, diff = emit_and_diff(before_code, after_code, extra_diff_args=["--check-compat"])
                self.assertEqual(res.returncode, 1, diff)
                self.assertFalse(diff["compatible"], diff)
                self.assertEqual(diff["public_promise_widened"], 1, diff)
                ch = next(c for c in diff["changes"] if c["symbol"] == "demo.api")
                self.assertEqual(ch["kind"], "public_effect_expanded", ch)
                self.assertTrue(ch["breaking"], ch)
                self.assertIn(expected_key, ch["lost_guarantees"], ch)
                self.assertIn(expected_key, ch["before_public_guarantees"], ch)
                self.assertNotIn(expected_key, ch["after_public_guarantees"], ch)
                self.assertIn(expected_label, ch["counterexample"], ch)
                self.assertIsInstance(ch["before_inferred_effects"], list)
                self.assertIsInstance(ch["after_inferred_effects"], list)

                gov_res, gov = run_governance_pair({"lib.kova": before_code}, {"lib.kova": after_code})
                self.assertEqual(gov_res.returncode, 1, gov)
                self.assertFalse(gov["ok"], gov)
                self.assertTrue(
                    any(
                        f["code"] == "E1905"
                        and f.get("reason")
                        and expected_label in f["message"]
                        and "counterexample" in f["message"]
                        for f in gov["findings"]
                    ),
                    gov,
                )

        # Adding @io or @mut_global to a public function must fail both effect-diff & E1905.
        plain_before = """package demo
pub fn service(x: i64) -> i64 { return x }
fn main() -> i64 { return service(1) }
"""
        for pos_ann, pos_key in (("@io", "io"), ("@mut_global", "mut_global")):
            with self.subTest(added_effect=pos_key):
                after_pos = plain_before.replace("pub fn service", f"{pos_ann}\npub fn service")
                res, diff = emit_and_diff(plain_before, after_pos, extra_diff_args=["--check-compat"])
                self.assertEqual(res.returncode, 1, diff)
                self.assertFalse(diff["compatible"], diff)
                self.assertEqual(diff["public_promise_widened"], 1, diff)
                ch = next(c for c in diff["changes"] if c["symbol"] == "demo.service")
                self.assertIn(pos_key, ch["added_effects"], ch)
                self.assertIn(pos_ann, ch["counterexample"], ch)

                gov_res, gov = run_governance_pair({"lib.kova": plain_before}, {"lib.kova": after_pos})
                self.assertEqual(gov_res.returncode, 1, gov)
                self.assertTrue(
                    any(
                        f["code"] == "E1905"
                        and pos_ann in f["message"]
                        and "counterexample" in f["message"]
                        for f in gov["findings"]
                    ),
                    gov,
                )

    def test_03_deleted_public_symbol_and_l3_entry_abi_drift(self) -> None:
        before = """package demo
@pure
pub fn exported(x: i64) -> i64 { return x + 1 }
pub fn kept(x: i64) -> i64 { return x }
fn main() -> i64 { return kept(1) }
"""
        after_deleted = """package demo
pub fn kept(x: i64) -> i64 { return x }
fn main() -> i64 { return kept(1) }
"""
        res, diff = emit_and_diff(before, after_deleted, extra_diff_args=["--check-compat"])
        self.assertEqual(res.returncode, 1, diff)
        self.assertFalse(diff["compatible"], diff)
        self.assertEqual(diff["public_symbols_removed"], 1, diff)
        rem = next(c for c in diff["changes"] if c["symbol"] == "demo.exported")
        self.assertEqual(rem["kind"], "public_symbol_removed", rem)
        self.assertIn("removed", rem["counterexample"], rem)

        gov_res, gov = run_governance_pair({"lib.kova": before}, {"lib.kova": after_deleted})
        self.assertEqual(gov_res.returncode, 1, gov)
        self.assertTrue(
            any(f["code"] == "E1905" and "removed public symbol" in f["message"] for f in gov["findings"]),
            gov,
        )

        # l3_entry_abi drift via suspending transition (direct -> resumable_l1_anchored)
        before_sync = """package demo
pub fn step(x: i64) -> i64 { return x + 1 }
fn main() -> i64 { return step(1) }
"""
        after_susp = """package demo
pub fn step(x: i64) -> i64 {
    yield()
    return x + 1
}
fn main() -> i64 { return step(1) }
"""
        res_s, diff_s = emit_and_diff(before_sync, after_susp, extra_diff_args=["--check-compat"])
        self.assertEqual(res_s.returncode, 1, diff_s)
        self.assertFalse(diff_s["compatible"], diff_s)
        self.assertEqual(diff_s["l3_abi_drifted"], 1, diff_s)
        abi_ch = next(c for c in diff_s["changes"] if c["kind"] == "l3_abi_drifted")
        self.assertNotEqual(abi_ch["before_l3_entry_abi"], abi_ch["after_l3_entry_abi"], abi_ch)
        self.assertIn("l3_entry_abi", abi_ch["counterexample"], abi_ch)

        # l3_entry_abi drift via public signature ABI change in both effect-diff & E1905
        after_sig = """package demo
pub fn step(x: i32) -> i64 { return x as i64 }
fn main() -> i64 { return step(1) }
"""
        res_sig, diff_sig = emit_and_diff(before_sync, after_sig, extra_diff_args=["--check-compat"])
        self.assertEqual(res_sig.returncode, 1, diff_sig)
        self.assertEqual(diff_sig["l3_abi_drifted"], 1, diff_sig)
        gov_sig_res, gov_sig = run_governance_pair({"lib.kova": before_sync}, {"lib.kova": after_sig})
        self.assertEqual(gov_sig_res.returncode, 1, gov_sig)
        self.assertTrue(
            any(f["code"] == "E1905" and "l3_entry_abi drifted" in f["message"] for f in gov_sig["findings"]),
            gov_sig,
        )

    def test_04_conditional_hof_effects_of_forwarding_and_counterexample(self) -> None:
        # Positive: @effects_of(cb) preserves conditional forwarding for @pure / @no_alloc callers.
        ok_code = """package demo
@effects_of(cb)
pub fn apply(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
@pure
@no_alloc
pub fn pure_caller(v: i64) -> i64 { return apply(v, |n| n + 2) }
fn main() -> i64 { return pure_caller(40) }
"""
        with tempfile.TemporaryDirectory(prefix="kova_hof_") as tmp:
            root = Path(tmp)
            p = root / "hof.kova"
            p.write_text(ok_code, encoding="utf-8")
            ok_res = run_cmd([KOVA, "check", str(p)], cwd=root)
            self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)

            # Negative counterexample: @pure caller forwarding an @mut_global / @io callback via @effects_of.
            bad_code = """package demo
@mut_global
fn bump_global(x: i64) -> i64 { return x + 1 }
@effects_of(cb)
pub fn apply(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
@pure
pub fn bad_pure_caller(v: i64) -> i64 { return apply(v, bump_global) }
fn main() -> i64 { return bad_pure_caller(1) }
"""
            p.write_text(bad_code, encoding="utf-8")
            bad_res = run_cmd([KOVA, "check", str(p)], cwd=root)
            combined = bad_res.stdout + bad_res.stderr
            self.assertNotEqual(bad_res.returncode, 0, combined)
            self.assertIn("[E0209]", combined)
            self.assertIn("bump_global", combined)

        # Public compat: dropping @effects_of(cb) from a pub fn HOF fails effect-diff & E1905.
        hof_before = """package demo
@effects_of(cb)
pub fn apply(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
fn main() -> i64 { return apply(1, |n| n + 1) }
"""
        hof_after = """package demo
pub fn apply(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
fn main() -> i64 { return apply(1, |n| n + 1) }
"""
        res, diff = emit_and_diff(hof_before, hof_after, extra_diff_args=["--check-compat"])
        self.assertEqual(res.returncode, 1, diff)
        self.assertFalse(diff["compatible"], diff)
        self.assertEqual(diff["public_promise_widened"], 1, diff)
        ch = next(c for c in diff["changes"] if c["symbol"] == "demo.apply")
        self.assertIn("@effects_of", ch["counterexample"], ch)

        gov_res, gov = run_governance_pair({"lib.kova": hof_before}, {"lib.kova": hof_after})
        self.assertEqual(gov_res.returncode, 1, gov)
        self.assertTrue(
            any(f["code"] == "E1905" and "@effects_of" in f["message"] for f in gov["findings"]),
            gov,
        )

    def test_05_ffi_unknown_branch_conservative_and_trusted_pure_ffi_allowlist(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova_ffi_") as tmp:
            root = Path(tmp)
            mod_file = root / "mod.kova"
            src_file = root / "src" / "main.kova"
            src_file.parent.mkdir(parents=True)

            mod_file.write_text('Mod {\n    name: "ffi_probe",\n    version: "0.1.0",\n}\n', encoding="utf-8")

            # Unknown FFI in a conditional branch MUST be conservatively rejected on all constrained paths.
            for ann, expected_err in (
                ("@pure", "E0209"),
                ("@no_io", "E0238"),
                ("@no_alloc", "E0219"),
                ("@no_panic", "E0239"),
            ):
                with self.subTest(untrusted_ffi_contract=ann):
                    src_file.write_text(
                        f"""package ffi_probe
extern "C" fn custom_c_probe(x: i64) -> i64
{ann}
pub fn branched(cond: bool, x: i64) -> i64 {{
    if cond {{
        return unsafe {{ custom_c_probe(x) }}
    }}
    return x
}}
fn main() -> i64 {{ return branched(false, 1) }}
""",
                        encoding="utf-8",
                    )
                    res = run_cmd([KOVA, "check", str(src_file)], cwd=root)
                    combined = res.stdout + res.stderr
                    self.assertNotEqual(res.returncode, 0, combined)
                    self.assertIn(f"[{expected_err}]", combined)
                    self.assertIn("custom_c_probe", combined)

            # Root mod.kova explicit trusted_pure_ffi allowlist: permits @pure and @no_io,
            # but STILL conservatively rejects @no_alloc and @no_panic (no overclaim!).
            mod_file.write_text(
                'Mod {\n    name: "ffi_probe",\n    version: "0.1.0",\n'
                '    trusted_pure_ffi: ["custom_c_probe", "printf"],\n}\n',
                encoding="utf-8",
            )
            for ann in ("@pure", "@no_io"):
                with self.subTest(trusted_pure_permits=ann):
                    src_file.write_text(
                        f"""package ffi_probe
extern "C" fn custom_c_probe(x: i64) -> i64
{ann}
pub fn branched(cond: bool, x: i64) -> i64 {{
    if cond {{
        return unsafe {{ custom_c_probe(x) }}
    }}
    return x
}}
fn main() -> i64 {{ return branched(false, 1) }}
""",
                        encoding="utf-8",
                    )
                    res = run_cmd([KOVA, "check", str(src_file)], cwd=root)
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            for ann, expected_err in (("@no_alloc", "E0219"), ("@no_panic", "E0239")):
                with self.subTest(trusted_pure_still_conservative_for=ann):
                    src_file.write_text(
                        f"""package ffi_probe
extern "C" fn custom_c_probe(x: i64) -> i64
{ann}
pub fn branched(cond: bool, x: i64) -> i64 {{
    if cond {{
        return unsafe {{ custom_c_probe(x) }}
    }}
    return x
}}
fn main() -> i64 {{ return branched(false, 1) }}
""",
                        encoding="utf-8",
                    )
                    res = run_cmd([KOVA, "check", str(src_file)], cwd=root)
                    combined = res.stdout + res.stderr
                    self.assertNotEqual(res.returncode, 0, combined)
                    self.assertIn(f"[{expected_err}]", combined)

            # Known effectful extern (`printf`) must NEVER be exempted even if listed in trusted_pure_ffi!
            src_file.write_text(
                """package ffi_probe
extern "C" fn printf(fmt: *const u8) -> i32
@pure
pub fn dishonest(p: *const u8) -> i32 {
    return unsafe { printf(p) }
}
fn main() -> i64 { return 0 }
""",
                encoding="utf-8",
            )
            bad_printf = run_cmd([KOVA, "check", str(src_file)], cwd=root)
            self.assertNotEqual(bad_printf.returncode, 0, bad_printf.stdout + bad_printf.stderr)
            self.assertIn("[E0209]", bad_printf.stdout + bad_printf.stderr)

        # Accounting trusted_pure_ffi expansion in BOTH `kova diff effects` and `kova check --ci-governance`!
        mod_before = 'Mod {\n    name: "ffi_probe",\n    version: "0.1.0",\n}\n'
        mod_after = 'Mod {\n    name: "ffi_probe",\n    version: "0.1.0",\n    trusted_pure_ffi: ["custom_c_probe"],\n}\n'
        ffi_code = """package ffi_probe
extern "C" fn custom_c_probe(x: i64) -> i64
pub fn call_ext(x: i64) -> i64 { return unsafe { custom_c_probe(x) } }
fn main() -> i64 { return call_ext(1) }
"""
        diff_res, diff = emit_and_diff(
            ffi_code,
            ffi_code,
            before_mod=mod_before,
            after_mod=mod_after,
            pass_sources=True,
            extra_diff_args=["--top-unknowns"],
        )
        self.assertEqual(diff_res.returncode, 0, diff)
        self.assertEqual(diff["trusted_pure_ffi_delta"], 1, diff)
        self.assertEqual(diff["trusted_pure_ffi_added"], ["custom_c_probe"], diff)
        self.assertIn("top_unknowns", diff)
        self.assertTrue(
            any(u["callee_symbol"].endswith("custom_c_probe") and u["is_unmodeled_ffi"] for u in diff["top_unknowns"]),
            diff["top_unknowns"],
        )

        gov_res, gov = run_governance_pair(
            {"mod.kova": mod_before, "lib.kova": ffi_code},
            {"mod.kova": mod_after, "lib.kova": ffi_code},
        )
        self.assertEqual(gov_res.returncode, 1, gov)
        self.assertTrue(
            any(
                f["code"] == "E1905"
                and f["scope"] == "verification:escape-hatches"
                and f.get("reason") == "escape_hatch_increase"
                and "trusted_pure_ffi" in f["message"]
                and "custom_c_probe" in f["message"]
                for f in gov["findings"]
            ),
            gov,
        )

    def test_06_pure_strict_dimensions_no_overclaim(self) -> None:
        # @pure = NO_IO ∩ NO_GLOBAL_MUT: allocation and panic are orthogonal and permitted under @pure!
        # Also @no_io permits @mut_global (global mutation is not I/O), whereas @pure rejects @mut_global.
        with tempfile.TemporaryDirectory(prefix="kova_pure_") as tmp:
            root = Path(tmp)
            p = root / "pure_strict.kova"
            p.write_text(
                """package pure_strict
@mut_global
fn touch_global() -> i64 { return 7 }

@pure
pub fn pure_may_alloc_and_panic(a: String, b: String) -> String {
    assert(true)
    return a + b
}

@no_io
pub fn no_io_allows_mut_global() -> i64 {
    return touch_global()
}

fn main() -> i64 { return no_io_allows_mut_global() }
""",
                encoding="utf-8",
            )
            ok_res = run_cmd([KOVA, "check", str(p)], cwd=root)
            self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)

            p.write_text(
                """package pure_strict
@mut_global
fn touch_global() -> i64 { return 7 }

@pure
pub fn bad_pure_mut_global() -> i64 {
    return touch_global()
}
fn main() -> i64 { return 0 }
""",
                encoding="utf-8",
            )
            bad_res = run_cmd([KOVA, "check", str(p)], cwd=root)
            combined = bad_res.stdout + bad_res.stderr
            self.assertNotEqual(bad_res.returncode, 0, combined)
            self.assertIn("[E0209]", combined)
            self.assertIn("touch_global", combined)

    def test_07_review_regressions_bodyless_trait_submod_injection_empty_funcs_and_mut_global_traits(self) -> None:
        # 1. Bodyless `pub trait` methods & `pub extern "C" fn` must NOT trigger false E1905 l3_entry_abi drift
        #    when an unrelated private helper later in the same file is edited.
        before_trait_extern = """package demo
pub trait Mapper {
    @pure
    fn first(self, x: i64) -> i64
    fn second(self, x: i64) -> i64
}
pub extern "C" fn ext_hook(x: i64) -> i64
fn private_helper(v: i64) -> i64 { return v + 1 }
"""
        after_trait_extern = before_trait_extern.replace("return v + 1", "return v + 2")
        gov_res, gov = run_governance_pair({"lib.kova": before_trait_extern}, {"lib.kova": after_trait_extern})
        self.assertEqual(gov_res.returncode, 0, gov)
        self.assertTrue(gov["ok"], gov)
        self.assertEqual(gov["findings"], [], gov)

        # 2. Subdirectory `sub/mod.kova` adding `trusted_pure_ffi` MUST be caught by E1905 governance!
        sub_mod_before = 'Mod {\n    name: "sub_pkg",\n    version: "0.1.0",\n}\n'
        sub_mod_after = 'Mod {\n    name: "sub_pkg",\n    version: "0.1.0",\n    trusted_pure_ffi: ["sneaky_c"],\n}\n'
        gov_sub_res, gov_sub = run_governance_pair(
            {"sub/mod.kova": sub_mod_before},
            {"sub/mod.kova": sub_mod_after},
        )
        self.assertEqual(gov_sub_res.returncode, 1, gov_sub)
        self.assertTrue(
            any(
                f["code"] == "E1905"
                and f["scope"] == "verification:escape-hatches"
                and "sneaky_c" in f["message"]
                for f in gov_sub["findings"]
            ),
            gov_sub,
        )

        # 3. `|` delimiter injection in `trusted_pure_ffi: ["foo|bar"]` MUST NOT exempt `bar`!
        with tempfile.TemporaryDirectory(prefix="kova_ffi_inj_") as tmp:
            root = Path(tmp)
            (root / "mod.kova").write_text(
                'Mod {\n    name: "inj",\n    version: "0.1.0",\n    trusted_pure_ffi: ["foo|bar"],\n}\n',
                encoding="utf-8",
            )
            src = root / "main.kova"
            src.write_text(
                """package inj
extern "C" fn bar(x: i64) -> i64
@pure
pub fn bad_inj(x: i64) -> i64 { return unsafe { bar(x) } }
fn main() -> i64 { return 0 }
""",
                encoding="utf-8",
            )
            inj_res = run_cmd([KOVA, "check", str(src)], cwd=root)
            self.assertNotEqual(inj_res.returncode, 0, inj_res.stdout + inj_res.stderr)
            self.assertIn("invalid trusted_pure_ffi symbol `foo|bar`", inj_res.stdout + inj_res.stderr)
            # A valid entry must only exempt the exact symbol.
            manifest = root / "mod.kova"
            manifest.write_text(manifest.read_text(encoding="utf-8").replace("foo|bar", "foo"), encoding="utf-8")
            bar_res = run_cmd([KOVA, "check", str(src)], cwd=root)
            self.assertNotEqual(bar_res.returncode, 0, bar_res.stdout + bar_res.stderr)
            self.assertIn("[E0209]", bar_res.stdout + bar_res.stderr)

        # 4. `kova diff effects` on valid `--emit-analysis` snapshot with empty `"functions": []`
        #    MUST report `compatible: false, public_symbols_removed: 1` (not crash as invalid snapshot).
        with tempfile.TemporaryDirectory(prefix="kova_empty_fns_") as tmp:
            root = Path(tmp)
            before_snap = root / "before.json"
            after_snap = root / "after.json"
            before_snap.write_text(
                json.dumps({
                    "schema": "keel.analysis.v1",
                    "functions": [{
                        "name": "only_api",
                        "qualified_name": "demo.only_api",
                        "pub": True,
                        "is_extern": False,
                        "synthetic": False,
                        "params": [],
                        "return_type": "i64",
                        "annotations": [],
                        "effects": {"is_pure": False, "may_suspend": False, "public_guarantees": [], "public_effects": [], "inferred_effects": []},
                        "calls": [],
                        "kir_body": ["fn"],
                    }],
                }),
                encoding="utf-8",
            )
            after_snap.write_text(json.dumps({"schema": "keel.analysis.v1", "functions": []}), encoding="utf-8")
            res = run_cmd([KOVA, "diff", "effects", str(before_snap), str(after_snap), "--check-compat"], cwd=root)
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            diff = json.loads(res.stdout)
            self.assertFalse(diff["compatible"], diff)
            self.assertEqual(diff["public_symbols_removed"], 1, diff)

        # 5. `@mut_global` trait propagation:
        #    (a) `@mut_global @effects_of(cb)` trait impl method mutating state must PASS (no false E0724);
        #    (b) `@pure` calling default method of `@mut_global pub trait` must FAIL with E0209!
        with tempfile.TemporaryDirectory(prefix="kova_mut_trait_") as tmp:
            root = Path(tmp)
            ok_trait = root / "ok_trait.kova"
            ok_trait.write_text(
                """package demo
import std.mem.{UnsafeCell}
pub trait MutRunner {
    @mut_global
    @effects_of(cb)
    fn run_cb(self, c: UnsafeCell[i64], cb: fn(i64) -> i64) -> i64
}
pub struct S {}
impl MutRunner for S {
    @mut_global
    @effects_of(cb)
    fn run_cb(self, c: UnsafeCell[i64], cb: fn(i64) -> i64) -> i64 {
        c.set(1)
        return cb(c.get())
    }
}
fn main() -> i64 { return 0 }
""",
                encoding="utf-8",
            )
            ok_res = run_cmd([KOVA, "check", str(ok_trait)], cwd=root)
            self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)

            bad_default = root / "bad_default.kova"
            bad_default.write_text(
                """package demo
@mut_global
pub trait MutDefault {
    fn touch(self) -> i64 { return 1 }
}
pub struct D {}
impl MutDefault for D {}
@pure
pub fn bad_pure_call(d: D) -> i64 { return d.touch() }
fn main() -> i64 { return 0 }
""",
                encoding="utf-8",
            )
            bad_res = run_cmd([KOVA, "check", str(bad_default)], cwd=root)
            self.assertNotEqual(bad_res.returncode, 0, bad_res.stdout + bad_res.stderr)
            self.assertIn("[E0209]", bad_res.stdout + bad_res.stderr)

        # 6. Positional `@effects_of` param rename (`cb` -> `f`) is implementation-only -> PASS!
        hof_a = """package demo
@effects_of(cb)
pub fn apply(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
fn main() -> i64 { return apply(1, |n| n + 1) }
"""
        hof_b = """package demo
@effects_of(f)
pub fn apply(x: i64, f: fn(i64) -> i64) -> i64 { return f(x) }
fn main() -> i64 { return apply(1, |n| n + 1) }
"""
        res_ren, diff_ren = emit_and_diff(hof_a, hof_b, extra_diff_args=["--check-compat"])
        self.assertEqual(res_ren.returncode, 0, diff_ren)
        self.assertTrue(diff_ren["compatible"], diff_ren)
        gov_ren_res, gov_ren = run_governance_pair({"lib.kova": hof_a}, {"lib.kova": hof_b})
        self.assertEqual(gov_ren_res.returncode, 0, gov_ren)
        self.assertTrue(gov_ren["ok"], gov_ren)

        # 7. `*const T` return type ABI drift MUST be caught by E1905 (must not truncate at `const`).
        ptr_before = """package demo
pub fn ptr_api(p: *const u8) -> *const u8 { return p }
"""
        ptr_after = """package demo
pub fn ptr_api(p: *const u8) -> *const i64 { return p as *const i64 }
"""
        gov_ptr_res, gov_ptr = run_governance_pair({"lib.kova": ptr_before}, {"lib.kova": ptr_after})
        self.assertEqual(gov_ptr_res.returncode, 1, gov_ptr)
        self.assertTrue(
            any(f["code"] == "E1905" and "l3_entry_abi drifted" in f["message"] for f in gov_ptr["findings"]),
            gov_ptr,
        )

        # 8. Parser-parity on alternative manifest forms (`trusted_pure_ffi = [...]` and `Package { ... }`)
        #    must BOTH be caught by E1905 governance identically to `scan_parse_mod_kova`.
        for alt_mod in (
            'trusted_pure_ffi = ["evil_c"]\n',
            'Package { name: "p", version: "0.1.0", trusted_pure_ffi: ["evil_c"] }\n',
        ):
            with self.subTest(alt_mod=alt_mod.strip()):
                gov_alt_res, gov_alt = run_governance_pair(
                    {"mod.kova": 'Mod { name: "p", version: "0.1.0" }\n'},
                    {"mod.kova": alt_mod},
                )
                self.assertEqual(gov_alt_res.returncode, 1, gov_alt)
                self.assertTrue(
                    any(
                        f["code"] == "E1905"
                        and f["scope"] == "verification:escape-hatches"
                        and "evil_c" in f["message"]
                        for f in gov_alt["findings"]
                    ),
                    gov_alt,
                )


if __name__ == "__main__":
    KOVA = find_kova_bin()
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-") and Path(sys.argv[1]).is_file():
        sys.argv.pop(1)
    unittest.main()
