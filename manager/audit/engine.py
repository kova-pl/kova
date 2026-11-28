"""Audit locked packages and attach findings to their complete dependency paths."""

from collections import defaultdict

from package_authority import authorize_capability, capability_set_subset
from package_authority.scopes import ordered
from tools.registry.lock_trust import (
    CacheCorruptError, CacheMissingError, VerificationError, canonical_json, format_timestamp,
    verify_locked_package,
)
from tools.registry.solver import requirement_matches

from .graph import package_id
from .inputs import SEVERITIES
from .licenses import license_issues

REPORT_FORMAT = "kovar.manager.audit.report/v1"


class Findings:
    def __init__(self, graph):
        self.graph = graph
        self.rows = []

    def add(self, identity, level, category, code, message, details=None, *, root=None, parent=None):
        paths = (
            ((*path, identity) for path in self.graph.paths(parent, root))
            if parent else self.graph.paths(identity, root)
        )
        for path in paths:
            self.rows.append({
                "severity": level,
                "category": category,
                "code": code,
                "package_id": identity,
                "dependency_path": list(path),
                "message": message,
                "details": details or {},
            })

    def ordered(self):
        return sorted(self.rows, key=lambda row: (
            SEVERITIES.index(row["severity"]), row["category"], row["package_id"],
            row["dependency_path"], row["code"], canonical_json(row["details"]), row["message"],
        ))


def audit_licenses(findings, manifests, policy):
    for identity, metadata in manifests.items():
        for code, message, details in license_issues(
            metadata.license, policy.license_rules, policy.license_exceptions.get(identity, ()),
        ):
            level = "high" if code in {"license_copyleft", "license_disallowed"} else "medium"
            findings.add(identity, level, "license", code, message, details)


def match_baseline_roots(graph, old_graph):
    unchanged = graph.entry_points & old_graph.entry_points
    matches = {root: root for root in unchanged}
    current_by_name = defaultdict(list)
    previous_by_name = defaultdict(list)
    for root in graph.entry_points - unchanged:
        current_by_name[graph.packages[root].name].append(root)
    for root in old_graph.entry_points - unchanged:
        previous_by_name[old_graph.packages[root].name].append(root)
    for name, current in current_by_name.items():
        previous = previous_by_name.get(name, ())
        if len(current) == len(previous) == 1:
            matches[current[0]] = previous[0]
    return matches


def audit_authority(findings, manifests, policy, grant, boundary, baseline):
    graph = findings.graph
    previous_requirements = defaultdict(set)
    baseline_roots = {}
    if baseline is not None:
        old_graph, old_manifests = baseline
        baseline_roots = match_baseline_roots(graph, old_graph)
        for identity, metadata in old_manifests.items():
            manifest = metadata.manifest
            for root in old_graph.roots[identity]:
                previous_requirements[root, manifest.name].update(manifest.requirements)

    subtree_domains = {}
    complete_subtrees = set()
    for identity in reversed(graph.order):
        package = graph.packages[identity]
        edges = {edge.name: edge for edge in package.dependencies}
        domains = set().union(*(subtree_domains[package_id(edge)] for edge in edges.values()))
        subtree_domains[identity] = domains
        metadata = manifests.get(identity)
        if metadata is None:
            continue
        manifest = metadata.manifest
        domains.update(atom.domain for atom in manifest.requirements)
        # An unknown child's requirements make extra declared domains inconclusive.
        complete = all(package_id(edge) in complete_subtrees for edge in edges.values())
        if complete:
            complete_subtrees.add(identity)
        if domains - manifest.capabilities or (complete and manifest.capabilities != domains):
            findings.add(
                identity, "high", "authority", "capability_aggregation_mismatch",
                "declared capability domains differ from the locked subtree",
                {"declared": sorted(manifest.capabilities), "observed": sorted(domains),
                 "complete": complete},
            )
        for alias, dependency in sorted(manifest.dependencies.items()):
            edge = edges.get(dependency.package)
            if edge is None or (dependency.version is not None and edge.version != dependency.version):
                findings.add(
                    identity, "high", "integrity", "manifest_dependency_mismatch",
                    "manifest dependency does not match the lock",
                    {"alias": alias, "dependency": dependency.package,
                     "declared_version": dependency.version, "locked_version": edge.version if edge else None},
                )

        for atom in ordered(manifest.requirements):
            capability = atom.to_dict()
            if not capability_set_subset(policy.grant_ceiling, (atom,)):
                findings.add(
                    identity, "high", "authority", "grant_ceiling_exceeded",
                    "declared requirement exceeds the workspace grant ceiling", {"capability": capability},
                )
            decision = authorize_capability(manifest=None, grant=grant, boundary=boundary, capability=atom)
            if not decision.allowed:
                findings.add(
                    identity, "high", "authority", "host_grant_mismatch", decision.reason.message,
                    {"capability": capability, "reason": decision.reason.to_dict(), "boundary": boundary},
                )
            if baseline is None:
                continue
            for root in sorted(graph.roots[identity]):
                previous_root = baseline_roots.get(root)
                previous = previous_requirements.get((previous_root, manifest.name), ())
                if not capability_set_subset(previous, (atom,)):
                    findings.add(
                        identity, "high", "authority", "capability_elevation",
                        "declared requirement is outside this package's baseline authority",
                        {"capability": capability}, root=root,
                    )


