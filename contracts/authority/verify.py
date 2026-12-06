#!/usr/bin/env python3
"""Deterministic conformance suite for the authority contract.

Run from anywhere:

    python3 contracts/authority/verify.py

The suite uses only local JSON fixtures and loopback-free in-memory evaluation.
It never opens a socket, spawns a process, reads the environment, or writes a
temporary file.
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import re
import sys
import unittest


sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import authority  # noqa: E402


FIXTURES = HERE / "fixtures"


def fixture(name: str):
    return authority.load_json(FIXTURES / name)


def grant_from(value):
    return authority.Grant.from_dict(value, "fixture.grant")


class AuthorityFixture:
    graph = authority.graph_from_file(FIXTURES / "dependency_graph.json")
    probe = authority.manifest_from_file(FIXTURES / "probe_manifest.json")
    host_grant = authority.grant_from_file(FIXTURES / "host_grant.json")
    delegation = fixture("delegation.json")


class AggregationTests(unittest.TestCase):
    def test_manifest_version_is_not_overwritten_by_dependency_edges(self):
        self.assertEqual(
            AuthorityFixture.graph.packages["workspace_app"].version, "0.5.0"
        )
        self.assertEqual(
            AuthorityFixture.graph.packages["image_codec"].version, "1.2.0"
        )

    def test_transitive_capability_aggregation_is_exact(self):
        report = authority.audit_package_graph(AuthorityFixture.graph)
        self.assertEqual(report["diagnostics"], [])
        self.assertEqual(
            report["aggregate"]["domains"],
            [".env", ".fs", ".net", ".proc"],
        )
        self.assertEqual(
            report["packages"]["workspace_app"]["aggregate_domains"],
            [".env", ".fs", ".net", ".proc"],
        )
        self.assertEqual(
            report["packages"]["workspace_app"]["direct_domains"],
            [".fs", ".net"],
        )
        self.assertEqual(
            report["packages"]["pixel_core"]["aggregate_domains"],
            [".fs"],
        )

    def test_dependencies_precede_root_in_topological_order(self):
        report = authority.audit_package_graph(AuthorityFixture.graph)
        order = report["topological_order"]
        self.assertLess(order.index("pixel_core"), order.index("image_codec"))
        self.assertLess(order.index("image_codec"), order.index("workspace_app"))
        self.assertLess(order.index("build_helper"), order.index("workspace_app"))
        self.assertEqual(order[-1], "workspace_app")

    def test_grandchild_requirement_has_provenance(self):
        report = authority.audit_package_graph(AuthorityFixture.graph)
        raw_asset = next(
            row
            for row in report["provenance"]
            if row["capability"]["domain"] == "fs"
            and row["capability"]["resource"]["path"]
            == "/workspace/assets/raw/**"
        )
        self.assertEqual(raw_asset["packages"], ["pixel_core"])
        scopes = {
            (
                item["domain"],
                item["action"],
                item["resource"].get(
                    "path",
                    item["resource"].get(
                        "host",
                        item["resource"].get(
                            "program",
                            item["resource"].get("key"),
                        ),
                    ),
                ),
            )
            for item in report["aggregate"]["capabilities"]
        }
        for expected in (
            ("fs", "read", "/workspace/src/**"),
            ("fs", "read", "/workspace/assets/raw/**"),
            ("net", "connect", "cdn.kavar.dev"),
            ("proc", "spawn", "/usr/bin/git"),
            ("env", "read", "CI"),
        ):
            self.assertIn(expected, scopes)

    def test_audit_is_byte_deterministic(self):
        first = authority.canonical_json(
            authority.audit_package_graph(AuthorityFixture.graph)
        )
        second = authority.canonical_json(
            authority.audit_package_graph(AuthorityFixture.graph)
        )
        self.assertEqual(first, second)

    def test_transitive_tag_mismatch_is_rejected(self):
        root = AuthorityFixture.graph.packages["workspace_app"]
        broken_root = replace(
            root,
            capabilities=root.capabilities - {"proc"},
        )
        packages = dict(AuthorityFixture.graph.packages)
        packages["workspace_app"] = broken_root
        graph = authority.PackageGraph("workspace_app", packages)
        report = authority.audit_package_graph(graph)
        self.assertEqual(len(report["diagnostics"]), 1)
        self.assertEqual(
            report["diagnostics"][0]["code"],
            "capability_aggregation_mismatch",
        )
        result = authority.compile_check(
            graph, AuthorityFixture.host_grant, "mcp_test"
        )
        self.assertFalse(result.ok)
        self.assertIn(
            "capability_aggregation_mismatch",
            {issue.code for issue in result.issues},
        )

    def test_missing_dependency_and_cycle_are_rejected(self):
        root = AuthorityFixture.graph.packages["workspace_app"]
        missing_root = replace(
            root,
            dependencies={
                **root.dependencies,
                "missing": authority.Dependency("absent"),
            },
        )
        with self.assertRaisesRegex(authority.AuthorityError, "missing dependency"):
            authority.audit_package_graph(
                authority.PackageGraph(
                    "workspace_app",
                    {"workspace_app": missing_root},
                )
            )

        cyclic = replace(
            AuthorityFixture.graph.packages["pixel_core"],
            dependencies={"codec": authority.Dependency("image_codec")},
        )
        packages = dict(AuthorityFixture.graph.packages)
        packages["pixel_core"] = cyclic
        with self.assertRaisesRegex(authority.AuthorityError, "dependency cycle"):
            authority.audit_package_graph(
                authority.PackageGraph("workspace_app", packages)
            )

    def test_dependency_version_edges_must_match_resolved_manifest(self):
        packages = dict(AuthorityFixture.graph.packages)
        packages["image_codec"] = replace(
            packages["image_codec"], version="1.2.1"
        )
        graph = authority.PackageGraph("workspace_app", packages)
        with self.assertRaisesRegex(
            authority.AuthorityError, "dependency version mismatch"
        ):
            authority.audit_package_graph(graph)
        with self.assertRaisesRegex(
            authority.AuthorityError, "dependency version mismatch"
        ):
            authority.compile_check(
                graph, AuthorityFixture.host_grant, "mcp_test"
            )


class CompileTests(unittest.TestCase):
    def test_reference_host_satisfies_all_supported_boundaries(self):
        for boundary in ("mcp_test", "native_ui"):
            with self.subTest(boundary=boundary):
                result = authority.compile_check(
                    AuthorityFixture.graph,
                    AuthorityFixture.host_grant,
                    boundary,
                )
                self.assertTrue(result.ok, [issue.to_dict() for issue in result.issues])
                self.assertTrue(result.audit_log)
                self.assertTrue(
                    all(event["decision"] == "allow" for event in result.audit_log)
                )

    def test_proc_is_rejected_on_wasi_and_browser(self):
        for boundary in ("wasi", "browser_vfs"):
            with self.subTest(boundary=boundary):
                result = authority.compile_check(
                    AuthorityFixture.graph,
                    AuthorityFixture.host_grant,
                    boundary,
                )
                self.assertFalse(result.ok)
                proc_issues = [
                    issue
                    for issue in result.issues
                    if issue.capability is not None
                    and issue.capability.domain == "proc"
                ]
                self.assertTrue(proc_issues)
                self.assertEqual(
                    {issue.code for issue in proc_issues},
                    {"boundary_unavailable"},
                )

    def test_missing_host_grant_is_a_compile_error(self):
        grant_data = fixture("host_grant.json")
        del grant_data["allow"]["env"]
        grant = grant_from(grant_data)
        result = authority.compile_check(
            AuthorityFixture.graph, grant, "mcp_test"
        )
        self.assertFalse(result.ok)
        self.assertIn(
            "host_grant_missing",
            {issue.code for issue in result.issues if issue.capability is not None},
        )

    def test_missing_host_grant_is_reported_for_every_domain(self):
        for domain in authority.DOMAINS:
            with self.subTest(domain=domain):
                grant_data = fixture("host_grant.json")
                del grant_data["allow"][domain]
                result = authority.compile_check(
                    AuthorityFixture.graph,
                    grant_from(grant_data),
                    "mcp_test",
                )
                self.assertFalse(result.ok)
                affected = {
                    issue.capability.domain
                    for issue in result.issues
                    if issue.capability is not None
                    and issue.code == "host_grant_missing"
                }
                self.assertIn(domain, affected)

    def test_explicit_deny_intersecting_requirement_is_a_compile_error(self):
        grant_data = fixture("host_grant.json")
        grant_data["deny"].append(
            {
                "id": "deny-build",
                "domain": "fs",
                "actions": ["write"],
                "paths": ["/workspace/build/**"],
                "reason": {
                    "code": "explicit_denial",
                    "message": "build output is denied",
                },
            }
        )
        result = authority.compile_check(
            AuthorityFixture.graph, grant_from(grant_data), "mcp_test"
        )
        self.assertFalse(result.ok)
        denied = {
            issue.code for issue in result.issues if issue.capability is not None
        }
        self.assertIn("explicit_denial", denied)

    def test_host_grant_boundaries_limit_requests_and_compile_checks(self):
        manifest = authority.Manifest.from_dict(
            {
                "schema": authority.MANIFEST_SCHEMA,
                "name": "scoped_package",
                "version": "1.0.0",
                "capabilities": [".fs"],
                "requires": {
                    "fs": [
                        {
                            "actions": ["read"],
                            "paths": ["/workspace/**"],
                        }
                    ]
                },
            }
        )
        grant = grant_from(
            {
                "schema": authority.GRANT_SCHEMA,
                "id": "mcp-only",
                "boundaries": ["mcp_test"],
                "allow": {
                    "fs": [
                        {
                            "actions": ["read"],
                            "paths": ["/workspace/**"],
                        }
                    ]
                },
            }
        )
        graph = authority.PackageGraph(
            manifest.name, {manifest.name: manifest}
        )
        self.assertTrue(
            authority.compile_check(graph, grant, "mcp_test").ok
        )
        compile_result = authority.compile_check(graph, grant, "native_ui")
        self.assertFalse(compile_result.ok)
        self.assertIn(
            "host_grant_missing",
            {
                issue.code
                for issue in compile_result.issues
                if issue.capability is not None
            },
        )

        decision = authority.evaluate_request(
            {
                "schema": authority.REQUEST_SCHEMA,
                "boundary": "native_ui",
                "package": manifest.name,
                "domain": "fs",
                "action": "read",
                "resource": {
                    "type": "path",
                    "path": "/workspace/src/main.keel",
                },
            },
            manifest,
            grant,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason.code, "host_grant_missing")

    def test_host_wildcard_and_cidr_deny_agree_across_checks(self):
        for wildcard, cidr, deny_port, host, reason in (
            ("*", "203.0.113.0/24", 9443, "203.0.113.7", "explicit_denial"),
            ("*.0.113.7", "203.0.113.7/32", 9443, "203.0.113.7", "explicit_denial"),
            ("*.0.113.7", "202.0.0.0/7", 9443, "203.0.113.7", "explicit_denial"),
            ("*.0.113.7", "203.0.113.8/29", 9443, "203.0.113.7", None),
            ("*.0.113.7", "203.0.113.7/32", 443, "203.0.113.7", None),
            ("*.0.113.7", "::/0", 9443, "203.0.113.7", None),
            ("*.0.113.7", "::/0", 9443, "fe80::1%zone.0.113.7", "static_requirement_missing"),
            ("*.00.113.7", "0.0.0.0/0", 9443, "203.00.113.7", None),
            ("*.example.com", "0.0.0.0/0", 9443, "api.example.com", None),
        ):
            with self.subTest(wildcard=wildcard, cidr=cidr, deny_port=deny_port, host=host):
                scope = {
                    "net": [
                        {
                            "actions": ["connect"],
                            "hosts": [wildcard],
                            "ports": [9443],
                        }
                    ]
                }
                manifest = authority.Manifest.from_dict(
                    {
                        "schema": authority.MANIFEST_SCHEMA,
                        "name": "wildcard_net",
                        "version": "1.0.0",
                        "capabilities": [".net"],
                        "requires": scope,
                    }
                )
                graph = authority.PackageGraph(manifest.name, {manifest.name: manifest})
                requested_data = {
                    "schema": authority.GRANT_SCHEMA,
                    "id": "requested-wildcard-net",
                    "boundaries": ["mcp_test"],
                    "allow": scope,
                }
                grant = grant_from(
                    {
                        **requested_data,
                        "id": "wildcard-net-host",
                        "deny": [
                            {
                                "id": "deny-cidr",
                                "domain": "net",
                                "actions": ["connect"],
                                "cidrs": [cidr],
                                "ports": [deny_port],
                            }
                        ],
                    }
                )
                decision = authority.evaluate_request(
                    {
                        "schema": authority.REQUEST_SCHEMA,
                        "boundary": "mcp_test",
                        "package": manifest.name,
                        "domain": "net",
                        "action": "connect",
                        "resource": {"type": "host", "host": host, "port": 9443},
                    },
                    manifest,
                    grant,
                )
                compiled = authority.compile_check(graph, grant, "mcp_test")
                delegated = authority.delegate_grant(
                    grant, grant_from(requested_data), "mcp_test"
                )
                self.assertEqual(decision.allowed, reason is None)
                if reason is not None:
                    self.assertEqual(decision.reason.code, reason)
                denied = reason == "explicit_denial"
                self.assertEqual(compiled.ok, not denied)
                self.assertEqual(delegated.allowed, not denied)
                if denied:
                    self.assertEqual(
                        [issue.code for issue in compiled.issues], ["explicit_denial"]
                    )
                    self.assertEqual(delegated.reason.code, "explicit_denial")

    def test_all_hosts_cover_cidrs_at_the_same_port(self):
        scope = {
            "net": [
                {
                    "actions": ["connect"],
                    "cidrs": ["203.0.113.0/24", "2001:db8::/32"],
                    "ports": [443],
                }
            ]
        }
        manifest = authority.Manifest.from_dict(
            {
                "schema": authority.MANIFEST_SCHEMA,
                "name": "cidr_client",
                "version": "1.0.0",
                "capabilities": [".net"],
                "requires": scope,
            }
        )
        graph = authority.PackageGraph(manifest.name, {manifest.name: manifest})
        requested_data = {
            "schema": authority.GRANT_SCHEMA,
            "id": "cidr-child",
            "boundaries": ["mcp_test"],
            "allow": scope,
        }
        requested = grant_from(requested_data)
        for host, port, covered in (
            ("*", 443, True),
            ("*", 8443, False),
            ("*.example.com", 443, False),
        ):
            with self.subTest(host=host, port=port):
                parent = grant_from(
                    {
                        **requested_data,
                        "id": "host-parent",
                        "allow": {
                            "net": [
                                {"actions": ["connect"], "hosts": [host], "ports": [port]}
                            ]
                        },
                    }
                )
                compiled = authority.compile_check(graph, parent, "mcp_test")
                delegated = authority.delegate_grant(parent, requested, "mcp_test")
                self.assertEqual(compiled.ok, covered)
                self.assertEqual(delegated.allowed, covered)
                if covered:
                    self.assertEqual(delegated.effective.allow, requested.allow)
                else:
                    self.assertEqual(
                        [issue.code for issue in compiled.issues],
                        ["scope_not_granted", "scope_not_granted"],
                    )
                    self.assertEqual(delegated.reason.code, "delegation_escalation")


class RequestMatrixTests(unittest.TestCase):
    def evaluate_case(self, case, auditor=None):
        name = case["package"]
        if name == AuthorityFixture.probe.name:
            manifest = AuthorityFixture.probe
        else:
            manifest = AuthorityFixture.graph.packages[name]
        request = {
            "schema": authority.REQUEST_SCHEMA,
            "boundary": case["boundary"],
            "package": name,
            "domain": case["domain"],
            "action": case["action"],
            "resource": case["resource"],
        }
        return authority.evaluate_request(
            request,
            {manifest.name: manifest},
            AuthorityFixture.host_grant,
            auditor=auditor,
        )

    def test_request_fixture_matrix(self):
        fixture_data = fixture("requests.json")
        auditor = authority.AuditLog()
        for case in fixture_data["cases"]:
            with self.subTest(case=case["name"]):
                decision = self.evaluate_case(case, auditor)
                if case["expect"] == "allow":
                    self.assertTrue(
                        decision.allowed,
                        None if decision.reason is None else decision.reason.to_dict(),
                    )
                    self.assertIsNone(decision.reason)
                else:
                    self.assertFalse(decision.allowed)
                    self.assertIsNotNone(decision.reason)
                    self.assertEqual(decision.reason.code, case["expect"])
                self.assertEqual(
                    decision.audit_event["schema"], authority.AUDIT_SCHEMA
                )
                self.assertEqual(
                    decision.audit_event["capability"]["domain"],
                    case["domain"],
                )
        self.assertEqual(
            [event["sequence"] for event in auditor.events],
            list(range(len(auditor.events))),
        )

    def test_all_domains_agree_at_each_hosted_boundary(self):
        cases = fixture("requests.json")["cases"]
        by_boundary = {
            boundary: {
                (case["domain"], case["expect"])
                for case in cases
                if case["boundary"] == boundary and case["expect"] == "allow"
            }
            for boundary in authority.BOUNDARIES
        }
        expected = {
            "mcp_test": {"fs", "net", "proc", "env"},
            "native_ui": {"fs", "net", "proc", "env"},
            "wasi": {"fs", "net", "env"},
            "browser_vfs": {"fs", "net", "env"},
        }
        for boundary, domains in expected.items():
            with self.subTest(boundary=boundary):
                allowed_domains = {
                    domain
                    for domain, outcome in by_boundary[boundary]
                    if outcome == "allow"
                }
                self.assertEqual(allowed_domains, domains)

    def test_explicit_denials_are_boundary_independent(self):
        cases = [
            (
                "fs",
                "read",
                {"type": "path", "path": "/workspace/secrets/key.pem"},
            ),
            (
                "net",
                "connect",
                {"type": "host", "host": "169.254.169.254", "port": 80},
            ),
            (
                "env",
                "read",
                {"type": "key", "key": "AWS_SECRET_ACCESS_KEY"},
            ),
        ]
        for boundary in authority.BOUNDARIES:
            for domain, action, resource in cases:
                with self.subTest(boundary=boundary, domain=domain):
                    decision = self.evaluate_case(
                        {
                            "package": "authority_probe",
                            "boundary": boundary,
                            "domain": domain,
                            "action": action,
                            "resource": resource,
                        }
                    )
                    self.assertFalse(decision.allowed)
                    self.assertEqual(
                        decision.reason.code,
                        "explicit_denial",
                        decision.reason.to_dict(),
                    )
        for boundary in ("mcp_test", "native_ui"):
            decision = self.evaluate_case(
                {
                    "package": "authority_probe",
                    "boundary": boundary,
                    "domain": "proc",
                    "action": "spawn",
                    "resource": {
                        "type": "program",
                        "program": "/usr/bin/curl",
                    },
                }
            )
            self.assertEqual(decision.reason.code, "explicit_denial")

    def test_deny_overrides_broad_grant(self):
        request = {
            "schema": authority.REQUEST_SCHEMA,
            "boundary": "native_ui",
            "package": "authority_probe",
            "domain": "fs",
            "action": "read",
            "resource": {
                "type": "path",
                "path": "/workspace/secrets/nested/token",
            },
        }
        decision = authority.evaluate_request(
            request,
            AuthorityFixture.probe,
            AuthorityFixture.host_grant,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason.code, "explicit_denial")
        self.assertEqual(decision.deny_id, "fs-secrets")
        self.assertIsNone(decision.audit_event["reason"]["details"].get("secret"))

    def test_scope_matches_but_action_is_not_granted(self):
        manifest = authority.Manifest.from_dict(
            {
                "schema": authority.MANIFEST_SCHEMA,
                "name": "action_probe",
                "version": "1.0.0",
                "capabilities": [".fs", ".net"],
                "requires": {
                    "fs": [
                        {
                            "actions": ["read", "write"],
                            "paths": ["/workspace/**"],
                        }
                    ],
                    "net": [
                        {
                            "actions": ["connect", "listen"],
                            "hosts": ["127.0.0.1"],
                            "ports": [9000],
                        }
                    ],
                },
            }
        )
        grant = grant_from(
            {
                "schema": authority.GRANT_SCHEMA,
                "id": "read-connect-only",
                "boundaries": ["mcp_test"],
                "allow": {
                    "fs": [
                        {
                            "actions": ["read"],
                            "paths": ["/workspace/**"],
                        }
                    ],
                    "net": [
                        {
                            "actions": ["connect"],
                            "hosts": ["127.0.0.1"],
                            "ports": [9000],
                        }
                    ],
                },
            }
        )
        cases = (
            ("fs", "write", {"type": "path", "path": "/workspace/out"}),
            (
                "net",
                "listen",
                {"type": "host", "host": "127.0.0.1", "port": 9000},
            ),
        )
        for domain, action, resource in cases:
            with self.subTest(domain=domain):
                decision = authority.evaluate_request(
                    {
                        "schema": authority.REQUEST_SCHEMA,
                        "boundary": "mcp_test",
                        "package": manifest.name,
                        "domain": domain,
                        "action": action,
                        "resource": resource,
                    },
                    manifest,
                    grant,
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.reason.code, "action_not_granted")

    def test_repeat_evaluation_is_byte_deterministic(self):
        case = next(
            item
            for item in fixture("requests.json")["cases"]
            if item["name"] == "browser-resolve-allow"
        )
        first = self.evaluate_case(case).to_dict()
        second = self.evaluate_case(case).to_dict()
        self.assertEqual(authority.canonical_json(first), authority.canonical_json(second))

    def test_serialized_decisions_cannot_mutate_audit_history(self):
        case = next(
            item
            for item in fixture("requests.json")["cases"]
            if item["name"] == "mcp-fs-allow"
        )
        auditor = authority.AuditLog()
        decision = self.evaluate_case(case, auditor)
        before = authority.canonical_json(auditor.events)

        serialized = decision.to_dict()
        serialized["audit_event"]["capability"]["resource"]["path"] = "/redacted"
        self.assertEqual(authority.canonical_json(auditor.events), before)
        self.assertEqual(
            decision.audit_event["capability"]["resource"]["path"],
            "/workspace/src/main.keel",
        )

        snapshot = auditor.events
        snapshot[0]["capability"]["resource"]["path"] = "/redacted"
        self.assertEqual(authority.canonical_json(auditor.events), before)
        decision.audit_event["capability"]["resource"]["path"] = "/redacted"
        self.assertEqual(authority.canonical_json(auditor.events), before)

    def test_static_requirements_cannot_be_bypassed_by_host_grant(self):
        case = {
            "package": "workspace_app",
            "boundary": "mcp_test",
            "domain": "proc",
            "action": "spawn",
            "resource": {"type": "program", "program": "/usr/bin/git"},
        }
        decision = self.evaluate_case(case)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason.code, "static_requirement_missing")
        self.assertIsNotNone(AuthorityFixture.host_grant.applies(
            "mcp_test", decision.capability
        ))


class DelegationTests(unittest.TestCase):
    def setUp(self):
        data = AuthorityFixture.delegation
        self.parent = grant_from(data["parent"])
        self.narrow = grant_from(data["narrow"])

    def test_all_four_domains_can_narrow(self):
        self.assertTrue(
            authority.capability_set_subset(self.parent.allow, self.narrow.allow)
        )
        self.assertFalse(
            authority.capability_set_subset(self.narrow.allow, self.parent.allow)
        )
        domains = {capability.domain for capability in self.narrow.allow}
        self.assertEqual(domains, set(authority.DOMAINS))
        result = authority.delegate_grant(
            self.parent, self.narrow, "mcp_test"
        )
        self.assertTrue(result.allowed, result.reason)
        self.assertIsNotNone(result.effective)
        self.assertTrue(
            authority.capability_set_subset(
                self.parent.allow, result.effective.allow
            )
        )

    def test_delegation_cannot_add_boundaries(self):
        widened = grant_from(
            {
                "schema": authority.GRANT_SCHEMA,
                "id": "widen-boundary",
                "boundaries": ["mcp_test", "wasi"],
                "allow": {
                    "fs": [
                        {
                            "actions": ["read"],
                            "paths": ["/workspace/src/**"],
                        }
                    ]
                },
            }
        )
        parent = grant_from(
            {
                "schema": authority.GRANT_SCHEMA,
                "id": "narrow-boundary-parent",
                "boundaries": ["mcp_test"],
                "allow": {
                    "fs": [
                        {
                            "actions": ["read"],
                            "paths": ["/workspace/**"],
                        }
                    ]
                },
            }
        )
        result = authority.delegate_grant(parent, widened, "mcp_test")
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason.code, "delegation_escalation")

    def test_each_domain_escalation_is_rejected(self):
        for case in AuthorityFixture.delegation["escalations"]:
            with self.subTest(case=case["name"]):
                result = authority.delegate_grant(
                    self.parent,
                    grant_from(case["grant"]),
                    "mcp_test",
                )
                self.assertFalse(result.allowed)
                self.assertEqual(result.reason.code, case["expect"])

    def test_parent_deny_on_any_retained_boundary_blocks_delegation(self):
        parent = grant_from(
            {
                "schema": authority.GRANT_SCHEMA,
                "id": "restricted-parent",
                "boundaries": ["mcp_test", "native_ui"],
                "allow": {
                    "fs": [
                        {
                            "actions": ["read"],
                            "paths": ["/workspace/**"],
                        }
                    ]
                },
                "deny": [
                    {
                        "id": "parent-native-secret",
                        "domain": "fs",
                        "actions": ["read"],
                        "paths": ["/workspace/secrets/**"],
                        "boundaries": ["native_ui"],
                    }
                ],
            }
        )
        requested = grant_from(
            {
                "schema": authority.GRANT_SCHEMA,
                "id": "requested-secret",
                "boundaries": ["mcp_test", "native_ui"],
                "allow": {
                    "fs": [
                        {
                            "actions": ["read"],
                            "paths": ["/workspace/secrets/**"],
                        }
                    ]
                },
            }
        )
        result = authority.delegate_grant(parent, requested, "mcp_test")
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason.code, "explicit_denial")
        self.assertEqual(
            result.reason.details["capabilities"][0]["resource"]["path"],
            "/workspace/secrets/**",
        )
        self.assertEqual(
            result.audit_event["deny_id"], "parent-native-secret"
        )

    def test_child_deny_narrows_effective_authority(self):
        result = authority.delegate_grant(
            self.parent, self.narrow, "mcp_test"
        )
        self.assertTrue(result.allowed)
        request = {
            "schema": authority.REQUEST_SCHEMA,
            "boundary": "mcp_test",
            "package": AuthorityFixture.probe.name,
            "domain": "env",
            "action": "read",
            "resource": {
                "type": "key",
                "key": "IMAGE_PRIVATE_TOKEN",
            },
        }
        denied = authority.evaluate_request(
            request,
            AuthorityFixture.probe,
            result.effective,
        )
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason.code, "explicit_denial")
        self.assertEqual(denied.deny_id, "plugin-private-images")

        request["resource"]["key"] = "IMAGE_PUBLIC_TAG"
        allowed = authority.evaluate_request(
            request,
            AuthorityFixture.probe,
            result.effective,
        )
        self.assertTrue(allowed.allowed, allowed.reason)

    def test_inherited_denies_apply_only_at_retained_boundaries(self):
        parent_data = fixture("delegation.json")["parent"]
        parent_data["deny"].append(
            {
                "id": "wasi-only-deny",
                "domain": "fs",
                "actions": ["read"],
                "paths": ["/workspace/other/**"],
                "boundaries": ["wasi"],
            }
        )
        parent = grant_from(parent_data)
        result = authority.delegate_grant(parent, self.narrow, "mcp_test")
        self.assertTrue(result.allowed, result.reason)

        request = {
            "schema": authority.REQUEST_SCHEMA,
            "boundary": "wasi",
            "package": AuthorityFixture.probe.name,
            "domain": "fs",
            "action": "read",
            "resource": {"type": "path", "path": "/workspace/secrets/key"},
        }
        denied = authority.evaluate_request(
            request, AuthorityFixture.probe, result.effective
        )
        self.assertEqual(denied.reason.code, "host_grant_missing")
        self.assertIsNone(denied.deny_id)
        self.assertIsNone(denied.audit_event["deny_id"])

        request["boundary"] = "native_ui"
        denied = authority.evaluate_request(
            request, AuthorityFixture.probe, result.effective
        )
        self.assertEqual(denied.reason.code, "explicit_denial")
        self.assertEqual(denied.deny_id, "parent-fs-secrets")
        self.assertEqual(
            result.effective.denies,
            (
                replace(parent.denies[0], boundaries=self.narrow.boundaries),
                *self.narrow.denies,
            ),
        )

    def test_delegation_is_deterministic(self):
        first = authority.delegate_grant(
            self.parent, self.narrow, "mcp_test"
        )
        second = authority.delegate_grant(
            self.parent, self.narrow, "mcp_test"
        )
        self.assertEqual(
            authority.canonical_json(first.to_dict()),
            authority.canonical_json(second.to_dict()),
        )


class ValidationTests(unittest.TestCase):
    def test_canonical_schema_identifiers_are_kova(self):
        self.assertEqual(authority.MANIFEST_SCHEMA, "kova.mod/v1")
        self.assertEqual(authority.GRAPH_SCHEMA, "kova.authority.graph/v1")
        self.assertEqual(authority.GRANT_SCHEMA, "kova.authority.grant/v1")
        self.assertEqual(authority.REQUEST_SCHEMA, "kova.authority.request/v1")
        self.assertEqual(authority.DECISION_SCHEMA, "kova.authority.decision/v1")
        self.assertEqual(authority.AUDIT_SCHEMA, "kova.authority.audit/v1")
        self.assertEqual(
            authority.AUDIT_REPORT_SCHEMA, "kova.authority.audit-report/v1"
        )

    def test_legacy_schema_identifiers_remain_accepted_during_migration(self):
        manifest = authority.Manifest.from_dict(
            {
                "schema": "kovar.mod/v1",
                "name": "legacy_manifest",
                "version": "1.0.0",
                "capabilities": [".fs"],
                "requires": {},
            }
        )
        self.assertEqual(manifest.name, "legacy_manifest")
        grant = authority.Grant.from_dict(
            {
                "schema": "kovar.authority.grant/v1",
                "id": "legacy-grant",
                "boundaries": ["mcp_test"],
                "allow": {},
            }
        )
        self.assertEqual(grant.id, "legacy-grant")
        manifest_data = {
            "schema": "kovar.mod/v1",
            "name": "legacy_manifest",
            "version": "1.0.0",
            "capabilities": [".fs"],
            "requires": {},
        }
        graph = authority.PackageGraph.from_dict(
            {
                "schema": "kovar.authority.graph/v1",
                "root": "legacy_manifest",
                "packages": {"legacy_manifest": manifest_data},
            }
        )
        decision = authority.evaluate_request(
            {
                "schema": "kovar.authority.request/v1",
                "boundary": "mcp_test",
                "package": "legacy_manifest",
                "domain": "fs",
                "action": "read",
                "resource": {
                    "type": "path",
                    "path": "/workspace/src/main.keel",
                },
            },
            graph.packages["legacy_manifest"],
            grant,
        )
        self.assertEqual(decision.to_dict()["schema"], authority.DECISION_SCHEMA)
        self.assertEqual(
            authority.audit_package_graph(graph)["schema"],
            authority.AUDIT_REPORT_SCHEMA,
        )

    def test_rejects_malformed_scopes(self):
        malformed = [
            {
                "schema": authority.MANIFEST_SCHEMA,
                "name": "bad",
                "version": "1.0.0",
                "capabilities": [".fs"],
                "requires": {
                    "fs": [
                        {
                            "actions": ["read"],
                            "paths": ["/workspace/../etc/**"],
                        }
                    ]
                },
            },
            {
                "schema": authority.MANIFEST_SCHEMA,
                "name": "bad",
                "version": "1.0.0",
                "capabilities": [".env"],
                "requires": {
                    "env": [
                        {
                            "actions": ["read", "read"],
                            "keys": ["HOME"],
                        }
                    ]
                },
            },
            {
                "schema": authority.MANIFEST_SCHEMA,
                "name": "bad",
                "version": "1.0.0",
                "capabilities": [],
                "requires": {
                    "fs": [
                        {
                            "actions": ["read"],
                            "paths": ["/workspace/**"],
                        }
                    ]
                },
            },
        ]
        for index, value in enumerate(malformed):
            with self.subTest(index=index):
                with self.assertRaises(authority.AuthorityError):
                    authority.Manifest.from_dict(value)

    def test_concrete_request_rejects_wildcards(self):
        for path in ("/workspace/**", "/**"):
            with self.subTest(path=path):
                base = {
                    "schema": authority.REQUEST_SCHEMA,
                    "boundary": "mcp_test",
                    "package": AuthorityFixture.probe.name,
                    "domain": "fs",
                    "action": "read",
                    "resource": {"type": "path", "path": path},
                }
                with self.assertRaises(authority.AuthorityError):
                    authority.evaluate_request(
                        base,
                        AuthorityFixture.probe,
                        AuthorityFixture.host_grant,
                    )

    def test_request_schema_rejects_subtree_selectors(self):
        schema = json.loads(
            (HERE / "request.schema.json").read_text(encoding="utf-8")
        )
        pattern = schema["$defs"]["fsResource"]["properties"]["path"]["pattern"]
        for value in ("/**", "/workspace/**"):
            with self.subTest(value=value):
                self.assertIsNone(re.search(pattern, value))
        self.assertIsNotNone(re.search(pattern, "/workspace/src/main.keel"))

    def test_connect_and_listen_without_ports_fail_before_authorization(self):
        for action, host in (("connect", "api.kova.dev"), ("listen", "127.0.0.1")):
            with self.subTest(action=action):
                request = {
                    "schema": authority.REQUEST_SCHEMA,
                    "boundary": "mcp_test",
                    "package": AuthorityFixture.probe.name,
                    "domain": "net",
                    "action": action,
                    "resource": {"type": "host", "host": host},
                }
                audit = authority.AuditLog()
                with self.assertRaisesRegex(
                    authority.AuthorityError, r"^request\.resource\.port:"
                ):
                    authority.evaluate_request(
                        request,
                        AuthorityFixture.probe,
                        AuthorityFixture.host_grant,
                        auditor=audit,
                    )
                self.assertEqual(audit.events, [])

    def test_grant_schema_requires_ports_for_connect_and_listen_denies(self):
        schema = json.loads(
            (HERE / "grant.schema.json").read_text(encoding="utf-8")
        )
        conditions = schema["$defs"]["denyRule"]["allOf"]
        guarded = any(
            condition.get("if", {})
            .get("properties", {})
            .get("domain", {})
            .get("const")
            == "net"
            and condition.get("if", {})
            .get("properties", {})
            .get("actions", {})
            .get("contains", {})
            .get("enum")
            == ["connect", "listen"]
            and condition.get("then", {}).get("required") == ["ports"]
            for condition in conditions
        )
        self.assertTrue(guarded)

    def test_schema_documents_are_valid_json(self):
        expected = {
            "capability-map.schema.json",
            "kova.mod.schema.json",
            "grant.schema.json",
            "request.schema.json",
            "audit-event.schema.json",
            "decision.schema.json",
        }
        actual = {
            path.name for path in HERE.glob("*.schema.json")
        }
        self.assertTrue(expected <= actual)
        schema_ids = {
            "kova.mod.schema.json": authority.MANIFEST_SCHEMA,
            "grant.schema.json": authority.GRANT_SCHEMA,
            "request.schema.json": authority.REQUEST_SCHEMA,
            "audit-event.schema.json": authority.AUDIT_SCHEMA,
            "decision.schema.json": authority.DECISION_SCHEMA,
        }
        for name in sorted(expected):
            with self.subTest(schema=name):
                value = json.loads((HERE / name).read_text(encoding="utf-8"))
                self.assertEqual(
                    value["$schema"],
                    "https://json-schema.org/draft/2020-12/schema",
                )
                if name in schema_ids:
                    schema_property = value["properties"]["schema"]
                    if "const" in schema_property:
                        self.assertEqual(schema_property["const"], schema_ids[name])
                    else:
                        self.assertEqual(schema_property["enum"][0], schema_ids[name])
                        self.assertEqual(
                            set(schema_property["enum"]),
                            {
                                schema_ids[name],
                                authority.LEGACY_SCHEMA_ALIASES[schema_ids[name]],
                            },
                        )
                refs = []

                def collect_refs(node):
                    if isinstance(node, dict):
                        if isinstance(node.get("$ref"), str):
                            refs.append(node["$ref"])
                        for child in node.values():
                            collect_refs(child)
                    elif isinstance(node, list):
                        for child in node:
                            collect_refs(child)

                collect_refs(value)
                for reference in refs:
                    target = reference.split("#", 1)[0]
                    if target.endswith(".json"):
                        self.assertTrue(
                            (HERE / target).is_file(),
                            f"{name} has unresolved local reference {reference}",
                        )


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.wasSuccessful():
        print(
            f"\nPASS: {result.testsRun} deterministic authority checks "
            "across fs/net/proc/env and all execution boundaries"
        )
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
