#!/usr/bin/env python3
"""Compute deterministic bootstrap cache keys and validate bootstrap.lock."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Iterable


ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = 1
HASH_SCHEMA = "kee/bootstrap-tree-v1"
TARGETS = ("linux-x86_64", "linux-aarch64", "macos-arm64", "windows-x86_64")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
VERSION_RE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.+-]+)?")
REVISION_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
TREE_SCOPES = {
    "compiler": ("compiler", "compiler/backend/llvm/bridge", "bootstrap.lock"),
    # Wasm runtime packs include the platform shim and generated GC from runtime/mem.
    "runtime": ("runtime/native", "runtime/abi/include/keel/runtime", "runtime/mem"),
}


class BootstrapError(ValueError):
    """A user-facing tree-hash or lock validation failure."""


def run_git(
    root: Path,
    *arguments: str,
    check: bool = True,
    input: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    command = ["git", "-C", str(root), *arguments]
    try:
        result = subprocess.run(command, input=input, capture_output=True, check=False)
    except OSError as error:
        raise BootstrapError(f"cannot execute git: {error}") from error
    if check and result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise BootstrapError(f"{' '.join(command)}: {message or result.returncode}")
    return result


def object_format(root: Path) -> str:
    result = run_git(root, "rev-parse", "--show-object-format").stdout.decode().strip()
    if result not in {"sha1", "sha256"}:
        raise BootstrapError(f"unsupported git object format: {result}")
    return result


def revision(root: Path, revision: str) -> str:
    if not (REVISION_RE.fullmatch(revision) or revision == "HEAD"):
        raise BootstrapError("revision must be HEAD or a full lowercase commit id")
    result = run_git(root, "rev-parse", "--verify", f"{revision}^{{commit}}")
    return result.stdout.decode().strip()


def git_paths(root: Path, *arguments: str) -> list[str]:
    output = run_git(root, *arguments).stdout
    return [
        path.decode("utf-8", "surrogateescape")
        for path in output.split(b"\0")
        if path
    ]


def tracked_entries(root: Path, revision: str) -> dict[str, tuple[str, bytes]]:
    entries: dict[str, tuple[str, bytes]] = {}
    output = run_git(root, "ls-tree", "-r", "-z", "--full-tree", revision).stdout
    for record in output.split(b"\0"):
        if not record:
            continue
        metadata, separator, path = record.partition(b"\t")
        if not separator:
            raise BootstrapError("invalid git ls-tree output")
        mode, kind, object_id = metadata.split(b" ", 2)
        if kind != b"blob" or mode not in {b"100644", b"100755", b"120000"}:
            continue
        entries[path.decode("utf-8", "surrogateescape")] = (
            mode.decode(), bytes.fromhex(object_id.decode())
        )
    return entries


def current_entries(root: Path) -> dict[str, tuple[str, bytes]]:
    """Hash non-ignored worktree files with Git's filter-aware object rules."""
    index = index_entries(root)
    dirty = dirty_paths(root)
    untracked = set(git_paths(root, "ls-files", "-z", "--others", "--exclude-standard"))
    honor_filemode = filemode_enabled(root)
    entries: dict[str, tuple[str, bytes]] = {}
    for path in sorted(set(index) | untracked):
        absolute = root / path
        try:
            info = absolute.lstat()
        except OSError:
            continue
        if info.st_mode & 0o170000 == 0o040000:
            continue
        if path in dirty or path in untracked:
            base_mode = index[path][0] if path in index else "100644"
            entries[path] = worktree_digest(root, path, base_mode, honor_filemode)
        else:
            entries[path] = index[path]
    return entries


def filemode_enabled(root: Path) -> bool:
    result = run_git(
        root, "config", "--type=bool", "--get", "core.filemode", check=False,
    )
    if result.returncode != 0:
        return True
    return result.stdout.strip().decode() != "false"


def index_entries(root: Path) -> dict[str, tuple[str, bytes]]:
    entries: dict[str, tuple[str, bytes]] = {}
    output = run_git(root, "ls-files", "-z", "--stage").stdout
    for record in output.split(b"\0"):
        if not record:
            continue
        metadata, separator, path = record.partition(b"\t")
        if not separator:
            raise BootstrapError("invalid git ls-files output")
        mode, object_id, stage = metadata.split(b" ")
        if stage != b"0" or mode not in {b"100644", b"100755", b"120000"}:
            continue
        entries[path.decode("utf-8", "surrogateescape")] = (
            mode.decode(), bytes.fromhex(object_id.decode())
        )
    return entries


