#!/usr/bin/env python3
"""Compute and move layered Kova CI build-artifact caches."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Iterable


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bootstrap_lock
from check_cpp_loc_guard import HOTPATCH_RELOC_HEADER


BUILD_DIR_TOKEN = "@KOVA_BUILD_DIR@"
MANIFEST_NAME = "cache-manifest.json"
MANIFEST_SCHEMA = "kova-ci-cache-v1"
CACHE_KEY_SCHEMA = "kova-ci-cache-key-v1"
NATIVE_KEY_SCHEMA = "kova-native-cache-key-v1"
NATIVE_OBJECT_PREFIX = "kova-objects-v2"
STAGE1_OBJECTS = {
    "stage1-objects": ("stage1-bin/kova.o", "scalar-diagnostics/kova-stage2.a"),
    "stage1-harness": ("stage1-test-harness/stage1-tests.a",),
}
RUNTIME_CORE_FILES = ("libkova_rt_core.a", "kova_rt_core.inputs")
EXACT_ARTIFACTS = {**STAGE1_OBJECTS, "runtime-core": RUNTIME_CORE_FILES}
SHARED_BRIDGE_FILES = {
    "linux": ("libkova_llvm_bridge.so",),
    "macos": ("libkova_llvm_bridge.dylib",),
    "windows": ("kova_llvm_bridge.dll", "kova_llvm_bridge.lib"),
}
LAYERS = ("compiler", "runtime", "bridge", "bridge-shared", "stage1-exe", *EXACT_ARTIFACTS)
STAGE1_EXE_SCHEMA = "kova-stage1-v1"
HARNESS_INPUTS = (
    "tests/stage_stage1_test_harness.py",
    "tests/stage1_conformance/stage1_test_harness.kova",
    "tests/stage1_conformance/kir_post_emit_verify_test.kova",
    "tests/stage1_conformance/diag_type_name_stdin_test.kova",
    "tests/migrated_l3/cgu_codegen_probe.kova",
)
STAGE1_ENTRY = "compiler/kova_s1.kova"
SOURCE_EXTENSIONS = (".kova", ".bmeta")
IMPORT_PATH = re.compile(r"\bimport\s+([a-zA-Z_]\w*(?:\s*\.\s*[a-zA-Z_]\w*)*)")
SOURCE_TRIVIA = re.compile(r"""//[^\r\n]*|/\*|"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'""")
COMMENT_DELIMITER = re.compile(r"/\*|\*/")
OS_VALUES = ("linux", "macos", "windows")
ARCH_VALUES = ("x86_64", "aarch64")
NATIVE_SOURCE_ROOTS = (
    "compiler",
    "runtime",
    "bootstrap",
    "tests",
    "benchmarks",
    "sdk",
)
NATIVE_SOURCE_SUFFIXES = (
    ".c",
    ".cc",
    ".cpp",
    ".cxx",
    ".h",
    ".hh",
    ".hpp",
    ".hxx",
    ".inc",
    ".m",
    ".mm",
    ".S",
    ".s",
    ".asm",
)

RUNTIME_BASES = (
    "kova_rt",
    "kova_rt_sys",
    "kova_rt_compact",
    "kova_crypto_rt",
    "kova_rt_obs_stub",
)
BACKEND_FILE = "keel_backend_libs.rsp"
WASM_ARCHIVE = re.compile(r"^libkova_rt_.*(?:wasm|wasip2).*\.a$")


class CacheError(ValueError):
    """A user-facing cache helper failure."""


GHCR_CACHE_REPOSITORY = "ghcr.io/kova-pl/kova-ci-cache"
GHCR_MEDIA_TYPE = "application/vnd.kova.ci-cache.v1.tar+zst"
GHCR_DIGEST = re.compile(r"\bsha256:[0-9a-fA-F]{64}\b")


def sanitize_oci_tag(value: str, *, max_length: int = 128) -> str:
    """Convert a cache identity into a deterministic OCI tag."""
    normalized = re.sub(r"[^a-z0-9._-]+", "-", value.lower()).strip(".-") or "cache"
    if len(normalized) <= max_length:
        return normalized
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"{normalized[:max_length - len(digest) - 1].rstrip('.-')}-{digest}"


def _ghcr_warn_or_raise(message: str, *, strict: bool) -> int:
    if strict:
        raise CacheError(message)
    print(f"GHCR cache warning: {message}", file=sys.stderr)
    return 0


def _ghcr_output(path: Path | None, hit: bool, hit_kind: str = "miss") -> None:
    if path is not None:
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"hit={'true' if hit else 'false'}\n")
            stream.write(f"hit_kind={hit_kind}\n")


def _run_oras(arguments: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["oras", *arguments], cwd=cwd, text=True, capture_output=True, check=False,
    )


def _ghcr_failure(result: subprocess.CompletedProcess[str]) -> str:
    detail = (result.stderr or result.stdout or "oras failed").strip()
    return f"oras {' '.join(result.args[1:])} failed: {detail}"


def _ghcr_push_report(reference: str, output: str) -> None:
    digest = GHCR_DIGEST.search(output or "")
    print(f"ghcr_push reference={reference} digest={digest.group(0) if digest else 'unknown'}")


def _extract_tar_zst(archive: Path, destination: Path, *, restore_prefix: str | None) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    listing = subprocess.run(
        ["tar", "--zstd", "-tf", str(archive)], text=True, capture_output=True, check=True,
    ).stdout.splitlines()
    prefix = restore_prefix.rstrip("/") + "/" if restore_prefix else None
    normalized = [entry[2:] if entry.startswith("./") else entry for entry in listing]
    selected = [
        entry for entry in normalized
        if entry and (not prefix or entry == prefix.rstrip("/") or entry.startswith(prefix))
    ]
    if not selected:
        raise CacheError(f"archive has no entries under restore prefix: {restore_prefix}")
    for entry in selected:
        path = Path(entry)
        if path.is_absolute() or ".." in path.parts:
            raise CacheError(f"unsafe archive member: {entry}")
    subprocess.run(
        ["tar", "--zstd", "-xf", str(archive), "-C", str(destination), *selected],
        text=True, capture_output=True, check=True,
    )


def _merge_missing(source: Path, destination: Path) -> None:
    """Merge a restored tree without replacing entries already on disk."""
    destination.mkdir(parents=True, exist_ok=True)
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        target = destination / relative
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(target.suffix + ".tmp." + str(os.getpid()))
            try:
                shutil.copy2(path, temporary)
                os.replace(temporary, target)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise


def _archive_directory(source: Path, archive: Path) -> None:
    ensure_dir(source, "GHCR cache source directory")
    archive.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["tar", "--zstd", "-cf", str(archive), "-C", str(source), "."],
        text=True, capture_output=True, check=True,
    )


def command_ghcr_restore(args: argparse.Namespace) -> int:
    """Pull and safely extract a GHCR cache archive."""
    if shutil.which("oras") is None:
        _ghcr_output(args.github_output, False)
        return _ghcr_warn_or_raise("oras is not installed", strict=args.strict)
    with tempfile.TemporaryDirectory(prefix="kova-ghcr-restore-") as temporary:
        output_dir = Path(temporary)
        tags = [args.tag]
        if args.fallback_tag and args.fallback_tag != args.tag:
            tags.append(args.fallback_tag)
        for index, tag in enumerate(tags):
            result = _run_oras(["pull", f"{args.repo}:{sanitize_oci_tag(tag)}", "-o", str(output_dir)])
            if result.returncode != 0:
                continue
            hit_kind = "exact" if index == 0 else "fallback"
            archives = sorted(output_dir.glob("*.tar.zst"))
            if not archives:
                _ghcr_output(args.github_output, False)
                return _ghcr_warn_or_raise("oras pull produced no .tar.zst archive", strict=args.strict)
            try:
                if args.preserve_existing:
                    with tempfile.TemporaryDirectory(prefix="kova-ghcr-merge-") as merge_dir:
                        restored = Path(merge_dir)
                        _extract_tar_zst(archives[0], restored, restore_prefix=args.restore_prefix)
                        _merge_missing(restored, args.target_dir)
                else:
                    _extract_tar_zst(archives[0], args.target_dir, restore_prefix=args.restore_prefix)
            except (OSError, subprocess.CalledProcessError, CacheError) as error:
                _ghcr_output(args.github_output, False)
                return _ghcr_warn_or_raise(str(error), strict=args.strict)
            _ghcr_output(args.github_output, True, hit_kind)
            return 0
    _ghcr_output(args.github_output, False)
    return _ghcr_warn_or_raise("cache artifact was unavailable", strict=args.strict)


