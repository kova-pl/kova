"""Command-line entry point for the workspace lock auditor."""

import argparse
from pathlib import Path
import sys

from package_authority import AuthorityError, BOUNDARIES, grant_from_file, load_json
from tools.registry.index_format import normalize_sha256, parse_auto
from tools.registry.index_format.errors import IndexFormatError
from tools.registry.lock_trust import (
    ContentAddressedCache, LockTrustError, canonical_json, parse_timestamp,
    parse_trust_store, strict_json_loads,
)
from tools.registry.solver import SolverError

from .engine import audit, render_text
from .graph import AuditInputError, parse_graph
from .inputs import parse_advisories, parse_manifests, parse_policy


def read_graph(path):
    return parse_graph(strict_json_loads(path.read_bytes()))


def check_pin(actual, expected, label):
    if expected is not None and actual != normalize_sha256(expected, path=label):
        raise AuditInputError(f"{label} pin does not match the supplied input")


def run(args):
    graph = read_graph(args.lock)
    manifests = parse_manifests(load_json(args.manifests), graph)
    policy = parse_policy(load_json(args.policy))
    grant = grant_from_file(args.host_grant)
    trust = parse_trust_store(args.trust.read_bytes())
    at = parse_timestamp(args.at, path="--at")
    advisories = parse_advisories(strict_json_loads(args.advisories.read_bytes()))
    check_pin(trust.digest, args.trust_digest, "trust digest")
    check_pin(advisories[1], args.advisories_digest, "advisories digest")

    index = None
    if args.index is not None:
        index = parse_auto(args.index.read_bytes())
        check_pin(index.digest, args.index_digest, "registry index digest")
    baseline = None
    if args.previous_lock is not None:
        old_graph = read_graph(args.previous_lock)
        old_manifests = parse_manifests(load_json(args.previous_manifests), old_graph, baseline=True)
        baseline = old_graph, old_manifests
    cache = ContentAddressedCache(args.cache) if args.cache is not None else None
    return audit(
        graph, manifests, policy, grant, args.boundary, advisories=advisories,
        trust=trust, at=at, cache=cache, index=index, baseline=baseline,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Audit a Kovar workspace lock offline.")
    parser.add_argument("lock", type=Path, help="canonical lockfile or versioned lock graph")
    parser.add_argument("--manifests", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--host-grant", type=Path, required=True)
    parser.add_argument("--boundary", choices=BOUNDARIES, required=True)
    parser.add_argument("--trust", type=Path, required=True)
    parser.add_argument("--trust-digest")
    parser.add_argument("--at", required=True, help="RFC 3339 trust evaluation time")
    parser.add_argument("--advisories", type=Path, required=True)
    parser.add_argument("--advisories-digest")
    parser.add_argument("--index", type=Path, help="pinned JSON or NDJSON registry snapshot")
    parser.add_argument("--index-digest")
    parser.add_argument("--cache", type=Path, help="local content-addressed artifact cache")
    parser.add_argument("--previous-lock", type=Path)
    parser.add_argument("--previous-manifests", type=Path)
    parser.add_argument("--format", choices=("json", "text"), default="json")
    args = parser.parse_args(argv)
    if (args.index is None) != (args.index_digest is None):
        parser.error("--index and --index-digest must be supplied together")
    if (args.previous_lock is None) != (args.previous_manifests is None):
        parser.error("--previous-lock and --previous-manifests must be supplied together")

    try:
        report = run(args)
        content = canonical_json(report) if args.format == "json" else render_text(report)
        sys.stdout.buffer.write((content + "\n").encode("utf-8"))
    except (AuditInputError, AuthorityError, IndexFormatError, LockTrustError,
            SolverError, OSError, UnicodeError) as error:
        print(f"manager audit: {error}", file=sys.stderr)
        return 2
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
