"""Parse the workspace policy and pinned audit inputs."""

from collections import defaultdict
from dataclasses import dataclass

from package_authority import Capability, Manifest, parse_manifest
from package_authority.scopes import array, flatten_map, string
from tools.registry.index_format import validate_package_name
from tools.registry.lock_trust import canonical_json_bytes, sha256_bytes
from tools.registry.solver import ParsedRequirement, parse_requirement

from .graph import AuditInputError, LockGraph, fields, package_id, validate_package_id
from .licenses import parse_expression

POLICY_FORMAT = "kovar.manager.audit.policy/v1"
MANIFEST_FORMAT = "kovar.manager.audit.manifests/v1"
ADVISORY_FORMAT = "kovar.manager.audit.advisories/v1"

SEVERITIES = ("critical", "high", "medium", "low")
ADVISORY_KINDS = {
    "vulnerability": ("known_vulnerability", "high"),
    "deprecation": ("deprecated_version", "medium"),
    "revocation": ("revoked_package", "critical"),
    "yank": ("yanked_package", "high"),
}


def document(value, name, expected_format, members):
    obj = fields(value, name, ("format", *members))
    if obj["format"] != expected_format:
        raise AuditInputError(f"{name}.format must be {expected_format!r}")
    return obj


def severity(value, where):
    if value not in SEVERITIES:
        raise AuditInputError(f"{where} must be one of {', '.join(SEVERITIES)}")
    return value


def policy_expression(value, where):
    text = string(value, where)
    try:
        return parse_expression(text)
    except ValueError as error:
        raise AuditInputError(f"{where}: {error}") from error


@dataclass(frozen=True)
class Policy:
    fail_on: str
    grant_ceiling: frozenset[Capability]
    license_rules: dict[str, str]
    license_exceptions: dict[str, set[tuple]]


def parse_policy(value):
    data = document(value, "policy", POLICY_FORMAT, ("fail_on", "grant_ceiling", "licenses"))
    licenses = fields(data["licenses"], "policy.licenses", ("allow",), ("deny", "copyleft", "exceptions"))
    rules = {}
    for group in ("allow", "deny", "copyleft"):
        where = f"policy.licenses.{group}"
        for entry in array(licenses.get(group, []), where):
            tree = policy_expression(entry, where)
            if tree[0] != "license":
                raise AuditInputError(f"{where} accepts only individual SPDX license terms")
            atom = tree[1]
            if atom in rules:
                raise AuditInputError(f"duplicate SPDX term {atom!r} in policy.licenses")
            rules[atom] = group

    exceptions = defaultdict(set)
    for entry in array(licenses.get("exceptions", []), "policy.licenses.exceptions"):
        where = "policy.licenses.exceptions"
        item = fields(entry, where, ("package_id", "expression"))
        identity = string(item["package_id"], f"{where}.package_id")
        validate_package_id(identity, f"{where}.package_id")
        tree = policy_expression(item["expression"], f"{where}.expression")
        if tree in exceptions[identity]:
            raise AuditInputError(f"duplicate license exception for {identity}")
        exceptions[identity].add(tree)
    return Policy(
        severity(data["fail_on"], "policy.fail_on"),
        flatten_map(data["grant_ceiling"], "policy.grant_ceiling", strict=True),
        rules,
        dict(exceptions),
    )


@dataclass(frozen=True)
class PackageMetadata:
    manifest: Manifest
    license: str | None


def parse_manifests(value, graph: LockGraph, *, baseline=False):
    data = document(value, "manifests", MANIFEST_FORMAT, ("packages",))
    if not isinstance(data["packages"], dict):
        raise AuditInputError("manifests.packages must be an object keyed by name@version")
    manifests = {}
    for identity, entry in sorted(data["packages"].items()):
        where = f"manifests.packages[{identity!r}]"
        if identity not in graph.packages:
            raise AuditInputError(f"{where} is absent from the lock graph")
        item = fields(entry, where, ("manifest",), ("license",))
        raw = item["manifest"]
        manifest = (
            parse_manifest(raw, where)
            if isinstance(raw, str)
            else Manifest.from_dict(raw, where, strict=True)
        )
        if package_id(manifest) != identity:
            raise AuditInputError(f"{where} manifest does not match its locked name and version")
        license_expression = item.get("license")
        if license_expression is not None and not isinstance(license_expression, str):
            raise AuditInputError(f"{where}.license must be a string or null")
        manifests[identity] = PackageMetadata(manifest, license_expression)
    if baseline:
        missing = sorted(graph.packages.keys() - manifests.keys())
        if missing:
            raise AuditInputError(f"baseline manifest is missing for {missing[0]}")
    return manifests


@dataclass(frozen=True)
class Advisory:
    id: str
    requirement: ParsedRequirement
    code: str
    severity: str
    message: str


def parse_advisories(value):
    data = document(value, "advisories", ADVISORY_FORMAT, ("advisories",))
    advisories = defaultdict(list)
    records = {}
    for entry in array(data["advisories"], "advisories.advisories"):
        where = "advisory"
        item = fields(entry, where, ("id", "package", "range", "kind", "message"))
        identity = string(item["id"], "advisory.id")
        if identity in records:
            raise AuditInputError(f"duplicate advisory ID {identity!r}")
        package = validate_package_name(item["package"], path="advisory.package")
        kind = string(item["kind"], "advisory.kind")
        if kind not in ADVISORY_KINDS:
            raise AuditInputError(f"advisory.kind is unknown: {kind!r}")
        code, level = ADVISORY_KINDS[kind]
        requirement = parse_requirement(string(item["range"], "advisory.range"))
        message = string(item["message"], "advisory.message")
        advisories[package].append(Advisory(identity, requirement, code, level, message))
        records[identity] = {**item, "range": requirement.text}
    body = {"format": ADVISORY_FORMAT, "advisories": [records[key] for key in sorted(records)]}
    return dict(advisories), sha256_bytes(canonical_json_bytes(body))