def command_ghcr_save(args: argparse.Namespace) -> int:
    """Pack and push a GHCR cache archive."""
    if shutil.which("oras") is None:
        return _ghcr_warn_or_raise("oras is not installed", strict=args.strict)
    archive = args.archive
    temporary = None
    try:
        if archive is None:
            temporary = tempfile.TemporaryDirectory(prefix="kova-ghcr-save-")
            archive = Path(temporary.name) / "cache.tar.zst"
            _archive_directory(args.source_dir, archive)
        else:
            regular_file(archive, "GHCR cache archive")
        reference = f"{args.repo}:{sanitize_oci_tag(args.tag)}"
        repo_slug = os.environ.get("GITHUB_REPOSITORY") or "kova-pl/kova"
        result = _run_oras([
            "push",
            "--annotation", f"org.opencontainers.image.source=https://github.com/{repo_slug}",
            "--annotation", "org.opencontainers.image.description=Kova CI build cache",
            reference,
            f"{archive.name}:{GHCR_MEDIA_TYPE}",
        ], cwd=archive.parent)
        if result.returncode != 0:
            return _ghcr_warn_or_raise(_ghcr_failure(result), strict=args.strict)
        _ghcr_push_report(reference, result.stdout)
        alias = args.alias_tag or args.fallback_tag
        if alias and sanitize_oci_tag(alias) != sanitize_oci_tag(args.tag):
            alias_reference = f"{args.repo}:{sanitize_oci_tag(alias)}"
            tagged = _run_oras(["tag", reference, alias_reference])
            if tagged.returncode != 0:
                return _ghcr_warn_or_raise(_ghcr_failure(tagged), strict=args.strict)
            print(f"ghcr_alias source={reference} target={alias_reference}")
        return 0
    except (OSError, subprocess.CalledProcessError, CacheError) as error:
        return _ghcr_warn_or_raise(str(error), strict=args.strict)
    finally:
        if temporary is not None:
            temporary.cleanup()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_dir(path: Path, description: str) -> Path:
    try:
        info = path.lstat()
    except FileNotFoundError as error:
        raise CacheError(f"{description} does not exist: {path}") from error
    if path.is_symlink() or not stat.S_ISDIR(info.st_mode):
        raise CacheError(f"{description} must be a directory: {path}")
    return path


def regular_file(path: Path, description: str) -> Path:
    try:
        info = path.lstat()
    except FileNotFoundError as error:
        raise CacheError(f"missing {description}: {path}") from error
    if not stat.S_ISREG(info.st_mode):
        raise CacheError(f"{description} must be a regular file: {path}")
    return path