def dirty_paths(root: Path) -> set[str]:
    paths = set()
    for arguments in (
        ("diff-files", "--name-only", "-z", "--no-renames"),
        ("diff-index", "--cached", "--name-only", "-z", "--no-renames", "HEAD", "--"),
    ):
        paths.update(git_paths(root, *arguments))
    return paths


def worktree_digest(
    root: Path,
    path: str,
    base_mode: str,
    honor_filemode: bool,
) -> tuple[str, bytes]:
    absolute = root / path
    if absolute.is_symlink():
        target = os.readlink(absolute).encode("utf-8", "surrogateescape")
        return "120000", git_content_digest(root, target)
    if honor_filemode:
        mode = "100755" if os.access(absolute, os.X_OK) else "100644"
    else:
        mode = base_mode
    return mode, git_worktree_digest(root, path)


def git_worktree_digest(root: Path, path: str) -> bytes:
    """Hash content through Git's attributes and clean filters."""
    result = run_git(
        root, "hash-object", f"--path={path}", "--stdin",
        input=(root / path).read_bytes(),
    )
    object_id = result.stdout.strip()
    if len(object_id) not in {40, 64}:
        raise BootstrapError(f"git hash-object returned an invalid object id for {path}")
    return bytes.fromhex(object_id.decode())


def git_content_digest(root: Path, content: bytes) -> bytes:
    result = run_git(root, "hash-object", "--no-filters", "--stdin", input=content)
    object_id = result.stdout.strip()
    if len(object_id) not in {40, 64}:
        raise BootstrapError("git hash-object returned an invalid content object id")
    return bytes.fromhex(object_id.decode())


def ignored_paths(root: Path, scopes: Iterable[str]) -> set[str]:
    arguments = ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--"]
    arguments.extend(scopes)
    return set(git_paths(root, *arguments))


def normalize_scope_path(path: str, scopes: Iterable[str]) -> str | None:
    for scope in scopes:
        if path == scope:
            return path
        if path.startswith(scope + "/"):
            return path
    return None


def scoped_entries(
    root: Path,
    revision: str,
) -> tuple[dict[str, tuple[str, bytes]], dict[str, str]]:
    """Return a content-addressed map using HEAD plus the worktree overlay."""
    tracked = {
        path: entry
        for path, entry in tracked_entries(root, revision).items()
        if normalize_scope_path(path, TREE_SCOPES["compiler"] + TREE_SCOPES["runtime"])
    }
    current = current_entries(root)
    ignored = ignored_paths(root, TREE_SCOPES["compiler"] + TREE_SCOPES["runtime"])
    current = {
        path: entry for path, entry in current.items()
        if path not in ignored
    }
    merged: dict[str, tuple[str, bytes]] = {}
    reasons: dict[str, str] = {}
    for path, entry in tracked.items():
        if path not in current:
            reasons[path] = "deleted in the worktree"
            continue
        merged[path] = entry
    for path, entry in current.items():
        if not normalize_scope_path(path, TREE_SCOPES["compiler"] + TREE_SCOPES["runtime"]):
            continue
        if path not in tracked:
            reasons[path] = "added in the worktree"
        elif tracked[path] != entry:
            reasons[path] = "modified in the worktree"
        merged[path] = entry
    return merged, reasons


