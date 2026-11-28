"""Differential and standalone tests for DWU 156."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import importlib.util
from ipaddress import ip_network
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
CONTRACT = ROOT / "contracts" / "authority"
COMPILER = ROOT / "compiler" / "package-authority"
sys.path.insert(0, str(COMPILER))
import package_authority as candidate


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


reference = load_module("authority_reference", CONTRACT / "authority.py")
IMPLEMENTATIONS = (reference, candidate)


def fixture(name):
    return reference.load_json(CONTRACT / "fixtures" / f"{name}.json")


def request(package, boundary, domain, action, **resource):
    return {
        "schema": reference.REQUEST_SCHEMA, "package": package, "boundary": boundary,
        "domain": domain, "action": action, "resource": resource,
    }


def manifest(name, requires, **fields):
    return {
        "schema": reference.MANIFEST_SCHEMA, "name": name, "version": "1",
        "capabilities": [f".{domain}" for domain in requires], "requires": requires, **fields,
    }


def grant(allow, deny=(), **fields):
    return {
        "schema": reference.GRANT_SCHEMA, "id": "test-host",
        "boundaries": list(reference.BOUNDARIES), "allow": allow, "deny": list(deny), **fields,
    }


def fixture_request(case):
    return {"schema": reference.REQUEST_SCHEMA, **{
        key: case[key] for key in ("package", "boundary", "domain", "action", "resource")
    }}


def effective_grant(result):
    def atoms(capabilities):
        return sorted(reference.canonical_json(atom.to_dict()) for atom in capabilities)

    value = result.effective
    return None if value is None else (
        value.id, sorted(value.boundaries), atoms(value.allow),
        [(rule.id, sorted(rule.boundaries), atoms(rule.capabilities), rule.code, rule.message)
         for rule in value.denies],
    )


class DifferentialTests(unittest.TestCase):
    def assert_record_parity(self, expected, actual):
        self.assertEqual(reference.canonical_json(expected), candidate.canonical_json(actual))

    def test_every_request_fixture_on_every_boundary(self):
        logs = [impl.AuditLog() for impl in IMPLEMENTATIONS]
        manifests = []
        grants = []
        for impl in IMPLEMENTATIONS:
            packages = dict(impl.graph_from_file(CONTRACT / "fixtures/dependency_graph.json").packages)
            probe = impl.manifest_from_file(CONTRACT / "fixtures/probe_manifest.json")
            packages[probe.name] = probe
            manifests.append(packages)
            grants.append(impl.grant_from_file(CONTRACT / "fixtures/host_grant.json"))
        for case in fixture("requests")["cases"]:
            original = fixture_request(case)
            for boundary in reference.BOUNDARIES:
                with self.subTest(case=case["name"], boundary=boundary):
                    op = {**original, "boundary": boundary}
                    expected = reference.evaluate_request(op, manifests[0], grants[0], auditor=logs[0])
                    actual = candidate.evaluate_request(op, manifests[1], grants[1], auditor=logs[1], strict=True)
                    self.assert_record_parity(expected.to_dict(), actual.to_dict())
                    if boundary == case["boundary"]:
                        self.assertEqual("allow" if actual.allowed else actual.reason.code, case["expect"])
        self.assert_record_parity(logs[0].events, logs[1].events)
        self.assertEqual([event["sequence"] for event in logs[1].events], list(range(len(logs[1].events))))

    def test_graph_audit_and_full_compile_records(self):
        original = fixture("dependency_graph")
        diamond = deepcopy(original)
        diamond["packages"]["build_helper"]["deps"] = {"pixels": {"package": "pixel_core", "version": "2.0.1"}}
        diamond["packages"]["build_helper"]["requires"]["fs"].append(
            {"actions": ["read"], "paths": ["/workspace/assets/raw/**"]}
        )
        mismatch = deepcopy(diamond)
        mismatch["packages"]["workspace_app"]["capabilities"].remove(".proc")
        mismatch["packages"]["pixel_core"]["capabilities"].append(".env")

        expected_order = ["pixel_core", "image_codec", "build_helper", "workspace_app"]
        for raw in (original, diamond, mismatch):
            graphs = [impl.PackageGraph.from_dict(raw) for impl in IMPLEMENTATIONS]
            expected, actual = [impl.audit_package_graph(graph) for impl, graph in zip(IMPLEMENTATIONS, graphs)]
            self.assert_record_parity(expected, actual)
            self.assertEqual(actual["topological_order"], expected_order)
            if raw is not original:
                self.assertIn({
                    "capability": {"domain": "fs", "action": "read",
                                   "resource": {"type": "path", "path": "/workspace/assets/raw/**"}},
                    "packages": ["build_helper", "pixel_core"],
                }, actual["provenance"])
            if raw is mismatch:
                self.assertEqual([row["package"] for row in actual["diagnostics"]], ["pixel_core", "workspace_app"])

            denied = fixture("host_grant")
            denied["deny"].insert(0, {"domain": "fs", "actions": ["read"], "paths": ["/workspace/src/private"]})
            for policy in (fixture("host_grant"), denied, grant({}), grant({}, boundaries=["native_ui"])):
                for boundary in reference.BOUNDARIES:
                    results = []
                    for impl, graph in zip(IMPLEMENTATIONS, graphs):
                        host = impl.Grant.from_dict(policy)
                        log = impl.AuditLog()
                        op = request("workspace_app", "native_ui", "fs", "read", type="path", path="/workspace/src/main")
                        impl.evaluate_request(op, graph.packages, host, auditor=log)
                        results.append(impl.compile_check(graph, host, boundary, auditor=log).to_dict())
                    with self.subTest(policy=policy["id"], boundary=boundary, mismatch=raw is mismatch):
                        self.assert_record_parity(*results)
                        self.assertEqual(results[1]["audit_log"][1]["sequence"], 1)

    def test_delegation_fixtures_across_boundaries(self):
        fixtures = fixture("delegation")
        cases = [{"name": "narrow", "grant": fixtures["narrow"], "expect": "allow"}, *fixtures["escalations"]]
        for case in cases:
            for boundary in reference.BOUNDARIES:
                with self.subTest(case=case["name"], boundary=boundary):
                    results = []
                    for impl in IMPLEMENTATIONS:
                        parent, child = [
                            impl.Grant.from_dict(value) for value in (fixtures["parent"], case["grant"])
                        ]
                        results.append((
                            impl.capability_set_subset(parent.allow, child.allow),
                            impl.capability_set_subset(child.allow, parent.allow),
                            impl.delegate_grant(parent, child, boundary),
                        ))
                    expected, actual = results
                    self.assertEqual(expected[:2], actual[:2])
                    self.assert_record_parity(expected[2].to_dict(), actual[2].to_dict())
                    self.assertEqual(effective_grant(expected[2]), effective_grant(actual[2]))
                    if boundary == "mcp_test":
                        result = actual[2]
                        self.assertEqual("allow" if result.allowed else result.reason.code, case["expect"])

    def test_delegation_reacquisition_precedes_child_deny_at_other_retained_boundary(self):
        allow = {"net": [{"actions": ["connect"], "ports": [443], "hosts": ["*"]}]}
        deny = {"id": "numeric-suffix", "domain": "net", "actions": ["connect"],
                "ports": [443], "hosts": ["*.0.113.7"], "boundaries": ["native_ui"]}
        parent = grant(allow, [deny], boundaries=["mcp_test", "native_ui"])
        child_allow = {"net": [{"actions": ["connect"], "ports": [443], "cidrs": ["203.0.113.0/24"]}]}
        requested = grant(child_allow, [deny], id="plugin", boundaries=["mcp_test", "native_ui"])

        def delegate(raw_child, expected_code):
            results = [
                impl.delegate_grant(impl.Grant.from_dict(parent), impl.Grant.from_dict(raw_child), "mcp_test")
                for impl in IMPLEMENTATIONS
            ]
            self.assert_record_parity(*(result.to_dict() for result in results))
            self.assertEqual(effective_grant(results[0]), effective_grant(results[1]))
            self.assertEqual(results[1].reason and results[1].reason.code, expected_code)
            return results[1]

        result = delegate(requested, "explicit_denial")
        self.assertEqual(result.audit_event["deny_id"], deny["id"])
        dropped = {**requested, "boundaries": ["mcp_test"], "deny": []}
        self.assertEqual(delegate(dropped, None).effective.denies, ())
        expanded = {**dropped, "boundaries": ["mcp_test", "browser_vfs"]}
        delegate(expanded, "delegation_escalation")

    def test_boundary_and_denial_precedence_and_policy_codes(self):
        spawn = {"proc": [{"actions": ["spawn"], "programs": ["git"]}]}
        matching_deny = {"domain": "proc", "actions": ["spawn"], "programs": ["git"]}
        for code in ("explicit_denial", "host_policy", "sensitive_resource"):
            reason = {"code": code, "message": f"test {code} policy"}
            first = {**matching_deny, "reason": reason}
            second = {**matching_deny, "id": "second"}
            for requires, boundary, allow, expected in (
                ({}, "wasi", {}, "static_requirement_missing"),
                (spawn, "wasi", {}, "boundary_unavailable"),
                (spawn, "native_ui", {}, code),
                (spawn, "native_ui", spawn, code),
            ):
                with self.subTest(code=code, expected=expected):
                    op = request("probe", boundary, "proc", "spawn", type="program", program="git")
                    records = [
                        impl.evaluate_request(
                            op, impl.Manifest.from_dict(manifest("probe", requires)),
                            impl.Grant.from_dict(grant(allow, [first, second])),
                        ).to_dict()
                        for impl in IMPLEMENTATIONS
                    ]
                    self.assert_record_parity(*records)
                    self.assertEqual(records[1]["reason"]["code"], expected)
                    if expected == code:
                        self.assertEqual(records[1]["deny_id"], "test-host-deny-0")

    def test_network_selector_relations_in_both_directions(self):
        selectors = [
            ("hosts", "*"), ("hosts", "*.example.test"), ("hosts", "EXAMPLE.TEST"),
            ("hosts", "one.example.test"), ("hosts", "deep.one.example.test"),
            ("hosts", "*.0.113.7"), ("hosts", "203.0.113.7"), ("hosts", "2001:0DB8::1"),
            ("cidrs", "203.0.113.0/24"), ("cidrs", "203.0.113.8/29"),
            ("cidrs", "203.0.113.7/32"), ("cidrs", "2001:db8::/32"), ("cidrs", "::/0"),
            ("cidrs", "fe80::%en0/64"), ("cidrs", "fe80::%en1/64"), ("cidrs", "fe80::/64"),
        ]
        for a_field, a_value in selectors:
            for b_field, b_value in selectors:
                for b_port in (443, 8443):
                    values = []
                    for impl in IMPLEMENTATIONS:
                        allow = {"actions": ["connect"], a_field: [a_value], "ports": [443]}
                        requested = {"actions": ["connect"], b_field: [b_value], "ports": [b_port]}
                        args = grant({"net": [allow]}, [{"domain": "net", **allow}])
                        ceiling = impl.Grant.from_dict(args)
                        child = impl.Grant.from_dict(grant({"net": [requested]}))
                        decision = impl.authorize_capability(
                            manifest=None, grant=ceiling, boundary="wasi", capability=next(iter(child.allow)),
                        )
                        values.append((impl.capability_set_subset(ceiling.allow, child.allow), decision.to_dict()))
                    with self.subTest(allow=a_value, request=b_value, port=b_port):
                        self.assertEqual(values[0][0], values[1][0])
                        self.assert_record_parity(values[0][1], values[1][1])

    def test_graph_errors_agree_before_compile_authorization(self):
        for mutation, code in (
            (lambda packages: packages["pixel_core"].update(deps={"parent": {"package": "workspace_app"}}),
             "dependency_cycle"),
            (lambda packages: packages.pop("pixel_core"), "missing_dependency"),
            (lambda packages: packages["pixel_core"].update(version="2.0.2"), "dependency_version_mismatch"),
        ):
            raw = fixture("dependency_graph")
            mutation(raw["packages"])
            messages = []
            for impl in IMPLEMENTATIONS:
                graph = impl.PackageGraph.from_dict(raw)
                log = impl.AuditLog()
                with self.assertRaises(impl.AuthorityError) as audit:
                    impl.audit_package_graph(graph)
                with self.assertRaises(impl.AuthorityError) as build:
                    impl.compile_check(graph, impl.Grant.from_dict(grant({})), "mcp_test", auditor=log)
                self.assertEqual(str(audit.exception), str(build.exception))
                self.assertEqual(log.events, [])
                messages.append(str(audit.exception))
                if impl is candidate:
                    self.assertEqual(audit.exception.code, code)
            self.assertEqual(*messages)

    def test_malformed_selectors_are_rejected_by_both(self):
        malformed = {
            ("fs", "read", "paths"): ["relative", "/bad//path", "/x/./y", "/x/../y",
                                     r"/x\y", "/trailing/", "/star/*", "/**/x/**", "//**", "/nul\0"],
            ("proc", "spawn", "programs"): ["../git", "usr/bin/git", "git *", "/bad//git"],
            ("env", "read", "keys"): ["A**", "A*B", "A=value", "1A"],
            ("net", "connect", "hosts"): ["*.*.test", "*.test", "*.example.test.", "a*b.test",
                                         "test/addr", "space host", "-label.test"],
            ("net", "connect", "cidrs"): ["192.0.2.1/24", "203.0.113.0/33", "2001:db8::1/64",
                                         "2001:db8::/129", "not-a-network"],
            ("net", "connect", "ports"): [0, 65536, True, "443", 3.5],
        }
        for (domain, action, field), values in malformed.items():
            for item in values:
                scope = {"actions": [action], field: [item]}
                if domain == "net":
                    scope = {"hosts": ["*"], "ports": [443], **scope}
                for impl in IMPLEMENTATIONS:
                    with self.subTest(impl=impl.__name__, field=field, item=item):
                        with self.assertRaises(impl.AuthorityError):
                            impl.Manifest.from_dict(manifest("bad", {domain: [scope]}))
                        with self.assertRaises(impl.AuthorityError):
                            impl.Grant.from_dict(grant({}, [{"domain": domain, **scope}]))

    def test_unknown_fields_domains_and_duplicate_actions_are_rejected(self):
        good = manifest("probe", {"fs": [{"actions": ["read"], "paths": ["/"]}]})
        variants = [
            {**good, "extra": True},
            {**good, "capabilities": [".ffi"]}, {**good, "capabilities": [".unsafe"]},
            {**good, "capabilities": [".fs", ".fs"]},
            {**good, "requires": {**good["requires"], "ffi": []}},
            {**good, "requires": {"fs": [{"actions": ["read", ".READ"], "paths": ["/"]}]}},
            {**good, "requires": {"fs": [{"actions": ["read"], "paths": ["/"], "ports": [443]}]}},
        ]
        for raw in variants:
            for impl in IMPLEMENTATIONS:
                with self.subTest(impl=impl.__name__, raw=raw):
                    with self.assertRaises(impl.AuthorityError):
                        impl.Manifest.from_dict(raw)

    def test_payload_fields_and_wildcards_never_enter_audit(self):
        raw_manifest = fixture("probe_manifest")
        name = raw_manifest["name"]
        sentinel = "sensitive-value-037"
        bad_requests = [
            request(name, "mcp_test", "fs", "read", type="path", path="/workspace/secret", contents=sentinel),
            request(name, "mcp_test", "proc", "spawn", type="program", program="/usr/bin/git", argv=[sentinel]),
            request(name, "mcp_test", "env", "read", type="key", key="HOME", value=sentinel),
            request(name, "mcp_test", "net", "connect", type="host", host="*.example.test", port=443),
            request(name, "mcp_test", "env", "read", type="key", key="*"),
            request(name, "mcp_test", "proc", "spawn", type="program", program="/usr/bin/**"),
            request(name, "mcp_test", "fs", "read", type="path", path="/**"),
        ]
        for impl in IMPLEMENTATIONS:
            log = impl.AuditLog()
            probe = impl.Manifest.from_dict(raw_manifest)
            policy = impl.Grant.from_dict(fixture("host_grant"))
            for op in bad_requests:
                with self.subTest(impl=impl.__name__, domain=op["domain"]):
                    with self.assertRaises(impl.AuthorityError):
                        impl.evaluate_request(op, probe, policy, auditor=log)
            self.assertEqual(log.events, [])
            op = request(name, "mcp_test", "env", "read", type="key", key="HOME")
            with patch.dict(os.environ, {"HOME": sentinel}):
                record = impl.evaluate_request(op, probe, policy, auditor=log).to_dict()
            self.assertTrue(record["allowed"])
            self.assertNotIn(sentinel, impl.canonical_json(record))
            self.assertEqual(log.events[0]["sequence"], 0)


class CeilingTests(unittest.TestCase):
    def test_runtime_header_values_and_boundary_projection(self):
        rt_header = (ROOT / "include/keel/runtime/rt_core.h").read_text(encoding="utf-8")
        symbols = (
            "KEEL_CAP_FS_READ", "KEEL_CAP_FS_WRITE", "KEEL_CAP_NET_EGRESS",
            "KEEL_CAP_NET_LISTEN", "KEEL_CAP_SPAWN", "KEEL_CAP_ENV",
        )
        for symbol in symbols:
            match = re.search(rf"\b{symbol}\s*=\s*1u\s*<<\s*(\d+)\b", rt_header)
            self.assertIsNotNone(match, symbol)
            self.assertEqual(getattr(candidate, symbol), 1 << int(match[1]))
        policy = candidate.Grant.from_dict(fixture("host_grant"))
        for boundary, mask in (("mcp_test", 95), ("native_ui", 95), ("wasi", 79), ("browser_vfs", 71)):
            with self.subTest(boundary=boundary):
                self.assertEqual(candidate.runtime_ceiling(policy, boundary), mask)
        self.assertEqual(candidate.runtime_ceiling(candidate.Grant.from_dict(grant({}, boundaries=["wasi"])), "native_ui"), 0)
        with self.assertRaises(candidate.AuthorityError):
            candidate.runtime_ceiling(policy, "unknown")

    def test_each_action_projects_only_its_bit_and_denies_can_clear_it(self):
        cases = [
            ("fs", "read", "paths", "/workspace/**", candidate.KEEL_CAP_FS_READ),
            ("fs", "write", "paths", "/workspace/out", candidate.KEEL_CAP_FS_WRITE),
            ("net", "connect", "hosts", "a.test", candidate.KEEL_CAP_NET_EGRESS),
            ("net", "resolve", "hosts", "*.example.test", candidate.KEEL_CAP_NET_EGRESS),
            ("net", "listen", "hosts", "::1", candidate.KEEL_CAP_NET_LISTEN),
            ("proc", "spawn", "programs", "git", candidate.KEEL_CAP_SPAWN),
            ("env", "read", "keys", "IMAGE_*", candidate.KEEL_CAP_ENV),
        ]
        for domain, action, field, value, bit in cases:
            scope = {"actions": [action], field: [value]}
            if action in ("connect", "listen"):
                scope["ports"] = [443]
            allow = {domain: [scope]}
            deny = {"domain": domain, **scope, "boundaries": ["native_ui"]}
            with self.subTest(action=action, domain=domain):
                policy = candidate.Grant.from_dict(grant(allow, [deny]))
                self.assertEqual(candidate.runtime_ceiling(policy, "mcp_test"), bit)
                self.assertEqual(candidate.runtime_ceiling(policy, "native_ui"), 0)
                if action in ("listen", "spawn"):
                    self.assertEqual(candidate.runtime_ceiling(policy, "browser_vfs"), 0)

    def test_cidr_subtraction_matches_concrete_ipv4_authorizations(self):
        allow = {"net": [{"actions": ["connect"], "cidrs": ["203.0.113.0/28"], "ports": [443]}]}
        probe = reference.Manifest.from_dict(manifest("probe", allow))
        deny = {"domain": "net", "actions": ["connect"], "ports": [443]}
        lower = {**deny, "cidrs": ["203.0.113.0/29"]}
        upper = {**deny, "cidrs": ["203.0.113.8/29"]}
        mixed = [
            lower, {**deny, "cidrs": ["203.0.113.8/30", "203.0.113.12/31"]},
            {**deny, "hosts": ["203.0.113.14", "*.0.113.15"]},
        ]
        for rules in ([], [lower], [lower, upper], mixed, mixed[:-1], [{**upper, "ports": [8443]}, lower]):
            raw = grant(allow, rules)
            oracle = reference.Grant.from_dict(raw)
            allowed = any(
                reference.evaluate_request(
                    request("probe", "mcp_test", "net", "connect", type="host", host=str(address), port=443),
                    probe, oracle,
                ).allowed
                for address in ip_network("203.0.113.0/28")
            )
            mask = candidate.runtime_ceiling(candidate.Grant.from_dict(raw), "mcp_test")
            self.assertEqual(mask, candidate.KEEL_CAP_NET_EGRESS if allowed else 0, rules)

    def test_ipv6_cidr_union_and_exact_zone_coverage(self):
        allow = {"net": [{"actions": ["connect"], "cidrs": ["2001:db8::/32"], "ports": [443]}]}
        deny = {"domain": "net", "actions": ["connect"], "ports": [443]}
        halves = [{**deny, "cidrs": ["2001:db8::/33", "2001:db8:8000::/33"]}]
        self.assertEqual(candidate.runtime_ceiling(candidate.Grant.from_dict(grant(allow, halves)), "wasi"), 0)
        scope = {"actions": ["connect"], "cidrs": ["fe80::1/128"], "ports": [443]}
        raw = grant({"net": [scope]}, [{**deny, "hosts": ["fe80::1"]}])
        probe = reference.Manifest.from_dict(manifest("probe", {"net": [scope]}))
        op = request("probe", "wasi", "net", "connect", type="host", host="fe80::1%en0", port=443)
        self.assertTrue(reference.evaluate_request(op, probe, reference.Grant.from_dict(raw)).allowed)
        self.assertEqual(candidate.runtime_ceiling(candidate.Grant.from_dict(raw), "wasi"), candidate.KEEL_CAP_NET_EGRESS)

    def test_env_prefix_union_and_delegated_scope(self):
        from string import ascii_letters, digits

        allow = {"env": [{"actions": ["read"], "keys": ["A*"]}]}
        blocked = ["A", *["A" + char + "*" for char in ascii_letters + digits + "_.-"]]
        parent = candidate.Grant.from_dict(grant(allow))
        for keys, expected in ((blocked, 0), (blocked[:-1], candidate.KEEL_CAP_ENV)):
            child = candidate.Grant.from_dict(
                grant(allow, [{"domain": "env", "actions": ["read"], "keys": keys}], id="plugin")
            )
            result = candidate.delegate_grant(parent, child, "mcp_test")
            self.assertTrue(result.allowed)
            self.assertEqual(candidate.runtime_ceiling(result.effective, "mcp_test"), expected)


class StandaloneTests(unittest.TestCase):
    def run_cli(self, directory, *args, seed="1", text=True):
        return subprocess.run(
            [sys.executable, "-B", str(directory), *map(str, args)],
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONIOENCODING": "utf-8:surrogateescape"},
            capture_output=True, text=text, check=False,
        )

    def test_ipv6_zone_case_is_preserved_for_authorization(self):
        connect = {"actions": ["connect"], "ports": [443]}
        network = {"net": [{**connect, "cidrs": ["fe80::/64"]}]}
        probe = candidate.Manifest.from_dict(manifest("probe", network), strict=True)
        exact_host = {**connect, "hosts": ["fe80::1%Eth0"]}
        exact_allow = candidate.Grant.from_dict(grant({"net": [exact_host]}), strict=True)
        exact_deny = candidate.Grant.from_dict(grant(network, [{"domain": "net", **exact_host}]), strict=True)

        for policy, zone, reason in (
            (exact_allow, "Eth0", None),
            (exact_allow, "eth0", "scope_not_granted"),
            (exact_deny, "Eth0", "explicit_denial"),
            (exact_deny, "eth0", None),
        ):
            with self.subTest(policy=policy, zone=zone):
                op = request(
                    "probe", "native_ui", "net", "connect", type="host",
                    host=f"FE80:0:0:0:0:0:0:1%{zone}", port=443,
                )
                decision = candidate.evaluate_request(op, probe, policy, strict=True)
                self.assertEqual(decision.allowed, reason is None)
                self.assertEqual(decision.reason.code if decision.reason else None, reason)
                self.assertEqual(decision.capability.resource.value, f"fe80::1%{zone}")

    def test_real_literal_and_json_manifests_produce_identical_audits(self):
        raw = fixture("dependency_graph")
        root = candidate.manifest_from_file(CONTRACT / "examples/workspace_app.kovar.mod")
        self.assertEqual(root, candidate.Manifest.from_dict(raw["packages"][raw["root"]]))
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            # Run an isolated copy with resolved inputs outside the checkout.
            tool = directory / "tool"
            shutil.copytree(COMPILER, tool)
            deps = []
            for name, value in raw["packages"].items():
                if name != raw["root"]:
                    path = directory / f"{name}.kovar.mod"
                    path.write_text(json.dumps(value), encoding="utf-8")
                    deps.append(path)
            root_file = directory / "kovar.mod"
            shutil.copyfile(CONTRACT / "examples/workspace_app.kovar.mod", root_file)
            graph_file = directory / "graph.json"
            graph_file.write_text(json.dumps(raw), encoding="utf-8")
            graph_args = ("--graph", graph_file)
            manifest_args = ["--manifest", root_file]
            for path in reversed(deps):
                manifest_args.extend(("--dependency", path))
            expected = reference.canonical_json(reference.audit_package_graph(reference.PackageGraph.from_dict(raw)))
            for args, seed in ((graph_args, "75"), (manifest_args, "2")):
                result = self.run_cli(tool, "audit", *args, seed=seed)
                self.assertEqual((result.returncode, result.stderr, result.stdout), (0, "", expected + "\n"))

    def test_cli_check_authorize_delegate_ceiling_and_build_errors(self):
        fixtures = CONTRACT / "fixtures"
        graph = reference.graph_from_file(fixtures / "dependency_graph.json")
        policy = reference.grant_from_file(fixtures / "host_grant.json")
        for boundary, status in (("native_ui", 0), ("wasi", 1)):
            result = self.run_cli(
                COMPILER, "check", "--graph", fixtures / "dependency_graph.json",
                "--grant", fixtures / "host_grant.json", "--boundary", boundary,
            )
            expected = reference.compile_check(graph, policy, boundary)
            self.assertEqual((result.returncode, result.stderr, result.stdout),
                             (status, "", reference.canonical_json(expected.to_dict()) + "\n"))

        ceiling = self.run_cli(
            COMPILER, "ceiling", "--grant", fixtures / "host_grant.json", "--boundary", "browser_vfs",
        )
        self.assertEqual((ceiling.returncode, ceiling.stderr, ceiling.stdout), (0, "", '{"mask":71}\n'))
        with TemporaryDirectory() as temp:
            directory = Path(temp)

            def write(name, value):
                path = directory / name
                path.write_text(json.dumps(value), encoding="utf-8")
                return path

            for name, expected_status in (("mcp-probe-proc-explicit-denial", 1), ("mcp-fs-allow", 0)):
                case = next(case for case in fixture("requests")["cases"] if case["name"] == name)
                operation = fixture_request(case)
                raw = fixture("probe_manifest") if expected_status else fixture("dependency_graph")["packages"]["workspace_app"]
                result = self.run_cli(
                    COMPILER, "authorize", "--manifest", write("manifest.json", raw),
                    "--grant", fixtures / "host_grant.json", "--request", write("request.json", operation),
                )
                record = reference.evaluate_request(operation, reference.Manifest.from_dict(raw), policy).to_dict()
                self.assertEqual((result.returncode, result.stderr, result.stdout),
                                 (expected_status, "", reference.canonical_json(record) + "\n"))

            data = fixture("delegation")
            parent = write("parent.json", data["parent"])
            for child, status in ((data["narrow"], 0), (data["escalations"][-1]["grant"], 1)):
                result = self.run_cli(
                    COMPILER, "delegate", "--parent", parent,
                    "--requested", write("child.json", child), "--boundary", "mcp_test",
                )
                record = reference.delegate_grant(
                    reference.Grant.from_dict(data["parent"]), reference.Grant.from_dict(child), "mcp_test",
                ).to_dict()
                self.assertEqual((result.returncode, result.stderr, result.stdout),
                                 (status, "", reference.canonical_json(record) + "\n"))

            raw = fixture("dependency_graph")
            raw["packages"]["workspace_app"]["capabilities"].remove(".proc")
            result = self.run_cli(COMPILER, "audit", "--graph", write("aggregate.json", raw))
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout)["diagnostics"][0]["code"], "capability_aggregation_mismatch")
            raw["packages"]["pixel_core"]["version"] = "bad-version"
            result = self.run_cli(COMPILER, "audit", "--graph", write("version.json", raw))
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertEqual(json.loads(result.stderr)["code"], "dependency_version_mismatch")

    def test_cli_rejects_empty_graph_path(self):
        fixtures = CONTRACT / "fixtures"
        for command, options in (
            ("audit", ()),
            ("check", ("--grant", fixtures / "host_grant.json", "--boundary", "native_ui")),
        ):
            with self.subTest(command=command):
                result = self.run_cli(COMPILER, command, "--graph", "", *options)
                self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
                self.assertEqual(json.loads(result.stderr), {
                    "code": "invalid_authority_input",
                    "message": "--graph path must not be empty",
                })

    def test_cli_normalizes_exactly_integral_json_ports(self):
        with TemporaryDirectory() as temp:
            root, host, operation = [Path(temp) / name for name in ("kovar.mod", "grant.json", "request.json")]
            boundary = "native_ui"
            scopes = {"net": [{"actions": ["connect"], "hosts": ["example.test"], "ports": ["PORT"]}]}
            inputs = {
                root: manifest("probe", scopes),
                host: grant(scopes),
                operation: request("probe", boundary, "net", "connect", type="host", host="example.test", port="PORT"),
            }
            commands = (
                ("authorize", "--manifest", root, "--grant", host, "--request", operation),
                ("check", "--manifest", root, "--grant", host, "--boundary", boundary),
            )
            expected = None
            for literal in ("443", "443.0", "4.43e2"):
                with self.subTest(port=literal):
                    for path, data in inputs.items():
                        path.write_text(json.dumps(data).replace('"PORT"', literal), encoding="utf-8")
                    records = []
                    for args in commands:
                        result = self.run_cli(COMPILER, *args)
                        self.assertEqual((result.returncode, result.stderr), (0, ""))
                        records.append(result.stdout)
                    if expected is None:
                        expected = records
                    self.assertEqual(records, expected)
                    decision = json.loads(records[0])
                    self.assertIs(type(decision["capability"]["resource"]["port"]), int)
                    self.assertIs(type(decision["audit_event"]["capability"]["resource"]["port"]), int)

            for literal in ("443.5", "443.0000000000000000001", "0.0", "65536.0", "true", '"443"'):
                with self.subTest(port=literal):
                    operation.write_text(json.dumps(inputs[operation]).replace('"PORT"', literal), encoding="utf-8")
                    result = self.run_cli(COMPILER, *commands[0])
                    self.assertEqual((result.returncode, result.stdout), (2, ""))
                    self.assertEqual(json.loads(result.stderr)["code"], "invalid_authority_input")

    def test_cli_rejects_lone_surrogates_in_decoded_strings(self):
        with TemporaryDirectory() as temp:
            root, host, operation = [Path(temp) / name for name in ("kovar.mod", "grant.json", "request.json")]
            character = "\U0001f642"
            path = f"/workspace/{character}"
            valid_manifest = (
                '.{ schema: "kovar.mod/v1", name: "probe", version: ' + json.dumps("1" + character)
                + ', capabilities: [.fs], requires: .{ fs: [.{ actions: [.read], paths: ["/workspace/**"] }] } }'
            )
            op = request("probe", "native_ui", "fs", "read", type="path", path=path)
            valid_request = json.dumps(op)
            scopes = {"fs": [{"actions": ["read"], "paths": ["/workspace/**"]}]}
            host.write_text(json.dumps(grant(scopes)), encoding="utf-8")
            args = ("authorize", "--manifest", root, "--grant", host, "--request", operation)

            root.write_text(valid_manifest, encoding="utf-8")
            operation.write_text(valid_request, encoding="utf-8")
            result = self.run_cli(COMPILER, *args, text=False)
            self.assertEqual((result.returncode, result.stderr), (0, b""))
            decision = json.loads(result.stdout.decode("utf-8"))
            self.assertEqual(decision["capability"]["resource"]["path"], path)
            self.assertEqual(decision["audit_event"]["capability"]["resource"]["path"], path)

            for target, original, invalid in (
                (operation, valid_request, valid_request.replace(r"\ud83d\ude42", r"\udc80")),
                (operation, valid_request, valid_request.replace(r"\ud83d\ude42", r"\ud800")),
                (operation, valid_request, valid_request.replace('"path":', r'"path\udc80":')),
                (root, valid_manifest, valid_manifest.replace(r"\ud83d\ude42", r"\udc80")),
            ):
                with self.subTest(file=target.name, invalid=invalid):
                    target.write_text(invalid, encoding="utf-8")
                    result = self.run_cli(COMPILER, *args, text=False)
                    self.assertEqual((result.returncode, result.stdout), (2, b""))
                    error = json.loads(result.stderr.decode("utf-8"))
                    self.assertEqual(error["code"], "invalid_authority_input")
                    self.assertIn("unpaired Unicode surrogate", error["message"])
                    target.write_text(original, encoding="utf-8")

    def test_literal_parser_skips_nested_block_comments(self):
        text = (
            '/* outer /* inner /* deepest */ inner */ outer */\n'
            '.{ schema: "kovar.mod/v1", name: /* outer /* inner */ outer */ "app",\n'
            '   version: "1", capabilities: [], requires: .{} }\n'
            '/* trailing /* inner */ trailing */'
        )
        self.assertEqual(candidate.parse_manifest(text), candidate.Manifest.from_dict(manifest("app", {})))

        with self.assertRaisesRegex(candidate.AuthorityError, r"kovar\.mod:4:1: unterminated block comment"):
            candidate.parse_manifest(text.removesuffix(" trailing */"), "kovar.mod")

    def test_literal_parser_rejects_ambiguous_or_invalid_values(self):
        valid = '.{ schema: "kovar.mod/v1", name: "app", version: "1", capabilities: [], requires: .{} }'
        self.assertEqual(candidate.parse_manifest("/* ok */\n" + valid).name, "app")
        for text in (
            valid.replace('name: "app"', 'name: "app", name: "other"'),
            valid.replace('version: "1"', "version: .one"),
            valid.replace('version: "1"', 'version: pick("1")'),
            valid + ",",
            valid[:-1],
            '{"schema":"kovar.mod/v1","name":"a","name":"b"}',
        ):
            with self.subTest(text=text):
                with self.assertRaises(candidate.AuthorityError):
                    candidate.parse_manifest(text)

    def test_strict_json_validation_at_file_boundaries(self):
        clean = manifest("probe", {"fs": [{"actions": ["read"], "paths": ["/"]}]})
        variants = [
            {key: value for key, value in clean.items() if key != "requires"},
            {**clean, "capabilities": ["fs"]},
            {**clean, "deps": {"alias": "child"}},
            {**clean, "requires": {"fs": [{"actions": [".read"], "paths": ["/"]}]}},
            {**clean, "requires": {"fs": [{"actions": ["read"], "paths": ["/", "/"]}]}},
        ]
        for value in variants:
            with self.subTest(value=value):
                with self.assertRaises(candidate.AuthorityError):
                    candidate.parse_manifest(json.dumps(value))

    def test_long_resolved_chain_uses_iterative_postorder(self):
        count = 1500
        packages = {}
        for index in range(count):
            name = f"pkg_{index}"
            deps = {"child": candidate.Dependency(f"pkg_{index + 1}", "1")} if index + 1 < count else {}
            packages[name] = candidate.Manifest(name, "1", frozenset(), frozenset(), deps)
        report = candidate.audit_package_graph(candidate.PackageGraph("pkg_0", packages))
        self.assertEqual(report["topological_order"], [f"pkg_{index}" for index in reversed(range(count))])
        self.assertEqual(report["diagnostics"], [])

    def test_shared_audit_log_sequences_concurrent_decisions(self):
        log = candidate.AuditLog()
        probe = candidate.Manifest.from_dict(fixture("probe_manifest"))
        host = candidate.Grant.from_dict(fixture("host_grant"))

        def authorize(index):
            op = request(probe.name, "mcp_test", "fs", "read", type="path", path=f"/workspace/{index}")
            return candidate.evaluate_request(op, probe, host, auditor=log).audit_event

        with ThreadPoolExecutor(max_workers=8) as workers:
            returned = list(workers.map(authorize, range(100)))
        events = log.events
        self.assertEqual([event["sequence"] for event in events], list(range(len(returned))))
        self.assertEqual(events, sorted(returned, key=lambda event: event["sequence"]))


if __name__ == "__main__":
    with patch.dict(sys.modules, {"authority": candidate}):
        upstream = load_module("authority_contract_checks", CONTRACT / "verify.py")
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite([
        loader.loadTestsFromModule(upstream),
        loader.loadTestsFromModule(sys.modules[__name__]),
    ])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.wasSuccessful() and not result.skipped:
        print(f"PASS {result.testsRun} authority checks, 0 skipped")
        raise SystemExit(0)
    raise SystemExit(1)