def atomic_json(path: Path, document: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise CacheError(f"manifest path must not be a symbolic link: {path}")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(
            json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def tree_hash(
    root: Path, directories: Iterable[str], extra_files: Iterable[str],
    *, suffixes: tuple[str, ...] = (), excluded_directories: tuple[str, ...] = (),
) -> str:
    files = []
    for directory in directories:
        walk_root = root / directory
        if not walk_root.exists():
            continue
        if walk_root.is_symlink() or not walk_root.is_dir():
            raise CacheError(f"cache-key input must be a directory: {walk_root}")
        for directory_path, dirs, names in os.walk(walk_root, onerror=_raise_walk_error):
            dirs[:] = [
                name for name in dirs
                if Path(directory_path, name).relative_to(root).as_posix()
                not in excluded_directories
            ]
            for name in dirs:
                if Path(directory_path, name).is_symlink():
                    raise CacheError(
                        f"cache-key input must not contain symlinks: "
                        f"{Path(directory_path, name)}"
                    )
            for name in names:
                if suffixes and not name.endswith(suffixes):
                    continue
                path = Path(directory_path) / name
                relative = path.relative_to(root).as_posix()
                if path.is_symlink() or not path.is_file():
                    raise CacheError(f"cache-key input must be a regular file: {path}")
                files.append((relative, path))
    for path in extra_files:
        absolute = root / path
        if absolute.exists():
            if absolute.is_symlink() or not absolute.is_file():
                raise CacheError(f"cache-key input must be a regular file: {absolute}")
            files.append((path, absolute))
    files.sort(key=lambda item: item[0].encode("utf-8"))
    digest = hashlib.sha256()
    digest.update(CACHE_KEY_SCHEMA.encode("utf-8") + b"\n")
    for relative, path in files:
        content = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                content.update(chunk)
        digest.update(relative.encode("utf-8") + b"\0")
        digest.update(content.hexdigest().encode("ascii") + b"\n")
    return digest.hexdigest()


def _raise_walk_error(error: OSError) -> None:
    raise error


def lock_abi_version(path: Path) -> int | None:
    if not path.exists():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CacheError(f"cannot read {path}: {error}") from error
    value = document.get("native_abi_version") if isinstance(document, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise CacheError(f"{path} has an invalid native_abi_version")
    return value


def bridge_section(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise CacheError(f"cannot read {path}: {error}") from error
    marker = -1
    search = 0
    while True:
        candidate = text.find("if(KEEL_PREBUILT_LLVM_BRIDGE)", search)
        if candidate < 0:
            break
        line_end = text.find("\n", candidate)
        if line_end < 0:
            break
        body = text[line_end + 1 :]
        if "add_library(kova_llvm_bridge" in body.split("\nendif()", 1)[0] or "add_library(keel_llvm_bridge" in body.split("\nendif()", 1)[0]:
            marker = candidate
            break
        search = line_end + 1
    if marker < 0:
        raise CacheError(f"{path} does not define the LLVM bridge section")
    depth = 0
    index = marker
    while index < len(text):
        if text.startswith("if(", index):
            depth += 1
            index += 3
            continue
        if text.startswith("endif()", index):
            depth -= 1
            if depth == 0:
                end = index + len("endif()")
                break
            index += len("endif()")
            continue
        index += 1
    else:
        raise CacheError(f"unterminated LLVM bridge section in {path}")
    return text[marker:end]


def native_bridge_key(root: Path) -> str:
    bridge_digest = tree_hash(root, ("compiler/backend/llvm/bridge",), (HOTPATCH_RELOC_HEADER.as_posix(),))
    lock = root / "bootstrap.lock"
    abi = lock_abi_version(lock)
    if abi is not None:
        configuration = f"bootstrap.lock native_abi_version={abi}\n".encode("utf-8")
    else:
        configuration = bridge_section(root / "CMakeLists.txt").encode("utf-8")
    digest = hashlib.sha256()
    digest.update(CACHE_KEY_SCHEMA.encode("utf-8") + b"\n")
    digest.update(bridge_digest.encode("ascii") + b"\n")
    digest.update(configuration)
    return digest.hexdigest()


def digest_document(document: object, domain: str) -> str:
    payload = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    return hashlib.sha256(domain.encode("utf-8") + b"\n" + payload).hexdigest()


def command_version(command: str, environment: dict[str, str]) -> str:
    try:
        arguments = shlex.split(command, posix=os.name != "nt")
    except ValueError:
        return "invalid-command"
    if not arguments:
        return "empty-command"
    try:
        result = subprocess.run(
            [*arguments, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=environment,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return f"unavailable: {type(error).__name__}"
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    if result.returncode != 0:
        return f"exit {result.returncode}"
    return "unavailable"


def native_host_identity(os_name: str, environment: dict[str, str]) -> dict[str, str]:
    identity = {
        "cc": environment.get("CC", ""),
        "cxx": environment.get("CXX", ""),
        "host_clang_sha256": environment.get("HOST_CLANG_SHA256", ""),
        "host_clang_version": environment.get("HOST_CLANG_VERSION", ""),
        "vctools_version": environment.get("VCToolsVersion", ""),
        "windows_sdk_version": environment.get("WindowsSDKVersion", ""),
        "macos_deployment_target": (
            environment.get("CMAKE_OSX_DEPLOYMENT_TARGET")
            or environment.get("MACOSX_DEPLOYMENT_TARGET")
            or ""
        ),
        "cc_version": (
            command_version(environment["CC"], environment)
            if environment.get("CC")
            else ""
        ),
        "cxx_version": (
            command_version(environment["CXX"], environment)
            if environment.get("CXX")
            else ""
        ),
        "macos_sdk_version": "",
    }
    if os_name == "macos":
        sdk_version = (
            environment.get("MACOSX_SDK_VERSION")
            or environment.get("SDK_VERSION")
            or ""
        )
        if not sdk_version:
            try:
                result = subprocess.run(
                    ["xcrun", "--show-sdk-version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    env=environment,
                    check=False,
                )
                sdk_version = result.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                sdk_version = ""
        identity["macos_sdk_version"] = sdk_version or "unavailable"
    return identity


def system_llvm_version(
    environment: dict[str, str], explicit: str | None,
) -> str:
    if explicit:
        return explicit
    if version := environment.get("LLVM_VERSION"):
        return version
    llvm_config = environment.get("LLVM_CONFIG") or shutil.which(
        "llvm-config", path=environment.get("PATH", "")
    )
    if llvm_config:
        version = command_version(llvm_config, environment)
        if not version.startswith(("unavailable", "exit", "invalid", "empty")):
            return version
    if compiler := environment.get("CC"):
        version = command_version(compiler, environment)
        if not version.startswith(("unavailable", "exit", "invalid", "empty")):
            return version
    return "unknown"


def native_sdk_identity(
    root: Path,
    llvm_root: Path | None,
    environment: dict[str, str],
    explicit_system_version: str | None,
) -> dict[str, str]:
    if llvm_root is None:
        return {
            "kind": "system-llvm",
            "version": system_llvm_version(environment, explicit_system_version),
        }
    sdk_root = ensure_dir(Path(llvm_root), "LLVM SDK root")
    lockfile = regular_file(
        root / "toolchain-sdk.lock.json", "toolchain SDK lockfile"
    )
    metadata_path = regular_file(
        sdk_root / "sdk-metadata.json", "SDK metadata"
    )
    marker_path = sdk_root / ".kova-sdk-sha256"
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CacheError(f"cannot read {metadata_path}: {error}") from error
    if not isinstance(metadata, dict):
        raise CacheError(f"{metadata_path} must contain a JSON object")
    if marker_path.is_file():
        try:
            marker = marker_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as error:
            raise CacheError(f"cannot read {marker_path}: {error}") from error
        if not marker:
            raise CacheError(f"{marker_path} is empty")
    else:
        marker = environment.get("KOVA_SDK_SHA256", "").strip()
        if not marker:
            try:
                lock = json.loads(lockfile.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
                raise CacheError(f"cannot read {lockfile}: {error}") from error
            targets = lock.get("targets", {})
            metadata_target = metadata.get("target")
            candidates = [metadata_target]
            if isinstance(metadata_target, str):
                candidates.append({
                    "linux-x64": "linux-x86_64",
                    "linux-arm64": "linux-aarch64",
                    "windows-x64": "windows-x86_64",
                }.get(metadata_target, metadata_target))
            if isinstance(targets, dict):
                for candidate in candidates:
                    record = targets.get(candidate)
                    if isinstance(record, dict) and str(record.get("sha256", "")).strip():
                        marker = str(record["sha256"]).strip()
                        break
        if not marker:
            raise CacheError(f"missing SDK marker: {marker_path}")
    return {
        "kind": "pinned-sdk",
        "lock_sha256": sha256_file(lockfile),
        "metadata_sha256": sha256_file(metadata_path),
        "marker": marker,
        "tag": str(metadata.get("tag", "")),
        "target": str(metadata.get("target", "")),
        "llvm_version": str(metadata.get("llvm_version", "")),
    }


def native_config_digest(root: Path) -> str:
    return tree_hash(
        root,
        ("cmake",),
        ("CMakeLists.txt", "CMakePresets.json", "scripts/gen_backend_rsp.py"),
    )


def native_source_digest(root: Path) -> str:
    return tree_hash(
        root,
        NATIVE_SOURCE_ROOTS,
        (),
        suffixes=NATIVE_SOURCE_SUFFIXES,
    )


def native_linkage(
    linkage: str | None, environment: dict[str, str],
) -> str:
    if linkage is None:
        static = environment.get("KOVA_STATIC_TOOLCHAIN", "").strip().lower()
        linkage = "static" if static in {"1", "on", "true", "yes"} else "default"
    if linkage not in {"static", "default", "shared-bridge"}:
        raise CacheError(f"unsupported --linkage value: {linkage}")
    return linkage


def compute_native_keys(
    root: Path,
    os_name: str,
    arch: str,
    build_type: str,
    *,
    linkage: str | None = None,
    llvm_root: Path | None = None,
    system_version: str | None = None,
    stage1_bootstrap: str = "stage0",
    stage1_seed_fallback: bool = False,
    env: dict[str, str] | None = None,
    environment: dict[str, str] | None = None,
) -> dict:
    if os_name not in OS_VALUES:
        raise CacheError(f"unsupported --os value: {os_name}")
    if arch not in ARCH_VALUES:
        raise CacheError(f"unsupported --arch value: {arch}")
    if not build_type or "/" in build_type or "\\" in build_type:
        raise CacheError(f"invalid --build-type value: {build_type!r}")
    if env is not None and environment is not None:
        raise CacheError("specify only one of env or environment")
    selected_environment = env if env is not None else environment
    selected_environment = dict(
        os.environ if selected_environment is None else selected_environment
    )
    mode = native_linkage(linkage, selected_environment)
    sdk_root = Path(llvm_root) if llvm_root is not None else None
    if (
        sdk_root is None
        and system_version is None
        and selected_environment.get("LLVM_ROOT")
    ):
        sdk_root = Path(selected_environment["LLVM_ROOT"])
    musl_sysroot = ""
    if mode == "static":
        musl_sysroot = selected_environment.get("KOVA_MUSL_SYSROOT", "").strip()
        if musl_sysroot:
            musl_sysroot = musl_sysroot.replace("\\", "/")
    compatibility = {
        "schema": NATIVE_KEY_SCHEMA,
        "os": os_name,
        "arch": arch,
        "build_type": build_type,
        "linkage": mode,
        "musl_sysroot": musl_sysroot,
        "host": native_host_identity(os_name, selected_environment),
        "sdk": native_sdk_identity(
            root, sdk_root, selected_environment, system_version
        ),
        "build_config": native_config_digest(root),
    }
    if mode == "shared-bridge":
        compatibility["msvc_runtime"] = selected_environment.get("CMAKE_MSVC_RUNTIME_LIBRARY", "")
        compatibility["build_flags"] = {
            name: selected_environment.get(name, "") for name in ("CFLAGS", "CXXFLAGS", "LDFLAGS")
        }
    compatible_digest = digest_document(
        compatibility, f"{NATIVE_KEY_SCHEMA}/compat"
    )
    source_digest = native_source_digest(root)
    restore_prefix = (
        f"{NATIVE_OBJECT_PREFIX}-{os_name}-{arch}-{compatible_digest}-"
    )
    object_action_key = f"{restore_prefix}{source_digest}"
    native_inputs = compatible_digest
    result = compute_keys(root, os_name, arch, build_type)
    result.update({
        "mode": mode,
        "linkage": mode,
        "object_restore_prefix": restore_prefix,
        "object_action_key": object_action_key,
        "native_compat_digest": compatible_digest,
        "native_source_digest": source_digest,
        "stage1_toolchain": compatible_digest,
        "native_inputs": native_inputs,
        "bridge_action_key": f'{result["bridge_action_key"]}-{native_inputs}',
        "runtime_action_key": f'{result["runtime_action_key"]}-{native_inputs}',
    })
    if mode == "shared-bridge":
        lockfile = regular_file(root / "toolchain-sdk.lock.json", "toolchain SDK lockfile")
        digest = digest_document({
            "bridge": result["native_bridge_key"],
            "compatibility": compatible_digest,
            "sdk_lock": sha256_file(lockfile),
        }, "kova-bridge-shared-v1")
        result["bridge_shared_action_key"] = (
            f"kova-bridge-shared-v1-{os_name}-{arch}-{build_type}-{digest}"
        )
    result.update(stage1_keys(
        root, result, compatible_digest, bootstrap=stage1_bootstrap,
        seed_fallback=stage1_seed_fallback, executable_identity={
            "compatibility": compatible_digest,
            "crt": selected_environment.get("CMAKE_MSVC_RUNTIME_LIBRARY", ""),
            "flags": {
                name: selected_environment.get(name, "")
                for name in ("CFLAGS", "CXXFLAGS", "LDFLAGS", "CL", "_CL_", "LINK", "_LINK_")
            },
        },
    ))
    return result


def native_keys(
    root: Path,
    os_name: str,
    arch: str,
    build_type: str,
    **kwargs: object,
) -> dict:
    return compute_native_keys(root, os_name, arch, build_type, **kwargs)


def native_keys_explain(result: dict) -> str:
    bridge_key = result.get("bridge_shared_action_key", result["bridge_action_key"])
    return (
        f"mode={result['mode']} "
        f"object_restore_prefix={result['object_restore_prefix']} "
        f"object_action_key={result['object_action_key']} "
        f"bridge={bridge_key} "
        f"runtime={result['runtime_action_key']} "
        f"native_compat_digest={result['native_compat_digest']} "
        f"native_source_digest={result['native_source_digest']} "
        f"stage1_toolchain={result['stage1_toolchain']} "
        f"stage1_exe_action_key={result['stage1_exe_action_key']} "
        f"native_inputs={result['native_inputs']}"
    )


def import_candidates(
    directory: Path, entry_dir: Path, name: str, *, legacy: bool, staged: bool,
) -> Iterable[Path]:
    """List checkout paths in Stage-1 loader order for a standalone build."""
    parts = name.split(".")
    namespace, leaf = parts[0], parts[-1]
    relative = Path(*parts)
    if name == "std":
        return
    for extension in SOURCE_EXTENSIONS:
        flat = relative.with_suffix(extension)
        nested = relative / (leaf + extension)
        if namespace in {"std", "core"} or (namespace == "rt" and not legacy):
            if namespace == "rt" and not legacy:
                logical = Path(*parts[1:])
                logical_flat = logical.with_suffix(extension)
                logical_nested = logical / (leaf + extension)
                yield Path("runtime") / logical_nested
                yield Path("runtime") / logical_flat
                yield nested
                yield flat
                continue
            yield nested
            yield flat
            if name == "core.atomic":
                yield Path("runtime") / ("atomic" + extension)
        elif namespace == "x" and len(parts) > 1:
            for suffix in (nested, flat):
                # A staged harness uses the distribution first. For the in-tree
                # compiler these paths are searched from the importer upwards.
                if staged:
                    yield suffix
                yield from (parent / suffix for parent in (directory, *directory.parents))
        else:
            if not legacy and namespace == "stage1" and len(parts) > 1 and extension == ".kova":
                yield flat
            yield directory / flat
            yield entry_dir / flat
            yield entry_dir / (leaf + extension)
            yield directory / nested
            yield entry_dir / nested
            if name == "mem.mem" and extension == ".kova":
                yield Path("std/mem/mem.kova")
                yield Path("std/mem.kova")


def without_source_trivia(source: str) -> str:
    pieces = []
    end = 0
    while match := SOURCE_TRIVIA.search(source, end):
        pieces.append(source[end:match.start()])
        end = match.end()
        if match.group() == "/*":
            depth = 1
            for delimiter in COMMENT_DELIMITER.finditer(source, end):
                depth += 1 if delimiter.group() == "/*" else -1
                if depth == 0:
                    end = delimiter.end()
                    break
            else:
                end = len(source)
        pieces.append(" ")
    pieces.append(source[end:])
    return "".join(pieces)


def stage1_import_hash(
    root: Path, entry: Path, fixtures: Iterable[str] = (), *, legacy: bool = False,
) -> str:
    # The harness copies fixtures over compiler/ before invoking the loader.
    overlay = {entry.parent / Path(name).name: Path(name) for name in fixtures}
    candidate_files = {}
    loaded = {}
    implicit = set()

    def resolve(directory: Path, name: str) -> Path | None:
        for candidate in import_candidates(directory, entry.parent, name, legacy=legacy, staged=bool(overlay)):
            source = overlay.get(candidate, candidate)
            if candidate not in candidate_files:
                candidate_files[candidate] = (root / source).is_file()
            if candidate_files[candidate]:
                return candidate
        return None

    def load(module: Path, *, prelude: bool = False) -> None:
        if module in loaded:
            return
        source = overlay.get(module, module)
        path = regular_file(root / source, "Stage-1 import")
        data = path.read_bytes()
        loaded[module] = hashlib.sha256(data).hexdigest()
        if module.suffix == ".bmeta":
            companion = path.with_suffix(".comptime")
            if companion.is_file():
                loaded[module.with_suffix(".comptime")] = sha256_file(companion)
            return
        if prelude:
            return
        code = without_source_trivia(data.decode("utf-8"))
        for match in IMPORT_PATH.finditer(code):
            name = re.sub(r"\s+", "", match[1])
            dependency = resolve(module.parent, name)
            if dependency is not None:
                load(dependency)
        if re.search(r"(?<![\w.])eprintln\s*\(", code) and not re.search(r"\bfn\s+eprintln\s*\(", code):
            implicit.add("std.io")
        for derive in re.findall(r"@derive\s*\(([^()]*)\)", code):
            recipes = {recipe.strip() for recipe in derive.split(",")}
            if "Json" in recipes:
                implicit.add("std.json")
            if recipes & {"Debug", "Display"}:
                implicit.add("std.fmt")

    load(entry)
    for name in ("std.io", "std.json", "std.fmt"):
        if name in implicit:
            module = resolve(entry.parent, name)
            if module is not None:
                load(module, prelude=name == "std.io")

    # Only names the resolver could select need a presence check. A new
    # higher-priority file changes this list even when its bytes are identical.
    fingerprint = [
        sorted((path.as_posix(), present) for path, present in candidate_files.items()),
        sorted((path.as_posix(), digest) for path, digest in loaded.items()),
    ]
    return hashlib.sha256(json.dumps(fingerprint, separators=(",", ":")).encode()).hexdigest()


def compute_keys(root: Path, os_name: str, arch: str, build_type: str) -> dict:
    if os_name not in OS_VALUES:
        raise CacheError(f"unsupported --os value: {os_name}")
    if arch not in ARCH_VALUES:
        raise CacheError(f"unsupported --arch value: {arch}")
    if not build_type or "/" in build_type or "\\" in build_type:
        raise CacheError(f"invalid --build-type value: {build_type!r}")
    try:
        tree_keys = bootstrap_lock.cache_keys(root)
    except (OSError, bootstrap_lock.BootstrapError) as error:
        raise CacheError(str(error)) from error
    compiler_key = tree_keys["compiler_cache_key"]
    runtime_key = tree_keys["runtime_cache_key"]
    bridge_key = native_bridge_key(root)
    platform = f"{os_name}-{arch}-{build_type}"
    cas_prefix = f"kova-cas-v2-{platform}-"
    return {
        "os": os_name,
        "arch": arch,
        "build_type": build_type,
        "compiler_cache_key": compiler_key,
        "runtime_cache_key": runtime_key,
        "native_bridge_key": bridge_key,
        "compiler_action_key": f"kova-compiler-v1-{platform}-{compiler_key[:24]}",
        "runtime_action_key": f"kova-runtime-v2-{platform}-{runtime_key[:24]}",
        "bridge_action_key": f"kova-bridge-v1-{platform}-{bridge_key[:24]}",
        # v2 snapshots contain compiler data only. Embedded workers live outside the CAS.
        "cas_action_key": f"{cas_prefix}{compiler_key[:16]}-{runtime_key[:16]}-{bridge_key[:16]}",
        "cas_restore_prefix": cas_prefix,
        "revision": tree_keys["revision"],
    }


def stage1_keys(
    root: Path, keys: dict, toolchain: str, *, executable_identity: dict | None = None,
    bootstrap: str = "stage0", seed_fallback: bool = False,
) -> dict:
    lock = bootstrap_lock.load_lock(root / "bootstrap.lock")
    target = f'{keys["os"]}-{keys["arch"]}'
    if target == "macos-aarch64":
        target = "macos-arm64"
    artifact = lock["artifacts"].get(target)
    if artifact is None:
        raise CacheError(f"bootstrap.lock has no Stage-0 SDK for {target}")
    digest = artifact["sha256"]
    platform = f'{keys["os"]}-{keys["arch"]}-{keys["build_type"]}'
    host = hashlib.sha256(f"{digest}\n{toolchain}\n".encode()).hexdigest()[:24]
    entry = Path(STAGE1_ENTRY)
    sources = stage1_import_hash(root, entry)
    # kova.o is produced by the pinned SDK and kova-stage2.a by the compiler
    # from this checkout. v0.4.3 treated rt.* and stage1.* as relative imports.
    stage0_version = lock["stage0_version"].removeprefix("v")
    bootstrap_sources = stage1_import_hash(root, entry, legacy=True) if stage0_version == "0.4.3" else sources
    compiler = hashlib.sha256(
        f'{keys["native_bridge_key"]}\n{sources}\n{bootstrap_sources}\n'.encode()
    ).hexdigest()[:24]
    stage0_std_inputs = (
        "cmake/prepare_stage0_std.py", "cmake/stage0_std.zip", "cmake/std_bootstrap_tier0.txt", "bootstrap/stage0_atomic.kova",
    )
    stage0_std_preparation = tree_hash(root, (), stage0_std_inputs)
    objects = hashlib.sha256(
        f"{compiler}\n{stage0_std_preparation}\n".encode()
    ).hexdigest()[:24]
    staging, harness_entry, *fixtures = HARNESS_INPUTS
    harness_sources = stage1_import_hash(
        root, Path("compiler") / Path(harness_entry).name, (harness_entry, *fixtures),
    )
    harness = hashlib.sha256(
        f"{tree_hash(root, (), (staging,))}\n{harness_sources}\n".encode()
    ).hexdigest()[:24]
    # libkova_rt_core.a is assembled from every generated Kova runtime root,
    # including runtime/http. Hash the complete runtime source set so a change
    # to an exported transport helper cannot restore a stale archive.
    runtime_core = tree_hash(root, ("runtime",), (), suffixes=(*SOURCE_EXTENSIONS, ".comptime"))
    cas_prefix = f"kova-stage1-cas-v3-{platform}-{host}-"
    cas_rolling_tag = sanitize_oci_tag(f"kova-stage1-cas-v3-{platform}-latest")
    result = {
        "stage0_version": stage0_version,
        "stage0_digest": digest,
        "stage1_objects_action_key": f"kova-stage1-objects-v2-{platform}-{host}-{objects}",
        "stage1_harness_action_key": f"kova-stage1-harness-v2-{platform}-{host}-{compiler}-{harness}",
        "runtime_core_action_key": f"kova-runtime-core-v2-{platform}-{host}-{compiler}-{runtime_core[:24]}-{tree_hash(root, (), ('CMakeLists.txt',))[:16]}",
        "stage1_cas_action_key": f"{cas_prefix}{compiler}-{harness}",
        "stage1_cas_restore_prefix": cas_prefix,
        "stage1_cas_rolling_tag": cas_rolling_tag,
    }
    if executable_identity is not None:
        if bootstrap not in {"stage0", "seed"}:
            raise CacheError(f"unsupported Stage-1 bootstrap: {bootstrap}")
        # Match the native link roots in CMake's runtime archive.
        memory_roots = (
            "runtime/mem/c_abi_exports.kova",
            "runtime/mem/island.kova",
            "runtime/mem/arena_core.kova",
            "runtime/mem/arena_island.kova",
            "runtime/mem/system_allocator.kova",
            "runtime/mem/perf_counters.kova",
        )
        debug_os_roots = (
            "runtime/debug/c_abi_exports.kova",
            "runtime/os/c_abi_exports.kova",
            "runtime/host/os_c_abi_exports.kova",
        )
        closure = {
            "compiler": tree_hash(root, ("compiler",), (), excluded_directories=("compiler/tests",)),
            "imports": sources,
            "runtime_abi": tree_hash(root, ("runtime/abi/include", "runtime/arch"), ()),
            # Includes the compact runtime, observation stub, static TLS and memory PALs.
            "native_runtime": tree_hash(
                root, ("runtime/native", "runtime/mem"), (),
                suffixes=NATIVE_SOURCE_SUFFIXES,
            ),
            "native_kova_core": tree_hash(
                root, ("runtime/core",), (), suffixes=SOURCE_EXTENSIONS,
            ),
            "native_kova_mem": {
                path: stage1_import_hash(root, Path(path))
                for path in memory_roots if (root / path).is_file()
            },
            "native_kova_fs": {
                path: stage1_import_hash(root, Path(path))
                for path in ("runtime/fs/c_abi_exports.kova", "runtime/host/cache_c_abi_exports.kova")
                if (root / path).is_file()
            },
            "native_kova_debug_os": {
                path: stage1_import_hash(root, Path(path))
                for path in debug_os_roots if (root / path).is_file()
            },
            # The split link rule uses the seed helper even when Stage-0 produced kova.o.
            "link_config": tree_hash(root, (), (
                "bootstrap.lock", "bootstrap/boot_from_bc.c", "bootstrap/seed_wait_stubs.c",
                "bootstrap/seed_causal_stubs.c", "bootstrap/seed_cold_stubs.c", "bootstrap/seed_cancel_stubs.c",
                "bootstrap/seed_mem_stubs.c", "bootstrap/seed_io_stubs.c", "bootstrap/seed_fs_cache_stubs.c",
                "bootstrap/seed_debug_os_stubs.c",
                "bootstrap/seed_context_compat.c", "bootstrap/seed_rt_core_compat.c",
                "bootstrap/seed_core_compat.c", "bootstrap/seed_sim_stubs.c",
                *stage0_std_inputs, "toolchain-sdk.lock.json",
            )),
            "bridge": keys.get("bridge_shared_action_key", keys["native_bridge_key"]),
        }

        def executable_key(producer: dict, mode: str) -> str:
            identity = {**executable_identity, "bootstrap": mode}
            fingerprint = digest_document({
                **closure, "identity": identity, "bootstrap": producer,
            }, STAGE1_EXE_SCHEMA)
            return f"{STAGE1_EXE_SCHEMA}-{platform}-{fingerprint}"

        if bootstrap == "stage0":
            result["stage1_exe_action_key"] = executable_key(
                {"stage0": digest, "imports": bootstrap_sources}, "stage0",
            )
        if bootstrap == "seed" or seed_fallback:
            seed_file = root / "bootstrap/stage1_seed.bc"
            if not seed_file.is_file():
                # After release cutover, the pinned manifest represents the
                # seed in the source-tree hash without downloading at key time.
                manifest = regular_file(root / "bootstrap/SEED_MANIFEST.txt", "Stage-1 seed manifest")
                fields = dict(line.split("=", 1) for line in manifest.read_text(encoding="utf-8").splitlines()
                              if "=" in line and not line.lstrip().startswith("#"))
                if not re.fullmatch(r"[0-9a-f]{64}", fields.get("bitcode_sha256", "")):
                    raise ValueError("Stage-1 seed manifest lacks a valid bitcode_sha256")
            # The pinned bitcode has the legacy loader even after the Stage-0 pin moves.
            legacy_sources = bootstrap_sources if stage0_version == "0.4.3" else stage1_import_hash(root, entry, legacy=True)
            seed_key = executable_key({
                "seed": tree_hash(root, ("bootstrap",), ()), "imports": legacy_sources,
            }, "seed")
            result["stage1_seed_exe_action_key"] = seed_key
            if bootstrap == "seed":
                result["stage1_exe_action_key"] = seed_key
    return result


def emit_outputs(result: dict, github_output: bool) -> None:
    text = "".join(f"{key}={value}\n" for key, value in result.items())
    destination = os.environ.get("GITHUB_OUTPUT") if github_output else None
    if destination:
        with Path(destination).open("a", encoding="utf-8") as output:
            output.write(text)
    else:
        print(text, end="")


def exact_artifact(
    build_dir: Path,
    relative: str,
    description: str,
    *,
    required: bool,
) -> Path | None:
    path = build_dir / relative
    if not path.exists():
        if required:
            raise CacheError(f"missing {description}: {path}")
        return None
    return regular_file(path, description)


def host_os() -> str:
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "win32":
        return "windows"
    return "macos"


def infer_stage_os(build_dir: Path) -> str:
    if (
        (build_dir / "stage1-bin/kova.exe").is_file()
        or (build_dir / "kova_llvm_bridge.lib").is_file()
        or (build_dir / "kova_rt.lib").is_file()
    ):
        return "windows"
    return host_os()


def executable_artifact(relative: str, source: Path) -> bool:
    return (
        bool(source.lstat().st_mode & 0o111)
        or relative.endswith(".exe")
        or relative == "kova-obsd"
        or relative == "kova"
        or relative.startswith("stage1-bin/kova")
    )


def stage1_exe_files(os_name: str, bridge_key: str) -> tuple[str, ...]:
    compiler = "kova.exe" if os_name == "windows" else "kova"
    return (compiler, *SHARED_BRIDGE_FILES[os_name]) if bridge_key else (compiler,)


def probe_stage1_exe(directory: Path, compiler: str) -> None:
    executable = directory.absolute() / compiler
    for arguments, expected in (
        (("--version",), 0),
        (("__internal_llvm_worker", "missing-worker-request"), 69),
    ):
        try:
            result = subprocess.run(
                [str(executable), *arguments], cwd=directory,
                capture_output=True, timeout=15, check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise CacheError(f"Stage-1 {arguments[0]} probe could not run: {type(error).__name__}") from error
        if result.returncode != expected or (expected == 0 and not result.stdout.strip()):
            raise CacheError(
                f"Stage-1 {arguments[0]} probe failed (exit {result.returncode}, expected {expected})"
            )


def layer_artifacts(layer: str, build_dir: Path, os_name: str) -> list[tuple[str, Path]]:
    if layer in EXACT_ARTIFACTS:
        return [
            (Path(relative).name, exact_artifact(build_dir, relative, f"{layer} artifact", required=True))
            for relative in EXACT_ARTIFACTS[layer]
        ]

    if layer == "compiler":
        suffix = ".exe" if os_name == "windows" else ""
        located = [
            (
                f"stage1-bin/kova{suffix}",
                exact_artifact(
                    build_dir, f"stage1-bin/kova{suffix}", "stage1 compiler", required=True
                ),
            )
        ]
        obsd = exact_artifact(
            build_dir, f"kova-obsd{suffix}", "kova-obsd", required=False
        )
        if obsd is not None:
            located.append((f"kova-obsd{suffix}", obsd))
        backend = exact_artifact(build_dir, BACKEND_FILE, BACKEND_FILE, required=True)
        located.append((BACKEND_FILE, backend))
        return located

    if layer == "bridge":
        library = "kova_llvm_bridge.lib" if os_name == "windows" else "libkova_llvm_bridge.a"
        return [
            (library, exact_artifact(build_dir, library, "bridge library", required=True)),
            (BACKEND_FILE, exact_artifact(build_dir, BACKEND_FILE, BACKEND_FILE, required=True)),
        ]

    if layer == "bridge-shared":
        return [
            (name, exact_artifact(build_dir, name, "shared bridge artifact", required=True))
            for name in SHARED_BRIDGE_FILES[os_name]
        ]

    if layer == "runtime":
        located = []
        native_names = set()
        for base in RUNTIME_BASES:
            name = f"{base}.lib" if os_name == "windows" else f"lib{base}.a"
            native_names.add(name)
            path = exact_artifact(
                build_dir, name, base, required=True
            )
            located.append((name, path))
        archives = []
        for path in build_dir.iterdir():
            if (
                path.name not in native_names
                and WASM_ARCHIVE.fullmatch(path.name)
                and path.is_file()
                and not path.is_symlink()
            ):
                archives.append(path)
        for path in sorted(archives):
            located.append((path.name, path))
        return located

    raise CacheError(f"unsupported layer: {layer}")


def tokenize_backend(
    path: Path,
    build_dir: Path,
    *,
    windows: bool | None = None,
) -> bytes:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise CacheError(f"cannot read backend response file {path}: {error}") from error
    variants = {str(build_dir), build_dir.as_posix(), os.path.abspath(build_dir)}
    try:
        variants.add(os.path.realpath(build_dir))
        variants.add(os.path.realpath(os.path.abspath(build_dir)))
    except OSError:
        pass
    if windows is None:
        windows = os.path.sep == "\\"
    lines = []
    for line in text.splitlines(keepends=True):
        newline = line[len(line.rstrip("\r\n")) :]
        body = line[: len(line) - len(newline)]
        if not any(variant in body for variant in variants if variant):
            lines.append(line)
            continue
        tokens = _rsp_tokens(body, windows=windows)
        if tokens is not None and len(tokens) == 1:
            argument = replace_build_prefix(tokens[0], variants, BUILD_DIR_TOKEN)
            lines.append(quote_rsp_argument(argument, windows=windows) + newline)
        else:
            lines.append(replace_build_prefix(body, variants, BUILD_DIR_TOKEN) + newline)
    return "".join(lines).encode("utf-8")


def replace_build_prefix(text: str, variants: set[str], replacement: str) -> str:
    for variant in sorted(variants, key=len, reverse=True):
        if not variant:
            continue
        start = 0
        while True:
            index = text.find(variant, start)
            if index < 0:
                break
            end = index + len(variant)
            following = text[end : end + 1]
            if following in {"", "/", "\\"} or following.isspace() or following in "\"'":
                text = text[:index] + replacement + text[end:]
                start = index + len(replacement)
            else:
                start = end
    return text


def _rsp_tokens(line: str, *, windows: bool = False) -> list[str] | None:
    if windows:
        return _windows_tokens(line)
    try:
        return shlex.split(line, comments=False, posix=True)
    except ValueError:
        return None


def _windows_tokens(line: str) -> list[str] | None:
    tokens = []
    index = 0
    while index < len(line):
        while index < len(line) and line[index].isspace():
            index += 1
        if index == len(line):
            break
        quoted = line[index] == '"'
        if quoted:
            index += 1
            end = line.find('"', index)
            if end < 0:
                return None
            tokens.append(line[index:end])
            index = end + 1
        else:
            end = index
            while end < len(line) and not line[end].isspace():
                end += 1
            tokens.append(line[index:end])
            index = end
    return tokens


def quote_rsp_argument(argument: str, *, windows: bool = os.path.sep == "\\") -> str:
    if any(character in argument for character in "\r\n"):
        raise CacheError("response-file arguments cannot contain newlines")
    if any(
        character.isspace() or character in "\"'\\"
        for character in argument
    ):
        if windows:
            return '"' + argument + '"'
        return '"' + argument.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return argument


def stage_layer(
    layer: str, build_dir: Path, cache_dir: Path, key: str, os_name: str | None,
    *, bridge_key: str = "",
) -> dict:
    build_dir = ensure_dir(build_dir, "build directory")
    if os_name is None:
        os_name = infer_stage_os(build_dir)
    if os_name not in OS_VALUES:
        raise CacheError(f"unsupported --os value: {os_name}")
    windows = os_name == "windows"
    if cache_dir.exists() and (cache_dir.is_symlink() or not cache_dir.is_dir()):
        raise CacheError(f"cache directory must be a directory: {cache_dir}")
    cache_dir.mkdir(parents=True, exist_ok=True)
    if layer == "stage1-exe":
        compiler, *sidecars = stage1_exe_files(os_name, bridge_key)
        artifacts = [
            (compiler, exact_artifact(build_dir, f"stage1-bin/{compiler}", "Stage-1 compiler", required=True)),
            *(layer_artifacts("bridge-shared", build_dir, os_name) if sidecars else []),
        ]
    else:
        artifacts = layer_artifacts(layer, build_dir, os_name)
    remove_stale_cache_files(cache_dir, {relative for relative, _ in artifacts})
    files = []
    for relative, source in artifacts:
        destination = cache_dir / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink() or (destination.exists() and not destination.is_file()):
            raise CacheError(f"cache destination must be a regular file: {destination}")
        executable = executable_artifact(relative, source)
        if relative == BACKEND_FILE:
            payload = tokenize_backend(source, build_dir, windows=windows)
            destination.write_bytes(payload)
        else:
            shutil.copy2(source, destination)
        mode = destination.stat().st_mode
        if executable:
            destination.chmod(mode | 0o111)
        files.append({
            "path": relative,
            "size": destination.stat().st_size,
            "executable": bool(destination.stat().st_mode & 0o111),
            "sha256": sha256_file(destination),
        })
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "layer": layer,
        "key": key,
        "files": files,
    }
    if layer == "stage1-exe":
        if {path.name for path in cache_dir.iterdir()} - {MANIFEST_NAME, compiler, *sidecars}:
            raise CacheError("unexpected files in Stage-1 executable bundle")
        manifest["bridge_key"] = bridge_key
        probe_stage1_exe(cache_dir, compiler)
    atomic_json(cache_dir / MANIFEST_NAME, manifest)
    return manifest


def remove_stale_cache_files(cache_dir: Path, keep: set[str]) -> None:
    manifest_path = cache_dir / MANIFEST_NAME
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return
    try:
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return
    files = document.get("files") if isinstance(document, dict) else None
    if not isinstance(files, list):
        return
    for record in files:
        if not isinstance(record, dict):
            continue
        try:
            relative = safe_relative_path(record.get("path"))
        except CacheError:
            continue
        if relative in keep:
            continue
        path = cache_dir / relative
        if path.is_file() and not path.is_symlink():
            path.unlink()


def safe_relative_path(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise CacheError("manifest file path must be a nonempty string")
    if value.startswith(("/", "\\", "./", "../")) or "\\" in value:
        raise CacheError(f"unsafe cache manifest path: {value!r}")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise CacheError(f"unsafe cache manifest path: {value!r}")
    return "/".join(parts)


def load_manifest(cache_dir: Path, key: str) -> dict:
    manifest_path = cache_dir / MANIFEST_NAME
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise CacheError(f"missing cache manifest: {manifest_path}")
    try:
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CacheError(f"cannot read cache manifest {manifest_path}: {error}") from error
    if not isinstance(document, dict):
        raise CacheError("cache manifest must be a JSON object")
    if document.get("schema") != MANIFEST_SCHEMA:
        raise CacheError("cache manifest has an unexpected schema")
    if document.get("key") != key:
        raise CacheError(f"cache manifest key does not match requested key {key}")
    layer = document.get("layer")
    if layer not in LAYERS:
        raise CacheError("cache manifest has an unexpected layer")
    files = document.get("files")
    if not isinstance(files, list):
        raise CacheError("cache manifest files must be a list")
    records = {}
    for record in files:
        if not isinstance(record, dict):
            raise CacheError("cache manifest file record must be an object")
        if set(record) != {"path", "size", "executable", "sha256"}:
            raise CacheError("cache manifest file record has unexpected fields")
        relative = safe_relative_path(record["path"])
        size = record["size"]
        executable = record["executable"]
        digest = record["sha256"]
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise CacheError(f"cache manifest has an invalid size for {relative}")
        if not isinstance(executable, bool):
            raise CacheError(f"cache manifest has an invalid executable flag for {relative}")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
        ):
            raise CacheError(f"cache manifest has an invalid SHA-256 for {relative}")
        if relative in records:
            raise CacheError(f"cache manifest lists {relative} more than once")
        records[relative] = record
    if not records:
        raise CacheError("cache manifest contains no files")
    return {"layer": layer, "files": records, "bridge_key": document.get("bridge_key")}


def expected_files(layer: str, files: dict[str, dict]) -> None:
    def require(relative: str) -> None:
        if relative not in files:
            raise CacheError(f"cache manifest is missing required file {relative}")

    if layer in EXACT_ARTIFACTS:
        expected = {Path(relative).name for relative in EXACT_ARTIFACTS[layer]}
        for relative in expected:
            require(relative)
    elif layer == "bridge":
        library = (
            "kova_llvm_bridge.lib"
            if "kova_llvm_bridge.lib" in files
            else "libkova_llvm_bridge.a"
        )
        if library not in files:
            raise CacheError("cache manifest is missing the bridge library")
        expected = {BACKEND_FILE, library}
    elif layer == "bridge-shared":
        if not any(set(files) == set(names) for names in SHARED_BRIDGE_FILES.values()):
            raise CacheError("cache manifest does not contain a complete shared bridge bundle")
        return
    elif layer == "runtime":
        windows = any(name.endswith(".lib") for name in files)
        expected = {
            f"{base}.lib" if windows else f"lib{base}.a"
            for base in RUNTIME_BASES
        }
        for relative in expected:
            require(relative)
        for relative in files:
            if relative not in expected and not (
                WASM_ARCHIVE.fullmatch(relative)
                and not relative.endswith(".lib")
            ):
                raise CacheError(f"cache manifest has an unexpected runtime file {relative}")
        return
    elif layer == "compiler":
        compiler = (
            "stage1-bin/kova.exe" if "stage1-bin/kova.exe" in files else "stage1-bin/kova"
        )
        require(compiler)
        require(BACKEND_FILE)
        expected = {compiler, BACKEND_FILE, "kova-obsd.exe", "kova-obsd"}
    else:
        raise CacheError(f"cache manifest has an unexpected layer: {layer}")
    for relative in files:
        if relative not in expected:
            raise CacheError(f"cache manifest has an unexpected {layer} file {relative}")


def verify_cache(
    cache_dir: Path, key: str, layer: str, *, os_name: str | None = None, bridge_key: str = "",
) -> dict:
    cache_dir = ensure_dir(cache_dir, "cache directory")
    manifest = load_manifest(cache_dir, key)
    if manifest["layer"] != layer:
        raise CacheError(
            f"cache manifest layer {manifest['layer']!r} does not match requested {layer!r}"
        )
    if layer == "stage1-exe":
        names = set(stage1_exe_files(os_name or host_os(), bridge_key))
        if manifest["bridge_key"] != bridge_key:
            raise CacheError("Stage-1 bundle does not match the requested bridge identity")
        if set(manifest["files"]) != names or {path.name for path in cache_dir.iterdir()} != names | {MANIFEST_NAME}:
            raise CacheError("Stage-1 executable bundle has an unexpected file inventory")
    else:
        expected_files(layer, manifest["files"])
    for relative, record in manifest["files"].items():
        source = cache_dir / relative
        if source.is_symlink() or not source.is_file():
            raise CacheError(f"cached file is missing or not regular: {relative}")
        if source.stat().st_size != record["size"]:
            raise CacheError(f"cached file size mismatch: {relative}")
        if sha256_file(source) != record["sha256"]:
            raise CacheError(f"cached file SHA-256 mismatch: {relative}")
    return manifest


def expand_backend(
    path: Path,
    build_dir: Path | None,
    *,
    windows: bool | None = None,
) -> None:
    if build_dir is None:
        return
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise CacheError(f"cannot read restored backend response file {path}: {error}") from error
    if windows is None:
        windows = os.path.sep == "\\" or (
            build_dir is not None and "\\" in str(build_dir)
        )
    source = str(build_dir)
    lines = []
    for line in text.splitlines(keepends=True):
        newline = line[len(line.rstrip("\r\n")) :]
        body = line[: len(line) - len(newline)]
        if BUILD_DIR_TOKEN not in body:
            lines.append(line)
            continue
        tokens = _rsp_tokens(body, windows=windows)
        if tokens is not None and len(tokens) == 1:
            argument = tokens[0].replace(BUILD_DIR_TOKEN, source)
            if windows and not source.endswith("/") and not source.endswith("\\"):
                argument = argument.replace(BUILD_DIR_TOKEN, source).replace(
                    source + "/", source + "\\"
                )
            lines.append(quote_rsp_argument(argument, windows=windows) + newline)
        else:
            lines.append(body.replace(BUILD_DIR_TOKEN, str(build_dir)) + newline)
    path.write_text("".join(lines), encoding="utf-8")


def restore_layer(
    layer: str,
    cache_dir: Path,
    dest_dir: Path,
    key: str,
    build_dir: Path | None,
    *,
    windows: bool | None = None,
    os_name: str | None = None,
    bridge_key: str = "",
) -> dict:
    manifest = verify_cache(cache_dir, key, layer, os_name=os_name, bridge_key=bridge_key)
    if dest_dir.exists() and (dest_dir.is_symlink() or not dest_dir.is_dir()):
        raise CacheError(f"destination must be a directory: {dest_dir}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    if layer == "stage1-exe" and {path.name for path in dest_dir.iterdir()} - manifest["files"].keys():
        raise CacheError("unexpected files in Stage-1 executable destination")
    for relative, record in manifest["files"].items():
        source = cache_dir / relative
        destination = dest_dir / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink() or (destination.exists() and not destination.is_file()):
            raise CacheError(f"restore destination must be a regular file: {destination}")
        shutil.copy2(source, destination)
        mode = destination.stat().st_mode
        if record["executable"]:
            destination.chmod(mode | 0o111)
        else:
            destination.chmod(mode & ~0o111)
        if relative == BACKEND_FILE:
            if windows is None:
                windows = os.path.sep == "\\" or (
                    build_dir is not None and "\\" in str(build_dir)
                )
            expand_backend(destination, build_dir, windows=windows)

    destination_root = dest_dir.absolute()
    if layer == "stage1-exe":
        compiler, *sidecars = stage1_exe_files(os_name or host_os(), bridge_key)
        probe_stage1_exe(destination_root, compiler)
        result = {"stage1_compiler": (destination_root / compiler).as_posix()}
        if sidecars:
            result["stage1_bridge_dir"] = destination_root.as_posix()
            result["bridge_lib"] = (destination_root / sidecars[0]).as_posix()
            if len(sidecars) == 2:
                result["bridge_implib"] = (destination_root / sidecars[1]).as_posix()
        return result
    if layer in STAGE1_OBJECTS:
        return {"stage1_objects_dir": destination_root.as_posix()}
    if layer == "runtime-core":
        return {"runtime_core_dir": destination_root.as_posix()}
    if layer == "bridge":
        library = next(
            relative for relative in manifest["files"] if Path(relative).name != BACKEND_FILE
        )
        return {"bridge_lib": str(destination_root / library)}
    if layer == "bridge-shared":
        library, *implibs = next(
            names for names in SHARED_BRIDGE_FILES.values() if names[0] in manifest["files"]
        )
        result = {"bridge_lib": (destination_root / library).as_posix()}
        if implibs:
            result["bridge_implib"] = (destination_root / implibs[0]).as_posix()
        return result
    if layer == "runtime":
        return {"runtime_dir": str(destination_root)}
    compiler_name = (
        "kova.exe" if "stage1-bin/kova.exe" in manifest["files"] else "kova"
    )
    compiler = destination_root / "stage1-bin" / compiler_name
    result = {"stage1_compiler": str(compiler)}
    obsd_name = "kova-obsd.exe" if "kova-obsd.exe" in manifest["files"] else "kova-obsd"
    if obsd_name in manifest["files"]:
        result["obsd_bin"] = str(destination_root / obsd_name)
    return result


def command_prune(args: argparse.Namespace) -> int:
    try:
        result = prune_cas(args.cas_dir, args.max_mb)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, CacheError) as error:
        print(f"ci_cache_helper: {error}", file=sys.stderr)
        return 1


def prune_cas(cas_dir: Path, max_mb: int) -> dict:
    if max_mb < 0:
        raise CacheError("--max-mb must be nonnegative")
    budget = max_mb * 1024 * 1024
    if not cas_dir.exists():
        return {"removed_files": 0, "removed_bytes": 0, "remaining_bytes": 0}
    cas_dir = ensure_dir(cas_dir, "CAS directory")
    files = []
    for directory, dirs, names in os.walk(cas_dir, onerror=_raise_walk_error):
        dirs[:] = [name for name in dirs if not Path(directory, name).is_symlink()]
        for name in names:
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file():
                continue
            info = path.stat()
            files.append((path, info.st_size, max(info.st_atime_ns, info.st_mtime_ns)))
    total = sum(size for _, size, _ in files)
    removed_files = 0
    removed_bytes = 0
    for path, size, _ in sorted(files, key=lambda item: (item[2], str(item[0]))):
        if total <= budget:
            break
        try:
            path.unlink()
        except FileNotFoundError:
            total -= size
            continue
        total -= size
        removed_files += 1
        removed_bytes += size
    return {
        "removed_files": removed_files,
        "removed_bytes": removed_bytes,
        "remaining_bytes": total,
    }


def command_keys(args: argparse.Namespace) -> int:
    try:
        result = compute_keys(args.root, args.os_name, args.arch, args.build_type)
        if args.stage1_toolchain is not None:
            result.update(stage1_keys(args.root, result, args.stage1_toolchain))
        suffix = args.native_inputs
        if args.linkage is not None:
            result["mode"] = args.linkage
            suffix = suffix or args.linkage
        if suffix:
            result["bridge_action_key"] = f'{result["bridge_action_key"]}-{suffix}'
            result["runtime_action_key"] = f'{result["runtime_action_key"]}-{suffix}'
        outputs = result
        if args.github_output:
            emit_outputs(outputs, True)
            return 0
        if args.json:
            print(json.dumps(outputs, sort_keys=True, indent=2))
            return 0
        for key, value in outputs.items():
            print(f"{key}={value}")
        return 0
    except (OSError, CacheError, bootstrap_lock.BootstrapError) as error:
        print(f"ci_cache_helper: {error}", file=sys.stderr)
        return 1


def command_native_keys(args: argparse.Namespace) -> int:
    try:
        result = compute_native_keys(
            args.root,
            args.os_name,
            args.arch,
            args.build_type,
            linkage=args.linkage,
            llvm_root=args.llvm_root,
            system_version=args.system_llvm_version,
            stage1_bootstrap=args.stage1_bootstrap,
            stage1_seed_fallback=args.stage1_seed_fallback,
        )
        outputs = result
        if args.github_output:
            emit_outputs(outputs, True)
            if args.explain:
                print(native_keys_explain(result))
        elif args.json:
            print(json.dumps(outputs, sort_keys=True, indent=2))
            if args.explain:
                print(native_keys_explain(result), file=sys.stderr)
        else:
            if args.explain:
                print(native_keys_explain(result))
            else:
                for key, value in outputs.items():
                    print(f"{key}={value}")
        return 0
    except (OSError, CacheError, bootstrap_lock.BootstrapError) as error:
        print(f"ci_cache_helper: {error}", file=sys.stderr)
        return 1


def command_stage(args: argparse.Namespace) -> int:
    try:
        manifest = stage_layer(
            args.layer, args.build_dir, args.cache_dir, args.key, args.os_name,
            bridge_key=args.bridge_key,
        )
        print(json.dumps({
            "layer": args.layer,
            "key": args.key,
            "files": len(manifest["files"]),
            "cache_dir": str(args.cache_dir),
        }, sort_keys=True))
        return 0
    except (OSError, CacheError) as error:
        print(f"ci_cache_helper: {error}", file=sys.stderr)
        return 1


def command_restore(args: argparse.Namespace) -> int:
    try:
        result = restore_layer(
            args.layer, args.cache_dir, args.dest_dir, args.key, args.build_dir,
            os_name=args.os_name, bridge_key=args.bridge_key,
        )
    except (OSError, CacheError) as error:
        print(f"::notice::CI cache miss ({args.layer}): {error}")
        emit_outputs({"hit": "false"}, args.github_output)
        return 0
    outputs = {"hit": "true", **result}
    if args.github_output:
        emit_outputs(outputs, True)
    else:
        for key, value in outputs.items():
            print(f"{key}={value}")
    return 0


def cache_stats_root(command: list[str]) -> str:
    for index, argument in enumerate(command[:-1]):
        if argument == "--global-cache-dir":
            return command[index + 1]
    for argument in command:
        if argument.startswith("--global-cache-dir="):
            return argument.partition("=")[2]
    root = os.environ.get("KEEL_CACHE_DIR") or os.environ.get("KEEL_GLOBAL_CACHE_DIR")
    if root:
        return root
    if os.name == "nt":
        if local := os.environ.get("LOCALAPPDATA"):
            return str(Path(local) / "keel" / "cache")
    else:
        if sys.platform.startswith("linux") and (xdg := os.environ.get("XDG_CACHE_HOME")):
            return str(Path(xdg) / "keel")
        if home := os.environ.get("HOME"):
            return str(Path(home) / ".cache" / "keel")
    return str(Path(os.environ.get("TMPDIR") or "/tmp") / "kova-cache")


_ARCHIVE_MAGIC = b"!<arch>\n"
_ARCHIVE_SPECIAL_MEMBERS = {b"/", b"/SYM64/", b"__.SYMDEF", b"__.SYMDEF SORTED"}


def _archive_member_name(header: bytes) -> bytes:
    return header[:16].rstrip(b" ")


def _archive_member_payload(member: bytes, header: bytes) -> bytes:
    size = int(header[48:58].strip() or b"0")
    payload = member[60:60 + size]
    name = _archive_member_name(header)
    if name.startswith(b"#1/"):
        name_size = int(name[3:] or b"0")
        return payload[name_size:]
    return payload


def _archive_member_is_special(member: bytes, header: bytes) -> bool:
    name = _archive_member_name(header)
    if name.startswith(b"#1/"):
        name_size = int(name[3:] or b"0")
        size = int(header[48:58].strip() or b"0")
        name = member[60:60 + min(name_size, size)].rstrip(b"\0")
    return name in _ARCHIVE_SPECIAL_MEMBERS


def _strip_nested_archives(path: Path) -> bool:
    data = path.read_bytes()
    if not data.startswith(_ARCHIVE_MAGIC):
        return False

    members: list[bytes] = []
    nested = False
    offset = len(_ARCHIVE_MAGIC)
    while offset < len(data):
        if offset + 60 > len(data):
            raise CacheError(f"truncated archive member in {path}")
        header = data[offset:offset + 60]
        if header[58:60] != b"`\n":
            raise CacheError(f"invalid archive member header in {path}")
        size = int(header[48:58].strip() or b"0")
        end = offset + 60 + size
        if end > len(data):
            raise CacheError(f"truncated archive member payload in {path}")
        member = data[offset:end]
        payload = _archive_member_payload(member, header)
        if not _archive_member_is_special(member, header) and payload.startswith(_ARCHIVE_MAGIC):
            nested = True
        else:
            members.append(member)
        offset = end + (size & 1)
    if not nested:
        return False

    rewritten = _ARCHIVE_MAGIC + b"".join(
        member + (b"\n" if len(member) % 2 else b"")
        for member in members
        if not _archive_member_is_special(member, member[:60])
    )
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(rewritten)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def command_cache_stats(args: argparse.Namespace) -> int:
    command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if not command:
        raise CacheError("cache-stats requires a build command")
    if (link_input := args.bootstrap_link_input) is not None:
        link_path = Path(link_input)
        archive = link_path.read_bytes().startswith(_ARCHIVE_MAGIC)
        if archive:
            if _strip_nested_archives(link_path):
                print("Stripped nested archives from Stage-1 link input", flush=True)
            index = command.index(link_input)
            if sys.platform == "darwin":
                flags = ["-force_load", link_input]
            elif os.name == "nt":
                flags = [f"/WHOLEARCHIVE:{link_input}"]
            else:
                flags = ["--whole-archive", link_input, "--no-whole-archive"]
            command[index:index + 1] = flags
            print("Stage-1 link input is a retained CGU archive", flush=True)
        else:
            print("Stage-1 link input is a legacy single object", flush=True)
    if os.environ.get("KOVA_CACHE_STATS") != "1":
        return subprocess.run(command).returncode

    producer = command[0]
    if Path(producer).stem.startswith("python") and len(command) > 1 and command[1].endswith(".py"):
        producer = command[1]
    stats = {
        "action": args.action,
        "artifact": args.artifact,
        "producer": producer,
        "cache_root": cache_stats_root(command),
        "frontend_hits": 0,
        "frontend_misses": 0,
        "cgu_reused": 0,
        "cgu_emitted": 0,
        "link_ms": 0,
    }
    start = time.perf_counter_ns()
    if args.action == "compile":
        result = subprocess.run([*command, "--timings", "--format=json"], stdout=subprocess.PIPE)
        timings = None
        for line in result.stdout.splitlines(keepends=True):
            if line.startswith(b'{"project_resolve_us":'):
                timings = json.loads(line)
            elif result.returncode == 0 and line.startswith(b'{"file":') and (
                json.loads(line).get("diagnostics") == []
            ):
                continue
            else:
                sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
        if timings is not None:
            whole = timings["frontend_whole_hits"]
            patch = timings["frontend_patch_hits"]
            enabled = os.environ.get("KEEL_FRONTEND_CACHE", "1") not in ("0", "false", "off")
            enabled = enabled and os.environ.get("KEEL_NO_CACHE") != "1"
            # Fall back to one frontend miss when no saved program or patch
            # supplied KIR. Package counters describe work within a patch.
            stats.update(
                frontend_hits=whole + patch + timings["frontend_package_hits"],
                frontend_misses=timings["frontend_package_misses"] + int(enabled and whole + patch == 0),
                cgu_reused=timings["cgu_hits"],
                cgu_emitted=timings["cgu_misses"],
                link_ms=timings["lld_link_us"] / 1000,
            )
        else:
            # Older bootstrap compilers may not emit a timings record.
            stats.update(frontend_hits=None, frontend_misses=None, cgu_reused=None,
                         cgu_emitted=None, link_ms=None)
    else:
        result = subprocess.run(command)
        stats["link_ms"] = round((time.perf_counter_ns() - start) / 1_000_000, 3)
        stats["prelink_hit"] = args.prelink_hit
    if result.returncode == 0:
        print("KOVA_CACHE_STATS " + json.dumps(stats, separators=(",", ":")))
    return result.returncode


def parse_max_mb(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("--max-mb must be an integer") from error
    if number < 0:
        raise argparse.ArgumentTypeError("--max-mb must be nonnegative")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    subparsers = parser.add_subparsers(dest="command", required=True)

    keys = subparsers.add_parser("keys", help="compute layered action-cache keys")
    keys.add_argument("--os", dest="os_name", choices=OS_VALUES, required=True)
    keys.add_argument("--arch", choices=ARCH_VALUES, required=True)
    keys.add_argument("--build-type", default="Release")
    keys.add_argument("--stage1-toolchain", help="native toolchain fingerprint for Stage-1 object caches")
    keys.add_argument("--linkage", choices=("static", "default"))
    keys.add_argument("--native-inputs", help="native compatibility/source digest for exact keys")
    keys.add_argument("--github-output", action="store_true")
    keys.add_argument("--json", action="store_true")

    native = subparsers.add_parser(
        "native-keys",
        help="compute native object and exact keys from the configured toolchain",
    )
    native.add_argument("--os", dest="os_name", choices=OS_VALUES, required=True)
    native.add_argument("--arch", choices=ARCH_VALUES, required=True)
    native.add_argument("--build-type", default="Release")
    native.add_argument("--linkage", choices=("static", "default", "shared-bridge"))
    native.add_argument("--llvm-root", type=Path)
    native.add_argument("--system-llvm-version")
    native.add_argument("--stage1-bootstrap", choices=("stage0", "seed"), default="stage0")
    native.add_argument("--stage1-seed-fallback", action="store_true", help="also key a seed-bootstrapped Stage-1 executable")
    native.add_argument("--github-output", action="store_true")
    native.add_argument("--json", action="store_true")
    native.add_argument("--explain", action="store_true")

    stage = subparsers.add_parser("stage", help="copy layer artifacts into a cache directory")
    stage.add_argument("--layer", choices=LAYERS, required=True)
    stage.add_argument("--build-dir", type=Path, required=True)
    stage.add_argument("--cache-dir", type=Path, required=True)
    stage.add_argument("--key", required=True)
    stage.add_argument("--os", dest="os_name", choices=OS_VALUES, default=None)
    stage.add_argument("--bridge-key", default="", help="shared bridge identity for a Stage-1 executable bundle")

    restore = subparsers.add_parser("restore", help="verify and restore a cached layer")
    restore.add_argument("--layer", choices=LAYERS, required=True)
    restore.add_argument("--cache-dir", type=Path, required=True)
    restore.add_argument("--dest-dir", type=Path, required=True)
    restore.add_argument("--key", required=True)
    restore.add_argument("--os", dest="os_name", choices=OS_VALUES)
    restore.add_argument("--bridge-key", default="", help="expected shared bridge identity for a Stage-1 executable bundle")
    restore.add_argument("--build-dir", type=Path)
    restore.add_argument("--github-output", action="store_true")

    stats = subparsers.add_parser("cache-stats", help="run a Stage-1 build action with optional metrics")
    stats.add_argument("--action", choices=("compile", "link"), required=True)
    stats.add_argument("--artifact", required=True)
    stats.add_argument("--prelink-hit", action="store_true")
    stats.add_argument("--bootstrap-link-input", help="whole-load this input if the bootstrap emitted an archive")
    stats.add_argument("argv", nargs=argparse.REMAINDER)

    prune = subparsers.add_parser("prune-cas", help="evict least-recently-used CAS files")
    prune.add_argument("--cas-dir", type=Path, required=True)
    prune.add_argument("--max-mb", type=parse_max_mb, default=512)

    ghcr_restore = subparsers.add_parser("ghcr-restore", help="restore a cache layer from GHCR OCI")
    ghcr_restore.add_argument("--repo", default=GHCR_CACHE_REPOSITORY)
    ghcr_restore.add_argument("--tag", required=True)
    ghcr_restore.add_argument("--target-dir", type=Path, required=True)
    ghcr_restore.add_argument("--fallback-tag")
    ghcr_restore.add_argument("--restore-prefix")
    ghcr_restore.add_argument("--preserve-existing", action="store_true")
    ghcr_restore.add_argument("--github-output", type=Path)
    ghcr_restore.add_argument("--strict", action="store_true")

    ghcr_save = subparsers.add_parser("ghcr-save", help="save a cache layer as a GHCR OCI artifact")
    ghcr_save.add_argument("--repo", default=GHCR_CACHE_REPOSITORY)
    ghcr_save.add_argument("--tag", required=True)
    ghcr_save.add_argument("--source-dir", type=Path, required=True)
    ghcr_save.add_argument("--archive", type=Path)
    ghcr_save.add_argument("--fallback-tag", help=argparse.SUPPRESS)
    ghcr_save.add_argument("--alias-tag", help="tag the pushed digest with a rolling alias")
    ghcr_save.add_argument("--strict", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {
        "keys": command_keys,
        "native-keys": command_native_keys,
        "stage": command_stage,
        "restore": command_restore,
        "cache-stats": command_cache_stats,
        "prune-cas": command_prune,
        "ghcr-restore": command_ghcr_restore,
        "ghcr-save": command_ghcr_save,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