def tree_digest(
    root: Path,
    kind: str,
    *,
    revision: str,
    worktree: dict[str, tuple[str, bytes]] | None = None,
) -> tuple[str, list[str]]:
    scopes = TREE_SCOPES[kind]
    if worktree is None:
        entries, reasons = scoped_entries(root, revision)
    else:
        entries = {
            path: entry for path, entry in worktree.items()
            if normalize_scope_path(path, scopes)
        }
        reasons = {}
    files = []
    for path in sorted(entries, key=lambda value: value.encode()):
        mode, digest = entries[path]
        if not isinstance(digest, bytes):
            raise BootstrapError(f"invalid content digest for {path}")
        files.append([path, mode, digest.hex()])
    document = {
        "schema": HASH_SCHEMA,
        "kind": kind,
        "scopes": list(scopes),
        "files": files,
    }
    key = hashlib.sha256(
        (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()
    ).hexdigest()
    return key, [f"{path}: {reason}" for path, reason in sorted(reasons.items())]


def cache_keys(root: Path, *, revision_name: str = "HEAD") -> dict:
    root = root.resolve()
    resolved = revision(root, revision_name)
    worktree, reasons = scoped_entries(root, resolved)
    compiler_key, _ = tree_digest(root, "compiler", revision=resolved, worktree=worktree)
    runtime_key, _ = tree_digest(root, "runtime", revision=resolved, worktree=worktree)
    object_format(root)
    scoped_reasons = {
        path: reason for path, reason in reasons.items()
        if normalize_scope_path(path, TREE_SCOPES["compiler"])
    }
    runtime_reasons = {
        path: reason for path, reason in reasons.items()
        if normalize_scope_path(path, TREE_SCOPES["runtime"])
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": resolved,
        "compiler_cache_key": compiler_key,
        "runtime_cache_key": runtime_key,
        "compiler_reasons": [
            f"{path}: {reason}" for path, reason in sorted(scoped_reasons.items())
        ],
        "runtime_reasons": [
            f"{path}: {reason}" for path, reason in sorted(runtime_reasons.items())
        ],
    }


def compare_receipt(root: Path, receipt: dict) -> dict:
    if not isinstance(receipt, dict):
        raise BootstrapError("cache receipt must be a JSON object")
    required = {"compiler_cache_key", "runtime_cache_key"}
    if not required <= set(receipt):
        raise BootstrapError(f"cache receipt must contain {sorted(required)}")
    current = cache_keys(root)
    reasons = []
    compiler = receipt["compiler_cache_key"] != current["compiler_cache_key"]
    runtime = receipt["runtime_cache_key"] != current["runtime_cache_key"]
    if compiler:
        detail = "; ".join(current["compiler_reasons"])
        reasons.append("compiler inputs changed" + (": " + detail if detail else ""))
    if runtime:
        detail = "; ".join(current["runtime_reasons"])
        reasons.append("runtime inputs changed" + (": " + detail if detail else ""))
    if not reasons:
        reasons.append("cache receipt and worktree match")
    return {
        "rebuild_compiler": compiler,
        "rebuild_runtime": runtime,
        "reason": "; ".join(reasons),
    }


def write_receipt(root: Path, path: Path) -> dict:
    keys = cache_keys(root)
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "compiler_cache_key": keys["compiler_cache_key"],
        "runtime_cache_key": keys["runtime_cache_key"],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return receipt


def validate_lock(document: object) -> None:
    if not isinstance(document, dict):
        raise BootstrapError("bootstrap.lock must be a JSON object")
    required = {"schema_version", "stage0_version", "channel", "native_abi_version", "artifacts"}
    optional = {"source_repository", "release_tag", "commit", "linux_static_bootstrap_compatible"}
    if set(document) - required - optional:
        raise BootstrapError(f"unknown bootstrap.lock fields: {sorted(set(document) - required - optional)}")
    missing = required - set(document)
    if missing:
        raise BootstrapError(f"missing bootstrap.lock fields: {sorted(missing)}")
    if document["schema_version"] != 1:
        raise BootstrapError("schema_version must be 1")
    if not isinstance(document["stage0_version"], str) or not VERSION_RE.fullmatch(document["stage0_version"]):
        raise BootstrapError("stage0_version must be a vX.Y.Z release tag")
    if document["channel"] not in {"stable", "preview"}:
        raise BootstrapError("channel must be stable or preview")
    abi = document["native_abi_version"]
    if isinstance(abi, bool) or not isinstance(abi, int) or abi < 1:
        raise BootstrapError("native_abi_version must be a positive integer")
    artifacts = document["artifacts"]
    if not isinstance(artifacts, dict) or set(artifacts) != set(TARGETS):
        raise BootstrapError(f"artifacts must contain exactly {list(TARGETS)}")
    for target, record in artifacts.items():
        if not isinstance(record, dict):
            raise BootstrapError(f"artifact {target} must be an object")
        expected = {"url", "sha256"}
        if set(record) != expected:
            raise BootstrapError(f"artifact {target} must contain url and sha256")
        if not isinstance(record["url"], str) or not record["url"].startswith(("https://", "http://")):
            raise BootstrapError(f"artifact {target} has an invalid URL")
        if not isinstance(record["sha256"], str) or not SHA256_RE.fullmatch(record["sha256"]):
            raise BootstrapError(f"artifact {target} has an invalid SHA-256")
    if "commit" in document and not isinstance(document["commit"], str):
        raise BootstrapError("commit must be a string")
    if "release_tag" in document and not isinstance(document["release_tag"], str):
        raise BootstrapError("release_tag must be a string")
    if "source_repository" in document and not isinstance(document["source_repository"], str):
        raise BootstrapError("source_repository must be a string")
    if "linux_static_bootstrap_compatible" in document and not isinstance(
        document["linux_static_bootstrap_compatible"], bool
    ):
        raise BootstrapError("linux_static_bootstrap_compatible must be a boolean")


def load_lock(path: Path) -> dict:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise BootstrapError(f"cannot read {path}: {error}") from error
    validate_lock(document)
    return document


def command_tree_hash(args: argparse.Namespace) -> int:
    try:
        result = cache_keys(args.root, revision_name=args.revision)
        if args.github_output:
            text = "\n".join([
                f"compiler_cache_key={result['compiler_cache_key']}",
                f"runtime_cache_key={result['runtime_cache_key']}",
                f"compiler_revision={result['revision']}",
            ]) + "\n"
            destination = args.output or os.environ.get("GITHUB_OUTPUT")
            if destination:
                with Path(destination).open("a", encoding="utf-8") as output:
                    output.write(text)
            else:
                print(text, end="")
        else:
            if args.output:
                args.output.write_text(json.dumps(result, sort_keys=True, indent=2) + "\n", encoding="utf-8")
            else:
                print(json.dumps(result, sort_keys=True, indent=2))
        return 0
    except (OSError, BootstrapError) as error:
        print(f"bootstrap_lock: {error}", file=sys.stderr)
        return 1


def command_validate(args: argparse.Namespace) -> int:
    try:
        document = load_lock(args.lock)
        if args.stage0_version and document["stage0_version"] != args.stage0_version:
            raise BootstrapError(
                f"stage0_version {document['stage0_version']} does not match {args.stage0_version}"
            )
        if args.native_abi_version is not None and document["native_abi_version"] != args.native_abi_version:
            raise BootstrapError(
                f"native_abi_version {document['native_abi_version']} does not match {args.native_abi_version}"
            )
        print(f"valid bootstrap.lock: stage0 {document['stage0_version']} "
              f"ABI {document['native_abi_version']} ({document['channel']})")
        return 0
    except (OSError, BootstrapError) as error:
        print(f"bootstrap_lock: {error}", file=sys.stderr)
        return 1


def command_should_rebuild(args: argparse.Namespace) -> int:
    try:
        if args.receipt is None:
            result = {
                "rebuild_compiler": True,
                "rebuild_runtime": True,
                "reason": "no cache receipt supplied",
            }
        elif not args.receipt.is_file():
            result = {
                "rebuild_compiler": True,
                "rebuild_runtime": True,
                "reason": "cache receipt is missing",
            }
        else:
            result = compare_receipt(args.root, json.loads(args.receipt.read_text(encoding="utf-8")))
        print(json.dumps(result, sort_keys=True))
        if args.github_output:
            with args.github_output.open("a", encoding="utf-8") as output:
                for key, value in result.items():
                    output.write(f"{key}={str(value).lower() if isinstance(value, bool) else value}\n")
        return 0
    except (OSError, json.JSONDecodeError, BootstrapError) as error:
        print(f"bootstrap_lock: {error}", file=sys.stderr)
        return 1


def command_receipt(args: argparse.Namespace) -> int:
    try:
        receipt = write_receipt(args.root, args.output)
        resolved = args.output.resolve()
        print(json.dumps({
            "compiler_cache_key": receipt["compiler_cache_key"],
            "runtime_cache_key": receipt["runtime_cache_key"],
            "receipt": str(resolved),
        }, sort_keys=True))
        return 0
    except (OSError, BootstrapError) as error:
        print(f"bootstrap_lock: {error}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    subparsers = parser.add_subparsers(dest="command", required=True)

    tree = subparsers.add_parser("tree-hash", help="compute compiler/runtime cache keys")

    tree.add_argument("--revision", default="HEAD")
    tree.add_argument("--output", type=Path)
    tree.add_argument("--github-output", action="store_true",
                      help="write GITHUB_OUTPUT key=value lines")

    validate = subparsers.add_parser("validate", help="validate bootstrap.lock")
    validate.add_argument("lock", type=Path, nargs="?", default=Path("bootstrap.lock"))
    validate.add_argument("--stage0-version")
    validate.add_argument("--native-abi-version", type=int)

    rebuild = subparsers.add_parser("should-rebuild", help="compare a receipt to the worktree")
    rebuild.add_argument("--receipt", type=Path)
    rebuild.add_argument("--github-output", type=Path)

    receipt = subparsers.add_parser("receipt", help="write a local cache receipt")
    receipt.add_argument("output", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {
        "tree-hash": command_tree_hash,
        "validate": command_validate,
        "should-rebuild": command_should_rebuild,
        "receipt": command_receipt,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
