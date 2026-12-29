#!/usr/bin/env python3
"""Exercise TODO execution and E1905 against disposable CLI fixtures."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


TRAP = 'assert_msg(false, "deliberate trap from TODO child")'
TESTS = f'''package isolation_test

@test
fn bare_test() {{ assert(true) }}

@test(
    "known trap",
    todo: "the contract is pending",
)
fn known_trap() {{ {TRAP} }}

@test(todo: "the Result contract is pending")
fn known_error() -> Result[void, i64] {{ return Err(7) }}

@test("green sibling")
fn green_sibling() {{ assert(true) }}
'''

BASE = '''package ratchet_fixture

// @governance-ack: previous independent review
@test("deleted case")
fn deleted_case() {}

@test("green case")
fn green_case() {}

@test("pending case", todo: "pending implementation")
fn pending_case() { assert(false) }

@cfg(target_os: "linux", pointer_width: 64)
@test
fn target_case() {}

@cfg(target_os: "macos", pointer_width: 64)
@test
fn target_case() {}

test "legacy case" { assert(true) }

fn unrestricted(x: i64) -> i64 { return x }

@requires(x >= 0 && x >= -1)
@ensures(result >= 0 && result <= 10)
fn bounded(x: i64) -> i64 { return x }

@invariant(self.value >= 0)
struct Bounded { value: i64 }
'''


def run(command, directory, environment, expected=None):
    result = subprocess.run(
        [str(part) for part in command], cwd=directory, env=environment,
        text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=120, check=False,
    )
    if expected is not None:
        assert result.returncode == expected, (command, result.returncode, result.stdout, result.stderr)
    return result


def run_bytes(command, directory, environment, expected=None):
    result = subprocess.run(
        [str(part) for part in command], cwd=directory, env=environment,
        capture_output=True, timeout=120, check=False,
    )
    if expected is not None:
        assert result.returncode == expected, (command, result.returncode, result.stdout, result.stderr)
    return result


def check_todo(compiler, directory, environment):
    tests_dir = directory / "tests"
    tests_dir.mkdir()
    (directory / "mod.kova").write_text('Mod {name: "todo_fixture", version: "0.1.0"}\n')
    source = tests_dir / "isolation_test.kova"
    source.write_text(TESTS)
    (tests_dir / "other_test.kova").write_text(
        'package other_test\n\n@test("green other file")\nfn other() { assert(true) }\n'
    )

    for arguments in [("test", source), ("test", "--batch")]:
        result = run((compiler, *arguments), directory, environment, expected=0)
        assert "[PASS] bare_test" in result.stdout, result.stdout
        assert "[PASS] green sibling" in result.stdout, result.stdout
        assert "[TODO/XFAIL] known trap: the contract is pending" in result.stdout, result.stdout
        assert "[TODO/XFAIL] known_error" in result.stdout, result.stdout
        assert result.stdout.count("[TODO/XFAIL]") == 2, result.stdout
        assert "deliberate trap from TODO child" not in result.stderr, result.stderr
        if "--batch" in arguments:
            assert "[PASS] green other file" in result.stdout, result.stdout

    # Force the KIR adapter. Both strings originate in frontend storage and
    # must survive teardown, linking and the isolated child invocation.
    source.write_text(
        TESTS.replace("known trap", "缺陷 🚧").replace("the contract is pending", "依赖待修复"),
        encoding="utf-8",
    )
    legacy = dict(environment, KEEL_FRONTEND_CACHE="1")
    result = run((compiler, "test", source), directory, legacy, expected=0)
    assert "[TODO/XFAIL] 缺陷 🚧: 依赖待修复" in result.stdout, result.stdout
    assert result.stdout.count("[TODO/XFAIL]") == 2, result.stdout

    source.write_text(TESTS.replace(TRAP, "assert(true)"))
    result = run((compiler, "test", source), directory, environment, expected=1)
    assert "E0829" in result.stderr and "Remove `todo:`" in result.stderr, result.stderr
    assert "[PASS] green sibling" in result.stdout, result.stdout
    assert "[TODO/XFAIL] known trap" not in result.stdout, result.stdout
    assert "[TODO/XFAIL] known_error" in result.stdout, result.stdout

    result = run((compiler, "test", source, "--format=agent"), directory, environment, expected=1)
    diagnostic, summary = map(json.loads, result.stdout.splitlines())
    assert summary["total_errors"] == 1 and summary["ok"] is False, summary
    assert diagnostic["code"] == "E0829" and "isolation_test.kova:" in diagnostic["loc"], diagnostic

    for declaration, diagnostic in (
        ('@test("empty", todo: "  ")', "non-empty quoted"),
        ('@test(todo: 3)', "non-empty quoted"),
        ('@test(todo: "one", todo: "two")', "duplicate `todo:`"),
        ('@fuzz(todo: "production")', "`@fuzz` is retired"),
        ('@deprecated(todo: "production")', "only supported on `@test`"),
        ('@todo("production")', "`@todo` is not supported"),
    ):
        source.write_text(f"{declaration}\nfn case() {{}}\n")
        result = run((compiler, "check", source), directory, environment, expected=1)
        assert diagnostic in result.stdout + result.stderr, (declaration, result.stdout, result.stderr)


def check_ratchet(compiler, directory, environment, governance_only=False):
    def git(*arguments):
        return run(("git", *arguments), directory, environment, expected=0).stdout.strip()

    def check(*base_args, expected=None):
        result = run((compiler, "check", "--ci-governance", "--json", *base_args), directory,
                     environment, expected=0 if expected is None else 1)
        report = json.loads(result.stdout)
        assert report["ok"] == (expected is None), report
        if expected is not None:
            assert all(f.get("reason") for f in report["findings"] if f["code"] == "E1905"), report
            assert any(f["code"] == "E1905" and expected in f["message"] for f in report["findings"]), report
        else:
            assert report["findings"] == [], report

    environment["CI"] = "true"
    evidence = directory / "evidence.json"
    evidence.write_text('{"diff":"not a Git baseline"}')
    missing = run((compiler, "check", "--ci", f"--governance-evidence={evidence}"),
                  directory, environment, expected=2)
    assert "Git worktree" in missing.stderr, missing
    evidence.unlink()
    git("init", "-q")
    git("config", "user.name", "Ratchet Test")
    git("config", "user.email", "ratchet@example.invalid")
    git("config", "commit.gpgsign", "false")
    source = directory / "tracked contract.kova"
    legacy = directory / "legacy.kova"
    contract_only = directory / "contract_only.kova"
    source.write_text(BASE)
    legacy.write_text("fn original_escape() { unsafe {} }\n")
    contract_only.write_text("@ensures(result >= 0)\nfn nonnegative() -> i64 { return 0 }\n")
    variants = directory / "variants.kova"
    linux = '@cfg(target_os: "linux", pointer_width: 64)\n'
    requires = "@requires(x > 0)\n"
    ensures = "@ensures(result == x)\n"
    identity = "fn identity(x: i64) -> i64 { return x }\n"
    other = '@cfg(target_os: "macos")\n' + requires + ensures + identity
    variants.write_text(linux + ensures + identity + other)
    relaxation = directory / "relaxation.kova"
    private = "@pure fn valid(x: i64) -> bool { return x >= 0 }\n"
    unused = "@pure fn ready() -> bool { return true }\n"
    checked = "fn checked(x: i64) {}\n"
    relaxation.write_text(private + unused + "@requires(valid(x))\n" + checked)
    git("add", ".")
    git("commit", "-qm", "verification baseline")
    base = git("rev-parse", "HEAD")
    explicit = ("--base-ref", base)
    check(*explicit)
    relaxation.write_text(unused + checked)
    check(*explicit)
    relaxation.write_text(private + unused.replace("true", "false") +
                          "@requires(valid(x))\n" + checked + "@requires(ready())\nfn added() {}\n")
    check(*explicit)
    git("checkout", base, "--", relaxation.name)
    invalid = run((compiler, "check", "--ack-all"), directory, environment, expected=2)
    assert "require --ci-governance" in invalid.stderr, invalid
    blanket = run((compiler, "check", "--ci-governance", "--ack-all", "--json", *explicit),
                  directory, environment, expected=1)
    findings = json.loads(blanket.stdout)["findings"]
    assert [(f["code"], f["scope"]) for f in findings] == [("E1901", "--ack-all")], findings

    if not governance_only:
        pattern = directory / "pattern.kova"
        pattern.write_text("fn f(n: u8) -> bool { return match n { 256 => true, _ => false } }")
        for flag in ("--json", "--format=agent"):
            result = run((compiler, "check", pattern, "--ci-governance", flag, *explicit),
                         directory, environment, expected=1)
            if flag == "--json":
                records = json.loads(result.stdout)["findings"]
            else:
                assert len(result.stdout.encode()) <= 1024
                *records, summary = map(json.loads, result.stdout.splitlines())
            assert any(r["code"] == "E0844" and r.get("origin_code") == "E0202"
                       and r.get("reason") == "literal_range" for r in records), records
        pattern.unlink()

    variants.write_text(linux + requires + ensures + identity + other)
    check(*explicit, expected="@requires on fn identity")
    agent = run((compiler, "check", "--ci-governance", "--format=agent", *explicit),
                directory, environment, expected=1)
    assert len(agent.stdout.encode()) <= 1024
    *records, summary = map(json.loads, agent.stdout.splitlines())
    assert summary["schema"] == "kova.agent/1"
    assert any(r["code"] == "E1905" and r["reason"] == "requires_strengthened" for r in records), records
    variants.write_text(linux + identity + other)
    check(*explicit, expected="@ensures on fn identity")
    variants.write_text('@cfg(pointer_width = 64)\n@cfg(target_os = "linux")\n' + ensures + identity + other)
    check(*explicit)
    # A guard change must not hide obligations on any overlapping variant.
    variants.write_text(requires + ensures + identity)
    check(*explicit, expected="@requires on fn identity")
    variants.write_text(ensures + identity + other)
    check(*explicit)
    variants.write_text(linux + identity + other)
    check(*explicit, expected="@ensures on fn identity")
    # Different OS values are disjoint; contracts on one do not affect the other.
    variants.write_text(linux + ensures + identity + other.replace(requires, ""))
    check(*explicit)
    git("checkout", base, "--", variants.name)

    declaration = "fn unrestricted(x: i64) -> i64 { return x }"
    source.write_text(BASE.replace(declaration, '@cfg(target_os: "linux")\n@requires(x > 0)\n' + declaration))
    check(*explicit, expected="@requires on fn ratchet_fixture::unrestricted")
    source.write_text(BASE)

    moved = directory / "moved.kova"
    source.write_text(BASE.replace(declaration, "") + "\n// @governance-ack: reviewed source removal\n")
    moved.write_text("package ratchet_fixture\n@requires(x > 0)\n" + declaration)
    check(*explicit, expected="@requires on fn ratchet_fixture::unrestricted")
    moved.write_text(moved.read_text() + "\n// @governance-ack: reviewed destination\n")
    check(*explicit, expected="@requires on fn ratchet_fixture::unrestricted")
    moved.unlink()
    source.write_text(BASE)

    removed = BASE.replace('@test("deleted case")\nfn deleted_case() {}\n', "")
    degraded = BASE.replace('@test("green case")', '@test("green case", todo: "known failure")')
    extra_unsafe = "\n@unsafe\nfn example_escape() {}\n"
    linux_cfg = '@cfg(target_os: "linux", pointer_width: 64)'
    for change, evidence in (
        (removed, "deleted_case"),
        (BASE.replace("fn deleted_case", "fn renamed_case"), "deleted_case"),
        (degraded, "downgraded green"),
        (BASE.replace('@test("green case")', '@cfg(target_os: "linux")\n@test("green case")'),
         "narrowed @cfg target coverage for @test fn ratchet_fixture::green_case"),
        (BASE.replace(linux_cfg, '@cfg(target_os: "linux", pointer_width: 64, target_arch: "aarch64")'),
         "narrowed @cfg target coverage for @test fn ratchet_fixture::target_case"),
        (BASE.replace(linux_cfg + "\n@test\nfn target_case() {}\n", ""),
         "narrowed @cfg target coverage for @test fn ratchet_fixture::target_case"),
        (BASE.replace('test "legacy case" { assert(true) }\n', ""),
         'removed or renamed test ratchet_fixture::"legacy case"'),
        (BASE.replace('test "legacy case" { assert(true) }', 'test "renamed legacy" { assert(true) }'),
         'removed or renamed test ratchet_fixture::"legacy case"'),
        (BASE.replace('test "legacy case"', '@cfg(target_os: "linux")\ntest "legacy case"'),
         'narrowed @cfg target coverage for test ratchet_fixture::"legacy case"'),
        (BASE.replace("@ensures(result >= 0 && result <= 10)\n", ""), "@ensures"),
        (BASE.replace(" && result <= 10", ""), "@ensures"),
        (BASE.replace("fn bounded(x: i64) -> i64 { return x }", "fn renamed_bounded(x: i64) -> i64 { return x }"),
         "@ensures on fn ratchet_fixture::bounded"),
        (BASE.replace("fn unrestricted", "@requires(x > 0)\nfn unrestricted"), "@requires on fn ratchet_fixture::unrestricted"),
        (BASE.replace("x >= -1)", "x >= -1 && x <= 10)"), "@requires on fn ratchet_fixture::bounded"),
        (BASE.replace("@invariant(self.value >= 0)\n", ""), "@invariant"),
        (BASE + extra_unsafe, "net increase in unsafe"),
        (BASE + "\n@allow(unused_binding)\nfn silenced() {}\n", "net increase in @allow"),
        (removed + "\n/*\n// @governance-ack: fake review\n*/\n", "deleted_case"),
    ):
        source.write_text(change)
        check(*explicit, expected=evidence)

    for change in (
        BASE.replace(" && x >= -1", ""),
        BASE.replace("@requires(x >= 0 && x >= -1)\n", ""),
        BASE + "\n@requires(x > 0)\nfn fresh(x: i64) -> i64 { return x }\n",
        BASE.replace("fn bounded", "@ensures(result == x)\nfn bounded"),
    ):
        source.write_text(change)
        check(*explicit)

    source.unlink()
    check(*explicit, expected="deleted_case")
    source.write_text(BASE)

    git("rm", "--", contract_only.name)
    check(*explicit, expected="@ensures on fn nonnegative")
    patch = run_bytes(("git", "-c", "core.quotePath=true", "diff", "--no-ext-diff", "--binary", base, "--"),
                      directory, environment, expected=0).stdout
    deletion_ack = {
        "ack_id": "approved-deletion",
        "baseline_sha": base,
        "author": "A. Reviewer",
        "reason": "Reviewed the tracked deletion",
        "scope": contract_only.name,
        "expires_epoch": int(time.time()) + 3600,
        "diff_sha256": hashlib.sha256(patch).hexdigest(),
    }
    acks = directory / "acks.json"
    environment["KOVA_CI_GOVERNANCE_ACKS"] = str(acks)
    for invalid in ("", "0" * 40):
        acks.write_text(json.dumps([{**deletion_ack, "baseline_sha": invalid}]))
        check(*explicit, expected="@ensures on fn nonnegative")
    acks.write_text(json.dumps([deletion_ack]))
    check(*explicit)
    contract_only.write_text("fn nonnegative() -> i64 { return -1 }\n" + extra_unsafe)
    check(*explicit, expected="@ensures on fn nonnegative")
    check(*explicit, expected="net increase in unsafe")
    acks.write_text(json.dumps([deletion_ack, {
        **deletion_ack, "ack_id": "escape-review", "scope": "verification:escape-hatches",
    }]))
    check(*explicit, expected="net increase in unsafe")

    # Git omits ignored replacements from both the diff and the untracked list.
    (directory / ".git" / "info" / "exclude").write_text(f"/{contract_only.name}\n")
    check(*explicit, expected="@ensures on fn nonnegative")
    check(*explicit, expected="net increase in unsafe")
    del environment["KOVA_CI_GOVERNANCE_ACKS"]
    git("checkout", base, "--", contract_only.name)

    source.write_text(BASE + extra_unsafe)
    legacy.write_text("fn original_escape() {}\n")
    check(*explicit)
    legacy.write_text("fn original_escape() { unsafe {} }\n")

    for change, expected in ((removed, "deleted_case"), (degraded, "downgraded green"),
                             (BASE.replace(" && result <= 10", ""), "@ensures"),
                             (BASE + extra_unsafe, "net increase in unsafe")):
        source.write_text(change + "\n// @governance-ack: self-approved\n")
        check(*explicit, expected=expected)

    source.write_text('@ensures(expr: "unknown()")\nfn legacy_expr() -> bool { return true }\n')
    strict = run((compiler, "check", source), directory, environment, expected=1)
    # Typed annotations remain supported. Legacy string arguments are rejected.
    diagnostic = strict.stdout + strict.stderr
    assert "E0891" in diagnostic and "legacy string contract" in diagnostic, diagnostic
    governed = run((compiler, "check", "--ci", "--json", *explicit), directory,
                   dict(environment, CI="false"), expected=1)
    assert any(f["code"] == "E0891" and "legacy expr" in f["message"]
               for f in json.loads(governed.stdout)["findings"]), governed.stdout
    card = json.loads(run((compiler, "explain", "E0891"), directory, environment, expected=0).stdout)
    assert "legacy expr:" in card["wrong"] and "typed contract" in card["right"], card
    assert "Metadata dependencies" in card["invariant"] and "rebuild" in card["right"], card
    graduated = BASE.replace(', todo: "pending implementation"', "").replace("assert(false)", "assert(true)")
    source.write_text(graduated + '\n@test(todo: "new contract")\nfn new_tracked_case() { assert(false) }\n')
    new_test = directory / "new_test.kova"
    new_test.write_text('@test("new contract", todo: "not implemented yet")\nfn new_case() { assert(false) }\n')
    check(*explicit)
    new_test.write_text(new_test.read_text() + "\nfn another_escape() { unsafe {} }\n")
    check(*explicit, expected="net increase in unsafe")
    new_test.unlink()
    source.write_text(BASE.replace("result <= 10", "result <= 10 && result != 5"))
    check(*explicit)
    source.write_text(BASE.replace(linux_cfg, '@cfg(pointer_width = 64)\n@cfg(target_os: "linux")'))
    check(*explicit)
    source.write_text(BASE.replace(linux_cfg, '@cfg(target_os: "linux")'))
    check(*explicit)

    source.write_text(degraded)
    git("commit", "-qam", "downgrade contract test")
    check(expected="downgraded green")  # HEAD~1 fallback
    git("commit", "--allow-empty", "-qm", "advance the branch tip")
    check()
    git("update-ref", "refs/heads/origin/main", base)
    check(expected="downgraded green")
    git("update-ref", "-d", "refs/heads/origin/main")
    git("update-ref", "refs/remotes/origin/main", base)
    check(expected="downgraded green")  # merge-base with origin/main wins



def check_cfg_and_special_predicate_contracts(compiler, directory, environment):
    def git(*arguments):
        return run(("git", *arguments), directory, environment, expected=0).stdout.strip()

    git("init", "-q")
    git("config", "user.name", "Ratchet Test")
    git("config", "user.email", "ratchet@example.invalid")
    git("config", "commit.gpgsign", "false")
    src = directory / "cfg_contracts.kova"
    base_src = (
        "package cfg_contracts\n\n"
        "@cfg(target_os: \"linux\")\n"
        "@requires(x >= 0)\n"
        "@ensures(r => (r | 1) > 0)\n"
        "pub fn mask_op(x: i64) -> i64 { return x | 1 }\n\n"
        "@cfg(target_os: \"macos\")\n"
        "@requires(x >= 0)\n"
        "@ensures(r => (r | 3) > 0)\n"
        "pub fn mask_op(x: i64) -> i64 { return x | 3 }\n"
    )
    src.write_text(base_src, encoding="utf-8")
    git("add", "cfg_contracts.kova")
    git("commit", "-qm", "base cfg contracts")
    base_sha = git("rev-parse", "HEAD")

    # Unchanged with special characters (| and :) must pass with zero findings.
    res_ok = run(
        (compiler, "check", "--ci-governance", "--json", f"--governance-base={base_sha}"),
        directory, environment, expected=0,
    )
    rep_ok = json.loads(res_ok.stdout)
    assert rep_ok["ok"] is True and rep_ok["findings"] == [], rep_ok

    # Weakening only the linux @cfg variant's @ensures must emit exact E1905 finding.
    src.write_text(base_src.replace("@ensures(r => (r | 1) > 0)", "@ensures(r => (r | 1) >= 0)"), encoding="utf-8")
    res_bad = run(
        (compiler, "check", "--ci-governance", "--json", f"--governance-base={base_sha}"),
        directory, environment, expected=1,
    )
    rep_bad = json.loads(res_bad.stdout)
    assert rep_bad["ok"] is False, rep_bad
    e1905_msgs = [f["message"] for f in rep_bad["findings"] if f["code"] == "E1905"]
    assert e1905_msgs == [
        'removed or changed @ensures on fn cfg_contracts::mask_op @cfg(3:5:linux,,,)'
    ], rep_bad


def main():
    compiler = Path(sys.argv[1]).resolve(strict=True)
    environment = os.environ.copy()
    for key in ("KOVA_CI_GOVERNANCE_BASE", "KOVA_CI_GOVERNANCE_ACKS", "KOVA_CI_GOVERNANCE_EVIDENCE",
                "GITHUB_BASE_SHA", "GITHUB_BASE_REF", "KEEL_PERSISTENT_TEST_HOST", "KOVA_PERSISTENT_TEST_HOST"):
        environment.pop(key, None)
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    with tempfile.TemporaryDirectory(prefix="kova-ratchet-") as temporary:
        work = Path(temporary)
        isolation = work / "isolation"
        governance = work / "governance"
        isolation.mkdir()
        governance.mkdir()
        governance_only = sys.argv[2:] == ["--governance-only"]
        if not governance_only:
            check_todo(compiler, isolation, environment)
        check_ratchet(compiler, governance, environment, governance_only)
        cfg_gov = work / "cfg_governance"
        cfg_gov.mkdir()
        check_cfg_and_special_predicate_contracts(compiler, cfg_gov, environment)


if __name__ == "__main__":
    main()
