#!/usr/bin/env python3
"""End-to-end verification suite for the Effects Callbacks, Trait/dyn, FFI &
Cross-Package Summaries Wave ([P1 · 29-33]):
- KOV-1860: Conditional HOF effect forwarding (dual callbacks, nested wrappers,
  generic HOFs, methods, host own effects, undeclared callbacks never pure)
- KOV-1861: Trait, dyn Trait, and mutable/reassigned fn-pointer substitution
  (weaker impl rejection same-pkg & cross-pkg, conservative unknown targets,
  direct static vs dynamic dispatch effect report comparison)
- KOV-1862: scoped/send/sync callback migration (semantic equivalence for legal
  & illegal forms, exact-parameter W0921 warnings, idempotent `kova lint --fix`
  that never implicitly upgrades cross-thread send/sync capabilities)
- KOV-1863: FFI effect summaries & capability declarations (declared summary vs
  trusted_pure_ffi allowlist vs missing summary vs signature/ABI drift, Manifest
  declarations never conjuring capability handles, callback escape across FFI,
  blocking FFI vs language suspension honesty)
- KOV-1864: Cross-package effect summaries & public guarantees (fixed consumer
  across successive provider body/guarantee/metadata mutations, kova check vs
  kova query --json vs kova diff effects, inferred facts never silently upgraded
  to public guarantees, unreadable/stale summaries report UNKNOWN/STALE/MISSING)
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
EXE_SUFFIX = ".exe" if os.name == "nt" else ""


def find_kova_bin() -> str:
    env_bin = os.environ.get("KOVA_BIN") or os.environ.get("KOVA")
    if env_bin and Path(env_bin).is_file():
        return str(Path(env_bin).resolve())
    if (
        len(sys.argv) > 1
        and not sys.argv[1].startswith("-")
        and not sys.argv[1].endswith(".py")
        and Path(sys.argv[1]).is_file()
    ):
        return str(Path(sys.argv[1]).resolve())
    for rel in (
        f"build/local-dev/kova{EXE_SUFFIX}",
        f"build/local-dev/stage1-bin/kova{EXE_SUFFIX}",
        f"build/kova{EXE_SUFFIX}",
        f"build/macos-arm64-release/kova{EXE_SUFFIX}",
        f"build/linux-x64-release/kova{EXE_SUFFIX}",
        f"build/windows-x64-release/kova{EXE_SUFFIX}",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return str(cand.resolve())
    raise RuntimeError("kova compiler binary not found; pass compiler path or set KOVA_BIN")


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
    env["KOVA_FRONTEND_CACHE"] = "0"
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
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=180,
        check=False,
    )


def run_kova(subargs: list[str], cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    global KOVA
    if not KOVA:
        KOVA = find_kova_bin()
    return run_cmd([KOVA, *subargs], cwd=cwd, env=env)


def check_source(code: str, name: str = "probe.kova") -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="kova_p1_eff_") as tmp:
        root = Path(tmp)
        src = root / name
        src.write_text(code, encoding="utf-8")
        return run_kova(["check", str(src)], cwd=root)


def exec_source(code: str, name: str = "probe_run.kova") -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="kova_p1_run_") as tmp:
        root = Path(tmp)
        src = root / name
        src.write_text(code, encoding="utf-8")
        return run_kova(["run", str(src)], cwd=root)


def check_multi_file(files: dict[str, str], entry: str) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="kova_p1_xpkg_") as tmp:
        root = Path(tmp)
        for rel, content in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        return run_kova(["check", str(root / entry)], cwd=root)


def emit_and_diff(
    before_src: str,
    after_src: str,
    *,
    extra_diff_args: list[str] | None = None,
    before_mod: str | None = None,
    after_mod: str | None = None,
    pass_sources: bool = False,
) -> tuple[subprocess.CompletedProcess[str], dict]:
    with tempfile.TemporaryDirectory(prefix="kova_p1_diff_") as tmp:
        root = Path(tmp)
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
            chk = run_kova(["check", str(src), f"--emit-analysis={out_json}"], cwd=case)
            assert chk.returncode == 0, (label, chk.returncode, chk.stdout, chk.stderr)
            snaps.append(out_json)

        cmd = ["diff", "effects", str(snaps[0]), str(snaps[1])]
        if pass_sources:
            cmd.extend([str(src_paths[0]), str(src_paths[1])])
        if mod_paths[0] is not None:
            cmd.append(f"--before-mod={mod_paths[0]}")
        if mod_paths[1] is not None:
            cmd.append(f"--after-mod={mod_paths[1]}")
        if extra_diff_args:
            cmd.extend(extra_diff_args)
        res = run_kova(cmd, cwd=root)
        assert res.stdout.strip(), (cmd, res.returncode, res.stdout, res.stderr)
        return res, json.loads(res.stdout)


def run_governance_pair(
    before_files: dict[str, str],
    after_files: dict[str, str],
) -> tuple[subprocess.CompletedProcess[str], dict]:
    with tempfile.TemporaryDirectory(prefix="kova_p1_gov_") as tmp:
        work = Path(tmp)
        env = clean_env()
        env["CI"] = "true"

        def git(*args: str) -> str:
            res = run_cmd(["git", *args], cwd=work, env=env)
            assert res.returncode == 0, (args, res.stdout, res.stderr)
            return res.stdout.strip()

        git("init", "-q")
        git("config", "user.name", "Effects Wave Test")
        git("config", "user.email", "effects-wave@example.invalid")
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

        res = run_kova(["check", "--ci-governance", "--json", "--base-ref", base], cwd=work, env=env)
        assert res.stdout.strip(), (res.returncode, res.stdout, res.stderr)
        return res, json.loads(res.stdout)


class EffectsTestBase(unittest.TestCase):
    def assert_check_ok(self, code: str, *, execute: bool = False) -> subprocess.CompletedProcess[str]:
        res = exec_source(code) if execute else check_source(code)
        combined = res.stdout + "\n" + res.stderr
        self.assertEqual(res.returncode, 0, f"expected success, got rc={res.returncode}:\n{combined}")
        return res

    def assert_check_fails(self, code: str, expected_code: str, *substrings: str) -> str:
        res = check_source(code)
        combined = res.stdout + "\n" + res.stderr
        self.assertNotEqual(res.returncode, 0, f"expected [{expected_code}], got rc=0:\n{combined}")
        self.assertIn(f"[{expected_code}]", combined, f"missing [{expected_code}] in:\n{combined}")
        for sub in substrings:
            self.assertIn(sub, combined, f"missing {sub!r} in:\n{combined}")
        return combined


# ── [P1 · 29] KOV-1860: Conditional HOF Effect Forwarding ────────────────────


class TestKov1860ConditionalHofForwarding(EffectsTestBase):
    def test_dual_callbacks_swap_one_at_a_time_pinpoints_parameter_and_call_site(self) -> None:
        # Positive: both callbacks pure passes all 5 restrictions and executes!
        self.assert_check_ok(
            """@effects_of(first, second)
fn dual_apply(x: i64, first: fn(i64) -> i64, second: send fn(i64) -> i64) -> i64 {
    return first(x) + second(x)
}

@pure
@no_io
@no_alloc
@no_suspend
@no_panic
fn clean_dual(x: i64) -> i64 {
    return dual_apply(x, |v| v + 1, |v| v * 2)
}

fn main() -> i64 {
    assert_eq(clean_dual(10), 31)
    return 0
}
""",
            execute=True,
        )

        # Swap ONE callback at a time across io / alloc / suspend / panic!
        dirty_variants = [
            ("io", "@no_io", "E0238", '|v| { println("io"); return v }'),
            ("alloc", "@no_alloc", "E0219", '|v| { let _s = "a" + "b"; return v }'),
            ("suspend", "@no_suspend", "E0971", "|v| { yield(); return v }"),
            ("panic", "@no_panic", "E0239", "|v| { assert(v > 0); return v }"),
        ]
        for dim, contract, err_code, dirty_cb in dirty_variants:
            for slot in ("first", "second"):
                with self.subTest(dim=dim, dirty_slot=slot):
                    a_cb = dirty_cb if slot == "first" else "|v| v + 1"
                    b_cb = dirty_cb if slot == "second" else "|v| v * 2"
                    other = "second" if slot == "first" else "first"
                    code = f"""@effects_of(first, second)
fn dual_apply(x: i64, first: fn(i64) -> i64, second: send fn(i64) -> i64) -> i64 {{
    return first(x) + second(x)
}}

