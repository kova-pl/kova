"""Standalone authority commands over resolved, local inputs."""

import argparse
import sys

from . import (
    BOUNDARIES, AuthorityError, audit_package_graph, canonical_json, compile_check,
    delegate_grant, evaluate_request, grant_from_file, graph_from_file,
    graph_from_manifests, load_json, manifest_from_file, runtime_ceiling,
)


def _graph_input(parser):
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--graph", help="resolved package graph JSON")
    source.add_argument("--manifest", help="root kovar.mod")
    parser.add_argument("--dependency", action="append", default=[], help="resolved dependency manifest")


def _load_graph(args):
    if args.graph is not None:
        if not args.graph:
            raise AuthorityError("--graph path must not be empty")
        if args.dependency:
            raise AuthorityError("--dependency requires --manifest")
        return graph_from_file(args.graph)
    return graph_from_manifests(
        manifest_from_file(args.manifest), [manifest_from_file(path) for path in args.dependency],
    )


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    audit = commands.add_parser("audit", help="aggregate and audit resolved static requirements")
    _graph_input(audit)
    check = commands.add_parser("check", help="compile-check the resolved closure against a host grant")
    _graph_input(check)
    check.add_argument("--grant", required=True)
    check.add_argument("--boundary", choices=BOUNDARIES, required=True)
    authorize = commands.add_parser("authorize", help="evaluate one concrete request")
    authorize.add_argument("--manifest", required=True)
    authorize.add_argument("--grant", required=True)
    authorize.add_argument("--request", required=True)
    delegate = commands.add_parser("delegate", help="evaluate one requested delegation")
    delegate.add_argument("--parent", required=True)
    delegate.add_argument("--requested", required=True)
    delegate.add_argument("--boundary", choices=BOUNDARIES, required=True)
    ceiling = commands.add_parser("ceiling", help="compute the host grant's runtime bitmask")
    ceiling.add_argument("--grant", required=True)
    ceiling.add_argument("--boundary", choices=BOUNDARIES, required=True)
    return parser


def _execute(args):
    if args.command == "audit":
        report = audit_package_graph(_load_graph(args))
        return not report["diagnostics"], report
    if args.command == "check":
        result = compile_check(_load_graph(args), grant_from_file(args.grant), args.boundary)
        return result.ok, result.to_dict()
    if args.command == "authorize":
        decision = evaluate_request(
            load_json(args.request), manifest_from_file(args.manifest),
            grant_from_file(args.grant), strict=True,
        )
        return decision.allowed, decision.to_dict()
    if args.command == "delegate":
        result = delegate_grant(
            grant_from_file(args.parent), grant_from_file(args.requested), args.boundary,
        )
        return result.allowed, result.to_dict()
    return True, {"mask": runtime_ceiling(grant_from_file(args.grant), args.boundary)}


def main():
    args = _parser().parse_args()
    try:
        ok, record = _execute(args)
        print(canonical_json(record))
    except (AuthorityError, OSError, UnicodeError) as error:
        code = error.code if isinstance(error, AuthorityError) else "invalid_authority_input"
        print(canonical_json({"code": code, "message": str(error)}), file=sys.stderr)
        return 2
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
