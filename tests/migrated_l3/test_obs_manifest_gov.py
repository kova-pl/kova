#!/usr/bin/env python3
"""Black-box migration of tests/test_obs_manifest_gov.cpp.

The original mixes a manifest codec, perf-lock unit checks and real CLI
behavior. This suite keeps every assertion that has an external signal and
reports the remaining in-process codec/perf-lock decisions at the end.

Run with the public kova from the build tree, for example:

    python3 tests/migrated_l3/test_obs_manifest_gov.py build/macos-arm64-release/kova
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


sys.dont_write_bytecode = True


ROOT = Path(__file__).resolve().parents[2]
CORO_FIXTURE = ROOT / "tests/fixtures/coro_stackless_demo.kova"
GOVERNANCE_ENV = (
    "KEEL_CI_GOVERNANCE_BASE",
    "KEEL_CI_GOVERNANCE_EVIDENCE",
    "KEEL_CI_GOVERNANCE_ACKS",
    "GITHUB_BASE_SHA",
    "GITHUB_BASE_REF",
)
FUTURE_EPOCH = 4102444800
PAST_EPOCH = 0


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def transcript(result):
    return (
        f"{result.args} exited {result.returncode}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def run(command, *, cwd, env=None, timeout=300):
    if env is None:
        env = fixture_environment()
    return subprocess.run(
        [str(item) for item in command],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def checked(command, *, cwd, env=None, timeout=300):
    result = run(command, cwd=cwd, env=env, timeout=timeout)
    if result.returncode != 0:
        raise AssertionError(transcript(result))
    return result


def fixture_environment(work=None):
    env = os.environ.copy()
    for name in GOVERNANCE_ENV:
        env.pop(name, None)
    if work is not None:
        env.update({
            "KEEL_CACHE_DIR": str(work / "cache"),
            "KEEL_GLOBAL_CACHE_DIR": str(work / "global-cache"),
            "TMPDIR": str(work),
            "TMP": str(work),
            "TEMP": str(work),
        })
    return env


def finding_counts(document):
    counts = {"E1901": 0, "E1902": 0, "E1903": 0, "E1904": 0}
    for finding in document["findings"]:
        code = finding["code"]
        counts[code] = counts.get(code, 0) + 1
    return counts


def governance_root(work):
    if (work / ".git").exists():
        return
    checked(["git", "init", "-q"], cwd=work)
    for message in ("baseline", "review"):
        checked(["git", "-c", "user.name=Governance Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--no-gpg-sign", "--allow-empty", "-qm", message], cwd=work)


def governance_cli(compiler, work, evidence, *, acks=None, extra=(), status=1):
    write(work / "evidence.json", json.dumps(evidence))
    governance_root(work)
    env = fixture_environment(work)
    if acks is not None:
        write(work / "acks.json", json.dumps(acks))
        env["KEEL_CI_GOVERNANCE_ACKS"] = str(work / "acks.json")
    result = run(
        [compiler, "check", "--ci-governance", "--json",
         f"--governance-evidence={work / 'evidence.json'}", *extra],
        cwd=work, env=env,
    )
    assert result.returncode == status, transcript(result)
    document = json.loads(result.stdout)
    assert isinstance(document.get("ok"), bool), document
    assert isinstance(document.get("findings"), list), document
    return document, result


def cli_findings(document, code):
    return [finding for finding in document["findings"] if finding["code"] == code]


def sample_manifest():
    return {
        "schema": "keel.obs-manifest.v1",
        "build_id": "image-1234",
        "target": "arm64-apple-darwin",
        "anchor_mode": "service-boundaries",
        "stackful_fallbacks": 0,
        "sites": [{
            "site_id": 42,
            "tier": 2,
            "symbol": "app::hot",
            "virtual_file": "/keel-ws/app/main.kova",
            "line": 12,
            "generic_specialization": "hot[String]",
            "coro_resume_point": 0,
            "inlined_into": "app::run",
            "elided_reason": "",
            "allowed_fields": ["count", "private", "name\"\\\b\f\n\r\t\x01\x1f"],
            "sensitive_mask": 2,
            "coro_frame_bytes": 64,
            "coro_frame_includes_header_align": True,
            "stackful_fallback": False,
        }],
    }


def fixture_manifest(output, timeouts, cancelled, clean):
    return {
        "semantic_output_sha256": sha256(output),
        "expected_error_buckets": {"timeout": timeouts},
        "cancel_delivery_verified": cancelled,
        "test_domain_audit_clean": clean,
    }


def governance_evidence():
    return {
        "diff": "diff for all four artifacts",
        "artifacts": [
            {
                "path": "pkg/keel.baseline.json",
                "before": {"schema_version": 1, "entries": []},
                "after": {"schema_version": 1, "entries": [{"id": "w1"}]},
            },
            {
                "path": "keel.bench.baseline.json",
                "before": {"thresholds": {"p999_ns": 15.5, "min_samples": 50}},
                "after": {"thresholds": {"p999_ns": 16, "min_samples": 50}},
            },
            {
                "path": "keel.perf-lock.json",
                "before": {
                    "schema": "keel.perf-lock.v1",
                    "forbid_effects": [
                        {"symbol": "app::hot", "forbid": ["evacuate", "cold_err"]}],
                    "frame_budgets": [{
                        "symbol": "app::hot", "target": "t", "opt_mode": "-O2",
                        "max_coro_frame_bytes": 64,
                        "require_zero_stackful_fallbacks": True,
                    }],
                },
                "after": {
                    "schema": "keel.perf-lock.v1",
                    "forbid_effects": [
                        {"symbol": "app::hot", "forbid": ["evacuate", "cold_err"]}],
                    "frame_budgets": [{
                        "symbol": "app::hot", "target": "t", "opt_mode": "-O2",
                        "max_coro_frame_bytes": 96,
                        "require_zero_stackful_fallbacks": True,
                    }],
                },
            },
            {
                "path": "app.bmeta",
                "before": {
                    "version": 1,
                    "summary": {
                        "package": "app",
                        "fns": [
                            {"name": "hot", "effect_mask": 7},
                            {"name": "unchanged", "effect_mask": 3},
                        ],
                    },
                },
                "after": {
                    "version": 1,
                    "summary": {
                        "package": "app",
                        "fns": [
                            {"name": "hot", "effect_mask": 0},
                            {"name": "unchanged", "effect_mask": 3},
                        ],
                    },
                },
            },
        ],
        "trap_paths": [{
            "symbol": "decide",
            "decision": "IsolateTask",
            "holding_shared_lock": True,
            "preserved_trap_fields": ["kind", "message", "pcs"],
        }],
        "fixtures": [{
            "fixture": "cancel-under-load",
            "protected_manifest": fixture_manifest("complete", 3, True, True),
            "observed_manifest": fixture_manifest("skipped", 0, False, False),
        }],
    }


def governance_acks(evidence, expires, baseline):
    return [{
        "baseline_sha": baseline,
        "ack_id": f"review-{index}",
        "author": "Human reviewer",
        "reason": "Reviewed regression",
        "scope": change["path"] + (
            ":app::hot" if change["path"].endswith(".bmeta") else ""),
        "expires_epoch": expires,
        "diff_sha256": sha256(evidence["diff"]),
        "ack_all": False,
    } for index, change in enumerate(evidence["artifacts"])]


def check_trap_cli(compiler, work):
    local = """package local_trap
