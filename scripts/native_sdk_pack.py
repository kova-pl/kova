#!/usr/bin/env python3
"""Pack and verify the self-contained ``kova-native-sdk`` dependency."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from typing import Iterable


ROOT = Path(__file__).resolve().parents[1]
BRIDGE_SOURCE = Path("native/llvm_bridge")
BRIDGE_HEADER = "llvm_bridge.h"
BACKEND_FILE = "keel_backend_libs.rsp"
MANIFEST_FILE = "manifest.json"
MANIFEST_SCHEMA = "kova-native-sdk-v1"
TARGETS = {
    "linux-x86_64": "x86_64-unknown-linux-gnu",
    "linux-aarch64": "aarch64-unknown-linux-gnu",
    "macos-arm64": "aarch64-apple-darwin",
    "windows-x86_64": "x86_64-pc-windows-msvc",
}
LIBRARY_NAMES = {
    "libkeel_llvm_bridge.a",
    "libkeel_llvm_bridge.lib",
    "keel_llvm_bridge.lib",
    "keel_llvm_bridge.dll",
    "keel_llvm_bridge.dylib",
    "keel_llvm_bridge.so",
}
SHA256_RE = re.compile(r"[0-9a-f]{64}")


class PackError(ValueError):
    """A user-facing packaging or verification failure."""


def canonical_json(document: object) -> bytes:
    return (
        json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")


def zstd_compress(payload: bytes) -> bytes:
    try:
        from compression import zstd
    except ImportError as error:
        raise PackError("tar.zst requires Python 3.14+ compression.zstd") from error
    return zstd.compress(payload, 3)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def regular_file(path: Path, description: str) -> Path:
    try:
        info = path.lstat()
    except FileNotFoundError as error:
        raise PackError(f"missing {description}: {path}") from error
    if not stat.S_ISREG(info.st_mode):
        raise PackError(f"{description} must be a regular file: {path}")
    return path


def safe_relative_path(value: str) -> str:
    """Return a normalized POSIX relative path or reject it."""
    if not isinstance(value, str) or not value:
        raise PackError("manifest file path must be a nonempty string")
    if value.startswith(("/", "\\", "./", "../")) or "\\" in value:
        raise PackError(f"unsafe package path: {value!r}")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise PackError(f"unsafe package path: {value!r}")
    return "/".join(parts)


def source_bridge_header(root: Path) -> Path:
    candidate = root / "include/keel/runtime/llvm_bridge.h"
    if candidate.exists():
        return regular_file(candidate, "LLVM bridge header")
    return regular_file(root / BRIDGE_SOURCE / BRIDGE_HEADER, "LLVM bridge header")


def is_regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def discover_library(path: Path) -> Path | None:
    if not is_regular_file(path):
        if path.exists():
            regular_file(path, "LLVM bridge library")
        return None
    return path


def locate_library(build_dir: Path, explicit: Path | None) -> Path:
    if explicit is not None:
        return regular_file(explicit, "LLVM bridge library")
    directories = [build_dir]
    for child in sorted(build_dir.iterdir()) if build_dir.is_dir() else []:
        if child.is_dir() and child.name.casefold() != "cmakefiles":
            directories.append(child)
    for directory in directories:
        for name in LIBRARY_NAMES:
            candidate = discover_library(directory / name)
            if candidate is not None:
                return candidate
    raise PackError(
        f"cannot find a keel_llvm_bridge library under {build_dir}; "
        "pass --bridge-lib, build keel_llvm_bridge, or point --build-dir at the packaging prefix"
    )


def library_symlink_error(path: Path) -> None:
    if path.is_symlink():
        raise PackError(f"LLVM bridge library must be a regular file: {path}")


def backend_response_file(build_dir: Path, explicit: Path | None) -> Path:
    if explicit is not None:
        return regular_file(explicit, "backend response file")
    found = sorted(build_dir.glob(f"**/{BACKEND_FILE}"))
    candidate = build_dir / BACKEND_FILE
    if len(found) == 1:
        return regular_file(found[0], "backend response file")
    if not found:
        raise PackError(f"missing backend response file: {build_dir / BACKEND_FILE}")
    raise PackError(f"ambiguous backend response files under {build_dir}; pass --backend-rsp")


def collect_inputs(
    root: Path,
    build_dir: Path,
    *,
    bridge_lib: Path | None,
    backend_rsp: Path | None,
) -> tuple[Path, Path, Path, list[Path]]:
    if not build_dir.is_dir():
        raise PackError(f"build directory does not exist: {build_dir}")
    header = source_bridge_header(root)
    library = locate_library(build_dir, bridge_lib)
    rsp = backend_response_file(build_dir, backend_rsp)
    extra_headers = sorted(
        path for path in (root / BRIDGE_SOURCE).rglob("*")
        if is_regular_file(path) and path.suffix in {".h", ".hpp"}
    )
    if not extra_headers:
        extra_headers = [header]
    return header, library, rsp, extra_headers


def manifest_files(
    root: Path,
    build_dir: Path,
    *,
    bridge_lib: Path | None,
    backend_rsp: Path | None,
) -> tuple[Path, list[dict]]:
    header, library, rsp, extra = collect_inputs(
        root, build_dir, bridge_lib=bridge_lib, backend_rsp=backend_rsp
    )
    library_symlink_error(library)
    entries: list[tuple[str, Path]] = []
    if header.parent == root / "include/keel/runtime":
        entries.append(("include/keel/runtime/llvm_bridge.h", header))
    else:
        entries.append(("include/llvm_bridge.h", header))
    entries.append((f"lib/{library.name}", library))
    for path in extra:
        relative = path.relative_to(root / BRIDGE_SOURCE).as_posix()
        if relative != BRIDGE_HEADER:
            entries.append((f"include/llvm_bridge/{relative}", path))
    entries.append((BACKEND_FILE, rsp))

    seen_names = set()
    file_records = []
    for name, path in entries:
        if name in seen_names:
            raise PackError(f"duplicate package file: {name}")
        seen_names.add(name)
        info = regular_file(path, f"package input {name}").stat()
        file_records.append({
            "path": name,
            "sha256": sha256_file(path),
            "size": info.st_size,
        })
    return header, file_records


def normalize_abi_version(value: object) -> int:
    if isinstance(value, bool):
        raise PackError("abi_version must be a positive integer")
    if isinstance(value, int):
        if value < 1:
            raise PackError("abi_version must be a positive integer")
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        number = int(value)
        if number >= 1:
            return number
    raise PackError("abi_version must be a positive integer")


def manifest_document(
    root: Path,
    build_dir: Path,
    target: str,
    abi_version: int,
    *,
    bridge_lib: Path | None,
    backend_rsp: Path | None,
) -> dict:
    if target not in TARGETS:
        raise PackError(f"unsupported target: {target}")
    triple = TARGETS[target]
    header, files = manifest_files(
        root, build_dir, bridge_lib=bridge_lib, backend_rsp=backend_rsp
    )
    compiler_abi = bridge_abi_version(header)
    if compiler_abi != abi_version:
        raise PackError(
            f"bridge header ABI version {compiler_abi} does not match --abi-version {abi_version}"
        )
    if len({record["path"] for record in files}) != len(files):
        raise PackError("manifest contains duplicate paths")
    return {
        "schema": MANIFEST_SCHEMA,
        "abi_version": abi_version,
        "target": target,
        "target_triple": triple,
        "llvm_version": "23.1.6",
        "backend_rsp": BACKEND_FILE,
        "files": sorted(files, key=lambda record: record["path"]),
    }


def bridge_abi_version(header: Path) -> int:
    values = []
    for match in re.finditer(
        rb"#\s*define\s+KEEL_LLVM_BRIDGE_ABI_VERSION\s+([0-9]+)\b",
        header.read_bytes(),
    ):
        values.append(int(match.group(1)))
    if len(values) != 1:
        raise PackError(f"{header} must define KEEL_LLVM_BRIDGE_ABI_VERSION exactly once")
    return values[0]


def safe_tarinfo(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mtime = 0
    info.pax_headers = {}
    return info


def tar_bytes(prefix: str, files: Iterable[tuple[str, bytes]]) -> bytes:
    output = io.BytesIO()
    with gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as stream:
        with tarfile.open(fileobj=stream, mode="w", format=tarfile.PAX_FORMAT) as archive:
            info = safe_tarinfo(tarfile.TarInfo(prefix))
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            archive.addfile(info)
            for relative, data in files:
                info = safe_tarinfo(tarfile.TarInfo(f"{prefix}/{relative}"))
                info.size = len(data)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(data))
    return output.getvalue()


def tar_zstd_bytes(prefix: str, files: Iterable[tuple[str, bytes]]) -> bytes:
    uncompressed = tar_bytes(prefix, files)
    return zstd_compress(gzip.decompress(uncompressed))


def write_archive(destination: Path, files: dict[str, bytes], compression: str, prefix: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(files.items())
    payload = tar_zstd_bytes(prefix, ordered) if compression == "zst" else tar_bytes(prefix, ordered)
    fd, name = tempfile.mkstemp(dir=destination.parent, prefix=f".{destination.name}.")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
        Path(name).chmod(0o644)
        Path(name).replace(destination)
    except OSError:
        Path(name).unlink(missing_ok=True)
        raise


def pack(
    *,
    root: Path,
    build_dir: Path,
    target: str,
    abi_version: int,
    out: Path,
    bridge_lib: Path | None = None,
    backend_rsp: Path | None = None,
) -> dict:
    root = root.resolve()
    manifest = manifest_document(
        root, build_dir.resolve(), target, abi_version,
        bridge_lib=bridge_lib.resolve() if bridge_lib else None,
        backend_rsp=backend_rsp.resolve() if backend_rsp else None,
    )
    header, library, rsp, extra = collect_inputs(
        root, build_dir.resolve(), bridge_lib=bridge_lib.resolve() if bridge_lib else None,
        backend_rsp=backend_rsp.resolve() if backend_rsp else None,
    )
    header_name = (
        "include/keel/runtime/llvm_bridge.h"
        if header.parent == root / "include/keel/runtime"
        else "include/llvm_bridge.h"
    )
    source_map: dict[str, Path] = {}
    source_map[header_name] = header
    source_map[f"lib/{library.name}"] = library
    for path in extra:
        relative = path.relative_to(root / BRIDGE_SOURCE).as_posix()
        if relative != BRIDGE_HEADER:
            source_map[f"include/llvm_bridge/{relative}"] = path
    source_map[BACKEND_FILE] = rsp
    contents = {name: path.read_bytes() for name, path in source_map.items()}
    contents[MANIFEST_FILE] = canonical_json(manifest)
    prefix = f"kova-native-{manifest['abi_version']}-{target}"
    compression = "zst" if out.suffix == ".zst" or str(out).endswith(".tar.zst") else "gz"
    if compression == "gz" and not str(out).endswith(".tar.gz"):
        raise PackError("archive output must end in .tar.gz or .tar.zst")
    write_archive(out, contents, compression, prefix)
    return manifest


def verify_directory(directory: Path, *, expected_abi: int | None) -> dict:
    root = directory / MANIFEST_FILE
    if not root.is_file():
        root = directory
    try:
        document = json.loads(Path(root).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise PackError(f"cannot read manifest {root}: {error}") from error
    validate_manifest(document)
    if expected_abi is not None and document["abi_version"] != expected_abi:
        raise PackError(f"manifest ABI {document['abi_version']} does not match expected {expected_abi}")
    base = Path(root).parent
    expected_files = {MANIFEST_FILE}
    for record in document["files"]:
        relative = safe_relative_path(record["path"])
        expected_files.add(relative)
        path = base / relative
        if path.is_symlink():
            raise PackError(f"package file must not be a symbolic link: {relative}")
        if not path.is_file():
            raise PackError(f"missing package file: {relative}")
        if sha256_file(path) != record["sha256"]:
            raise PackError(f"package SHA-256 mismatch: {relative}")
        if path.stat().st_size != record["size"]:
            raise PackError(f"package size mismatch: {relative}")
    actual_files = {
        path.relative_to(base).as_posix()
        for path in base.rglob("*")
        if path.is_file()
    }
    unexpected = sorted(actual_files - expected_files)
    if unexpected:
        raise PackError(f"unexpected package files: {', '.join(unexpected)}")
    return document


def validate_manifest(document: object) -> None:
    if not isinstance(document, dict):
        raise PackError("manifest must be a JSON object")
    required = {"schema", "abi_version", "target", "target_triple", "llvm_version", "backend_rsp", "files"}
    if set(document) != required:
        raise PackError(f"manifest fields must be {sorted(required)}")
    if document["schema"] != MANIFEST_SCHEMA:
        raise PackError(f"unsupported manifest schema: {document['schema']!r}")
    normalize_abi_version(document["abi_version"])
    target = document["target"]
    if target not in TARGETS or document["target_triple"] != TARGETS[target]:
        raise PackError("manifest target/triple is unsupported or inconsistent")
    if not isinstance(document["llvm_version"], str) or not document["llvm_version"]:
        raise PackError("manifest llvm_version must be a nonempty string")
    if document["backend_rsp"] != BACKEND_FILE:
        raise PackError("manifest backend_rsp is invalid")
    files = document["files"]
    if not isinstance(files, list) or not files:
        raise PackError("manifest files must be a nonempty array")
    seen = set()
    expected = {"path", "sha256", "size"}
    for record in files:
        if not isinstance(record, dict) or set(record) != expected:
            raise PackError("manifest file records must contain path, sha256, size")
        path = safe_relative_path(record["path"])
        if path in seen:
            raise PackError(f"duplicate manifest path: {path}")
        seen.add(path)
        if not isinstance(record["sha256"], str) or not SHA256_RE.fullmatch(record["sha256"]):
            raise PackError(f"invalid SHA-256 for {path}")
        if isinstance(record["size"], bool) or not isinstance(record["size"], int) or record["size"] < 0:
            raise PackError(f"invalid size for {path}")
        if path == MANIFEST_FILE:
            raise PackError("manifest cannot list itself")


def extract_directory(archive: Path, destination: Path) -> Path:
    if archive.is_dir():
        return archive
    destination.mkdir(parents=True, exist_ok=True)
    suffix = str(archive)
    if not suffix.endswith((".tar.gz", ".tar.zst")):
        raise PackError("archive must end in .tar.gz or .tar.zst")
    try:
        with _open_tar(archive) as package:
            members = package.getmembers()
            roots = {member.name.split("/", 1)[0] for member in members}
            if len(roots) != 1:
                raise PackError("archive must have exactly one top-level directory")
            if not members or not members[0].isdir():
                raise PackError("archive must start with its top-level directory")
            for member in members:
                name = member.name
                if name.startswith("/") or ".." in Path(name).parts:
                    raise PackError(f"unsafe archive member: {name}")
                if member.issym() or member.islnk():
                    raise PackError(f"archive links are not supported: {name}")
            package.extractall(destination, filter="data")
    except (OSError, tarfile.TarError) as error:
        raise PackError(f"cannot extract {archive}: {error}") from error
    return destination / roots.pop()


@contextmanager
def _open_tar(path: Path):
    if str(path).endswith(".tar.zst"):
        try:
            from compression import zstd
        except ImportError as error:
            raise PackError("tar.zst verification requires Python 3.14+ compression.zstd") from error
        with zstd.ZstdFile(path, mode="rb") as stream:
            with tarfile.open(fileobj=stream, mode="r:") as package:
                yield package
    else:
        with tarfile.open(path, mode="r:gz") as package:
            yield package


def resolve_package(path: Path, *, work: Path | None = None) -> tuple[Path, Path | None]:
    if path.is_dir():
        return path, None
    if not path.is_file():
        raise PackError(f"package does not exist: {path}")
    temporary = work is None
    if work is None:
        work = Path(tempfile.mkdtemp(prefix="kova-native-sdk-"))
    return extract_directory(path, work), work if temporary else None


def command_pack(args: argparse.Namespace) -> int:
    try:
        manifest = pack(
            root=args.root,
            build_dir=args.build_dir,
            target=args.target,
            abi_version=args.abi_version,
            out=args.out,
            bridge_lib=args.bridge_lib,
            backend_rsp=args.backend_rsp,
        )
        print(f"packed {manifest['target']} ABI {manifest['abi_version']}: "
              f"{args.out} ({len(manifest['files'])} files)")
        return 0
    except (OSError, PackError) as error:
        print(f"native_sdk_pack: {error}", file=sys.stderr)
        return 1


def command_verify(args: argparse.Namespace) -> int:
    requested = args.package or os.environ.get("KOVA_NATIVE_SDK_DIR")
    if not requested:
        print("native_sdk_pack: provide a package path or KOVA_NATIVE_SDK_DIR", file=sys.stderr)
        return 2
    package = Path(requested)
    if not package.exists():
        print(f"native_sdk_pack: package does not exist: {package}", file=sys.stderr)
        return 1
    try:
        directory, temporary = resolve_package(package, work=args.work)
        try:
            manifest = verify_directory(directory, expected_abi=args.abi_version)
        finally:
            if temporary is not None:
                shutil.rmtree(temporary, ignore_errors=True)
        print(f"verified {manifest['target']} ABI {manifest['abi_version']}: {directory}")
        return 0
    except (OSError, PackError) as error:
        print(f"native_sdk_pack: {error}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="repository source root")
    subparsers = parser.add_subparsers(dest="command", required=True)

    pack_parser = subparsers.add_parser("pack", help="create a native SDK archive")
    pack_parser.add_argument("--build-dir", type=Path, required=True)
    pack_parser.add_argument("--target", choices=sorted(TARGETS), required=True)
    pack_parser.add_argument("--abi-version", type=int, required=True)
    pack_parser.add_argument("--out", type=Path, required=True)
    pack_parser.add_argument("--bridge-lib", type=Path)
    pack_parser.add_argument("--backend-rsp", type=Path)
    pack_parser.add_argument("--root", type=Path, default=argparse.SUPPRESS,
                             help="repository source root (also accepted before the command)")

    verify_parser = subparsers.add_parser("verify", help="verify an archive or extracted SDK")
    verify_parser.add_argument("package", type=Path, nargs="?", help="archive or extracted SDK")
    verify_parser.add_argument("--abi-version", type=int)
    verify_parser.add_argument("--work", type=Path, help="temporary extraction directory")
    verify_parser.add_argument("--root", type=Path, default=argparse.SUPPRESS,
                               help="repository source root (also accepted before the command)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "abi_version", None) is not None:
        try:
            args.abi_version = normalize_abi_version(args.abi_version)
        except PackError as error:
            print(f"native_sdk_pack: {error}", file=sys.stderr)
            return 2
    return command_pack(args) if args.command == "pack" else command_verify(args)


if __name__ == "__main__":
    raise SystemExit(main())