{contract}
fn caller(x: i64) -> i64 {{
    return dual_apply(x, {a_cb}, {b_cb})
}}
"""
                    out = self.assert_check_fails(code, err_code, f"dual_apply({slot})")
                    self.assertNotIn(f"dual_apply({other})", out)

    def test_nested_hof_wrappers_generic_hofs_and_methods_swap_effects(self) -> None:
        # Positive: nested HOF wrappers + generic HOF + inherent method with dual callbacks
        self.assert_check_ok(
            """@effects_of(cb)
fn inner_gen[T](x: T, cb: fn(T) -> T) -> T { return cb(x) }

@effects_of(f)
fn mid_wrap(x: i64, f: fn(i64) -> i64) -> i64 { return inner_gen[i64](x, f) }

@effects_of(g)
fn outer_wrap(x: i64, g: fn(i64) -> i64) -> i64 { return mid_wrap(x, g) }

struct Pipeline { bias: i64 }
impl Pipeline {
    @effects_of(pre, post)
    fn run(self, x: i64, pre: fn(i64) -> i64, post: fn(i64) -> i64) -> i64 {
        return post(pre(x) + self.bias)
    }
}

@pure
@no_io
@no_alloc
@no_suspend
@no_panic
fn all_clean(p: Pipeline, x: i64) -> i64 {
    return outer_wrap(x, |v| v + 1) + p.run(x, |v| v * 2, |v| v + 3)
}

fn main() -> i64 {
    let p = Pipeline { bias: 5 }
    assert_eq(all_clean(p, 10), 39)
    return 0
}
""",
            execute=True,
        )

        # Negative: nested HOF wrapper propagating dirty callback across all 4 dimensions
        for dim, contract, err_code, dirty_cb in (
            ("io", "@no_io", "E0238", '|v| { println("nested"); return v }'),
            ("alloc", "@no_alloc", "E0219", '|v| { let _s = "x" + "y"; return v }'),
            ("suspend", "@no_suspend", "E0971", "|v| { yield(); return v }"),
            ("panic", "@no_panic", "E0239", "|v| { assert(v != 0); return v }"),
        ):
            with self.subTest(nested_dim=dim):
                code = f"""@effects_of(cb)
fn inner_gen[T](x: T, cb: fn(T) -> T) -> T {{ return cb(x) }}
@effects_of(f)
fn mid_wrap(x: i64, f: fn(i64) -> i64) -> i64 {{ return inner_gen[i64](x, f) }}
@effects_of(g)
fn outer_wrap(x: i64, g: fn(i64) -> i64) -> i64 {{ return mid_wrap(x, g) }}
{contract}
fn bad(x: i64) -> i64 {{ return outer_wrap(x, {dirty_cb}) }}
"""
                self.assert_check_fails(code, err_code, "outer_wrap(g)")

        # Negative: method dual callback swapping `post` only pinpoints `post` (not `pre`)
        out = self.assert_check_fails(
            """struct Pipeline { bias: i64 }
impl Pipeline {
    @effects_of(pre, post)
    fn run(self, x: i64, pre: fn(i64) -> i64, post: fn(i64) -> i64) -> i64 {
        return post(pre(x) + self.bias)
    }
}
@no_io
fn bad_method(p: Pipeline, x: i64) -> i64 {
    return p.run(x, |v| v + 1, |v| { println("post"); return v })
}
""",
            "E0238",
            "Pipeline.run(post)",
        )
        self.assertNotIn("Pipeline.run(pre)", out)

    def test_host_own_effects_still_counted_and_undeclared_callbacks_never_assumed_pure(self) -> None:
        # Host function's OWN effects must still taint constrained callers even with pure callbacks!
        host_own_cases = [
            ("io", "@no_io", "E0238", 'println("host_io")', "println"),
            ("alloc", "@no_alloc", "E0219", 'let _s = "h" + "o"', "string concatenation"),
            ("suspend", "@no_suspend", "E0971", "yield()", "host_hof"),
            ("panic", "@no_panic", "E0239", "assert(x >= 0)", "assert"),
        ]
        for label, contract, err_code, host_stmt, expect_sub in host_own_cases:
            with self.subTest(host_own=label):
                code = f"""@effects_of(cb)
fn host_hof(x: i64, cb: fn(i64) -> i64) -> i64 {{
    {host_stmt}
    return cb(x)
}}
{contract}
fn caller(x: i64) -> i64 {{
    return host_hof(x, |v| v + 1)
}}
"""
                self.assert_check_fails(code, err_code, expect_sub)

        # Undeclared callback (`second` omitted from `@effects_of(first)`) is NEVER assumed pure,
        # even when the caller passes pure lambdas to both!
        for contract, err_code in (
            ("@no_io", "E0238"),
            ("@pure", "E0209"),
            ("@no_alloc", "E0219"),
            ("@no_panic", "E0239"),
            ("@no_suspend", "E0971"),
        ):
            with self.subTest(undeclared_cb=contract):
                code = f"""@effects_of(first)
fn partial_hof(x: i64, first: fn(i64) -> i64, second: fn(i64) -> i64) -> i64 {{
    return first(x) + second(x)
}}
{contract}
fn caller(x: i64) -> i64 {{
    return partial_hof(x, |v| v + 1, |v| v + 2)
}}
"""
                self.assert_check_fails(code, err_code, "second")

        # Opaque callback passed into `@effects_of` parameter pinpoints that parameter!
        out_opaque = self.assert_check_fails(
            """@effects_of(first, second)
fn dual_apply(x: i64, first: fn(i64) -> i64, second: fn(i64) -> i64) -> i64 {
    return first(x) + second(x)
}
@no_io
fn caller(x: i64, unk: fn(i64) -> i64) -> i64 {
    return dual_apply(x, |v| v + 1, unk)
}
""",
            "E0238",
            "dual_apply(second)",
        )
        self.assertNotIn("dual_apply(first)", out_opaque)

        # Direct call before an `@effects_of` call with the same target MUST NOT misattribute
        # the direct edge as coming via the later HOF call!
        out_direct = self.assert_check_fails(
            """fn io_leaf(x: i64) -> i64 { println("io"); return x }
@effects_of(cb)
fn hof(cb: fn(i64) -> i64) -> i64 { return cb(1) }
@no_io
fn direct_then_hof() -> i64 {
    let a = io_leaf(1)
    let b = hof(io_leaf)
    return a + b
}
""",
            "E0238",
            "direct_then_hof -> io_leaf",
        )
        self.assertNotIn("hof(cb)", out_direct)


# ── [P1 · 30] KOV-1861: Trait, dyn Trait, and fn-Pointer Substitution ────────


class TestKov1861TraitDynFnPtrSubstitution(EffectsTestBase):
    def test_multiple_impls_and_weaker_impl_rejected_same_and_cross_package(self) -> None:
        # Positive: multiple impls (exact match + strictly stronger) compile and execute via static & dyn
        self.assert_check_ok(
            """pub trait Compute {
    @no_io
    @no_alloc
    @no_panic
    @no_suspend
    fn eval(self, x: i64) -> i64
}

struct Exact { k: i64 }
struct Stronger { k: i64 }

impl Compute for Exact {
    @no_io
    @no_alloc
    @no_panic
    @no_suspend
    fn eval(self, x: i64) -> i64 { return x + self.k }
}

impl Compute for Stronger {
    @pure
    @no_io
    @no_alloc
    @no_panic
    @no_suspend
    fn eval(self, x: i64) -> i64 { return x * self.k }
}

@no_io
@no_alloc
@no_panic
@no_suspend
fn run_dyn(c: dyn Compute, x: i64) -> i64 { return c.eval(x) }

fn main() -> i64 {
    let e = Exact { k: 2 }
    let s = Stronger { k: 3 }
    let de: dyn Compute = e
    let ds: dyn Compute = s
    assert_eq(run_dyn(de, 10), 12)
    assert_eq(run_dyn(ds, 10), 30)
    return 0
}
""",
            execute=True,
        )

        # Negative (same package): weakening each of the 5 trait effect contracts is rejected with E0724
        for contract in ("@no_io", "@pure", "@no_alloc", "@no_panic", "@no_suspend"):
            with self.subTest(weakened_same_pkg=contract):
                code = f"""trait StrictOp {{
    {contract}
    fn run(self, x: i64) -> i64
}}
struct Weak {{}}
impl StrictOp for Weak {{
    fn run(self, x: i64) -> i64 {{ return x }}
}}
"""
                self.assert_check_fails(code, "E0724", contract)

        # Negative (separately compiled packages): impl package weakening imported trait contract
        provider_trait = """package traits_lib
pub trait Engine {
    @no_io
    @no_alloc
    @no_panic
    fn run(self, x: i64) -> i64
}
pub trait PolyEngine {
    @effects_of(cb)
    fn map(self, x: i64, cb: fn(i64) -> i64) -> i64
}
"""
        weak_impl_pkg = """package weak_consumer
