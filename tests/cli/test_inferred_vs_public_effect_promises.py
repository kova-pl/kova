#!/usr/bin/env python3
"""KOV-2017 executable regression suite.

This suite separates implementation facts, public promises, and unknown facts
across four boundaries: same package, independent consumer package, dynamic
dispatch (`dyn`), and FFI. It also checks the R22 handoff invariant that
transaction, lock-order, and UI policy framework rules add no effect bits.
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
FIXTURES = ROOT / "tests" / "effect_promise_fixtures"
GOLDEN = FIXTURES / "expected_summary.json"
EXE_SUFFIX = ".exe" if os.name == "nt" else ""


def find_kova_bin() -> str:
    if (
        len(sys.argv) > 1
        and not sys.argv[1].startswith("-")
        and not sys.argv[1].endswith(".py")
        and Path(sys.argv[1]).is_file()
    ):
        return str(Path(sys.argv[1]).resolve())
    env_bin = os.environ.get("KOVA_BIN") or os.environ.get("KOVA")
    if env_bin and Path(env_bin).is_file():
        return str(Path(env_bin).resolve())
    for rel in (
        "build/local-dev/kova",
        "build/local-dev/stage1-bin/kova",
        "build/kova",
        "build/windows-x64-release/kova",
        "build/linux-x64-release/kova",
        "build/macos-arm64-release/kova",
    ):
        candidate = ROOT / (rel + EXE_SUFFIX)
        if candidate.is_file():
            return str(candidate.resolve())
    return r"C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe"


KOVA = find_kova_bin()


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
    env["KOVA_FRONTEND_CACHE"] = "0"
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["PYTHONUTF8"] = "1"
    return env


def run_cmd(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd),
        env=clean_env(),
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=180,
        check=False,
    )


def run_kova(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return run_cmd([KOVA, *args], cwd)


def write_tree(src: Path, dst: Path) -> None:
    for path in src.rglob("*"):
        if not path.is_file():
            continue
        out = dst / path.relative_to(src)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")


def emit_analysis(root: Path, src: Path, label: str) -> tuple[Path, dict]:
    out = root / f"{label}.analysis.json"
    result = run_kova(["check", str(src), f"--emit-analysis={out}"], root)
    assert result.returncode == 0, (label, result.returncode, result.stdout, result.stderr)
    assert out.is_file(), (label, out, result.stdout, result.stderr)
    return out, json.loads(out.read_text(encoding="utf-8"))


def diff_pair(root: Path, before: Path, after: Path, *extra: str):
    result = run_kova(["diff", "effects", str(before), str(after), *extra], root)
    assert result.stdout.strip(), (result.returncode, result.stdout, result.stderr)
    return result, json.loads(result.stdout)


def functions(snapshot: dict) -> dict[str, dict]:
    return {fn["qualified_name"]: fn for fn in snapshot.get("functions", [])}


def buckets(fn: dict) -> dict[str, list[str]]:
    effects = fn["effects"]
    inferred = effects.get("inferred_effects", [])
    # `may_alloc` is a concrete inferred implementation fact for an
    # unannotated function; it is only an unknown when the function is already
    # conservative across the other dimensions (dyn/FFI) or explicitly
    # unconstrained. Keep the classification stable and visible to reviewers.
    unknown = [
        item
        for item in inferred
        if item in ("may_io", "impure", "may_panic")
    ]
    return {
        "implementation_facts": sorted(inferred),
        "public_promises": sorted(
            effects.get("public_guarantees", []) + effects.get("public_effects", [])
        ),
        "unknown": sorted(unknown),
    }


def change_for(diff: dict, symbol: str) -> dict:
    matches = [change for change in diff.get("changes", []) if change["symbol"] == symbol]
    assert matches, (symbol, diff)
    return matches[0]


def change_summary(diff: dict) -> list[dict]:
    rows = []
    for change in diff.get("changes", []):
        rows.append({
            "symbol": change["symbol"],
            "kind": change["kind"],
            "breaking": change["breaking"],
            "implementation_facts": {
                "before": change.get("before_inferred_effects", []),
                "after": change.get("after_inferred_effects", []),
            },
            "public_promises": {
                "before": change.get("before_public_guarantees", [])
                + change.get("before_public_effects", []),
                "after": change.get("after_public_guarantees", [])
                + change.get("after_public_effects", []),
            },
            "unknown": {
                "before": [
                    item
                    for item in change.get("before_inferred_effects", [])
                    if item in ("may_io", "impure", "may_panic")
                ],
                "after": [
                    item
                    for item in change.get("after_inferred_effects", [])
                    if item in ("may_io", "impure", "may_panic")
                ],
            },
        })
    return rows


def assert_unchanged_public_promises(diff: dict, symbol: str) -> dict:
    change = change_for(diff, symbol)
    assert change["before_public_guarantees"] == change["after_public_guarantees"], change
    assert change["before_public_effects"] == change["after_public_effects"], change
    assert change["kind"] == "impl_only_changed", change
    assert not change["breaking"], change
    return change


def generate_summary() -> dict:
    boundaries: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="kova_kov2017_golden_") as tmp:
        root = Path(tmp)
        for name, entry in (
            ("same_pkg", "provider.kova"),
            ("independent_consumer", "consumer.kova"),
            ("dynamic_dispatch", "dispatch.kova"),
            ("ffi", "ffi.kova"),
        ):
            before_dir = root / name / "before"
            after_dir = root / name / "after"
            write_tree(FIXTURES / name / "before", before_dir)
            write_tree(FIXTURES / name / "after", after_dir)
            before_path, before_snapshot = emit_analysis(
                before_dir, before_dir / entry, f"{name}-before"
            )
            after_path, after_snapshot = emit_analysis(
                after_dir, after_dir / entry, f"{name}-after"
            )
            extra = ["--check-compat"]
            if name == "ffi":
                extra += [
                    "--before-mod=" + str(before_dir / "mod.kova"),
                    "--after-mod=" + str(after_dir / "mod.kova"),
                    "--top-unknowns",
                ]
            result, diff = diff_pair(root, before_path, after_path, *extra)
            boundaries.append({
                "boundary": name,
                "entry": entry,
                "compatible": diff["compatible"],
                "public_promise_widened": diff["public_promise_widened"],
                "private_impl_changed": diff["private_impl_changed"],
                "l3_abi_drifted": diff["l3_abi_drifted"],
                "exit_code": result.returncode,
                "changes": change_summary(diff),
            })
        weak_before_dir = root / "explicit_weakening" / "before"
        weak_after_dir = root / "explicit_weakening" / "after"
        weak_before_dir.mkdir(parents=True)
        weak_after_dir.mkdir(parents=True)
        (weak_before_dir / "lib.kova").write_text(
            (FIXTURES / "same_pkg" / "weakened.kova.before").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (weak_after_dir / "lib.kova").write_text(
            (FIXTURES / "same_pkg" / "weakened.kova.after").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        wb, _ = emit_analysis(weak_before_dir, weak_before_dir / "lib.kova", "weak-before")
        wa, _ = emit_analysis(weak_after_dir, weak_after_dir / "lib.kova", "weak-after")
        result, diff = diff_pair(root, wb, wa, "--check-compat")
        boundaries.append({
            "boundary": "same_pkg",
            "entry": "weakened.kova",
            "scenario": "explicit_public_effect_weakening",
            "compatible": diff["compatible"],
            "public_promise_widened": diff["public_promise_widened"],
            "private_impl_changed": diff["private_impl_changed"],
            "l3_abi_drifted": diff["l3_abi_drifted"],
            "exit_code": result.returncode,
            "changes": change_summary(diff),
        })

    return {
        "schema": "kova.kov2017.inferred-vs-public.v1",
        "separation": {
            "implementation_facts": "inferred_effects from analysis; never promoted to public arrays",
            "public_promises": "public_guarantees plus public_effects from the declaration",
            "unknown": "inferred conservative may/impure facts; not public promises",
        },
        "boundaries": boundaries,
        "r22_handoff": {
            "transaction_lock_ui_effect_bits": 0,
            "uncovered_scope": [
                "runtime lock-order enforcement",
                "transaction rollback behavior",
                "UI policy dispatch",
                "real committed-capability grants outside fact_contract",
            ],
            "rollback": "delete the KOV-2017 fixtures/test/report only; no compiler/stdlib edits are included",
        },
    }


def update_report(summary: dict) -> None:
    report = FIXTURES / "REPORT.md"
    rows = []
    for boundary in summary["boundaries"]:
        scenario = boundary.get("scenario", boundary["boundary"])
        rows.append(
            f"| `{boundary['entry']}` / {scenario} | {boundary['exit_code']} | "
            f"{boundary['compatible']} | {boundary['public_promise_widened']} | "
            f"{len(boundary['changes'])} |"
        )
    report.write_text(
        "# KOV-2017 — Inferred facts vs public effect promises\n\n"
        "This report is generated by `tests/cli/test_inferred_vs_public_effect_promises.py` "
        "with `KOVA_UPDATE_GOLDEN=1`. The fixtures compile with the existing CLI and "
        "do not modify compiler or stdlib production code.\n\n"
        "| Boundary / fixture | Exit | Compatible | Public widened | Changes |\n"
        "| --- | --- | --- | --- | --- |\n" + "\n".join(rows) + "\n\n"
        "## Separation contract\n\n"
        "- `implementation_facts`: analysis `inferred_effects`; implementation-only changes are visible but never copied into public arrays.\n"
        "- `public_promises`: `public_guarantees` + `public_effects`; these are the only stable declaration promises compared for compatibility.\n"
        "- `unknown`: conservative inferred may/impure facts. Unconstrained `dyn`/fn pointers and untrusted FFI are kept here rather than promoted.\n\n"
        "## Positive and negative cases\n\n"
        "- Same package: allocation and suspension change inference without changing the declared public `@pure` promise. Suspension is reported separately as `l3_abi_drifted`.\n"
        "- Independent consumer: provider implementation becomes allocating while the separately compiled consumer remains governed by the public declaration.\n"
        "- Dynamic dispatch: constrained `dyn` remains conservative; unconstrained `dyn`/fn pointer exposes all may facts and no public guarantees.\n"
        "- FFI: an untrusted extern is unknown and appears in `top_unknowns`; a trusted manifest entry is a separate delta and does not create public promises.\n"
        "- Explicit weakening: dropping `@pure` produces `public_effect_expanded`, `public_promise_widened=1`, and exit 1.\n\n"
        "## R22 handoff (KOV-2122)\n\n"
        "- Transaction, lock-order, UI policy, and committed-capability stand-ins have zero `inferred_effects` and zero `public_effects`; framework rules only consume real calls and committed capabilities.\n"
        "- `compiler/hir_facts/fact_contract.kova::check_capability_grant` rejects `Kfct0005PostEffectPathSwitchForbidden` and `Kfct0001UnknownConstructConservativeReject`; this report references the contract without expanding permissions.\n\n"
        "## Uncovered scope\n\n"
        "- Runtime lock-order enforcement, transaction rollback side effects, UI policy dispatch, and real committed-capability grants outside the fact contract are not exercised here.\n"
        "- Production compiler/stdlib behavior is intentionally not changed by this ticket.\n\n"
        "## Rollback note\n\n"
        "Remove `tests/effect_promise_fixtures/` and `tests/cli/test_inferred_vs_public_effect_promises.py`, then revert the two CMake registration lines. No compiler or stdlib edits need rollback.\n",
        encoding="utf-8",
    )


class TestInferredVsPublicEffectPromises(unittest.TestCase):
    def test_01_same_pkg_impl_alloc_and_suspend_do_not_promote(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova_kov2017_same_") as tmp:
            root = Path(tmp)
            before_dir = root / "before"
            after_dir = root / "after"
            write_tree(FIXTURES / "same_pkg" / "before", before_dir)
            write_tree(FIXTURES / "same_pkg" / "after", after_dir)
            before_snapshot_path, before_snapshot = emit_analysis(
                before_dir, before_dir / "provider.kova", "before"
            )
            after_snapshot_path, after_snapshot = emit_analysis(
                after_dir, after_dir / "provider.kova", "after"
            )
            result, diff = diff_pair(root, before_snapshot_path, after_snapshot_path, "--check-compat")
            self.assertEqual(result.returncode, 1, diff)
            self.assertFalse(diff["compatible"], diff)
            self.assertEqual(diff["public_promise_widened"], 0, diff)
            self.assertEqual(diff["l3_abi_drifted"], 1, diff)
            self.assertGreaterEqual(diff["private_impl_changed"], 2, diff)

            before_stable = functions(before_snapshot)["same_pkg.stable"]
            after_stable = functions(after_snapshot)["same_pkg.stable"]
            self.assertEqual(buckets(before_stable)["public_promises"], ["pure"])
            self.assertEqual(buckets(after_stable)["public_promises"], ["pure"])
            self.assertIn("may_alloc", buckets(after_stable)["implementation_facts"])
            self.assertNotIn("may_alloc", buckets(after_stable)["public_promises"])
            stable_change = change_for(diff, "same_pkg.stable")
            self.assertEqual(stable_change["kind"], "impl_only_changed", stable_change)
            self.assertFalse(stable_change["breaking"], stable_change)
            self.assertIn("may_alloc", stable_change["after_inferred_effects"], stable_change)
            self.assertNotIn("may_alloc", stable_change["after_public_guarantees"], stable_change)

            before_internal = functions(before_snapshot)["same_pkg.internal"]
            after_internal = functions(after_snapshot)["same_pkg.internal"]
            self.assertEqual(
                buckets(before_internal)["public_promises"],
                buckets(after_internal)["public_promises"],
            )
            self.assertIn("may_suspend", buckets(after_internal)["implementation_facts"])
            self.assertNotIn("may_suspend", buckets(after_internal)["public_promises"])
            internal_change = change_for(diff, "same_pkg.internal")
            self.assertEqual(internal_change["kind"], "l3_abi_drifted", internal_change)
            self.assertNotEqual(internal_change["before_l3_entry_abi"], internal_change["after_l3_entry_abi"])
            self.assertIn("may_suspend", internal_change["after_inferred_effects"], internal_change)
            self.assertNotIn("may_suspend", internal_change["after_public_guarantees"], internal_change)

            # The ABI change is real and must be reported separately, not hidden
            # by the public promise check.

    def test_02_explicit_public_effect_weakening_is_breaking(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova_kov2017_weak_") as tmp:
            root = Path(tmp)
            before_dir = root / "before"
            after_dir = root / "after"
            before_dir.mkdir()
            after_dir.mkdir()
            (before_dir / "lib.kova").write_text(
                (FIXTURES / "same_pkg" / "weakened.kova.before").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (after_dir / "lib.kova").write_text(
                (FIXTURES / "same_pkg" / "weakened.kova.after").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            before_path, before_snapshot = emit_analysis(before_dir, before_dir / "lib.kova", "before")
            after_path, after_snapshot = emit_analysis(after_dir, after_dir / "lib.kova", "after")
            result, diff = diff_pair(root, before_path, after_path, "--check-compat")
            self.assertEqual(result.returncode, 1, diff)
            self.assertFalse(diff["compatible"], diff)
            self.assertEqual(diff["public_promise_widened"], 1, diff)
            change = change_for(diff, "same_pkg_weakened.public_api")
            self.assertEqual(change["kind"], "public_effect_expanded")
            self.assertTrue(change["breaking"])
            self.assertIn("pure", change["lost_guarantees"], change)
            self.assertIn("@pure", change["counterexample"], change)
            self.assertEqual(
                buckets(functions(before_snapshot)["same_pkg_weakened.public_api"])["public_promises"],
                ["no_alloc", "no_panic", "no_suspend", "pure"],
            )
            self.assertEqual(
                buckets(functions(after_snapshot)["same_pkg_weakened.public_api"])["public_promises"],
                ["no_alloc", "no_panic", "no_suspend"],
            )

    def test_03_independent_consumer_sees_facts_without_public_promotion(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova_kov2017_xpkg_") as tmp:
            root = Path(tmp)
            before_dir = root / "v1"
            after_dir = root / "v2"
            write_tree(FIXTURES / "independent_consumer" / "before", before_dir)
            write_tree(FIXTURES / "independent_consumer" / "after", after_dir)
            before_path, before_snapshot = emit_analysis(
                before_dir, before_dir / "consumer.kova", "before"
            )
            after_path, after_snapshot = emit_analysis(
                after_dir, after_dir / "consumer.kova", "after"
            )
            result, diff = diff_pair(root, before_path, after_path, "--check-compat")
            self.assertEqual(result.returncode, 0, diff)
            self.assertTrue(diff["compatible"], diff)
            self.assertEqual(diff["public_promise_widened"], 0, diff)
            change = assert_unchanged_public_promises(diff, "provider.exported")
            self.assertIn("may_alloc", change["after_inferred_effects"], change)
            self.assertNotIn("may_alloc", change["after_public_guarantees"], change)
            before_exported = functions(before_snapshot)["provider.exported"]
            after_exported = functions(after_snapshot)["provider.exported"]
            self.assertEqual(
                buckets(before_exported)["public_promises"],
                buckets(after_exported)["public_promises"],
            )

            # The consumer's call remains governed by the provider's public
            # declaration; the provider fact is not injected as a promise.
            before_consumer = functions(before_snapshot)["consumer.consume"]
            after_consumer = functions(after_snapshot)["consumer.consume"]
            self.assertEqual(
                buckets(before_consumer)["public_promises"],
                buckets(after_consumer)["public_promises"],
            )

    def test_04_dynamic_dispatch_separates_unknown_from_promises(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova_kov2017_dyn_") as tmp:
            root = Path(tmp)
            before_dir = root / "before"
            after_dir = root / "after"
            write_tree(FIXTURES / "dynamic_dispatch" / "before", before_dir)
            write_tree(FIXTURES / "dynamic_dispatch" / "after", after_dir)
            before_path, before_snapshot = emit_analysis(
                before_dir, before_dir / "dispatch.kova", "before"
            )
            after_path, after_snapshot = emit_analysis(
                after_dir, after_dir / "dispatch.kova", "after"
            )
            result, diff = diff_pair(root, before_path, after_path, "--check-compat")
            self.assertEqual(result.returncode, 0, diff)
            self.assertEqual(diff["public_promise_widened"], 0, diff)
            after_static = functions(after_snapshot)["dispatch.static_call"]
            after_dyn = functions(after_snapshot)["dispatch.dyn_call"]
            self.assertIn("may_alloc", after_static["effects"]["inferred_effects"], after_static)
            self.assertEqual(after_static["effects"]["public_guarantees"], [], after_static)
            self.assertIn("may_alloc", after_dyn["effects"]["inferred_effects"], after_dyn)
            self.assertEqual(after_dyn["effects"]["public_guarantees"], [], after_dyn)

            # The explicit unconstrained dispatch fixture must not be upgraded
            # from unknown to a public promise merely because one impl is pure.
            unconstrained_dir = root / "unconstrained"
            unconstrained_dir.mkdir()
            (unconstrained_dir / "dispatch.kova").write_text(
                (FIXTURES / "dynamic_dispatch" / "unconstrained.kova").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            _, unconstrained_snapshot = emit_analysis(
                unconstrained_dir, unconstrained_dir / "dispatch.kova", "unconstrained"
            )
            for symbol in ("unconstrained_dispatch.open_dyn", "unconstrained_dispatch.open_fnptr"):
                fn = functions(unconstrained_snapshot)[symbol]
                self.assertEqual(fn["effects"]["public_guarantees"], [])
                self.assertEqual(
                    set(fn["effects"]["inferred_effects"]),
                    {"may_io", "impure", "may_alloc", "may_suspend", "may_panic"},
                )

    def test_05_ffi_unknown_and_trusted_summary_boundary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova_kov2017_ffi_") as tmp:
            root = Path(tmp)
            before_dir = root / "before"
            after_dir = root / "after"
            write_tree(FIXTURES / "ffi" / "before", before_dir)
            write_tree(FIXTURES / "ffi" / "after", after_dir)
            before_path, before_snapshot = emit_analysis(
                before_dir, before_dir / "ffi.kova", "before"
            )
            after_path, after_snapshot = emit_analysis(
                after_dir, after_dir / "ffi.kova", "after"
            )
            result, diff = diff_pair(
                root, before_path, after_path,
                "--before-mod=" + str(before_dir / "mod.kova"),
                "--after-mod=" + str(after_dir / "mod.kova"),
                "--check-compat", "--top-unknowns",
            )
            self.assertEqual(result.returncode, 0, diff)
            self.assertEqual(diff["trusted_pure_ffi_delta"], 1, diff)
            self.assertEqual(diff["trusted_pure_ffi_added"], ["known_native"], diff)
            self.assertTrue(any(u.get("is_unmodeled_ffi") for u in diff.get("top_unknowns", [])), diff)
            before_ffi = functions(before_snapshot)["ffi_provider.through_ffi"]
            after_ffi = functions(after_snapshot)["ffi_provider.through_ffi"]
            self.assertEqual(
                buckets(before_ffi)["public_promises"],
                buckets(after_ffi)["public_promises"],
            )
            self.assertTrue(
                {"may_alloc", "may_panic"}
                <= set(buckets(after_ffi)["implementation_facts"]),
                after_ffi,
            )
            self.assertIn("may_alloc", buckets(after_ffi)["implementation_facts"], after_ffi)
            self.assertNotIn("may_io", buckets(after_ffi)["public_promises"])
            leaf = functions(after_snapshot)["ffi_provider.leaf"]
            self.assertEqual(buckets(leaf)["implementation_facts"], [], leaf)
            self.assertEqual(buckets(leaf)["public_promises"], [], leaf)

    def test_06_r22_framework_rules_add_zero_effect_bits(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova_kov2017_r22_") as tmp:
            root = Path(tmp)
            write_tree(FIXTURES / "r22", root)
            _, snapshot = emit_analysis(root, root / "framework.kova", "r22")
            for symbol in (
                "r22_framework.transaction_step",
                "r22_framework.lock_order_step",
                "r22_framework.ui_policy_step",
                "r22_framework.committed_capability_step",
            ):
                fn = functions(snapshot)[symbol]
                self.assertEqual(fn["effects"]["inferred_effects"], [], fn)
                self.assertIn("pure", fn["effects"]["public_guarantees"], fn)
                self.assertEqual(fn["effects"]["public_effects"], [], fn)

            contract = (ROOT / "compiler/hir_facts/fact_contract.kova").read_text(encoding="utf-8")
            self.assertIn("already_committed_effect", contract)
            self.assertIn("Kfct0005PostEffectPathSwitchForbidden", contract)
            self.assertIn("Kfct0001UnknownConstructConservativeReject", contract)

    def test_07_summary_exposes_three_buckets(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova_kov2017_sum_") as tmp:
            root = Path(tmp)
            before_dir = root / "before"
            after_dir = root / "after"
            write_tree(FIXTURES / "same_pkg" / "before", before_dir)
            write_tree(FIXTURES / "same_pkg" / "after", after_dir)
            before_path, before_snapshot = emit_analysis(
                before_dir, before_dir / "provider.kova", "before"
            )
            after_path, after_snapshot = emit_analysis(
                after_dir, after_dir / "provider.kova", "after"
            )
            _, diff = diff_pair(root, before_path, after_path, "--check-compat")
            summary = {
                "schema": "kova.kov2017.inferred-vs-public.v1",
                "separation": {
                    "implementation_facts": "inferred_effects; never promoted to public arrays",
                    "public_promises": "public_guarantees plus public_effects from the declaration",
                    "unknown": "inferred may/impure facts when the snapshot is conservative",
                },
                "boundaries": [{
                    "boundary": "same_pkg",
                    "compatible": diff["compatible"],
                    "public_promise_widened": diff["public_promise_widened"],
                    "private_impl_changed": diff["private_impl_changed"],
                    "l3_abi_drifted": diff["l3_abi_drifted"],
                    "changes": change_summary(diff),
                }],
            }
            text = json.dumps(summary, indent=2, sort_keys=True) + "\n"
            parsed = json.loads(text)
            change = parsed["boundaries"][0]["changes"][0]
            self.assertIn("implementation_facts", change)
            self.assertIn("public_promises", change)
            self.assertIn("unknown", change)
            self.assertEqual(sorted(change["public_promises"]["before"]), ["pure"])
            self.assertEqual(sorted(change["public_promises"]["after"]), ["pure"])
            self.assertIn("may_alloc", change["implementation_facts"]["after"])
            self.assertEqual(change["unknown"], {"before": [], "after": []})

    def test_08_golden_summary_and_report(self) -> None:
        summary = generate_summary()
        if os.environ.get("KOVA_UPDATE_GOLDEN") == "1":
            GOLDEN.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            update_report(summary)
        self.assertTrue(GOLDEN.is_file(), GOLDEN)
        self.assertEqual(
            json.loads(GOLDEN.read_text(encoding="utf-8"))["schema"],
            "kova.kov2017.inferred-vs-public.v1",
        )
        rendered = json.dumps(summary, indent=2, sort_keys=True) + "\n"
        self.assertEqual(rendered, GOLDEN.read_text(encoding="utf-8"))
        self.assertIn("implementation_facts", rendered)
        self.assertIn("public_promises", rendered)
        self.assertIn("unknown", rendered)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
