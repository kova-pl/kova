"""Command-line interface for lock creation, verification, and offline replay."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from pathlib import Path
import sys
from typing import Any

from ..index_format import normalize_sha256, parse_auto
from ..index_format.errors import IndexFormatError
from ..solver.errors import SolverError
from . import lock_snapshot
from .cache import ContentAddressedCache
from .canonical import canonical_json_bytes, strict_json_loads
from .errors import (
    DigestMismatchError,
    LockTrustError,
    MissingSignatureError,
    ValidationError,
)
from .model import (
    SignatureMetadata,
    parse_lockfile,
    serialize_lockfile_bytes,
    signature_from_mapping,
)
from .replay import (
    replay_lockfile,
    verify_lock_against_snapshot,
)
from .trust import (
    SigningKey,
    parse_trust_store,
    verify_lockfile,
)


EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2


def _read(path: str) -> bytes:
    if path == "-":
        return sys.stdin.buffer.read()
    return Path(path).read_bytes()


def _write(path: str | None, payload: bytes) -> None:
    if path is None or path == "-":
        sys.stdout.buffer.write(payload)
        return
    Path(path).write_bytes(payload)


def _split_assignment(value: str, option: str) -> tuple[str, str | None]:
    text = value.strip()
    for separator in ("=", "@"):
        if separator in text:
            name, remainder = text.split(separator, 1)
            name = name.strip()
            remainder = remainder.strip()
            if not name:
                raise ValueError(f"{option} requires a package name")
            return name, remainder
    return text, None


def _version_assignment(value: str, option: str) -> tuple[str, str]:
    name, version = _split_assignment(value, option)
    if version is None or not version:
        raise ValueError(f"{option} requires NAME=VERSION")
    return name, version


def _feature_assignment(value: str) -> tuple[str, tuple[str, ...]]:
    name, features = _split_assignment(value, "--features")
    if features is None:
        raise ValueError("--features requires NAME=FEATURE[,FEATURE...]")
    return name, tuple(
        feature.strip()
        for feature in features.split(",")
        if feature.strip()
    )


def _dependency_groups(value: str) -> tuple[str, ...]:
    groups = tuple(
        group.strip()
        for group in value.split(",")
        if group.strip()
    )
    if not groups:
        raise ValueError("--dependency-groups requires at least one group")
    return groups


def _signature_manifest(path: str) -> dict[str, SignatureMetadata]:
    value = strict_json_loads(_read(path))
    if not isinstance(value, Mapping):
        raise ValidationError(
            "signature manifest must be a JSON object",
            path="signatures",
            code="invalid_signature_manifest",
        )
    values: Mapping[Any, Any]
    if "signatures" in value:
        nested = value["signatures"]
        if not isinstance(nested, Mapping):
            raise ValidationError(
                "signatures must be a JSON object",
                path="signatures.signatures",
                code="invalid_signature_manifest",
            )
        values = nested
    else:
        values = value
    result: dict[str, SignatureMetadata] = {}
    for key, item in values.items():
        if not isinstance(key, str):
            raise ValidationError(
                "signature manifest keys must be strings",
                path="signatures",
                code="invalid_signature_manifest",
            )
        result[key] = signature_from_mapping(
            item,
            path=f"signatures.{key}",
        )
    return result


def _render_text(command: str, report: Mapping[str, Any]) -> str:
    if command == "verify":
        keys = ",".join(report.get("key_ids", ())) or "-"
        return (
            f"verified {report['kind']} {report['digest']} "
            f"packages={len(report.get('packages', ()))} keys={keys}\n"
        )
    if command == "replay":
        return (
            f"replayed {report['lock_digest']} "
            f"packages={report.get('packages', 0)}\n"
        )
    if command == "trust":
        lines = [
            f"trust-store {report['digest']} keys={len(report.get('keys', ()))}\n"
        ]
        for key in report.get("keys", ()):
            lines.append(
                f"{key['key_id']} {key['effective_status']} {key['fingerprint']}\n"
            )
        return "".join(lines)
    return ""


def _emit_report(
    command: str,
    report: Mapping[str, Any],
    *,
    output: str | None,
    output_format: str,
) -> None:
    if output_format == "text":
        _write(output, _render_text(command, report).encode("utf-8"))
        return
    _write(output, canonical_json_bytes(report) + b"\n")


def _run_lock(arguments: argparse.Namespace) -> int:
    snapshot = parse_auto(_read(arguments.snapshot))
    signatures = (
        _signature_manifest(arguments.signatures)
        if arguments.signatures
        else None
    )
    signer: SigningKey | None = None
    if arguments.signing_key:
        signer = SigningKey.from_file(
            arguments.signing_key,
            key_id=arguments.key_id,
        )
    if signer is None and signatures is None:
        raise MissingSignatureError(
            "--signing-key or --signatures is required",
            path="signing_key",
            code="missing_signing_key",
        )

    pinned = [
        _version_assignment(value, "--pin")
        for value in arguments.pin
    ]
    locked = [
        _version_assignment(value, "--lock")
        for value in arguments.lock
    ]
    requested_features: dict[str, tuple[str, ...]] = {}
    for value in arguments.features:
        name, features = _feature_assignment(value)
        requested_features[name] = tuple(
            sorted(
                set(requested_features.get(name, ()))
                | set(features)
            )
        )
    lockfile = lock_snapshot(
        snapshot,
        list(arguments.require),
        signer=signer,
        signatures=signatures,
        index_digest=arguments.index_digest,
        dependency_groups=_dependency_groups(arguments.dependency_groups),
        locked=locked,
        pinned=pinned,
        allow_yanked=arguments.allow_yanked,
        requested_features=requested_features,
    )
    _write(
        arguments.output,
        serialize_lockfile_bytes(lockfile),
    )
    return EXIT_OK


def _run_verify(arguments: argparse.Namespace) -> int:
    lockfile = parse_lockfile(_read(arguments.lockfile))
    trust_store = parse_trust_store(_read(arguments.trust))
    verification = verify_lockfile(
        lockfile,
        trust_store,
        now=arguments.at,
    )
    report = verification.to_mapping()
    report["command"] = "verify"
    if arguments.expected_lock_digest is not None:
        expected = normalize_sha256(
            arguments.expected_lock_digest, path="expected_lock_digest"
        )
        if verification.digest != expected:
            raise DigestMismatchError(
                f"expected lock digest {expected} does not match {verification.digest}",
                path="lockfile.digest",
                code="lock_digest_mismatch",
            )
    if arguments.index:
        if arguments.expected_lock_digest is None:
            raise ValidationError(
                "--index requires an independently trusted --expected-lock-digest",
                path="expected_lock_digest",
                code="missing_expected_lock_digest",
            )
        if lockfile.index_digest is None:
            raise ValidationError(
                "the lockfile has no source index digest",
                path="lockfile.index_digest",
                code="missing_index_digest",
            )
        snapshot = parse_auto(_read(arguments.index))
        verify_lock_against_snapshot(
            lockfile,
            snapshot,
            dependency_groups=_dependency_groups(
                arguments.dependency_groups
            ),
        )
        report["index_verified"] = True
    if arguments.cache:
        cache = ContentAddressedCache(arguments.cache)
        entries = tuple(
            cache.verify(package.artifact_digest)
            for package in lockfile.packages
        )
        report["cache"] = {
            "entries": len(entries),
            "root": str(cache.root),
            "verified": True,
        }
    _emit_report(
        "verify",
        report,
        output=arguments.output,
        output_format=arguments.format,
    )
    return EXIT_OK


def _run_replay(arguments: argparse.Namespace) -> int:
    lockfile = parse_lockfile(_read(arguments.lockfile))
    trust_store = parse_trust_store(_read(arguments.trust))
    snapshot = parse_auto(_read(arguments.index)) if arguments.index else None
    result = replay_lockfile(
        lockfile,
        trust_store,
        ContentAddressedCache(arguments.cache),
        output_dir=arguments.output_dir,
        now=arguments.at,
        snapshot=snapshot,
        dependency_groups=_dependency_groups(
            arguments.dependency_groups
        ),
    )
    report = result.to_mapping()
    report["command"] = "replay"
    _emit_report(
        "replay",
        report,
        output=arguments.output,
        output_format=arguments.format,
    )
    return EXIT_OK


def _run_trust(arguments: argparse.Namespace) -> int:
    store = parse_trust_store(_read(arguments.trust_store))
    for key_id in arguments.require_active:
        store.verify_key(key_id, now=arguments.at)
    keys = store.keys
    if arguments.key:
        keys = (store.key(arguments.key),)
    report = {
        "command": "trust",
        "digest": store.digest,
        "keys": [
            {
                **key.to_mapping(),
                "effective_status": key.effective_status(arguments.at),
                "fingerprint": key.fingerprint,
            }
            for key in keys
        ],
        "ok": True,
    }
    _emit_report(
        "trust",
        report,
        output=arguments.output,
        output_format=arguments.format,
    )
    return EXIT_OK


def _add_output_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="output format (default: json)",
    )
    parser.add_argument("-o", "--output", help="write output to this path")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kova-registry-lock",
        description=(
            "Create canonical signed lockfiles, verify registry trust, and "
            "replay artifacts from an offline cache."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    lock_parser = subparsers.add_parser(
        "lock",
        help="resolve an index snapshot and write a signed lockfile",
    )
    lock_parser.add_argument("snapshot", help="index JSON/NDJSON, or '-' for stdin")
    lock_parser.add_argument(
        "--require",
        action="append",
        default=[],
        metavar="NAME[=REQ]",
        help="root requirement; repeat for multiple packages",
    )
    lock_parser.add_argument(
        "--pin",
        action="append",
        default=[],
        metavar="NAME=VERSION",
        help="force an exact version",
    )
    lock_parser.add_argument(
        "--lock",
        action="append",
        default=[],
        metavar="NAME=VERSION",
        help="prefer a version during resolution",
    )
    lock_parser.add_argument(
        "--allow-yanked",
        action="append",
        default=[],
        metavar="NAME[@VERSION]|*",
        help="explicitly allow yanked versions",
    )
    lock_parser.add_argument(
        "--features",
        action="append",
        default=[],
        metavar="NAME=FEATURE[,FEATURE...]",
        help="request package features",
    )
    lock_parser.add_argument(
        "--dependency-groups",
        default="normal",
        metavar="GROUP[,GROUP...]",
        help="dependency groups to lock (default: normal)",
    )
    lock_parser.add_argument(
        "--signing-key",
        metavar="PATH",
        help="Ed25519 seed file (plain text or JSON)",
    )
    lock_parser.add_argument(
        "--key-id",
        metavar="ID",
        help="key ID for a plain signing-key file",
    )
    lock_parser.add_argument(
        "--signatures",
        metavar="PATH",
        help="JSON package-to-signature manifest",
    )
    lock_parser.add_argument(
        "--index-digest",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="record the source index digest in the lock (default: on)",
    )
    lock_parser.add_argument(
        "--format",
        choices=("json",),
        default="json",
        help="lockfile output format (default: json)",
    )
    lock_parser.add_argument("-o", "--output", help="write the lockfile to this path")

    verify_parser = subparsers.add_parser(
        "verify",
        help="verify a lockfile signature and optional source/cache integrity",
    )
    verify_parser.add_argument("lockfile", help="lockfile path, or '-' for stdin")
    verify_parser.add_argument("--trust", required=True, help="trust-store path")
    verify_parser.add_argument(
        "--index", help="source index snapshot (requires --expected-lock-digest)"
    )
    verify_parser.add_argument(
        "--expected-lock-digest",
        metavar="SHA256",
        help="independently trusted SHA-256 digest of the canonical lock body",
    )
    verify_parser.add_argument("--cache", help="optional content-addressed cache root")
    verify_parser.add_argument(
        "--dependency-groups",
        default="normal",
        metavar="GROUP[,GROUP...]",
        help="index dependency groups to cross-check (default: normal)",
    )
    verify_parser.add_argument(
        "--at",
        help="evaluation time for key status (RFC 3339; default: now)",
    )
    _add_output_arguments(verify_parser)

    replay_parser = subparsers.add_parser(
        "replay",
        help="replay a lockfile from the local cache without network access",
    )
    replay_parser.add_argument("lockfile", help="lockfile path, or '-' for stdin")
    replay_parser.add_argument("--trust", required=True, help="trust-store path")
    replay_parser.add_argument(
        "--cache",
        required=True,
        help="content-addressed cache root",
    )
    replay_parser.add_argument("--index", help="optional source index snapshot")
    replay_parser.add_argument(
        "--dependency-groups",
        default="normal",
        metavar="GROUP[,GROUP...]",
        help="index dependency groups to cross-check (default: normal)",
    )
    replay_parser.add_argument(
        "--output-dir",
        help="materialize verified artifacts under this directory",
    )
    replay_parser.add_argument(
        "--at",
        help="evaluation time for key status (RFC 3339; default: now)",
    )
    _add_output_arguments(replay_parser)

    trust_parser = subparsers.add_parser(
        "trust",
        help="inspect and validate a canonical trust store",
    )
    trust_parser.add_argument("trust_store", help="trust-store path, or '-' for stdin")
    trust_parser.add_argument("--key", help="show only this key ID")
    trust_parser.add_argument(
        "--require-active",
        action="append",
        default=[],
        metavar="KEY_ID",
        help="fail unless this key is active; repeat as needed",
    )
    trust_parser.add_argument(
        "--at",
        help="evaluation time for key status (RFC 3339; default: now)",
    )
    _add_output_arguments(trust_parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    arguments = parser.parse_args(argv)
    handlers = {
        "lock": _run_lock,
        "verify": _run_verify,
        "replay": _run_replay,
        "trust": _run_trust,
    }
    try:
        return handlers[arguments.command](arguments)
    except (LockTrustError, IndexFormatError, SolverError) as error:
        code = getattr(error, "code", "lock_trust_error")
        print(f"{parser.prog}: {code}: {error}", file=sys.stderr)
        return EXIT_FAILURE
    except OSError as error:
        print(f"{parser.prog}: io_error: {error}", file=sys.stderr)
        return EXIT_FAILURE
    except (TypeError, ValueError) as error:
        print(f"{parser.prog}: invalid_argument: {error}", file=sys.stderr)
        return EXIT_FAILURE


__all__ = ["EXIT_FAILURE", "EXIT_OK", "EXIT_USAGE", "main"]