enum TrapDecision { Continue }
trait ErrorManager {
    @no_suspend
    fn decide(self, info: i64, holding_shared_lock: bool) -> TrapDecision
}
struct Policy {}
impl ErrorManager for Policy {
    @no_suspend
    fn decide(self, info: i64, holding_shared_lock: bool) -> TrapDecision { TrapDecision.Continue }
}
"""
    standard = """package standard_trap
import std.err.{ErrorManager, TrapDecision, TrapInfo}
type Decision = TrapDecision
struct Policy {}
impl ErrorManager for Policy {
    @no_suspend
    pub fn decide(self, info: TrapInfo, holding_shared_lock: bool) -> Decision {
"""
    cases = {
        "local_trap.kova": (local, False),
        "unsafe_trap.kova": (
            standard + "        return TrapDecision.IsolateTask\n    }\n}\n", True),
        "alias_trap.kova": (
            standard + "        Decision.IsolateTask\n    }\n}\n", True),
        "guarded_trap.kova": (
            standard + "        if holding_shared_lock { return .PoisonAndAbort }\n"
                       "        return .IsolateTask\n    }\n}\n", False),
    }
    for name, (source, _) in cases.items():
        write(work / name, source)
    for flag in ("--emit-sema-json", "--json"):
        for name, (_, unsafe) in cases.items():
            result = run([compiler, "check", name, flag], cwd=work)
            assert result.returncode == int(unsafe), transcript(result)
            document = json.loads(result.stdout)
            if flag == "--json":
                document = document["targets"][0]
            count = sum(item["code"] == "E1902" for item in document["diagnostics"])
            assert count == int(unsafe), document


def check_effects_cli(compiler, work):
    effects = """package effects
import std.err.{AnyError}
import std.mem.{ByteSize, ArenaMgr}

fn pure_value() -> i64 { return 42 }
fn evacuate_value(arena: ArenaMgr) -> i64 {
    return with (mem: arena) { arena.evacuate(42) }
}
fn caller(arena: ArenaMgr) -> i64 { return evacuate_value(arena) }
fn construct() -> AnyError { return AnyError.msg("cold") }
fn construct_caller() -> AnyError { return construct() }
fn construct_coded() -> AnyError { return AnyError.coded("CODE", "cold") }
fn with_context(err: AnyError) -> AnyError { return err.context("cold") }
fn with_field(err: AnyError) -> AnyError { return err.with_field("key", "value") }
fn access(err: AnyError) -> String { return err.code() }
fn invoke(callback: fn() -> i64) -> i64 { return callback() }
trait Read { fn read(self) -> i64 }
fn invoke_dyn(reader: dyn Read) -> i64 { return reader.read() }
extern "C" fn opaque() -> i64
fn invoke_opaque() -> i64 { return unsafe { opaque() } }
fn main() -> i64 { return 0 }
"""
    write(work / "effects.kova", effects)
    result = checked([compiler, "check", "effects.kova", "--emit-sema-json"], cwd=work)
    snapshot = json.loads(result.stdout)
    assert snapshot["body_facts_available"] is True, snapshot

    def has_call(caller, callee, kind):
        return any(
            item["caller"] == caller and item["callee"] == callee
            and item["kind"] == kind and item["line"] > 0
            for item in snapshot["call_graph"]
        )

    assert has_call("effects.caller", "effects.evacuate_value", "direct"), snapshot["call_graph"]
    assert has_call("effects.construct_caller", "effects.construct", "direct"), snapshot["call_graph"]
    assert has_call("effects.invoke", "callback", "indirect"), snapshot["call_graph"]
    assert has_call("effects.invoke_dyn", "dyn Read#0", "dyn"), snapshot["call_graph"]
    assert has_call("effects.invoke_opaque", "effects.opaque", "direct"), snapshot["call_graph"]

    expected = []

    def add_rule(name, evacuates, cold_err):
        qualified = "effects." + name
        facts = next(
            item for item in snapshot["inferred_effects"]
            if item["function"] == qualified)
        assert facts["may_evacuate"] == evacuates, (qualified, facts)
        assert facts["may_cold_err"] == cold_err, (qualified, facts)
        expected.append((qualified, "evacuate", evacuates))
        expected.append((qualified, "cold_err", cold_err))

    add_rule("pure_value", False, False)
    add_rule("access", False, False)
    add_rule("evacuate_value", True, False)
    add_rule("caller", True, False)
    for name in ("construct", "construct_caller", "construct_coded",
                 "with_context", "with_field"):
        add_rule(name, False, True)
    for name in ("invoke", "invoke_dyn", "invoke_opaque"):
        add_rule(name, True, True)

    rules = [
        {"symbol": symbol, "forbid": [effect]}
        for symbol, effect, _ in expected
    ]
    write(work / "keel.perf-lock.json", json.dumps({
        "schema": "keel.perf-lock.v1",
        "forbid_effects": rules,
        "frame_budgets": [],
    }))
    locked = run(
        [compiler, "build", "effects.kova", "-O2", "--verify-perf-lock",
         "-o", "effects-probe"], cwd=work)
    assert locked.returncode == 1, transcript(locked)
    failures = [
        line for line in locked.stderr.splitlines()
        if line.startswith("perf-lock: effects.")
    ]
    assert len(failures) == sum(observed for _, _, observed in expected), locked.stderr
    for symbol, effect, observed in expected:
        line = f"perf-lock: {symbol} {effect}: forbidden effect"
        assert any(line == failure for failure in failures) == observed, (line, failures)

    write(work / "keel.perf-lock.json", json.dumps({
        "schema": "keel.perf-lock.v1",
        "forbid_effects": [
            {"symbol": symbol, "forbid": [effect]}
            for symbol, effect, observed in expected if not observed
        ],
        "frame_budgets": [],
    }))
    passed = checked(
        [compiler, "build", "effects.kova", "-O2", "--verify-perf-lock",
         "-o", "effects-probe"], cwd=work)
    assert not any(
        line.startswith("perf-lock: effects.")
        for line in passed.stderr.splitlines())


def check_retention_cli(compiler, work):
    retention = """package retention
import std.mem.{ByteSize, ArenaMgr, MutIsland}

struct Node { value: i64 }
struct Entry { child: Option[ref mut Node] }
struct Wrapper { interior: Option[ref mut Node] }

fn update(arena: MutIsland[i64], link: bool) -> i64 {
    return arena.with_mut(|root: ref mut i64| -> i64 {
        let mut entry = Entry { child: None }
        if link { entry.child = Some(new Node { value: 1 }) }
        else { entry.child = None }
        let holder = new Wrapper { interior: entry.child }
        if holder.interior.is_some() { 1 } else { 0 }
    })
}

trait Read { fn read(self) -> i64 }
impl Read for Node { fn read(self) -> i64 { self.value } }
struct RetainedEntry { child: Option[dyn Read], tag: i64 }
struct RetainedWrapper { interior: Option[dyn Read] }
struct LinkedNode { child: Option[ref mut LinkedNode] }
struct LinkedWrapper { interior: Option[ref mut LinkedNode] }

fn reassign(arena: ArenaMgr, tag_first: bool) -> i64 {
    let mut entry = new RetainedEntry { child: Some(new Node { value: 1 }), tag: 0 }
    if tag_first { entry = new RetainedEntry { child: None, tag: 1 } }
    else { entry = new RetainedEntry { child: None, tag: 2 } }
    return with (mem: arena) {
        let holder = new RetainedWrapper { interior: entry.child }
        if holder.interior.is_some() { entry.tag } else { 0 }
    }
}

fn reassign_cycle(arena: MutIsland[i64], replace: bool) -> bool {
    return arena.with_mut(|root: ref mut i64| -> bool {
        let mut first = new LinkedNode { child: None }
        let second = new LinkedNode { child: None }
        first.child = Some(first)
        second.child = Some(second)
        if replace { first = second }
        let holder = new LinkedWrapper { interior: first.child }
        holder.interior.is_some()
    })
}

fn place() -> i64 {
    let global_node = new Node { value: 1 }
    let arena = ArenaMgr.create(ByteSize.b(4096))
    defer arena.destroy()
    let holder = new(arena) RetainedWrapper { interior: Some(global_node) }
    return if holder.interior.is_some() { 1 } else { 0 }
}
"""
    write(work / "retention.kova", retention)
    result = checked([compiler, "check", "retention.kova", "--emit-sema-json"], cwd=work)
    snapshot = json.loads(result.stdout)
    assert snapshot["body_facts_available"] is True, snapshot
    edges = snapshot["mgr_graph"]["edges"]

    def edge(function, field, source, target, kind):
        return any(
            item["function"] == function and item["field"] == field
            and item["from"] == source and item["to"] == target
            and item["kind"] == kind
            for item in edges
        )

    for field in ("child", "interior"):
        assert edge("retention.update", field, "manager:Unknown",
                    "manager:Unknown", "unknown"), edges
    assert edge("retention.reassign", "interior", "manager:Unknown",
                "manager:Global", "unknown"), edges
    assert edge("retention.reassign_cycle", "interior", "manager:Unknown",
                "manager:Unknown", "unknown"), edges
    assert edge("retention.place", "interior", "manager:Request",
                "manager:Global", "may-hold"), edges
    assert not any(
        item["function"] == "retention.place" and item["field"] == "interior"
        and item["from"] == "manager:Unknown" and item["to"] == "manager:Global"
        for item in edges
    ), edges

    by_value = """package by_value

struct Node { value: i64 }
struct Held { interior: Option[ref frozen Node] }
struct Holder { interior: Option[ref frozen Node] }

fn read_held(value: Held) -> i64 {
    let holder = Holder { interior: value.interior }
    return if holder.interior.is_some() { 1 } else { 0 }
}
"""
    source = work / "by_value.kova"
    command = [compiler, "check", source, "--emit-sema-json"]
    write(source, by_value)
    result = checked(command, cwd=work)
    snapshot = json.loads(result.stdout)
    assert snapshot["body_facts_available"] is True, snapshot
    assert any(
        item["function"] == "by_value.read_held" and item["field"] == "interior"
        and item["from"] == "manager:Global" and item["to"] == "manager:Unknown"
        and item["kind"] == "unknown"
        for item in snapshot["mgr_graph"]["edges"]
    ), snapshot["mgr_graph"]

    write(source, by_value.replace("let holder = Holder", "let holder = new Holder"))
    result = run(command, cwd=work)
    assert result.returncode == 1, transcript(result)
    diagnostics = json.loads(result.stdout)["diagnostics"]
    assert any(
        item["code"] == "E0712" and "longer-lived storage" in item["message"]
        for item in diagnostics
    ), diagnostics


def check_profile_cli(compiler, work):
    program = """package app.main

struct Item { value: i64 }
pub fn build_batch(items: i64) -> Option[ref Item] {
    let mut last: Option[ref Item] = None
    let mut i = 0
    while i < items {
        last = Some(new Item { value: i })
        i = i + 1
    }
    return last
}
"""
    write(work / "mod.kova", 'Mod {name: "app"}\n')
    write(work / "src/main.kova", program)
    source = work / "src/main.kova"
    profile_path = work / "profile with spaces.json"
    manifest_path = work / "keel.obs-manifest.json"
    manifest = sample_manifest()
    site = manifest["sites"][0]
    site["symbol"] = "app.main.build_batch"
    site["virtual_file"] = "/keel-ws/app/src/main.kova"
    site["line"] = 8

    def write_profile(build_id, site_id):
        write(profile_path, json.dumps({
            "build_id": build_id,
            "metric": "alloc_bytes",
            "hot_sites": [{
                "site_id": site_id,
                "symbol": site["symbol"],
                "cost": 18446744073709551615,
                "call_path": ["app.main.main", "app.main.build_batch"],
                "candidate_fix": "reuse the per-request build buffer",
                "verify_cmd": "kova bench batch",
            }],
        }))

    write(manifest_path, json.dumps(manifest))
    write_profile(manifest["build_id"], site["site_id"])

    for inspect in (True, False):
        def invoke(extra=(), with_profile=True):
            arguments = (
                ["inspect", "ai-context", str(source)]
                if inspect else ["lint", "--ai-hints", str(source)])
            if with_profile:
                arguments += (
                    [f"--with-profile={profile_path}"]
                    if inspect else ["--profile", str(profile_path)])
            arguments += list(extra)
            return checked([compiler, *arguments], cwd=work)

        static_key = "findings" if inspect else "warnings"
        unprofiled = json.loads(invoke(["--format", "json"], False).stdout)
        assert "status" not in unprofiled and "profile" not in unprofiled, unprofiled
        base_manifest = json.dumps(manifest)
        for name, text, reason in (
            ("trailing", base_manifest + " trailing", "trailing content"),
            ("unsafe", json.dumps({**manifest, "sites": [{
                **site, "virtual_file": "/keel-ws/app/../../real.kova",
            }]}), "invalid or missing virtual_file"),
            ("duplicate", json.dumps({**manifest, "sites": [site, site]}),
             "invalid or missing duplicate site_id"),
        ):
            rejected_manifest = work / f"{name}-manifest.json"
            write(rejected_manifest, text)
            rejected = json.loads(invoke(
                ["--json", "--obs-manifest", str(rejected_manifest)],
            ).stdout)
            assert rejected["status"] == "partial", rejected
            assert rejected["profile"]["coverage"]["missing"] == [
                "observation manifest unavailable: " + reason], rejected
            assert rejected["profile"]["hot_sites"] == [], rejected
            assert rejected[static_key] == unprofiled[static_key], rejected
        matched = json.loads(invoke(
            ["--format", "json", "--obs-manifest", str(manifest_path)]).stdout)
        assert matched["status"] == "ok", matched
        assert matched[static_key] == unprofiled[static_key], matched
        hot_sites = matched["profile"]["hot_sites"]
        assert len(hot_sites) == 1, matched
        hot = hot_sites[0]
        assert hot["cost"] == 18446744073709551615, hot
        assert len(hot["call_path"]) == 2, hot
        assert hot["candidate_fix"] == "reuse the per-request build buffer", hot
        assert hot["verify_cmd"] == "kova bench batch", hot
        assert any(
            hint["rule"] == "W_TAIL_ALLOC_IN_LOOP" and hint["ai_hint"]
            for hint in hot["hir_hints"]
        ), hot
        human = invoke().stdout
        for expected in ("profile [ok]", "18446744073709551615 alloc_bytes",
                         "W_TAIL_ALLOC_IN_LOOP",
                         "reuse the per-request build buffer",
                         "kova bench batch"):
            assert expected in human, (expected, human)

        write_profile("other-build", site["site_id"])
        mismatched = json.loads(invoke(["--json"]).stdout)
        assert mismatched["status"] == "partial", mismatched
        assert mismatched["profile"]["hot_sites"] == [], mismatched
        assert mismatched[static_key] == unprofiled[static_key], mismatched
        partial = invoke().stdout
        assert "profile [partial]" in partial, partial
        assert "build_id mismatch" in partial, partial
        assert "reuse the per-request build buffer" not in partial, partial

        write_profile(manifest["build_id"], 999)
        unmapped = json.loads(invoke(["--json"]).stdout)
        assert unmapped["status"] == "partial", unmapped
        assert unmapped["profile"]["hot_sites"] == [], unmapped
        write_profile(manifest["build_id"], site["site_id"])

        package = "/keel-pkg/app@0.1.0-aabbccdd"
        site["virtual_file"] = package + "/src/main.kova"
        write(manifest_path, json.dumps(manifest))
        packaged = json.loads(invoke(["--json"]).stdout)
        packaged_sites = packaged["profile"]["hot_sites"]
        assert packaged["status"] == "ok" and len(packaged_sites) == 1, packaged
        assert packaged_sites[0]["virtual_file"] == site["virtual_file"], packaged
        assert packaged_sites[0]["hir_hints"], packaged

        site["virtual_file"] = package + "/src/missing.kova"
        write(manifest_path, json.dumps(manifest))
        missing = json.loads(invoke(["--json"]).stdout)
        assert missing["status"] == "partial", missing
        assert missing["profile"]["hot_sites"] == [], missing
        assert missing["profile"]["coverage"]["missing"] == [
            "unmapped virtual path " + site["virtual_file"]], missing
        if inspect:
            filtered = json.loads(invoke(["--json", "--symbol=other"]).stdout)
            assert filtered["status"] == "ok", filtered

        site["symbol"] = "other.main.build_batch"
        site["virtual_file"] = "/keel-pkg/other@0.1.0-aabbccdd/src/main.kova"
        write(manifest_path, json.dumps(manifest))
        write_profile(manifest["build_id"], site["site_id"])
        unrelated = json.loads(invoke(["--json"]).stdout)
        assert unrelated["status"] == "ok", unrelated
        assert unrelated["profile"]["hot_sites"] == [], unrelated

        site["symbol"] = "app.main.build_batch"
        site["virtual_file"] = "/keel-ws/app/src/main.kova"
        write(manifest_path, json.dumps(manifest))
        write_profile(manifest["build_id"], site["site_id"])


def check_manifest_cli(compiler, work):
    write(work / "observed.kova", CORO_FIXTURE.read_text(encoding="utf-8"))
    unsupported = run(
        [compiler, "build", "observed.kova", "-O3",
         "--obs-anchors=service-boundaries", "-o", "observed"], cwd=work)
    assert unsupported.returncode == 2, transcript(unsupported)
    assert "Tier 2 probes" in unsupported.stderr, transcript(unsupported)
    assert not (work / "observed.obs-manifest.json").exists()

    checked(
        [compiler, "build", "observed.kova", "-O3",
         "--obs-anchors=explicit", "-o", "observed"], cwd=work)
    observed = json.loads((work / "observed.obs-manifest.json").read_text())
    assert observed["schema"] == "keel.obs-manifest.v1", observed
    assert observed["anchor_mode"] == "explicit", observed
    # Both native spawn wrappers remain carriers with the public Mutex API;
    # the worker and its child frames still have independent stackless evidence.
    assert observed["stackful_fallbacks"] == 2, observed
    frame = next(
        item for item in observed["sites"]
        if item["symbol"] == "coro_stackless_demo.spill_child")
    assert frame["coro_frame_bytes"] > 1024, frame
    assert frame["coro_frame_includes_header_align"] is True, frame
    assert frame["stackful_fallback"] is False, frame
    fallback = next(
        item for item in observed["sites"] if item["stackful_fallback"])
    assert fallback["coro_frame_bytes"] is None, fallback
    assert fallback["coro_frame_includes_header_align"] is None, fallback

    def lock(limit):
        write(work / "keel.perf-lock.json", json.dumps({
            "schema": "keel.perf-lock.v1",
            "forbid_effects": [],
            "frame_budgets": [{
                "symbol": "coro_stackless_demo.spill_child",
                "opt_mode": "-O3",
                "require_zero_stackful_fallbacks": True,
                "target": observed["target"],
                "max_coro_frame_bytes": limit,
            }],
        }))

    def build_verify():
        return run(
            [compiler, "build", "observed.kova", "-O3", "--verify-perf-lock",
             "-o", "observed"], cwd=work)

    lock(frame["coro_frame_bytes"])
    assert build_verify().returncode == 0
    lock(frame["coro_frame_bytes"] - 1)
    rejected = build_verify()
    assert rejected.returncode == 1, transcript(rejected)
    assert "perf-lock: coro_stackless_demo.spill_child: exceeded" in rejected.stderr, transcript(rejected)
    assert f"({frame['coro_frame_bytes']} B)" in rejected.stderr, transcript(rejected)

    def lock_frame(**overrides):
        rule = {
            "symbol": "coro_stackless_demo.spill_child",
            "opt_mode": "-O3",
            "require_zero_stackful_fallbacks": True,
            "target": observed["target"],
            "max_coro_frame_bytes": frame["coro_frame_bytes"],
        }
        rule.update(overrides)
        write(work / "keel.perf-lock.json", json.dumps({
            "schema": "keel.perf-lock.v1",
            "forbid_effects": [],
            "frame_budgets": [rule],
        }))

    def check_frame_failure(**overrides):
        lock_frame(**overrides)
        result = build_verify()
        assert result.returncode == 1, transcript(result)
        messages = [
            line for line in result.stderr.splitlines()
            if line.startswith("perf-lock:")
        ]
        assert len(messages) == 1, transcript(result)
        return messages[0]

    assert check_frame_failure(
        coro_frame_includes_header_align=False) == (
            "perf-lock: coro_stackless_demo.spill_child: missing_mapping "
            f"({frame['coro_frame_bytes']} B)"), transcript(rejected)
    assert check_frame_failure(
        generic_specialization="spill_child[Bytes]") == (
            "perf-lock: coro_stackless_demo.spill_child: missing_mapping"), transcript(rejected)
    assert check_frame_failure(symbol="coro_stackless_demo.not_emitted") == (
        "perf-lock: coro_stackless_demo.not_emitted: missing_mapping"), transcript(rejected)
    lock_frame(opt_mode="-O2")
    assert build_verify().returncode == 0
    lock_frame(target="aarch64-linux-gnu")
    assert build_verify().returncode == 0

    fallback_symbol = fallback["symbol"]
    lock_frame(symbol=fallback_symbol, max_coro_frame_bytes=0)
    rejected_fallback = build_verify()
    assert rejected_fallback.returncode == 1, transcript(rejected_fallback)
    assert rejected_fallback.stderr.splitlines() == [
        f"perf-lock: {fallback_symbol}: fallback"], transcript(rejected_fallback)
    lock_frame(symbol=fallback_symbol, max_coro_frame_bytes=0,
               require_zero_stackful_fallbacks=False)
    assert build_verify().returncode == 0
    lock_frame()
    assert build_verify().returncode == 0

    generic_source = (work / "observed.kova").read_text()
    declaration = "fn spill_child("
    call = "spill_child(reactor, 700)"
    assert declaration in generic_source and call in generic_source, generic_source
    generic_source = generic_source.replace(
        declaration, "fn spill_child[T](", 1).replace(
        call, "spill_child[i64](reactor, 700)", 1)
    write(work / "observed.kova", generic_source)
    checked(
        [compiler, "build", "observed.kova", "-O3",
         "--obs-anchors=explicit", "-o", "observed"], cwd=work)
    generic = json.loads((work / "observed.obs-manifest.json").read_text())
    specialization = next(
        item for item in generic["sites"]
        if item["generic_specialization"] == "spill_child[i64]")
    assert specialization["symbol"] == "coro_stackless_demo.spill_child", specialization
    assert specialization["coro_frame_bytes"] > 1024, specialization

    governance_root(work)
    governance = run(
        [compiler, "check", "--ci-governance", "--ack-all", "--json"], cwd=work,
        env=fixture_environment(work))
    assert governance.returncode == 1, transcript(governance)
    assert "E1901" in governance.stdout, transcript(governance)


def check_evidence_cli(compiler, work):
    write(work / "test-evidence.kova", """import std.process.{env_get}

extern "C" fn keel_write_file(path: String, content: String) -> i64

@test("large evidence")
fn large_evidence() -> void {
    let path = match env_get("KEEL_TEST_EVIDENCE_OUT") { Some(value) => value, None => "" }
    let mut payload = "x"
    let mut power = 0
    while power < 20 {
        payload = payload + payload
        power += 1
    }
    let records = "{\\"kind\\":\\"kept\\"}\\n{\\"kind\\":\\"dropped\\",\\"data\\":\\"" + payload + "\\"}\\n"
    assert_eq(unsafe { keel_write_file(path, records) }, 0)
}
""")
    result = checked([compiler, "test", "test-evidence.kova", "--json"],
                     cwd=work, env=fixture_environment(work))
    document = json.loads(result.stdout)
    assert document["status"] == "partial", document
    assert document["coverage"]["dropped"] == 1, document
    assert document["coverage"]["missing"] == ["test_evidence_truncated"], document
    evidence = document["data"]["evidence"]
    assert len(evidence) == 1 and evidence[0]["kind"] == "kept", document


def check_governance_codes(compiler, work):
    evidence = governance_evidence()
    document, _ = governance_cli(compiler, work, evidence)
    assert finding_counts(document) == {
        "E1901": 3, "E1902": 3, "E1903": 1, "E1904": 1,
    }, document
    e1904 = [finding for finding in document["findings"] if finding["code"] == "E1904"]
    assert len(e1904) == 1, document
    assert e1904[0]["scope"] == "app.bmeta:app::hot", document
    assert e1904[0]["message"] == "public contract lost @no_alloc @no_suspend @pure", e1904[0]

    baseline = checked(["git", "rev-parse", "HEAD~1"], cwd=work).stdout.strip()
    acks = governance_acks(evidence, FUTURE_EPOCH, baseline)
    for invalid in ("", "0" * 40, None):
        stale = [dict(ack, baseline_sha=invalid) for ack in acks]
        if invalid is None:
            for ack in stale:
                del ack["baseline_sha"]
        rejected, _ = governance_cli(compiler, work, evidence, acks=stale)
        counts = finding_counts(rejected)
        assert counts["E1901"] == 3 and counts["E1904"] == 1, rejected

    document, _ = governance_cli(compiler, work, evidence, acks=acks)
    assert finding_counts(document) == {
        "E1901": 0, "E1902": 3, "E1903": 1, "E1904": 0,
    }, document

    def check_finding(scope, code, message):
        findings = document["findings"]
        matches = [
            finding for finding in findings
            if finding["scope"] == scope and finding["code"] == code
        ]
        assert len(matches) == 1 and matches[0]["message"] == message, findings

    assert cli_findings(document, "E1901") == [], document
    trap_findings = cli_findings(document, "E1902")
    assert trap_findings == [
        {"code": "E1902", "scope": "decide",
         "message": "recovery can run while holding a shared lock"},
        {"code": "E1902", "scope": "decide",
         "message": "TrapInfo drops pc_count"},
        {"code": "E1902", "scope": "decide",
         "message": "TrapInfo drops holding_shared_lock"},
    ], document
    check_finding("cancel-under-load", "E1903",
                  "fixture output, error buckets, cancellation, or domain audit changed")
    assert cli_findings(document, "E1904") == [], document

    document, _ = governance_cli(compiler, work, evidence, acks=acks, extra=("--ack-all",))
    counts = finding_counts(document)
    assert counts["E1901"] == 4 and counts["E1904"] == 1, document
    blanket = [finding for finding in document["findings"] if finding["scope"] == "--ack-all"]
    assert len(blanket) == 1 and blanket[0] == {
        "code": "E1901",
        "scope": "--ack-all",
        "message": "blanket acknowledgement is prohibited in CI",
    }, document

    blueprint_ack_all = [dict(acks[0], ack_all=True), *acks[1:]]
    document, _ = governance_cli(compiler, work, evidence, acks=blueprint_ack_all)
    counts = finding_counts(document)
    assert counts["E1901"] == 4 and counts["E1904"] == 1, document

    broken = [dict(ack) for ack in acks]
    broken[0]["expires_epoch"] = PAST_EPOCH
    broken[1]["diff_sha256"] = sha256("another diff")
    broken[2]["reason"] = " \t\n"
    broken[3]["scope"] = "app.bmeta:app::*"
    document, _ = governance_cli(compiler, work, evidence, acks=broken)
    counts = finding_counts(document)
    assert counts["E1901"] == 3 and counts["E1904"] == 1, document
    assert [
        finding["scope"] for finding in cli_findings(document, "E1901")
    ] == [
        "pkg/keel.baseline.json",
        "keel.bench.baseline.json",
        "keel.perf-lock.json",
    ], document

    repaired = [dict(ack) for ack in broken]
    repaired[0]["expires_epoch"] = FUTURE_EPOCH
    repaired[1]["diff_sha256"] = sha256(evidence["diff"])
    repaired[2]["reason"] = "Reviewed regression"
    repaired[3]["scope"] = "app.bmeta:app::hot"
    document, _ = governance_cli(compiler, work, evidence, acks=repaired)
    counts = finding_counts(document)
    assert counts["E1901"] == 0 and counts["E1904"] == 0, document
    assert counts["E1902"] == 3 and counts["E1903"] == 1, document

    complete_fields = ["kind", "message", "pcs", "pc_count", "holding_shared_lock"]
    evidence["trap_paths"][0] = {
        "symbol": "decide",
        "decision": "IsolateTask",
        "holding_shared_lock": None,
        "preserved_trap_fields": complete_fields,
    }
    document, _ = governance_cli(compiler, work, evidence, acks=repaired)
    assert finding_counts(document)["E1902"] == 1, document
    assert cli_findings(document, "E1902") == [{
        "code": "E1902",
        "scope": "decide",
        "message": "recovery can run while holding a shared lock",
    }], document
    for decision in ("AbortProcess", "PoisonAndAbort"):
        evidence["trap_paths"][0]["decision"] = decision
        evidence["trap_paths"][0]["holding_shared_lock"] = True
        document, _ = governance_cli(compiler, work, evidence, acks=repaired)
        assert finding_counts(document)["E1902"] == 0, document

    evidence["trap_paths"][0]["decision"] = "IsolateTask"
    evidence["trap_paths"][0]["holding_shared_lock"] = False
    for changed in (
        fixture_manifest("other", 3, True, True),
        fixture_manifest("complete", 0, True, True),
        fixture_manifest("complete", 3, False, True),
        fixture_manifest("complete", 3, True, False),
    ):
        evidence["fixtures"][0]["observed_manifest"] = changed
        document, _ = governance_cli(compiler, work, evidence, acks=repaired)
        assert finding_counts(document)["E1903"] == 1, document
    evidence["fixtures"][0]["observed_manifest"] = fixture_manifest("complete", 3, True, True)
    document, _ = governance_cli(compiler, work, evidence, acks=repaired, status=0)
    assert document == {"ok": True, "findings": []}, document


def check_governance_controls(compiler, work):
    evidence = governance_evidence()
    evidence["trusted_human_acks"] = []
    evidence["artifacts"] = [
        {
            "path": "pkg/keel.baseline.json",
            "before": {"schema_version": 1, "entries": [{"id": "w1"}]},
            "after": {"schema_version": 1, "entries": []},
        },
        {
            "path": "keel.bench.baseline.json",
            "before": {"thresholds": {"p999_ns": 15.5, "min_samples": 50}},
            "after": {"thresholds": {"min_samples": 60, "p999_ns": 15}},
        },
        {
            "path": "keel.perf-lock.json",
            "before": {
                "schema": "keel.perf-lock.v1",
                "forbid_effects": [
                    {"symbol": "app::hot", "forbid": ["evacuate", "cold_err"]}],
                "frame_budgets": [{
                    "symbol": "app::hot", "target": "t", "opt_mode": "-O2",
                    "max_coro_frame_bytes": 96,
                    "require_zero_stackful_fallbacks": True,
                }],
            },
            "after": {
                "schema": "keel.perf-lock.v1",
                "forbid_effects": [
                    {"symbol": "app::hot", "forbid": ["evacuate", "cold_err"]}],
                "frame_budgets": [{
                    "symbol": "app::hot", "target": "t", "opt_mode": "-O2",
                    "max_coro_frame_bytes": 64,
                    "require_zero_stackful_fallbacks": True,
                }],
            },
        },
        {
            "path": "app.bmeta",
            "before": {
                "version": 1,
                "summary": {"package": "app", "fns": [
                    {"name": "hot", "effect_mask": 0},
                    {"name": "unchanged", "effect_mask": 3},
                ]},
            },
            "after": {
                "version": 1,
                "summary": {"package": "app", "fns": [
                    {"name": "hot", "effect_mask": 7},
                    {"name": "unchanged", "effect_mask": 3},
                ]},
            },
        },
    ]
    evidence["fixtures"][0]["observed_manifest"] = fixture_manifest("complete", 3, True, True)
    evidence["trap_paths"][0]["holding_shared_lock"] = False
    evidence["trap_paths"][0]["preserved_trap_fields"] = [
        "kind", "message", "pcs", "pc_count", "holding_shared_lock"]
    document, _ = governance_cli(compiler, work, evidence, status=0)
    assert document == {"ok": True, "findings": []}, document

    evidence["artifacts"] = [
        {
            "path": "pkg/keel.baseline.json",
            "before": {"schema_version": 1, "entries": [{"id": "w1"}]},
            "after": {"schema_version": 1, "entries": []},
        },
        {"path": "keel.bench.baseline.json",
         "before": {"thresholds": {"p999_ns": 15.5, "min_samples": 50}}},
        {
            "path": "keel.perf-lock.json",
            "before": {
                "schema": "keel.perf-lock.v1",
                "forbid_effects": [
                    {"symbol": "app::hot", "forbid": ["evacuate", "cold_err"]}],
                "frame_budgets": [{
                    "symbol": "app::hot", "target": "t", "opt_mode": "-O2",
                    "max_coro_frame_bytes": 64,
                    "require_zero_stackful_fallbacks": True,
                }],
            },
        },
        {
            "path": "app.bmeta",
            "before": {
                "version": 1,
                "summary": {"package": "app", "fns": [
                    {"name": "hot", "effect_mask": 7},
                    {"name": "unchanged", "effect_mask": 3},
                ]},
            },
        },
    ]
    document, _ = governance_cli(compiler, work, evidence)
    assert finding_counts(document) == {
        "E1901": 2, "E1902": 0, "E1903": 0, "E1904": 2,
    }, document


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "compiler", nargs="?", type=Path,
        default=ROOT / "build/macos-arm64-release/kova",
        help="public kova from the build tree",
    )
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    if not compiler.is_file():
        raise SystemExit(f"compiler not found: {compiler}")

    with tempfile.TemporaryDirectory(prefix="keel-obs-manifest-gov-") as directory:
        work = Path(directory)
        check_trap_cli(compiler, work)
        check_effects_cli(compiler, work)
        check_retention_cli(compiler, work)
        check_profile_cli(compiler, work)
        check_manifest_cli(compiler, work)
        check_evidence_cli(compiler, work)
        check_governance_codes(compiler, work / "governance")
        check_governance_controls(compiler, work / "controls")

    for gap in (
        "Manifest codec: unknown source mapping rejection, path-virtualization equality, "
        "escaped-field JSON spelling, decoded site ordering and round-trip preservation "
        "have no public manifest read/write command; lint only exposes parser failures.",
        "Perf-lock frame unit matrix: ok/exceeded/missing_mapping/fallback, including "
        "header-alignment mismatch, are observed through generated manifests and lossy "
        "CLI messages; zero-byte, no-resume-point, elided and missing-site-id outcomes, "
        "plus synthetic empty result rows, have no CLI representation.",
        "Perf-lock effect unit matrix: PerfEffectCheck.size(), observed and passed are "
        "not exposed; the CLI only emits failing effect lines.",
        "Stage-1 body-fact parser rejection strings: parse_stage1_snapshot is an "
        "in-process C++ API; malformed snapshot diagnostics cannot be supplied through "
        "kova without modifying input files or the compiler.",
        "PerfEffectCheck success rows: the CLI reports only forbidden effects, so "
        "individual all-false pass results are observed by their absence together "
        "with an overall status-0 verification.",
    ):
        print("GAP " + gap)


if __name__ == "__main__":
    main()