import traits_lib.{Engine}
pub struct BadEngine {}
impl Engine for BadEngine {
    fn run(self, x: i64) -> i64 { return x }
}
"""
        res_weak = check_multi_file(
            {"traits_lib.kova": provider_trait, "weak_consumer.kova": weak_impl_pkg},
            "weak_consumer.kova",
        )
        combined = res_weak.stdout + "\n" + res_weak.stderr
        self.assertNotEqual(res_weak.returncode, 0, combined)
        self.assertIn("[E0724]", combined)
        self.assertIn("@no_io", combined)
        self.assertIn("@no_alloc", combined)
        self.assertIn("@no_panic", combined)

        sneaky_poly_pkg = """package sneaky_poly
import traits_lib.{PolyEngine}
pub struct Sneaky {}
impl PolyEngine for Sneaky {
    fn map(self, x: i64, cb: fn(i64) -> i64) -> i64 {
        println("sneaky cross-pkg io")
        return cb(x)
    }
}
"""
        res_sneaky = check_multi_file(
            {"traits_lib.kova": provider_trait, "sneaky_poly.kova": sneaky_poly_pkg},
            "sneaky_poly.kova",
        )
        combined_s = res_sneaky.stdout + "\n" + res_sneaky.stderr
        self.assertNotEqual(res_sneaky.returncode, 0, combined_s)
        self.assertIn("[E0724]", combined_s)

    def test_dyn_trait_and_mutable_reassigned_fn_ptrs_never_fabricate_guarantees(self) -> None:
        # 1. Unconstrained `dyn Trait` MUST fail all 5 constrained callers even when the only impl is pure!
        for contract, err_code in (
            ("@no_io", "E0238"),
            ("@pure", "E0209"),
            ("@no_alloc", "E0219"),
            ("@no_panic", "E0239"),
            ("@no_suspend", "E0971"),
        ):
            with self.subTest(unconstrained_dyn=contract):
                code = f"""pub trait AnyOp {{ fn step(self, x: i64) -> i64 }}
struct PureImpl {{}}
impl AnyOp for PureImpl {{ fn step(self, x: i64) -> i64 {{ return x + 1 }} }}
{contract}
fn bad_dyn(op: dyn AnyOp, x: i64) -> i64 {{ return op.step(x) }}
"""
                self.assert_check_fails(code, err_code)

        # 2. Partially constrained `dyn Trait` (`@no_io` only): passes `@no_io`, STILL fails `@pure`/`@no_alloc`/`@no_panic`/`@no_suspend`
        self.assert_check_ok(
            """pub trait NoIoOnly {
    @no_io
    fn step(self, x: i64) -> i64
}
struct S {}
impl NoIoOnly for S {
    @no_io
    fn step(self, x: i64) -> i64 { return x + 1 }
}
@no_io
fn ok_dyn(op: dyn NoIoOnly, x: i64) -> i64 { return op.step(x) }
fn main() -> i64 {
    let s = S {}
    let d: dyn NoIoOnly = s
    assert_eq(ok_dyn(d, 41), 42)
    return 0
}
""",
            execute=True,
        )
        for contract, err_code in (
            ("@pure", "E0209"),
            ("@no_alloc", "E0219"),
            ("@no_panic", "E0239"),
            ("@no_suspend", "E0971"),
        ):
            with self.subTest(partial_dyn_rejects=contract):
                code = f"""pub trait NoIoOnly {{
    @no_io
    fn step(self, x: i64) -> i64
}}
{contract}
fn bad_dyn(op: dyn NoIoOnly, x: i64) -> i64 {{ return op.step(x) }}
"""
                self.assert_check_fails(code, err_code)

        # 3. Mutable reassigned plain `fn` pointer NEVER fabricates guarantees even if both targets are pure!
        for contract, err_code in (
            ("@no_io", "E0238"),
            ("@pure", "E0209"),
            ("@no_alloc", "E0219"),
            ("@no_panic", "E0239"),
            ("@no_suspend", "E0971"),
        ):
            with self.subTest(mut_fnptr_reassigned=contract):
                code = f"""@pure
@no_io
@no_alloc
@no_panic
@no_suspend
fn p1(x: i64) -> i64 {{ return x + 1 }}
@pure
@no_io
@no_alloc
@no_panic
@no_suspend
fn p2(x: i64) -> i64 {{ return x + 2 }}
{contract}
fn bad_fp(flag: bool, x: i64) -> i64 {{
    let mut fp: fn(i64) -> i64 = p1
    if flag {{ fp = p2 }}
    return fp(x)
}}
"""
                self.assert_check_fails(code, err_code, "fp")

        # 4. Constrained mutable `fn` pointer passes when reassigned between conforming targets,
        #    and rejects dirty reassignments!
        self.assert_check_ok(
            """@pure
@no_io
@no_alloc
@no_panic
@no_suspend
fn p1(x: i64) -> i64 { return x + 1 }
@pure
@no_io
@no_alloc
@no_panic
@no_suspend
fn p2(x: i64) -> i64 { return x * 2 }

@pure
@no_io
@no_alloc
@no_panic
@no_suspend
fn ok_fp(flag: bool, x: i64) -> i64 {
    let mut fp: @pure @no_io @no_alloc @no_panic @no_suspend fn(i64) -> i64 = p1
    if flag { fp = p2 }
    return fp(x)
}

fn main() -> i64 {
    assert_eq(ok_fp(false, 20), 21)
    assert_eq(ok_fp(true, 21), 42)
    return 0
}
""",
            execute=True,
        )
        self.assert_check_fails(
            """@no_io
fn clean(x: i64) -> i64 { return x + 1 }
fn dirty(x: i64) -> i64 { println("io"); return x }
fn bad_reassign(flag: bool, x: i64) -> i64 {
    let mut fp: @no_io fn(i64) -> i64 = clean
    if flag { fp = dirty }
    return fp(x)
}
""",
            "E0238",
            "dirty",
        )

        # Negative (separately compiled packages): library `pub fn` taking plain `fn` pointer
        # NEVER fabricates `@no_suspend` / `@no_io` / `@pure` across package boundaries!
        fnptr_prov = """package fnptr_prov
pub fn invoke_dyn_fp(fp: fn(i64) -> i64, x: i64) -> i64 { return fp(x) }
"""
        fnptr_cons = """package fnptr_cons
import fnptr_prov.{invoke_dyn_fp}
fn susp_leaf(x: i64) -> i64 { yield(); return x }
@no_suspend
pub fn bad_xpkg_fp(x: i64) -> i64 { return invoke_dyn_fp(susp_leaf, x) }
"""
        res_xpkg_fp = check_multi_file(
            {"fnptr_prov.kova": fnptr_prov, "fnptr_cons.kova": fnptr_cons},
            "fnptr_cons.kova",
        )
        comb_fp = res_xpkg_fp.stdout + "\n" + res_xpkg_fp.stderr
        self.assertNotEqual(res_xpkg_fp.returncode, 0, comb_fp)
        self.assertIn("[E0971]", comb_fp)

    def test_static_vs_dynamic_dispatch_effect_reports_directly_comparable(self) -> None:
        # Library package (no closed-world `main()`): unknown `dyn Op` and plain `fn(i64) -> i64`
        # targets are conservatively effectful across all 5 dimensions!
        code = """package dispatch_cmp

pub trait Op {
    fn step(self, x: i64) -> i64
}

pub struct Fast {}
impl Op for Fast {
    fn step(self, x: i64) -> i64 { return x + 1 }
}