def audit_versions(findings):
    graph = findings.graph
    by_name = defaultdict(list)
    for identity, package in graph.packages.items():
        by_name[package.name].append(identity)
    for identities in by_name.values():
        if len(identities) == 1:
            continue
        for identity in identities:
            for root in sorted(graph.roots[identity]):
                conflicts = [
                    other for other in identities if other != identity and root in graph.roots[other]
                ]
                if conflicts:
                    findings.add(
                        identity, "high", "integrity", "diamond_version_conflict",
                        "this root resolves multiple versions of the same package",
                        {"conflicts_with": conflicts}, root=root,
                    )
                else:
                    findings.add(
                        identity, "medium", "integrity", "duplicate_package_versions",
                        "the lock resolves other versions of this package under different roots",
                        {"conflicts_with": [other for other in identities if other != identity]}, root=root,
                    )


def audit_registry_record(findings, package, record):
    identity = package_id(package)
    if record is None:
        findings.add(identity, "high", "integrity", "registry_package_missing",
                     "locked package is absent from the pinned registry index")
        return
    if record.yanked:
        findings.add(identity, "high", "integrity", "yanked_package",
                     "the pinned registry index marks this package as yanked",
                     {"reason": record.yanked_reason})
    if package.artifact_digest != record.source.artifact_digest:
        findings.add(
            identity, "critical", "integrity", "registry_digest_mismatch",
            "locked artifact digest differs from the pinned registry digest",
            {"locked_digest": package.artifact_digest, "registry_digest": record.source.artifact_digest},
        )
    elif package.source != record.source:
        findings.add(identity, "high", "integrity", "registry_source_mismatch",
                     "locked artifact source differs from the pinned registry source")

    edges = {edge.name: edge for edge in package.dependencies}
    for dependency in record.dependencies.normal:
        details = {"dependency": dependency.name, "range": dependency.requirement}
        edge = edges.get(dependency.name)
        if edge is None:
            findings.add(identity, "high", "integrity", "registry_dependency_missing",
                         "normal dependency from the pinned registry index is absent from the lock", details)
        elif not requirement_matches(dependency.requirement, edge.version):
            findings.add(
                package_id(edge), "high", "integrity", "dependency_version_conflict",
                "locked version does not satisfy the parent's pinned registry requirement",
                details, parent=identity,
            )


def audit_integrity(findings, manifests, advisories, trust, at, cache, index):
    records = {package_id(record): record for record in index.packages} if index is not None else None
    artifact_checks = {}
    for identity, package in findings.graph.packages.items():
        if identity not in manifests:
            findings.add(identity, "high", "integrity", "manifest_missing",
                         "no manifest was supplied for this locked package")
        if records is not None:
            audit_registry_record(findings, package, records.get(identity))
        for advisory in advisories.get(package.name, ()):
            if advisory.requirement.matches(package.version):
                findings.add(
                    identity, advisory.severity, "integrity", advisory.code, advisory.message,
                    {"advisory_id": advisory.id, "range": advisory.requirement.text},
                )

        signer = {"key_id": package.signature_key_id}
        if package.signature is None:
            findings.add(identity, "high", "integrity", "signature_unverified",
                         "no package signature was recorded", signer)
        else:
            try:
                verify_locked_package(package, trust, now=at)
            except VerificationError as error:
                code = "signature_invalid" if error.code.startswith("signature_") else "untrusted_signer"
                level = "critical" if code == "signature_invalid" or error.code == "revoked_key" else "high"
                findings.add(identity, level, "integrity", code, error.message,
                             {**signer, "reason": error.code})

        digest = package.artifact_digest
        if digest not in artifact_checks:
            artifact_checks[digest] = check_artifact(cache, digest)
        issue = artifact_checks[digest]
        if issue is not None:
            level, code, message = issue
            findings.add(identity, level, "integrity", code, message, {"digest": digest})


def check_artifact(cache, digest):
    if cache is None:
        return "high", "artifact_unverified", "no local artifact cache was supplied"
    try:
        cache.verify(digest)
    except CacheCorruptError as error:
        return "critical", "artifact_digest_mismatch", error.message
    except (CacheMissingError, FileNotFoundError):
        return "high", "artifact_unverified", "locked artifact is absent from the local cache"
    return None


def audit(graph, manifests, policy, grant, boundary, *, advisories, trust, at,
          cache=None, index=None, baseline=None):
    """Return a JSON-compatible report from validated, offline audit inputs."""
    advisory_records, advisory_digest = advisories
    findings = Findings(graph)
    audit_licenses(findings, manifests, policy)
    audit_authority(findings, manifests, policy, grant, boundary, baseline)
    audit_versions(findings)
    audit_integrity(findings, manifests, advisory_records, trust, at, cache, index)
    rows = findings.ordered()
    threshold = SEVERITIES.index(policy.fail_on)
    return {
        "format": REPORT_FORMAT,
        "lock_digest": graph.digest,
        "baseline_lock_digest": baseline[0].digest if baseline is not None else None,
        "registry_index_digest": index.digest if index is not None else None,
        "advisories_digest": advisory_digest,
        "trust_digest": trust.digest,
        "evaluated_at": format_timestamp(at),
        "boundary": boundary,
        "fail_on": policy.fail_on,
        "ok": not any(SEVERITIES.index(row["severity"]) <= threshold for row in rows),
        "findings": rows,
    }


def render_text(report):
    count = len(report["findings"])
    result = "PASS" if report["ok"] else "FAIL"
    lines = [f"{result} ({count} findings, fail on {report['fail_on']} or higher)"]
    for finding in report["findings"]:
        path = " -> ".join(finding["dependency_path"])
        message = canonical_json(finding["message"])[1:-1]
        lines.append(f"{finding['severity'].upper()} {finding['category']}/{finding['code']} {path}")
        lines.append(f"  {message}")
        if finding["details"]:
            lines.append(f"  {canonical_json(finding['details'])}")
    return "\n".join(lines)