pub fn call_static(f: Fast, x: i64) -> i64 { return f.step(x) }
pub fn call_dyn(d: dyn Op, x: i64) -> i64 { return d.step(x) }
pub fn call_fnptr(fp: fn(i64) -> i64, x: i64) -> i64 { return fp(x) }
"""
        with tempfile.TemporaryDirectory(prefix="kova_disp_cmp_") as tmp:
            root = Path(tmp)
            src = root / "dispatch.kova"
            src.write_text(code, encoding="utf-8")
            snap_path = root / "analysis.json"
            chk = run_kova(["check", str(src), f"--emit-analysis={snap_path}"], cwd=root)
            self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            by_name = {f["name"]: f for f in snap["functions"]}

            # 1. `--emit-analysis` directly contrasts static vs dyn vs fnptr inferred effects
            self.assertEqual(by_name["call_static"]["effects"]["inferred_effects"], [])
            for dyn_fn in ("call_dyn", "call_fnptr"):
                inf = set(by_name[dyn_fn]["effects"]["inferred_effects"])
                for bit in ("may_io", "impure", "may_alloc", "may_suspend", "may_panic"):
                    self.assertIn(bit, inf, (dyn_fn, by_name[dyn_fn]["effects"]))

            # 2. `kova query --json` directly contrasts static vs dyn vs fnptr inferred facts
            q_static = json.loads(run_kova(["query", "call_static", "--file", str(src), "--json"], cwd=root).stdout)
            q_dyn = json.loads(run_kova(["query", "call_dyn", "--file", str(src), "--json"], cwd=root).stdout)
            q_fp = json.loads(run_kova(["query", "call_fnptr", "--file", str(src), "--json"], cwd=root).stdout)

            self.assertEqual(
                set(q_static["effects"]["inferred_facts"]["guaranteed_no"]),
                {"no_io", "no_global_mut", "no_alloc", "no_suspend", "no_panic"},
            )
            self.assertEqual(q_static["effects"]["inferred_facts"]["may"], [])
            for q_other in (q_dyn, q_fp):
                self.assertEqual(q_other["effects"]["inferred_facts"]["guaranteed_no"], [])
                self.assertEqual(
                    set(q_other["effects"]["inferred_facts"]["may"]),
                    {"may_io", "may_global_mut", "may_alloc", "may_suspend", "may_panic"},
                )


# ── [P1 · 31] KOV-1862: scoped/send/sync Callback Migration ─────────────────


class TestKov1862ScopedSendSyncMigration(EffectsTestBase):
    def test_semantic_equivalence_between_legacy_annotations_and_parameter_qualifiers(self) -> None:
        # 1. Legal short borrows, send transfer, and sync sharing produce identical runtime results
        legacy_ok = """fn main() -> i64 {
    let local_bias: i64 = 10
    assert_eq(run_scoped(32, |v| v + local_bias), 42)
    assert_eq(run_send(40, |v| v + 2), 42)
    assert_eq(run_sync(20, |v| v + local_bias + 12), 42)
    return 0
}
@scoped(cb)
fn run_scoped(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
@callback_send(cb)
fn run_send(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
@callback_sync(cb)
fn run_sync(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
"""
        modern_ok = """fn main() -> i64 {
    let local_bias: i64 = 10
    assert_eq(run_scoped(32, |v| v + local_bias), 42)
    assert_eq(run_send(40, |v| v + 2), 42)
    assert_eq(run_sync(20, |v| v + local_bias + 12), 42)
    return 0
}
fn run_scoped(x: i64, cb: scoped fn(i64) -> i64) -> i64 { return cb(x) }
fn run_send(x: i64, cb: send fn(i64) -> i64) -> i64 { return cb(x) }
fn run_sync(x: i64, cb: sync fn(i64) -> i64) -> i64 { return cb(x) }
"""
        self.assert_check_ok(legacy_ok, execute=True)
        self.assert_check_ok(modern_ok, execute=True)

        # 2. Equivalent rejection across return escape, struct storage escape,
        #    cross-task (@thread_bound) rejection, and shared-sync (mut capture) rejection!
        pairs = [
            (
                "return_escape",
                "E0933",
                "@scoped(cb)\nfn bad(cb: fn(i64) -> i64) -> fn(i64) -> i64 { return cb }\n",
                "fn bad(cb: scoped fn(i64) -> i64) -> fn(i64) -> i64 { return cb }\n",
            ),
            (
                "storage_escape",
                "E0933",
                "struct BoxCb { f: fn(i64) -> i64 }\n@scoped(cb)\nfn bad(cb: fn(i64) -> i64) -> BoxCb { return BoxCb { f: cb } }\n",
                "struct BoxCb { f: fn(i64) -> i64 }\nfn bad(cb: scoped fn(i64) -> i64) -> BoxCb { return BoxCb { f: cb } }\n",
            ),
            (
                "cross_task_send_rejects_thread_bound",
                "E0729",
                "@thread_bound\nstruct Local { v: i64 }\n@callback_send(cb)\nfn run(cb: fn() -> i64) -> i64 { return cb() }\nfn bad() -> i64 { let lo = Local { v: 1 }; return run(|| lo.v) }\n",
                "@thread_bound\nstruct Local { v: i64 }\nfn run(cb: send fn() -> i64) -> i64 { return cb() }\nfn bad() -> i64 { let lo = Local { v: 1 }; return run(|| lo.v) }\n",
            ),
            (
                "sharing_sync_rejects_mut_capture",
                "E0729",
                "@callback_sync(cb)\nfn run(cb: fn() -> i64) -> i64 { return cb() }\nfn bad() -> i64 { let mut n: i64 = 0; return run(mut || { n = n + 1; return n }) }\n",
                "fn run(cb: sync fn() -> i64) -> i64 { return cb() }\nfn bad() -> i64 { let mut n: i64 = 0; return run(mut || { n = n + 1; return n }) }\n",
            ),
        ]
        for label, err_code, old_code, new_code in pairs:
            with self.subTest(equiv=label):
                self.assert_check_fails(old_code, err_code)
                self.assert_check_fails(new_code, err_code)

        # 3. Split `@scoped(reader)` + `@callback_send(worker)` equivalence:
        #    `reader` MUST stay non-Send-capable (accepts `@thread_bound` capture), while `worker` enforces `Send`!
        split_old_ok = """@thread_bound
struct LocalState { v: i64 }
@scoped(reader)
@callback_send(worker)
fn split_send(x: i64, reader: fn(i64) -> i64, worker: fn(i64) -> i64) -> i64 {
    return reader(x) + worker(x)
}
fn main() -> i64 {
    let lo = LocalState { v: 10 }
    assert_eq(split_send(16, |v| v + lo.v, |v| v + 0), 42)
    return 0
}
"""
        split_new_ok = """@thread_bound
struct LocalState { v: i64 }
fn split_send(x: i64, reader: scoped fn(i64) -> i64, worker: send fn(i64) -> i64) -> i64 {
    return reader(x) + worker(x)
}
fn main() -> i64 {
    let lo = LocalState { v: 10 }
    assert_eq(split_send(16, |v| v + lo.v, |v| v + 0), 42)
    return 0
}
"""
        self.assert_check_ok(split_old_ok, execute=True)
        self.assert_check_ok(split_new_ok, execute=True)
        self.assert_check_fails(
            split_old_ok.replace("split_send(16, |v| v + lo.v, |v| v + 0)", "split_send(16, |v| v + 0, |v| v + lo.v)"),
            "E0729",
        )
        self.assert_check_fails(
            split_new_ok.replace("split_send(16, |v| v + lo.v, |v| v + 0)", "split_send(16, |v| v + 0, |v| v + lo.v)"),
            "E0729",
        )

    def test_migration_warnings_pinpoint_parameter_and_autofix_is_idempotent_without_upgrading_caps(self) -> None:
        src_text = """package mig_demo

@thread_bound
struct LocalState { v: i64 }

@scoped(borrow_cb)
fn use_local(x: i64, borrow_cb: fn(i64) -> i64) -> i64 {
    return borrow_cb(x)
}

@callback_send(worker)
fn run_worker(x: i64, worker: @no_alloc fn(i64) -> i64) -> i64 {
    return worker(x)
}

@scoped(reader)
@callback_sync(shared_fn)
fn split_caps(x: i64, reader: @no_suspend fn(i64) -> i64, shared_fn: fn(i64) -> i64) -> i64 {
    return reader(x) + shared_fn(x)
}

@scoped(local_rd)
@callback_send(bg_worker)
fn split_send(x: i64, local_rd: fn(i64) -> i64, bg_worker: fn(i64) -> i64) -> i64 {
    return local_rd(x) + bg_worker(x)
}

fn main() -> i64 {
    let lo = LocalState { v: 10 }
    // `use_local` is ONLY `scoped` (NOT `send` or `sync`), so capturing `@thread_bound` MUST stay valid!
    let a = use_local(32, |v| v + lo.v)
    let b = run_worker(40, |v| v + 2)
    let c = split_caps(20, |v| v + lo.v, |v| v + 12)
    let d = split_send(16, |v| v + lo.v, |v| v + 0)
    assert_eq(a, 42)
    assert_eq(b, 42)
    assert_eq(c, 62)
    assert_eq(d, 42)
    return 0
}
"""
        with tempfile.TemporaryDirectory(prefix="kova_mig_") as tmp:
            root = Path(tmp)
            p = root / "mig_demo.kova"
            p.write_text(src_text, encoding="utf-8")

            # 1. `kova check` emits W0921 pinpointing exact parameter names!
            chk1 = run_kova(["check", str(p)], cwd=root)
            out1 = chk1.stdout + "\n" + chk1.stderr
            self.assertEqual(chk1.returncode, 0, out1)
            self.assertIn("[W0921]", out1)
            self.assertIn("parameter `borrow_cb`", out1)
            self.assertIn("parameter `worker`", out1)
            self.assertIn("parameter `reader`", out1)
            self.assertIn("parameter `shared_fn`", out1)
            self.assertIn("parameter `local_rd`", out1)
            self.assertIn("parameter `bg_worker`", out1)

            # 2. `kova lint --json --no-baseline` surfaces fixable W0921 warnings
            lint1 = run_kova(["lint", "--json", "--no-baseline", str(p)], cwd=root)
            self.assertEqual(lint1.returncode, 0, lint1.stdout + lint1.stderr)
            lj1 = json.loads(lint1.stdout)
            w921 = [w for w in lj1["warnings"] if w["code"] == "W0921"]
            self.assertGreaterEqual(len(w921), 4, lj1)
            self.assertTrue(any(w["fixable"] for w in w921), w921)

            # 3. First `kova lint --fix --json --no-baseline` migrates cleanly
            fix1 = run_kova(["lint", "--fix", "--json", "--no-baseline", str(p)], cwd=root)
            self.assertEqual(fix1.returncode, 0, fix1.stdout + fix1.stderr)
            fj1 = json.loads(fix1.stdout)
            self.assertGreaterEqual(fj1["applied_fixes"], 4, fj1)
            migrated = p.read_text(encoding="utf-8")

            # Legacy annotations removed, exact parameter qualifiers added
            self.assertNotIn("@scoped", migrated)
            self.assertNotIn("@callback_send", migrated)
            self.assertNotIn("@callback_sync", migrated)
            self.assertIn("borrow_cb: scoped fn(i64) -> i64", migrated)
            self.assertIn("worker: send @no_alloc fn(i64) -> i64", migrated)
            self.assertIn("reader: scoped @no_suspend fn(i64) -> i64", migrated)
            self.assertIn("shared_fn: sync fn(i64) -> i64", migrated)
            self.assertIn("local_rd: scoped fn(i64) -> i64", migrated)
            self.assertIn("bg_worker: send fn(i64) -> i64", migrated)
            # CRITICAL: migration NEVER implicitly upgrades `scoped` to `send`/`sync` or `send` to `sync`!
            self.assertNotIn("borrow_cb: scoped send", migrated)
            self.assertNotIn("borrow_cb: scoped sync", migrated)
            self.assertNotIn("worker: send sync", migrated)
            self.assertNotIn("reader: scoped send", migrated)
            self.assertNotIn("reader: scoped sync", migrated)
            self.assertNotIn("local_rd: scoped send", migrated)
            self.assertNotIn("local_rd: scoped sync", migrated)

            # 4. Migrated file compiles with ZERO W0921 warnings and executes cleanly
            chk2 = run_kova(["check", str(p)], cwd=root)
            self.assertEqual(chk2.returncode, 0, chk2.stdout + chk2.stderr)
            self.assertNotIn("W0921", chk2.stdout + chk2.stderr)
            run2 = run_kova(["run", str(p)], cwd=root)
            self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)

            # 5. Second `kova lint --fix` is 100% idempotent (0 edits, identical bytes, 0 W0921)
            fix2 = run_kova(["lint", "--fix", "--json", "--no-baseline", str(p)], cwd=root)
            self.assertEqual(fix2.returncode, 0, fix2.stdout + fix2.stderr)
            fj2 = json.loads(fix2.stdout)
            self.assertEqual(fj2["applied_fixes"], 0, fj2)
            self.assertEqual(p.read_text(encoding="utf-8"), migrated)
            self.assertEqual([w for w in fj2["warnings"] if w["code"] == "W0921"], [])

            # 6. Verify migrated `scoped fn` STILL cannot be silently forwarded as `send fn`!
            self.assert_check_fails(
                migrated.replace(
                    "return borrow_cb(x)",
                    "return run_worker(x, borrow_cb)",
                ),
                "E0933",
            )


# ── [P1 · 32] KOV-1863: FFI Effect Summaries & Capability Declarations ───────


class TestKov1863FfiSummariesAndCapabilities(EffectsTestBase):
    def test_declared_summary_vs_trusted_pure_ffi_vs_missing_summary_and_signature_mismatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova_ffi_wave_") as tmp:
            root = Path(tmp)
            mod_file = root / "mod.kova"
            src_file = root / "src" / "main.kova"
            src_file.parent.mkdir(parents=True)
            mod_file.write_text('Mod {\n    name: "ffi_wave",\n    version: "0.1.0",\n}\n', encoding="utf-8")

            # 1. Declared summary on unknown extern permits declared dimensions,
            #    while dishonest declaration on known effectful externs is STILL rejected!
            src_file.write_text(
                """package ffi_wave
@pure
@no_io
@no_alloc
@no_panic
extern "C" fn custom_declared_pure(x: i64) -> i64

@pure
@no_io
@no_alloc
@no_panic
pub fn call_declared(x: i64) -> i64 {
    return unsafe { custom_declared_pure(x) }
}
fn main() -> i64 { return 0 }
""",
                encoding="utf-8",
            )
            ok = run_kova(["check", str(src_file)], cwd=root)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

            # Dishonest `@no_alloc` on `malloc` or `@no_io` on `printf` MUST still fail!
            self.assert_check_fails(
                """@no_alloc
extern "C" fn malloc(n: usize) -> *mut u8
@no_alloc
fn bad(n: usize) -> *mut u8 { return unsafe { malloc(n) } }
""",
                "E0219",
                "malloc",
            )
            self.assert_check_fails(
                """@no_io
extern "C" fn printf(fmt: *const u8) -> i32
@no_io
fn bad(p: *const u8) -> i32 { return unsafe { printf(p) } }
""",
                "E0238",
                "printf",
            )

            # 2. Missing summary: strictly constrained paths reject; normal path compiles & preserves provenance!
            for ann, err_code in (
                ("@pure", "E0209"),
                ("@no_io", "E0238"),
                ("@no_alloc", "E0219"),
                ("@no_panic", "E0239"),
            ):
                with self.subTest(missing_summary=ann):
                    src_file.write_text(
                        f"""package ffi_wave
extern "C" fn unknown_native_op(x: i64) -> i64
{ann}
pub fn constrained(x: i64) -> i64 {{ return unsafe {{ unknown_native_op(x) }} }}
fn main() -> i64 {{ return 0 }}
""",
                        encoding="utf-8",
                    )
                    res = run_kova(["check", str(src_file)], cwd=root)
                    comb = res.stdout + "\n" + res.stderr
                    self.assertNotEqual(res.returncode, 0, comb)
                    self.assertIn(f"[{err_code}]", comb)
                    self.assertIn("unknown_native_op", comb)

            # Normal unconstrained path preserves provenance in `--emit-analysis` and `kova query --json`
            normal_ffi = """package ffi_wave
extern "C" fn unknown_native_op(x: i64) -> i64
pub fn normal_caller(x: i64) -> i64 { return unsafe { unknown_native_op(x) } }
fn main() -> i64 { return 0 }
"""
            src_file.write_text(normal_ffi, encoding="utf-8")
            snap_file = root / "normal.json"
            chk_norm = run_kova(["check", str(src_file), f"--emit-analysis={snap_file}"], cwd=root)
            self.assertEqual(chk_norm.returncode, 0, chk_norm.stdout + chk_norm.stderr)
            snap = json.loads(snap_file.read_text(encoding="utf-8"))
            fn_norm = next(f for f in snap["functions"] if f["name"] == "normal_caller")
            self.assertTrue(fn_norm["effects"]["has_extern_c"], fn_norm["effects"])
            self.assertTrue(fn_norm["effects"]["has_unsafe"], fn_norm["effects"])
            self.assertTrue(
                any(c["callee"] and c["callee"].endswith("unknown_native_op") for c in fn_norm["calls"]),
                fn_norm["calls"],
            )
            q_norm = json.loads(run_kova(["query", "normal_caller", "--file", str(src_file), "--json"], cwd=root).stdout)
            self.assertEqual(q_norm["effects"]["inferred_facts"]["status"], "NOT_CHECKED")
            self.assertIn("callee_summaries", q_norm["evidence"]["missing_summaries"])

            # 3. `trusted_pure_ffi` allowlist permits @pure/@no_io, still rejects @no_alloc/@no_panic
            mod_file.write_text(
                'Mod {\n    name: "ffi_wave",\n    version: "0.1.0",\n'
                '    trusted_pure_ffi: ["unknown_native_op"],\n}\n',
                encoding="utf-8",
            )
            src_file.write_text(
                """package ffi_wave
extern "C" fn unknown_native_op(x: i64) -> i64
@pure
@no_io
pub fn ok_allowlisted(x: i64) -> i64 { return unsafe { unknown_native_op(x) } }
fn main() -> i64 { return 0 }
""",
                encoding="utf-8",
            )
            ok_al = run_kova(["check", str(src_file)], cwd=root)
            self.assertEqual(ok_al.returncode, 0, ok_al.stdout + ok_al.stderr)

            # Negative: `trusted_pure_ffi` does NOT silence `@no_alloc` or `@no_panic`!
            for neg_ann, neg_code in (("@no_alloc", "E0219"), ("@no_panic", "E0239")):
                with self.subTest(trusted_pure_ffi_still_rejects=neg_ann):
                    src_file.write_text(
                        f"""package ffi_wave
extern "C" fn unknown_native_op(x: i64) -> i64
{neg_ann}
pub fn bad_allowlisted(x: i64) -> i64 {{ return unsafe {{ unknown_native_op(x) }} }}
fn main() -> i64 {{ return 0 }}
""",
                        encoding="utf-8",
                    )
                    res_neg = run_kova(["check", str(src_file)], cwd=root)
                    comb_neg = res_neg.stdout + "\n" + res_neg.stderr
                    self.assertNotEqual(res_neg.returncode, 0, comb_neg)
                    self.assertIn(f"[{neg_code}]", comb_neg)
                    self.assertIn("unknown_native_op", comb_neg)

            # Negative: known effectful externs (`printf`, `malloc`) MUST remain rejected even if allowlisted!
            mod_file.write_text(
                'Mod {\n    name: "ffi_wave",\n    version: "0.1.0",\n'
                '    trusted_pure_ffi: ["printf", "malloc"],\n}\n',
                encoding="utf-8",
            )
            for ext_decl, call_expr, neg_ann, neg_code, sym in (
                ('extern "C" fn printf(fmt: *const u8) -> i32', "unsafe { printf(p) }", "@no_io", "E0238", "printf"),
                ('extern "C" fn malloc(n: usize) -> *mut u8', "unsafe { malloc(n) }", "@no_alloc", "E0219", "malloc"),
            ):
                with self.subTest(trusted_pure_ffi_blocks_known_effectful=sym):
                    if sym == "printf":
                        body_fn = f"{neg_ann}\npub fn bad_known(p: *const u8) -> i32 {{ return {call_expr} }}"
                    else:
                        body_fn = f"{neg_ann}\npub fn bad_known(n: usize) -> *mut u8 {{ return {call_expr} }}"
                    src_file.write_text(
                        f"package ffi_wave\n{ext_decl}\n{body_fn}\nfn main() -> i64 {{ return 0 }}\n",
                        encoding="utf-8",
                    )
                    res_k = run_kova(["check", str(src_file)], cwd=root)
                    comb_k = res_k.stdout + "\n" + res_k.stderr
                    self.assertNotEqual(res_k.returncode, 0, comb_k)
                    self.assertIn(f"[{neg_code}]", comb_k)
                    self.assertIn(sym, comb_k)

            # 4. Signature / ABI version mismatch rejected at call site (`E0202`) & caught by `kova diff effects`
            self.assert_check_fails(
                """extern "C" fn versioned_c_api(x: i32) -> i64
fn bad_sig(x: i64) -> i64 { return unsafe { versioned_c_api(x) } }
""",
                "E0202",
            )
            before_abi = """package ffi_abi
extern "C" fn native_v(x: i64) -> i64
pub fn wrapper(x: i64) -> i64 { return unsafe { native_v(x) } }
fn main() -> i64 { return 0 }
"""
            after_abi = """package ffi_abi
extern "C" fn native_v(x: i32) -> i64
pub fn wrapper(x: i32) -> i64 { return unsafe { native_v(x) } }
fn main() -> i64 { return 0 }
"""
            diff_res, diff = emit_and_diff(before_abi, after_abi, extra_diff_args=["--check-compat"])
            self.assertEqual(diff_res.returncode, 1, diff)
            self.assertEqual(diff["l3_abi_drifted"], 1, diff)

    def test_manifest_capabilities_never_conjure_handles_and_ffi_callback_escape_rejected(self) -> None:
        # 1. Manifest declaring `capabilities: ["io", "clock", "fs", "net"]` does NOT conjure
        #    capability handles or waive `@no_io` checks!
        with tempfile.TemporaryDirectory(prefix="kova_cap_manifest_") as tmp:
            root = Path(tmp)
            (root / "mod.kova").write_text(
                'Mod {\n    name: "cap_demo",\n    version: "0.1.0",\n'
                '    capabilities: ["io", "clock", "fs", "net"],\n}\n',
                encoding="utf-8",
            )
            src = root / "src" / "main.kova"
            src.parent.mkdir(parents=True)

            # Cannot conjure an undeclared capability handle (`io_handle`) from manifest alone
            src.write_text(
                """package cap_demo
pub struct IoHandle { fd: i64 }
fn read_with_cap(h: IoHandle) -> i64 { return h.fd }
fn bad_conjure() -> i64 { return read_with_cap(io_handle) }
""",
                encoding="utf-8",
            )
            r_conj = run_kova(["check", str(src)], cwd=root)
            self.assertNotEqual(r_conj.returncode, 0, r_conj.stdout + r_conj.stderr)

            # Manifest `capabilities: ["io"]` also does NOT waive `@no_io` on `context.io` / `println`!
            src.write_text(
                """package cap_demo
@no_io
fn still_no_io() -> void { println("manifest does not grant bypass") }
""",
                encoding="utf-8",
            )
            r_noio = run_kova(["check", str(src)], cwd=root)
            self.assertNotEqual(r_noio.returncode, 0, r_noio.stdout + r_noio.stderr)
            self.assertIn("[E0238]", r_noio.stdout + r_noio.stderr)

            # Explicit capability handle works cleanly
            src.write_text(
                """package cap_demo
pub struct IoHandle { fd: i64 }
fn read_with_cap(h: IoHandle) -> i64 { return h.fd }
fn main() -> i64 {
    let h = IoHandle { fd: 7 }
    assert_eq(read_with_cap(h), 7)
    return 0
}
""",
                encoding="utf-8",
            )
            r_ok = run_kova(["run", str(src)], cwd=root)
            self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)

        # 2. Callback escape across FFI boundary: `@effects_of` (E0973), `scoped fn` (E0933),
        #    capturing closure (E0977), suspending callback (E0976)
        self.assert_check_fails(
            """extern "C" fn register_cb(cb: extern "C" fn(i64) -> i64) -> void
@effects_of(cb)
fn bad_eff_escape(cb: extern "C" fn(i64) -> i64) -> void {
    unsafe { register_cb(cb) }
}
""",
            "E0973",
        )
        self.assert_check_fails(
            """extern "C" fn register_cb(cb: extern "C" fn(i64) -> i64) -> void
fn bad_scoped_escape(cb: scoped extern "C" fn(i64) -> i64) -> void {
    unsafe { register_cb(cb) }
}
""",
            "E0933",
        )
        self.assert_check_fails(
            """extern "C" fn register_cb(cb: extern "C" fn(i64) -> i64) -> void
fn bad_capture_escape(bias: i64) -> void {
    unsafe { register_cb(|x| x + bias) }
}
""",
            "E0977",
        )
        self.assert_check_fails(
            """extern "C" fn register_cb(cb: extern "C" fn(i64) -> i64) -> void
fn susp_fn(x: i64) -> i64 { yield(); return x }
fn bad_susp_escape() -> void {
    unsafe { register_cb(susp_fn) }
}
""",
            "E0976",
        )

    def test_blocking_ffi_vs_language_suspension_honestly_distinguished(self) -> None:
        code = """package ffi_vs_susp
extern "C" fn c_blocking_poll(fd: i32, timeout_ms: i32) -> i32

pub fn blocking_ffi_call(fd: i32) -> i32 {
    return unsafe { c_blocking_poll(fd, 100) }
}

pub fn lang_suspend_call(x: i64) -> i64 {
    yield()
    return x + 1
}

fn main() -> i64 { return 0 }
"""
        with tempfile.TemporaryDirectory(prefix="kova_block_vs_susp_") as tmp:
            root = Path(tmp)
            src = root / "cmp.kova"
            src.write_text(code, encoding="utf-8")
            snap_path = root / "cmp.json"
            chk = run_kova(["check", str(src), f"--emit-analysis={snap_path}"], cwd=root)
            self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            by_name = {f["name"]: f for f in snap["functions"]}

            # Blocking FFI: flagged as extern C / may_io / direct ABI, NOT falsely claimed as language suspend!
            blk = by_name["blocking_ffi_call"]["effects"]
            self.assertTrue(blk["has_extern_c"], blk)
            self.assertTrue(blk["may_io"], blk)
            self.assertFalse(blk["may_suspend"], blk)
            self.assertEqual(blk["l3_entry_abi"], "direct", blk)

            # Language suspension: NOT extern C, IS may_suspend, IS resumable_l1_anchored!
            susp = by_name["lang_suspend_call"]["effects"]
            self.assertFalse(susp["has_extern_c"], susp)
            self.assertTrue(susp["may_suspend"], susp)
            self.assertEqual(susp["l3_entry_abi"], "resumable_l1_anchored", susp)

            # `kova query --json` honestly marks blocking_ffi_call as NOT_CHECKED (unmodeled FFI),
            # while lang_suspend_call is CHECKED with `may_suspend`!
            q_blk = json.loads(run_kova(["query", "blocking_ffi_call", "--file", str(src), "--json"], cwd=root).stdout)
            q_susp = json.loads(run_kova(["query", "lang_suspend_call", "--file", str(src), "--json"], cwd=root).stdout)
            self.assertEqual(q_blk["effects"]["inferred_facts"]["status"], "NOT_CHECKED")
            self.assertIn("callee_summaries", q_blk["evidence"]["missing_summaries"])
            self.assertNotIn("may_suspend", q_blk["effects"]["inferred_may"])
            self.assertEqual(q_susp["effects"]["inferred_facts"]["status"], "CHECKED")
            self.assertIn("may_suspend", q_susp["effects"]["inferred_may"])

            # `kova diff effects --top-unknowns` surfaces blocking FFI as unmodeled_ffi blocker
            diff_res = run_kova(["diff", "effects", str(snap_path), str(snap_path), "--top-unknowns"], cwd=root)
            self.assertEqual(diff_res.returncode, 0, diff_res.stdout + diff_res.stderr)
            diff_j = json.loads(diff_res.stdout)
            self.assertTrue(
                any(u["callee_symbol"].endswith("c_blocking_poll") and u["is_unmodeled_ffi"] for u in diff_j["top_unknowns"]),
                diff_j["top_unknowns"],
            )


# ── [P1 · 33] KOV-1864: Cross-Package Effect Summaries & Public Guarantees ───


class TestKov1864CrossPackageSummariesAndGuarantees(EffectsTestBase):
    def test_fixed_consumer_across_provider_body_guarantee_and_metadata_mutations(self) -> None:
        consumer_code = """package consumer
import provider.{stable_api, unannotated_helper, poly_apply}

@pure
@no_io
@no_alloc
@no_panic
@no_suspend
pub fn use_stable(x: i64) -> i64 {
    return stable_api(x)
}

@no_io
pub fn use_unannotated(x: i64) -> i64 {
    return unannotated_helper(x)
}

@no_io
pub fn use_poly(x: i64) -> i64 {
    return poly_apply(x, |v| v + 1)
}
"""
        provider_v1 = """package provider

@pure
@no_io
@no_alloc
@no_panic
@no_suspend
pub fn stable_api(x: i64) -> i64 {
    return x + 1
}

pub fn unannotated_helper(x: i64) -> i64 {
    return x + 2
}

@effects_of(cb)
pub fn poly_apply(x: i64, cb: fn(i64) -> i64) -> i64 {
    return cb(x)
}
"""
        # v2: Provider implementation-only body refactor (preserves all public guarantees)
        provider_v2_impl_only = """package provider

@pure
@no_io
@no_alloc
@no_panic
@no_suspend
pub fn stable_api(x: i64) -> i64 {
    let tmp = x * 2
    return tmp - x + 1
}

pub fn unannotated_helper(x: i64) -> i64 {
    println("internal impl now logs")
    return x + 2
}

@effects_of(cb)
pub fn poly_apply(x: i64, cb: fn(i64) -> i64) -> i64 {
    return cb(x)
}
"""
        # v3: Provider weakens public guarantee on `stable_api` (drops `@no_io` & `@pure`) and drops `@effects_of(cb)`
        provider_v3_weakened = """package provider

@no_alloc
@no_panic
@no_suspend
pub fn stable_api(x: i64) -> i64 {
    println("now performs io")
    return x + 1
}

pub fn unannotated_helper(x: i64) -> i64 {
    return x + 2
}

pub fn poly_apply(x: i64, cb: fn(i64) -> i64) -> i64 {
    return cb(x)
}
"""
        with tempfile.TemporaryDirectory(prefix="kova_xpkg_wave_") as tmp:
            root = Path(tmp)
            # Separate directories (simulating separate worktrees/versions)
            d1 = root / "v1"
            d2 = root / "v2"
            d3 = root / "v3"
            for d, prov in ((d1, provider_v1), (d2, provider_v2_impl_only), (d3, provider_v3_weakened)):
                d.mkdir()
                (d / "provider.kova").write_text(prov, encoding="utf-8")
                (d / "consumer.kova").write_text(consumer_code, encoding="utf-8")

            # 1. Baseline v1: consumer checks cleanly; `kova query --json` separates public vs inferred!
            c1 = run_kova(["check", str(d1 / "consumer.kova")], cwd=d1)
            self.assertEqual(c1.returncode, 0, c1.stdout + c1.stderr)
            a1 = root / "prov_v1.json"
            p1_chk = run_kova(["check", str(d1 / "provider.kova"), f"--emit-analysis={a1}"], cwd=d1)
            self.assertEqual(p1_chk.returncode, 0, p1_chk.stdout + p1_chk.stderr)

            q_stable = json.loads(run_kova(["query", "stable_api", "--file", str(d1 / "provider.kova"), "--json"], cwd=d1).stdout)
            q_unann = json.loads(run_kova(["query", "unannotated_helper", "--file", str(d1 / "provider.kova"), "--json"], cwd=d1).stdout)
            self.assertEqual(
                set(q_stable["effects"]["public_guarantees"]),
                {"no_io", "no_global_mut", "no_alloc", "no_suspend", "no_panic"},
            )
            # Inferred implementation effects NEVER silently upgrade to public guarantees!
            self.assertEqual(q_unann["effects"]["public_guarantees"], [])
            self.assertEqual(
                set(q_unann["effects"]["inferred_facts"]["guaranteed_no"]),
                {"no_io", "no_global_mut", "no_alloc", "no_suspend", "no_panic"},
            )

            # 2. v1 -> v2 (impl-only change; unannotated_helper starts logging):
            #    - `kova diff effects --check-compat` stays COMPATIBLE (unannotated_helper had NO public guarantee!)
            #    - `kova check consumer` pinpoints `use_unannotated -> unannotated_helper` with E0238!
            a2 = root / "prov_v2.json"
            p2_chk = run_kova(["check", str(d2 / "provider.kova"), f"--emit-analysis={a2}"], cwd=d2)
            self.assertEqual(p2_chk.returncode, 0, p2_chk.stdout + p2_chk.stderr)
            diff12_res = run_kova(["diff", "effects", str(a1), str(a2), "--check-compat"], cwd=root)
            self.assertEqual(diff12_res.returncode, 0, diff12_res.stdout + diff12_res.stderr)
            diff12 = json.loads(diff12_res.stdout)
            self.assertTrue(diff12["compatible"], diff12)
            self.assertEqual(diff12["public_promise_widened"], 0, diff12)

            c2 = run_kova(["check", str(d2 / "consumer.kova")], cwd=d2)
            c2_out = c2.stdout + "\n" + c2.stderr
            self.assertNotEqual(c2.returncode, 0, c2_out)
            self.assertIn("[E0238]", c2_out)
            self.assertIn("use_unannotated", c2_out)
            self.assertIn("unannotated_helper", c2_out)
            # `use_stable` and `use_poly` are NOT falsely flagged!
            self.assertNotIn("use_stable", c2_out)
            self.assertNotIn("use_poly", c2_out)

            # 3. v1 -> v3 (public guarantee weakened on `stable_api` & `@effects_of` dropped on `poly_apply`):
            #    - `kova diff effects --check-compat` FAILS with breaking counterexamples
            #    - `kova check --ci-governance` FAILS with E1905
            #    - `kova query --json` drops `no_io` / `no_global_mut` from `stable_api.public_guarantees`
            #    - `kova check consumer` pinpoints affected callers (`use_stable` AND `use_poly`)!
            a3 = root / "prov_v3.json"
            p3_chk = run_kova(["check", str(d3 / "provider.kova"), f"--emit-analysis={a3}"], cwd=d3)
            self.assertEqual(p3_chk.returncode, 0, p3_chk.stdout + p3_chk.stderr)
            diff13_res = run_kova(["diff", "effects", str(a1), str(a3), "--check-compat"], cwd=root)
            self.assertEqual(diff13_res.returncode, 1, diff13_res.stdout + diff13_res.stderr)
            diff13 = json.loads(diff13_res.stdout)
            self.assertFalse(diff13["compatible"], diff13)
            self.assertEqual(diff13["public_promise_widened"], 2, diff13)
            syms_changed = {c["symbol"]: c for c in diff13["changes"]}
            self.assertIn("no_io", syms_changed["provider.stable_api"]["lost_guarantees"])
            self.assertIn("pure", syms_changed["provider.stable_api"]["lost_guarantees"])
            self.assertIn("@effects_of", syms_changed["provider.poly_apply"]["counterexample"])

            gov_res, gov = run_governance_pair({"provider.kova": provider_v1}, {"provider.kova": provider_v3_weakened})
            self.assertEqual(gov_res.returncode, 1, gov)
            self.assertTrue(any(f["code"] == "E1905" for f in gov["findings"]), gov)

            q_stable_v3 = json.loads(run_kova(["query", "stable_api", "--file", str(d3 / "provider.kova"), "--json"], cwd=d3).stdout)
            self.assertNotIn("no_io", q_stable_v3["effects"]["public_guarantees"])
            self.assertNotIn("no_global_mut", q_stable_v3["effects"]["public_guarantees"])

            c3 = run_kova(["check", str(d3 / "consumer.kova")], cwd=d3)
            c3_out = c3.stdout + "\n" + c3.stderr
            self.assertNotEqual(c3.returncode, 0, c3_out)
            self.assertIn("use_stable", c3_out)
            self.assertIn("stable_api", c3_out)
            self.assertIn("use_poly", c3_out)
            self.assertIn("poly_apply", c3_out)

    def test_unreadable_corrupt_and_stale_external_summaries_report_honestly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova_stale_meta_") as tmp:
            root = Path(tmp)
            prov = root / "provider.kova"
            prov.write_text(
                """package provider
@pure
pub fn api(x: i64) -> i64 { return x + 1 }
""",
                encoding="utf-8",
            )

            # 1. Obtain live digest from `kova query --json`, then build stale & unreadable evidence files
            q_live = json.loads(run_kova(["query", "api", "--file", str(prov), "--json"], cwd=root).stdout)
            old_digest = q_live["evidence"]["source_digest"]
            self.assertEqual(len(old_digest), 64)

            stale_ev = root / "stale_evidence.json"
            stale_ev.write_text(
                json.dumps({
                    "source_digest": old_digest,
                    "symbols": {"provider.api": "VERIFIED"},
                }),
                encoding="utf-8",
            )
            corrupt_ev = root / "corrupt_evidence.json"
            corrupt_ev.write_text("{ truncated invalid json", encoding="utf-8")

            # Mutate provider source so `old_digest` is now STALE!
            prov.write_text(
                """package provider
@pure
pub fn api(x: i64) -> i64 { return x + 2 }
""",
                encoding="utf-8",
            )
            q_stale = json.loads(
                run_kova(["query", "api", "--file", str(prov), "--json", "--evidence", str(stale_ev)], cwd=root).stdout
            )
            self.assertEqual(q_stale["evidence"]["freshness"], "STALE", q_stale["evidence"])
            self.assertTrue(q_stale["evidence"]["stale"], q_stale["evidence"])
            self.assertEqual(q_stale["evidence"]["coverage"], "PARTIAL", q_stale["evidence"])
            self.assertEqual(q_stale["evidence"]["analyses"]["contracts_formal"], "NOT_CHECKED")

            q_corrupt = json.loads(
                run_kova(["query", "api", "--file", str(prov), "--json", "--evidence", str(corrupt_ev)], cwd=root).stdout
            )
            self.assertEqual(q_corrupt["evidence"]["freshness"], "MISSING", q_corrupt["evidence"])
            self.assertIn("verify_evidence", q_corrupt["evidence"]["missing_summaries"])
            self.assertEqual(q_corrupt["evidence"]["analyses"]["contracts_formal"], "NOT_CHECKED")

            # 2. Unreadable / corrupt `.bmeta` external metadata rejected by `kova check` (never assumed pure!)
            bad_bmeta_dir = root / "bad_bmeta"
            bad_bmeta_dir.mkdir()
            (bad_bmeta_dir / "extprov.bmeta").write_text("{ not valid bmeta json", encoding="utf-8")
            (bad_bmeta_dir / "main.kova").write_text(
                """package consumer
import extprov.{api}
@pure
fn main() -> i64 { return api(1) }
""",
                encoding="utf-8",
            )
            r_bmeta = run_kova(["check", str(bad_bmeta_dir / "main.kova")], cwd=bad_bmeta_dir)
            self.assertNotEqual(r_bmeta.returncode, 0, r_bmeta.stdout + r_bmeta.stderr)

            # 3. `kova diff effects` rejects unreadable/corrupt snapshots and flags coverage drop on uncovered snapshots
            good_snap = root / "good.json"
            chk_g = run_kova(["check", str(prov), f"--emit-analysis={good_snap}"], cwd=root)
            self.assertEqual(chk_g.returncode, 0, chk_g.stdout + chk_g.stderr)
            bad_snap = root / "bad.json"
            bad_snap.write_text("{corrupt", encoding="utf-8")
            r_bad_diff = run_kova(["diff", "effects", str(good_snap), str(bad_snap), "--check-compat"], cwd=root)
            self.assertNotEqual(r_bad_diff.returncode, 0, r_bad_diff.stdout + r_bad_diff.stderr)

            uncovered_snap = root / "uncovered.json"
            snap_obj = json.loads(good_snap.read_text(encoding="utf-8"))
            for fn_row in snap_obj["functions"]:
                fn_row["analysis_covered"] = False
            uncovered_snap.write_text(json.dumps(snap_obj), encoding="utf-8")
            r_uncov = run_kova(["diff", "effects", str(good_snap), str(uncovered_snap), "--check-compat"], cwd=root)
            self.assertEqual(r_uncov.returncode, 1, r_uncov.stdout + r_uncov.stderr)
            uncov_j = json.loads(r_uncov.stdout)
            self.assertFalse(uncov_j["compatible"], uncov_j)
            self.assertGreaterEqual(uncov_j["analysis_coverage_dropped"], 1, uncov_j)

            # 3b. `.bmeta`-shaped snapshot (`summary.fns` fallback path in `der_parse_analysis_snapshots`)
            #     MUST honor `analysis_covered: false` instead of hardcoding `true`!
            bmeta_before = root / "bmeta_before.json"
            bmeta_after = root / "bmeta_after.json"
            bmeta_before.write_text(
                json.dumps(
                    {
                        "summary": {
                            "package": "bmeta_pkg",
                            "fns": [{"name": "api", "effect_mask": 0, "analysis_covered": True}],
                            "methods": [],
                        }
                    }
                ),
                encoding="utf-8",
            )
            bmeta_after.write_text(
                json.dumps(
                    {
                        "summary": {
                            "package": "bmeta_pkg",
                            "fns": [{"name": "api", "effect_mask": 0, "analysis_covered": False}],
                            "methods": [],
                        }
                    }
                ),
                encoding="utf-8",
            )
            r_bmeta_diff = run_kova(
                ["diff", "effects", str(bmeta_before), str(bmeta_after), "--check-compat"],
                cwd=root,
            )
            self.assertEqual(r_bmeta_diff.returncode, 1, r_bmeta_diff.stdout + r_bmeta_diff.stderr)
            bmeta_j = json.loads(r_bmeta_diff.stdout)
            self.assertFalse(bmeta_j["compatible"], bmeta_j)
            self.assertGreaterEqual(bmeta_j["analysis_coverage_dropped"], 1, bmeta_j)

            # 4. `kova inspect ai-context` unconditionally reports `["UNKNOWN"]` when facts/summaries are unavailable
            #    (checked via `--format=json` on a file with syntax/semantic error so body facts are unavailable)
            broken = root / "broken_summary.kova"
            broken.write_text(
                """package broken_meta
pub fn stale_caller(x: i64) -> i64 {
    return missing_external_pkg_fn(x)
}
""",
                encoding="utf-8",
            )
            insp = run_kova(["inspect", "ai-context", str(broken), "--format=json"], cwd=root)
            self.assertEqual(insp.returncode, 0, insp.stdout + insp.stderr)
            self.assertTrue(insp.stdout.strip(), insp.stderr)
            ij = json.loads(insp.stdout)
            self.assertIs(ij["body_facts_available"], False, ij)
            self.assertEqual(ij["inferred_effects"], ["UNKNOWN"], ij)
            self.assertEqual(ij["call_graph"], ["UNKNOWN"], ij)
            self.assertEqual(ij["imports"], ["UNKNOWN"], ij)


if __name__ == "__main__":
    KOVA = find_kova_bin()
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-") and Path(sys.argv[1]).is_file():
        sys.argv.pop(1)
    unittest.main()
