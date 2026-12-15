#!/usr/bin/env python3
"""Fast local development driver for Kova across macOS, Linux and Windows."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from dataclasses import dataclass, field
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows uses msvcrt below.
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX uses fcntl above.
    msvcrt = None


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import bootstrap_lock  # noqa: E402
import native_sdk_pack  # noqa: E402
from check_cpp_loc_guard import HOTPATCH_RELOC_HEADER  # noqa: E402


SCHEMA_VERSION = 1
KEEP_SLOTS = 3
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "kova" / "dev-cache"
DEFAULT_GLOBAL_CAS = Path.home() / ".cache" / "kova" / "cas"
METADATA = "dev-cache.json"
CAS_STATS = "cas-stats.json"
HOST_PRESETS = {
    ("Darwin", "arm64"): "macos-arm64-release",
    ("Linux", "x86_64"): "linux-x64-release",
    ("Linux", "aarch64"): "linux-x64-release",
    ("Windows", "AMD64"): "windows-x64-release",
    ("Windows", "x86_64"): "windows-x64-release",
}
HOST_TARGETS = {
    ("Darwin", "arm64"): "macos-arm64",
    ("Linux", "x86_64"): "linux-x86_64",
    ("Linux", "aarch64"): "linux-aarch64",
    ("Windows", "AMD64"): "windows-x86_64",
    ("Windows", "x86_64"): "windows-x86_64",
}
SHA256_RE = re.compile(r"[0-9a-f]{64}")
SAFE_SLOT_RE = re.compile(r"[0-9a-f]{64}(?:-[A-Za-z0-9_.-]+)?")
DEFAULT_CAS_QUOTA_MIB = 2048
DEFAULT_CAS_MIN_FREE_MIB = 512
DEFAULT_STALE_FILE_SECONDS = 1.0
CAS_GC_LOCKS = ("gc.lock", "gc.active")
CAS_GC_CONTROL_FILES = {*CAS_GC_LOCKS, "gc.schedule", "cas/v2/gc.launch", "cas/v2/gc.stamp"}


class DevCacheError(Exception):
    """A user-facing local development cache failure."""


def executable_suffix() -> str:
    return ".exe" if os.name == "nt" else ""


def library_prefix(target: str | None = None) -> str:
    windows = (target == "windows-x86_64") if target else os.name == "nt"
    return "" if windows else "lib"


def library_suffix(target: str | None = None) -> str:
    windows = (target == "windows-x86_64") if target else os.name == "nt"
    return ".lib" if windows else ".a"


def host_system() -> str:
    return platform.system()


def normalize_machine(machine: str | None = None) -> str:
    value = (machine or platform.machine() or "").lower()
    return {
        "arm64": "arm64",
        "aarch64": "aarch64",
        "x86_64": "x86_64",
        "amd64": "AMD64",
        "x86": "x86",
        "i386": "x86",
    }.get(value, value)


def host_key(machine: str | None = None) -> tuple[str, str]:
    key = (host_system(), normalize_machine(machine))
    if key not in HOST_TARGETS:
        raise DevCacheError(
            f"unsupported host {key[0]} {key[1] or platform.machine()}; "
            "use macOS arm64, Linux x86_64/aarch64 or Windows x86_64"
        )
    return key


def host_target(machine: str | None = None) -> str:
    return HOST_TARGETS[host_key(machine)]


def host_preset(machine: str | None = None) -> str:
    return HOST_PRESETS[host_key(machine)]


def default_cache_dir() -> Path:
    value = os.environ.get("KOVA_DEV_CACHE_DIR")
    return Path(value).expanduser() if value else DEFAULT_CACHE_DIR


def global_cas_dir(cache_dir: Path) -> Path:
    value = os.environ.get("KEEL_GLOBAL_CACHE_DIR")
    if value:
        return Path(value).expanduser()
    # Share the compiler CAS across every local worktree by default. A cache
    # directory chosen explicitly through --cache-dir keeps its own CAS unless
    # KEEL_GLOBAL_CACHE_DIR is already exported.
    if cache_dir.expanduser() == DEFAULT_CACHE_DIR:
        return DEFAULT_GLOBAL_CAS
    return cache_dir / "cas"


def canonical_json(document: object) -> bytes:
    return (
        json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")


def digest_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_relative(value: str) -> str:
    pure = PurePosixPath(value.replace("\\", "/"))
    if pure.is_absolute() or not pure.parts or ".." in pure.parts:
        raise DevCacheError(f"cache path must be a relative path: {value!r}")
    if pure.parts[0].endswith(":"):
        raise DevCacheError(f"cache path must be relative to the slot: {value!r}")
    return pure.as_posix()


def load_lock(root: Path) -> dict:
    path = root / "bootstrap.lock"
    # The shipped lock always uses https release assets. Local fixtures and
    # air-gapped mirrors may use file:// transport, so validate a sanitized
    # copy while preserving the original URL for the downloader.
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise bootstrap_lock.BootstrapError(f"cannot read {path}: {error}") from error
    if not isinstance(document, dict):
        raise bootstrap_lock.BootstrapError("bootstrap.lock must be a JSON object")
    sanitized = json.loads(json.dumps(document))
    artifacts = sanitized.get("artifacts")
    if isinstance(artifacts, dict):
        for record in artifacts.values():
            if isinstance(record, dict) and isinstance(record.get("url"), str):
                if record["url"].startswith("file://"):
                    record["url"] = "https://example.invalid/" + Path(
                        urllib.parse.urlparse(record["url"]).path
                    ).name
    bootstrap_lock.validate_lock(sanitized)
    return document


def cache_keys(root: Path) -> dict:
    return bootstrap_lock.cache_keys(root)


def native_bridge_key(root: Path, lock: dict) -> str:
    """Content hash over the native bridge inputs and the lock's native ABI."""
    bridge = root / "compiler/backend/llvm/bridge"
    if not bridge.is_dir():
        raise DevCacheError(f"missing native bridge directory: {bridge}")
    entries: list[list[str]] = []

    def visit(directory: Path) -> None:
        for path in sorted(directory.iterdir(), key=lambda item: item.name):
            relative = path.relative_to(root).as_posix()
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                entries.append([relative, "symlink:" + os.readlink(path)])
            elif stat.S_ISREG(mode):
                entries.append([relative, digest_file(path)])
            elif stat.S_ISDIR(mode):
                visit(path)
            else:
                raise DevCacheError(f"unsupported native bridge input: {path}")

    visit(bridge)
    for relative in (Path("runtime/abi/include/keel/runtime/llvm_bridge.h"), HOTPATCH_RELOC_HEADER):
        header = root / relative
        if header.is_file():
            entries.append([relative.as_posix(), digest_file(header)])
    document = {
        "schema": "kova/native-bridge-key-v1",
        "abi_version": lock["native_abi_version"],
        "files": entries,
    }
    return digest_bytes(canonical_json(document))


def layer_root(cache_dir: Path, layer: str) -> Path:
    return cache_dir / layer


def slot_path(cache_dir: Path, layer: str, key: str) -> Path:
    if not SAFE_SLOT_RE.fullmatch(key):
        raise DevCacheError(f"invalid {layer} cache key: {key!r}")
    return layer_root(cache_dir, layer) / key


def slot_key(key: str, preset: str | None) -> str:
    """Keep the raw content key for the auto-detected release preset. Other
    presets (Debug, sanitizers) get an isolated slot because the binaries and
    runtime archives differ even though the source inputs match."""
    if not preset or preset == host_preset():
        return key
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", preset)
    return f"{key}-{safe}"


def compiler_names(target: str | None = None) -> dict[str, str]:
    suffix = ".exe" if (target == "windows-x86_64" or (target is None and os.name == "nt")) else ""
    return {
        "stage1": f"stage1-bin/kova{suffix}",
        "kova": f"kova{suffix}",
        "rsp": "keel_backend_libs.rsp",
        "obsd": f"kova-obsd{suffix}",
    }


def runtime_names(unit: str, target: str) -> str:
    return f"{library_prefix(target)}{unit}{library_suffix(target)}"


def runtime_archive_names(target: str) -> set[str]:
    return {
        runtime_names(unit, target)
        for unit in (
            "keel_rt", "keel_rt_sys", "keel_rt_core", "keel_rt_compact",
            "keel_crypto_rt", "keel_rt_obs_stub",
        )
    }


def bridge_library_name(target: str) -> str:
    return f"{library_prefix(target)}keel_llvm_bridge{library_suffix(target)}"


def slot_metadata(path: Path) -> dict | None:
    metadata = path / METADATA
    if not metadata.is_file():
        return None
    try:
        document = json.loads(metadata.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (
        not isinstance(document, dict)
        or document.get("schema_version") != SCHEMA_VERSION
        or not isinstance(document.get("files"), list)
    ):
        return None
    return document


def slot_has_artifacts(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink():
        return False
    for item in path.rglob("*"):
        try:
            if item.name == METADATA:
                continue
            if item.is_file() and not item.is_symlink():
                return True
            if item.is_symlink():
                return True
        except OSError:
            continue
    return False


def slot_usable(path: Path, layer: str, target: str) -> bool:
    if not slot_has_artifacts(path):
        return False
    if layer == "compiler":
        names = compiler_names(target)
        return (path / names["kova"]).is_file() or (path / names["stage1"]).is_file()
    if layer == "runtime":
        return any((path / name).is_file() for name in runtime_archive_names(target))
    if layer == "native_sdk":
        return (
            any(path.rglob(bridge_library_name(target)))
            and (path / "keel_backend_libs.rsp").is_file()
            and (path / "manifest.json").is_file()
        )
    raise DevCacheError(f"unknown cache layer: {layer}")


def slot_matches(path: Path, layer: str, key: str) -> bool:
    metadata = slot_metadata(path)
    return (
        metadata is not None
        and metadata.get("layer") == layer
        and metadata.get("key") == key
    )


def find_slot(
    cache_dir: Path, layer: str, key: str, target: str, preset: str | None = None,
) -> Path | None:
    key = slot_key(key, preset)
    path = slot_path(cache_dir, layer, key)
    if not slot_usable(path, layer, target):
        return None
    metadata = slot_metadata(path)
    if metadata is not None and not slot_matches(path, layer, key):
        return None
    return path


def slot_records(path: Path) -> list[dict]:
    metadata = slot_metadata(path)
    if metadata is not None:
        records = []
        for record in metadata["files"]:
            if not isinstance(record, dict) or not isinstance(record.get("path"), str):
                continue
            record = {**record, "path": normalize_relative(record["path"])}
            records.append(record)
        if records:
            return records
    records = []
    for source in sorted(path.rglob("*"), key=lambda item: item.as_posix()):
        if source.is_dir() and not source.is_symlink():
            continue
        relative = source.relative_to(path).as_posix()
        if relative == METADATA:
            continue
        if source.is_symlink():
            records.append({
                "path": relative, "kind": "symlink", "link": os.readlink(source),
            })
        else:
            records.append({
                "path": relative,
                "kind": "file",
                "size": source.stat().st_size,
                "mode": stat.S_IMODE(source.stat().st_mode),
            })
    return records


def is_executable_artifact(relative: str) -> bool:
    return PurePosixPath(relative).name in {
        "kova", "kova.exe", "kova-stage1",
        "kova-stage1.exe", "kova-obsd", "kova-obsd.exe",
    }


def publish_slot(
    cache_dir: Path,
    layer: str,
    key: str,
    entries: list[tuple[Path, str]],
    *,
    extra: dict | None = None,
    preset: str | None = None,
) -> Path:
    """Atomically publish a cache slot from build artifacts."""
    root = layer_root(cache_dir, layer)
    root.mkdir(parents=True, exist_ok=True)
    key = slot_key(key, preset)
    destination = slot_path(cache_dir, layer, key)
    if slot_matches(destination, layer, key) and slot_has_artifacts(destination):
        return destination
    staging = Path(tempfile.mkdtemp(dir=root, prefix=f".{key}."))
    try:
        records = []
        for source, relative in entries:
            relative = normalize_relative(relative)
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                link = os.readlink(source)
                target.symlink_to(link)
                records.append({"path": relative, "kind": "symlink", "link": link})
                continue
            if not source.is_file():
                raise DevCacheError(f"cache source is not a regular file: {source}")
            shutil.copyfile(source, target)
            mode = stat.S_IMODE(source.stat().st_mode)
            if is_executable_artifact(relative):
                mode |= 0o111
            target.chmod(mode)
            records.append({
                "path": relative,
                "kind": "file",
                "size": target.stat().st_size,
                "sha256": digest_file(target),
                "mode": mode,
            })
        if not records:
            raise DevCacheError(f"no artifacts to cache in {layer} slot {key}")
        document = {
            "schema_version": SCHEMA_VERSION,
            "layer": layer,
            "key": key,
            "created": time.time_ns(),
            "files": records,
        }
        if extra:
            document.update(extra)
        (staging / METADATA).write_bytes(canonical_json(document))
        if slot_matches(destination, layer, key) and slot_has_artifacts(destination):
            shutil.rmtree(staging, ignore_errors=True)
            return destination
        if destination.exists() or destination.is_symlink():
            if destination.is_dir() and not destination.is_symlink():
                shutil.rmtree(destination)
            else:
                destination.unlink()
        staging.rename(destination)
        return destination
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def restore_slot(path: Path, build_dir: Path) -> list[str]:
    if not path.is_dir():
        raise DevCacheError(f"cache slot is missing: {path}")
    restored = []
    for record in slot_records(path):
        relative = normalize_relative(record["path"])
        source = path / relative
        destination = build_dir / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink() or destination.exists():
            if destination.is_dir() and not destination.is_symlink():
                shutil.rmtree(destination)
            else:
                destination.unlink()
        if record.get("kind") == "symlink" or source.is_symlink():
            link = record.get("link") or os.readlink(source)
            destination.symlink_to(link)
            restored.append(relative)
            continue
        if not source.is_file():
            raise DevCacheError(f"cache artifact is missing: {source}")
        size = record.get("size")
        if isinstance(size, int) and source.stat().st_size != size:
            raise DevCacheError(f"cache artifact has the wrong size: {source}")
        expected = record.get("sha256")
        if (
            isinstance(expected, str) and SHA256_RE.fullmatch(expected)
            and is_executable_artifact(relative)
            and digest_file(source) != expected
        ):
            raise DevCacheError(f"cache artifact has the wrong SHA-256: {source}")
        shutil.copyfile(source, destination)
        mode = int(record.get("mode") or 0o644) or 0o644
        if is_executable_artifact(relative):
            mode |= 0o111
        destination.chmod(mode)
        restored.append(relative)
    return restored


def slot_integrity(path: Path) -> str | None:
    """Cheap structural check used before committing to a fast restore."""
    if not path.is_dir() or path.is_symlink():
        return f"cache slot is missing: {path}"
    records = slot_records(path)
    if not records:
        return f"cache slot has no artifacts: {path}"
    for record in records:
        source = path / record["path"]
        if record.get("kind") == "symlink" or source.is_symlink():
            continue
        if not source.is_file():
            return f"cache artifact is missing: {source}"
        size = record.get("size")
        if isinstance(size, int) and source.stat().st_size != size:
            return f"cache artifact has the wrong size: {source}"
    return None


def slot_age(path: Path) -> int:
    metadata = slot_metadata(path)
    if metadata is not None and isinstance(metadata.get("created"), int):
        return metadata["created"]
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def prune_layer(cache_dir: Path, layer: str, keep: int) -> list[str]:
    root = layer_root(cache_dir, layer)
    if not root.is_dir():
        return []
    slots = []
    for path in root.iterdir():
        if path.name.startswith(".") or not path.is_dir() or path.is_symlink():
            continue
        slots.append((slot_age(path), path))
    slots.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    removed = []
    for _, path in slots[keep:]:
        shutil.rmtree(path, ignore_errors=True)
        removed.append(path.name)
    return removed


def prune_stage0(cache_dir: Path, keep: int) -> list[str]:
    root = cache_dir / "stage0"
    if not root.is_dir():
        return []
    targets = []
    for version in root.iterdir():
        if not version.is_dir() or version.is_symlink():
            continue
        for target in version.iterdir():
            if target.is_dir() and not target.is_symlink():
                targets.append((slot_age(target), target))
    targets.sort(key=lambda item: (item[0], item[1].as_posix()), reverse=True)
    removed = []
    for _, path in targets[keep:]:
        shutil.rmtree(path, ignore_errors=True)
        removed.append(path.relative_to(root).as_posix())
    for version in root.iterdir():
        if version.is_dir() and not any(version.iterdir()):
            version.rmdir()
    return removed


def directory_size(directory: Path) -> tuple[int, int]:
    if not directory.is_dir():
        return 0, 0
    size = 0
    files = 0
    pending = [str(directory)]
    while pending:
        current = pending.pop()
        try:
            entries = os.scandir(current)
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(entry.path)
                elif stat.S_ISREG(info.st_mode):
                    size += info.st_size
                    files += 1
                else:
                    files += 1
    return size, files

@dataclass
class CasInventory:
    path: Path
    entries: list["CasEntry"] = field(default_factory=list)
    stale_temps: list[Path] = field(default_factory=list)
    stale_locks: list[Path] = field(default_factory=list)
    active_leases: list[Path] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


@dataclass
class CasEntry:
    path: Path
    category: str
    logical_bytes: int
    physical_bytes: int
    dedup_key: tuple[int, int] | None
    last_access: float
    action_key: str | None
    payload_digests: set[str] = field(default_factory=set)
    pinned: bool = False
    pin_reason: str = ""


def _cas_category(relative: PurePosixPath) -> str:
    parts = relative.parts
    top = parts[0] if parts else ""
    stem = relative.stem
    if top == "cas" and stem.startswith("cgu-"):
        return "runtime_old_code"
    if top == "cas" and stem.startswith("kir-"):
        return "index_journal"
    if top == "cas" and (relative.name.endswith(".dwo") or relative.name.endswith(".digests")):
        return "prefetch_unpack"
    if top in {"ac", "early", "link-actions-v2", "macho-hotpatch-v1"} or parts[:2] in {
        ("frontend-v1", "entries"), ("frontend-v1", "kir"), ("frontend-v1", "bmeta"),
    }:
        return "index_journal"
    if top == "p":
        return "shared_persistent"
    if top in {"rt", "runtime"}:
        return "runtime_old_code"
    if top in {"toolchain", "toolchains", "toolchain-pin", "toolchain_pin"}:
        return "toolchain_pin"
    if top in {"scratch", "tmp"}:
        return "scratch"
    if top == "bridge-workers" or relative.name.endswith(".lock"):
        return "prefetch_unpack"
    return "shared_persistent"


def _cas_is_temp(relative: PurePosixPath) -> bool:
    name = relative.name
    if name.startswith(".keel-") or name.startswith(".tmp"):
        return True
    if name.endswith(".tmp") or name.endswith(".lock.tmp"):
        return True
    return False


def _cas_is_lock(relative: PurePosixPath) -> bool:
    if not relative.name.endswith(".lock"):
        return False
    parts = relative.parts
    if len(parts) == 3:
        key = parts[2].removesuffix(".lock")
        return key[:2] == parts[1] and bool(SHA256_RE.fullmatch(key))
    return len(parts) == 2 and parts[0] == "bridge-workers" and parts[1].endswith(".lock")


def _cas_action_key(relative: PurePosixPath) -> str | None:
    parts = relative.parts
    if len(parts) == 3 and parts[0] in {"ac", "link-actions-v2", "macho-hotpatch-v1"}:
        key = parts[2]
        if SHA256_RE.fullmatch(key):
            return key
    if len(parts) == 3 and parts[0] == "cas":
        name = parts[2]
        if name.startswith("kir-") and name.endswith(".cgu"):
            key = name[4:-4]
            if SHA256_RE.fullmatch(key):
                return key
    if len(parts) == 4 and parts[:2] == ("frontend-v1", "entries"):
        name = parts[3]
        stem = name.removesuffix(".json")
        return stem if SHA256_RE.fullmatch(stem) else None
    return None


def _cas_payload_digests(relative: PurePosixPath) -> set[str]:
    parts = relative.parts
    if len(parts) == 3 and parts[0] == "cas" and SHA256_RE.fullmatch(parts[2]):
        return {relative.name}
    if len(parts) == 3 and parts[0] == "cas":
        name = parts[2]
        key = ""
        if name.startswith("cgu-") and name.endswith(".o"):
            key = name[4:-2]
        elif name.endswith(".dwo"):
            base = name[:-4]
            if base.startswith("cgu-"):
                key = base[4:]
        if SHA256_RE.fullmatch(key):
            return {key}
    if len(parts) == 4 and parts[:2] == ("frontend-v1", "kir"):
        name = parts[3]
        digest = name.removesuffix(".kir")
        if SHA256_RE.fullmatch(digest):
            return {digest}
    if len(parts) == 4 and parts[:2] == ("frontend-v1", "bmeta"):
        digest = parts[3].removesuffix(".bmeta")
        if SHA256_RE.fullmatch(digest):
            return {digest}
    return set()


def _cas_lock_is_held(path: Path) -> bool:
    """Probe an advisory lock without changing its contents or ownership."""
    if not path.exists():
        return False
    try:
        with path.open("r+b") as stream:
            if fcntl is not None:
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                except OSError:
                    return True
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                return False
            if msvcrt is not None:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    return True
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                return False
    except OSError:
        return True
    return False


def _cas_lock_age(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _read_action_references(path: Path, action_key: str | None = None) -> set[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return set()
    if text.startswith("keel.cache.v2\t"):
        _, separator, text = text.partition("\n")
        if not separator:
            return set()
    if path.parent.parent.name == "macho-hotpatch-v1":
        try:
            record = json.loads(text)
        except ValueError:
            return set()
        digest = record.get("object") if isinstance(record, dict) else None
        return {digest} if isinstance(digest, str) and SHA256_RE.fullmatch(digest) else set()
    if action_key is not None and path.name.startswith("kir-") and path.name.endswith(".cgu"):
        lines = text.splitlines()
        if len(lines) < 2 or len(lines[0]) != 64:
            return set()
        return {row for row in lines[1:] if SHA256_RE.fullmatch(row)}
    return {match.group(0) for match in SHA256_RE.finditer(text)}


def _safe_stat(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def scan_cas(cas: Path) -> CasInventory:
    inventory = CasInventory(path=cas)
    if not cas.exists():
        return inventory
    if not cas.is_dir() or cas.is_symlink():
        inventory.skipped.append(f"not-a-directory:{cas}")
        return inventory

    now = time.time()
    for directory, dirs, names in os.walk(
        cas, onerror=lambda error: inventory.skipped.append(str(error))
    ):
        dirs[:] = sorted(
            name for name in dirs if not Path(directory, name).is_symlink()
        )
        for name in sorted(names):
            path = Path(directory) / name
            try:
                relative = PurePosixPath(path.relative_to(cas).as_posix())
            except ValueError:
                continue
            if relative.as_posix() in CAS_GC_CONTROL_FILES:
                continue
            if _cas_is_temp(relative):
                inventory.stale_temps.append(path)
                continue
            if _cas_is_lock(relative):
                if _cas_lock_is_held(path):
                    inventory.active_leases.append(path)
                    continue
                if now - _cas_lock_age(path) > DEFAULT_STALE_FILE_SECONDS:
                    inventory.stale_locks.append(path)
                continue
            if path.is_symlink() or not path.is_file():
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            inventory.entries.append(
                CasEntry(
                    path=path,
                    category=_cas_category(relative),
                    logical_bytes=info.st_size,
                    physical_bytes=info.st_size,
                    dedup_key=(info.st_dev, info.st_ino),
                    last_access=max(info.st_mtime, info.st_atime),
                    action_key=_cas_action_key(relative),
                    payload_digests=_cas_payload_digests(relative),
                )
            )
    return inventory


def _cas_references(inventory: CasInventory) -> tuple[dict[str, set[str]], dict[str, CasEntry]]:
    """Map action roots to blobs and blob digests to entries."""
    roots: dict[str, set[str]] = {}
    blobs: dict[str, CasEntry] = {}
    for entry in inventory.entries:
        if entry.action_key is not None:
            roots[entry.action_key] = _read_action_references(entry.path, entry.action_key)
        for digest in entry.payload_digests:
            blobs[digest] = entry
    return roots, blobs


def _cas_lease_owners(inventory: CasInventory) -> dict[str, str]:
    return {lock.stem: lock.as_posix() for lock in inventory.active_leases}


def _cas_leaf_owners(inventory: CasInventory) -> dict[str, set[str]]:
    roots = _cas_references(inventory)[0]
    owners: dict[str, set[str]] = {}
    for action_key, digests in roots.items():
        for digest in digests:
            owners.setdefault(digest, set()).add(action_key)
    return owners


def _cas_pin_entries(inventory: CasInventory) -> None:
    roots = _cas_references(inventory)[0]
    owners = _cas_leaf_owners(inventory)
    lease_owners = _cas_lease_owners(inventory)
    leased = set()
    for action_key in lease_owners:
        leased.update(roots.get(action_key, set()))
    for entry in inventory.entries:
        entry.pinned = False
        entry.pin_reason = ""
        if entry.action_key is not None:
            if entry.action_key in lease_owners:
                entry.pinned = True
                entry.pin_reason = "active_worktree_lease"
            continue
        if entry.category == "toolchain_pin":
            entry.pinned = True
            entry.pin_reason = "toolchain_release"
        elif entry.category == "prefetch_unpack":
            entry.pinned = True
            entry.pin_reason = "active_worktree_lease"
        elif entry.category == "scratch":
            continue
        if entry.payload_digests & leased:
            entry.pinned = True
            entry.pin_reason = "active_worktree_lease"


def _cas_action_reference_targets(
    roots: dict[str, set[str]], owners: dict[str, set[str]],
) -> dict[str, set[str]]:
    """Resolve each action's file references to owned blob digests."""
    return {
        action_key: {digest for digest in digests if digest in owners}
        for action_key, digests in roots.items()
    }


def _cas_action_candidates(
    inventory: CasInventory, owners: dict[str, set[str]],
) -> list[tuple[float, str, list[CasEntry]]]:
    lease_owners = _cas_lease_owners(inventory)
    roots = _cas_references(inventory)[0]
    references = _cas_action_reference_targets(roots, owners)
    by_action: dict[str, list[CasEntry]] = {}
    payloads_by_digest: dict[str, list[CasEntry]] = {}
    for entry in inventory.entries:
        if entry.action_key is not None:
            by_action.setdefault(entry.action_key, []).append(entry)
        for digest in entry.payload_digests:
            payloads_by_digest.setdefault(digest, []).append(entry)

    candidates = []
    for action_key, entries in by_action.items():
        if action_key in lease_owners:
            continue
        unit = list(entries)
        for digest in references.get(action_key, set()):
            owners_for_blob = owners.get(digest, set())
            if owners_for_blob == {action_key}:
                for payload in payloads_by_digest.get(digest, []):
                    if payload not in unit:
                        unit.append(payload)
        candidates.append((
            min(item.last_access for item in unit),
            action_key,
            unit,
        ))
    return sorted(candidates)


def _cas_entry_reachable(
    entry: CasEntry, owners: dict[str, set[str]], retained_actions: set[str],
) -> bool:
    return any(owners.get(digest, set()) & retained_actions for digest in entry.payload_digests)


def _cas_unreachable_payload(
    entry: CasEntry, owners: dict[str, set[str]], selected_actions: set[str],
) -> bool:
    if entry.action_key is not None or not entry.payload_digests:
        return False
    for digest in entry.payload_digests:
        actions = owners.get(digest, set())
        if actions - selected_actions:
            return False
    return True


def _cas_low_disk(path: Path) -> bool:
    try:
        free = shutil.disk_usage(path).free
    except OSError:
        return False
    return free < DEFAULT_CAS_MIN_FREE_MIB * 1024 * 1024


def cas_quota_report(inventory: CasInventory) -> dict:
    roots = _cas_references(inventory)[0]
    _cas_pin_entries(inventory)
    categories: dict[str, dict[str, int]] = {
        name: {
            "category": name, "logical_bytes": 0, "physical_bytes": 0, "files": 0,
        }
        for name in (
            "shared_persistent", "index_journal", "scratch", "prefetch_unpack",
            "runtime_old_code", "toolchain_pin",
        )
    }
    charged_groups: set[tuple[int, int]] = set()
    charged_categories: set[tuple[str, tuple[int, int]]] = set()
    logical_total = 0
    physical_total = 0
    pinned_total = 0
    scratch_total = 0
    toolchain_total = 0

    for entry in inventory.entries:
        logical_total += entry.logical_bytes
        row = categories.setdefault(
            entry.category,
            {"category": entry.category, "logical_bytes": 0, "physical_bytes": 0, "files": 0},
        )
        row["logical_bytes"] += entry.logical_bytes
        row["files"] += 1
        if entry.dedup_key is not None and entry.dedup_key in charged_groups:
            continue
        if entry.dedup_key is not None:
            charged_groups.add(entry.dedup_key)
        physical_total += entry.physical_bytes
        category_key = (entry.category, entry.dedup_key) if entry.dedup_key is not None else None
        if category_key not in charged_categories:
            row["physical_bytes"] += entry.physical_bytes
            if category_key is not None:
                charged_categories.add(category_key)
        if entry.pinned:
            pinned_total += entry.physical_bytes
        if entry.category == "scratch":
            scratch_total += entry.physical_bytes
        if entry.category == "toolchain_pin":
            toolchain_total += entry.physical_bytes

    return {
        "compiler_dev_cache_enabled": True,
        "logical_total_bytes": logical_total,
        "physical_dedup_bytes": physical_total,
        "unreclaimable_pinned_bytes": pinned_total,
        "scratch_peak_bytes": scratch_total,
        "toolchain_pinned_bytes": toolchain_total,
        "active_file_count": len(inventory.entries),
        "active_lease_count": len(inventory.active_leases),
        "stale_lock_count": len(inventory.stale_locks),
        "stale_temp_bytes": sum(_safe_stat(path) for path in inventory.stale_temps),
        "prefetch_halted": (
            physical_total >= DEFAULT_CAS_QUOTA_MIB * 1024 * 1024
            or _cas_low_disk(inventory.path)
        ),
        "categories": [categories[name] for name in sorted(categories)],
        "references": len(roots),
    }


def cas_gc_plan(inventory: CasInventory, max_mib: int) -> dict:
    report = cas_quota_report(inventory)
    budget = max_mib * 1024 * 1024
    owners = _cas_leaf_owners(inventory)
    selected: list[CasEntry] = []
    remaining = report["physical_dedup_bytes"]
    seen: set[tuple[int, int]] = set()

    selected_actions: set[str] = set()
    for _, action_key, unit in _cas_action_candidates(inventory, owners):
        if remaining <= budget:
            break
        selected_actions.add(action_key)
        for entry in unit:
            if entry.dedup_key is not None and entry.dedup_key in seen:
                continue
            if entry.dedup_key is not None:
                seen.add(entry.dedup_key)
            selected.append(entry)
            remaining -= entry.physical_bytes

    retained_actions = set(_cas_references(inventory)[0]) - selected_actions
    for entry in inventory.entries:
        if entry.pinned or entry.action_key is not None:
            continue
        if entry.category in {"prefetch_unpack", "scratch", "toolchain_pin"}:
            continue
        if _cas_entry_reachable(entry, owners, retained_actions):
            continue
        if not _cas_unreachable_payload(entry, owners, selected_actions):
            continue
        if entry.dedup_key is not None and entry.dedup_key in seen:
            continue
        if entry.dedup_key is not None:
            seen.add(entry.dedup_key)
        selected.append(entry)
        remaining -= entry.physical_bytes

    status = "ok"
    if remaining > budget:
        status = "budget_exceeded_pinned"
    return {
        "status": status,
        "budget_bytes": budget,
        "bytes_before": report["physical_dedup_bytes"],
        "bytes_after": remaining,
        "would_evict": len(selected),
        "would_evict_bytes": sum(entry.physical_bytes for entry in selected),
        "selected": selected,
        "stale_locks": list(inventory.stale_locks),
        "stale_temps": list(inventory.stale_temps),
        "recovered_lock_bytes": sum(_safe_stat(path) for path in inventory.stale_locks),
        "recovered_temp_bytes": sum(_safe_stat(path) for path in inventory.stale_temps),
        "active_lease_count": report["active_lease_count"],
        "quota": report,
        "reference_count": report["references"],
    }


def cas_gc_apply(plan: dict, *, dry_run: bool) -> dict:
    if dry_run:
        return {
            "status": "dry_run" if plan["status"] == "ok" else plan["status"],
            "budget_bytes": plan["budget_bytes"],
            "bytes_before": plan["bytes_before"],
            "bytes_after": plan["bytes_after"],
            "removed_files": 0,
            "removed_bytes": 0,
            "would_evict": plan["would_evict"],
            "would_evict_bytes": plan["would_evict_bytes"],
            "recovered_lock_bytes": 0,
            "recovered_temp_bytes": 0,
            "active_lease_count": plan["active_lease_count"],
            "quota": plan["quota"],
        }

    removed_files = 0
    removed_bytes = 0
    recovered_lock_bytes = 0
    recovered_temp_bytes = 0
    errors: list[str] = []
    for entry in plan["selected"]:
        try:
            entry.path.unlink()
            removed_files += 1
            removed_bytes += entry.physical_bytes
        except FileNotFoundError:
            continue
        except OSError as error:
            errors.append(f"{entry.path}: {error}")
    for path in plan["stale_temps"]:
        try:
            recovered_temp_bytes += _safe_stat(path)
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as error:
            errors.append(f"{path}: {error}")
    for path in plan["stale_locks"]:
        try:
            recovered_lock_bytes += _safe_stat(path)
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as error:
            errors.append(f"{path}: {error}")
    return {
        "status": plan["status"],
        "budget_bytes": plan["budget_bytes"],
        "bytes_before": plan["bytes_before"],
        "bytes_after": plan["bytes_before"] - removed_bytes,
        "removed_files": removed_files,
        "removed_bytes": removed_bytes,
        "would_evict": plan["would_evict"],
        "would_evict_bytes": plan["would_evict_bytes"],
        "recovered_lock_bytes": recovered_lock_bytes,
        "recovered_temp_bytes": recovered_temp_bytes,
        "active_lease_count": plan["active_lease_count"],
        "quota": plan["quota"],
        "errors": errors,
    }


def _try_cas_gc_lock(held: ExitStack, path: Path) -> bool:
    if path.is_symlink():
        raise DevCacheError(f"cache GC lock is a symlink: {path}")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0), 0o600)
    held.callback(os.close, fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise DevCacheError(f"cache GC lock is not a regular file: {path}")
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            # The compiler's LockFileEx range starts at byte zero, so this
            # exclusive byte-range lock conflicts with both modes it uses.
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError as error:
        if error.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
            return False
        raise
    return True


def run_cas_gc(cas: Path, max_mib: int, dry_run: bool) -> dict:
    with ExitStack() as held:
        if dry_run:
            inventory = scan_cas(cas)
        elif cas.is_dir() and not cas.is_symlink():
            # Match the compiler's lock order and hold both through deletion.
            for name in CAS_GC_LOCKS:
                if not _try_cas_gc_lock(held, cas / name):
                    return {"status": "busy", "lock": name}
            inventory = scan_cas(cas)
        else:
            inventory = CasInventory(path=cas)
        return cas_gc_apply(cas_gc_plan(inventory, max_mib), dry_run=dry_run)


def stage0_directory(cache_dir: Path, lock: dict, target: str) -> Path:
    return cache_dir / "stage0" / lock["stage0_version"] / target


def locate_kova(directory: Path) -> Path | None:
    candidates = []
    for root, _, names in os.walk(directory):
        for name in names:
            if name in {"kova", "kova.exe"}:
                candidates.append(Path(root) / name)
    if not candidates:
        return None
    candidates.sort(
        key=lambda path: (len(path.relative_to(directory).parts), path.as_posix())
    )
    return candidates[0]


def stage0_path(
    cache_dir: Path, lock: dict, target: str, *, use_override: bool = True,
) -> Path | None:
    override = os.environ.get("KOVA_STAGE0")
    if override and use_override:
        path = Path(override).expanduser()
        if not path.is_file():
            raise DevCacheError(f"KOVA_STAGE0 does not point to a file: {path}")
        return path.resolve()
    compiler = locate_kova(stage0_directory(cache_dir, lock, target))
    return compiler.resolve() if compiler is not None else None


def stage0_binaries(compiler: Path) -> tuple[Path, Path]:
    suffix = ".exe" if compiler.suffix == ".exe" else ""
    kova = compiler.with_name(f"kova{suffix}")
    if not kova.is_file():
        alias = compiler.with_name(f"kova-stage1{suffix}")
        kova = alias if alias.is_file() else compiler
    return compiler, kova


def expected_stage0(cache_dir: Path, lock: dict, target: str) -> Path:
    """Predict the public release layout without downloading anything."""
    directory = stage0_directory(cache_dir, lock, target)
    suffix = ".exe" if target == "windows-x86_64" else ""
    return directory / f"bin/kova{suffix}"


def download(url: str, destination: Path) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "file":
        source = Path(urllib.request.url2pathname(parsed.path))
        try:
            shutil.copyfile(source, destination)
        except OSError as error:
            raise DevCacheError(f"cannot read {source}: {error}") from error
        return
    if parsed.scheme not in {"http", "https"}:
        raise DevCacheError(f"unsupported stage0 URL scheme: {parsed.scheme or '(none)'}")
    request = urllib.request.Request(url, headers={"User-Agent": "kova-dev-cache/1"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response, \
                destination.open("wb") as output:
            shutil.copyfileobj(response, output)
    except (urllib.error.URLError, OSError) as error:
        raise DevCacheError(f"cannot download {url}: {error}") from error


def archive_name(url: str) -> str:
    name = Path(urllib.parse.unquote(urllib.parse.urlparse(url).path)).name
    if not name:
        raise DevCacheError(f"stage0 URL has no archive name: {url}")
    return name


def extract_stage0(archive: Path, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    try:
        if archive.suffix == ".zip":
            with zipfile.ZipFile(archive) as package:
                for member in package.infolist():
                    name = member.filename
                    if name.startswith(("/", "\\")) or ".." in PurePosixPath(name).parts:
                        raise DevCacheError(f"unsafe stage0 archive member: {name}")
                package.extractall(destination)
        else:
            with tarfile.open(archive, mode="r:*") as package:
                members = package.getmembers()
                roots = {
                    member.name.split("/", 1)[0]
                    for member in members
                    if member.name and not member.name.startswith("._")
                }
                if len(roots) != 1:
                    raise DevCacheError(
                        "stage0 archive must have exactly one top-level directory"
                    )
                for member in members:
                    if member.name.startswith("/") or ".." in PurePosixPath(member.name).parts:
                        raise DevCacheError(
                            f"unsafe stage0 archive member: {member.name}"
                        )
                    if member.issym() or member.islnk():
                        raise DevCacheError(
                            f"stage0 archive links are not supported: {member.name}"
                        )
                package.extractall(destination, filter="data")
    except (OSError, tarfile.TarError, zipfile.BadZipFile) as error:
        raise DevCacheError(f"cannot extract {archive}: {error}") from error
    children = [child for child in destination.iterdir() if child.is_dir()]
    files = [child for child in destination.iterdir() if not child.is_dir()]
    if len(children) == 1 and not files:
        return children[0]
    return destination


def remove_tree_or_link(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def ensure_stage0(
    cache_dir: Path,
    lock: dict,
    target: str,
    *,
    offline: bool = False,
    quiet: bool = False,
) -> Path:
    existing = stage0_path(cache_dir, lock, target)
    if existing is not None:
        return existing
    record = lock["artifacts"][target]
    expected = record["sha256"]
    if not SHA256_RE.fullmatch(expected):
        raise DevCacheError(f"bootstrap.lock has an invalid SHA-256 for {target}")
    if offline:
        raise DevCacheError(
            f"stage0 is not cached for {target}; "
            f"--offline forbids downloading {record['url']}"
        )
    directory = stage0_directory(cache_dir, lock, target)
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        dir=directory.parent, prefix=f".{target}.", ignore_cleanup_errors=(os.name == "nt")
    ) as temporary:
        work = Path(temporary)
        archive = work / archive_name(record["url"])
        download(record["url"], archive)
        actual = digest_file(archive)
        if actual != expected:
            raise DevCacheError(
                f"stage0 SHA-256 mismatch for {target}: "
                f"expected {expected}, got {actual}"
            )
        extracted = extract_stage0(archive, work / "extract")
        staging = work / "root"
        extracted.rename(staging)
        shutil.copyfile(archive, staging / archive.name)
        compiler = locate_kova(staging)
        if compiler is None:
            raise DevCacheError(
                f"stage0 archive for {target} contains no kova binary"
            )
        if os.name != "nt":
            compiler.chmod(compiler.stat().st_mode | 0o111)
            kova = compiler.with_name("kova")
            if kova.is_file():
                kova.chmod(kova.stat().st_mode | 0o111)
        if directory.exists() or directory.is_symlink():
            remove_tree_or_link(directory)
        staging.rename(directory)
    compiler = stage0_path(cache_dir, lock, target)
    if compiler is None:
        raise DevCacheError(f"cannot resolve stage0 kova for {target}")
    if not quiet:
        print(f"stage0: {compiler}", file=sys.stderr)
    return compiler


def compiler_launcher() -> str | None:
    for name in ("sccache", "ccache"):
        executable = shutil.which(name)
        if executable:
            return executable
    return None


def cmake_option_supported(root: Path, option: str) -> bool:
    helper = root / "cmake/kova_cache.cmake"
    if not helper.is_file():
        return False
    try:
        text = helper.read_text(encoding="utf-8")
    except OSError:
        return False
    return re.search(rf"set\(\s*{re.escape(option)}\b", text) is not None


def presets_document(root: Path) -> dict:
    path = root / "CMakePresets.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise DevCacheError(f"cannot read {path}: {error}") from error
    return document


def preset_records(root: Path) -> dict[str, dict]:
    document = presets_document(root)
    return {
        record.get("name"): record
        for record in document.get("configurePresets", [])
        if isinstance(record, dict) and record.get("name")
    }


def preset_chain(root: Path, preset: str) -> list[dict]:
    records = preset_records(root)
    if preset not in records:
        raise DevCacheError(f"unknown CMake configure preset: {preset}")
    chain = []
    pending = records[preset]
    while pending is not None:
        chain.append(pending)
        parents = pending.get("inherits")
        if not parents:
            pending = None
        elif isinstance(parents, str):
            pending = records.get(parents)
        else:
            pending = records.get(parents[0])
    return list(reversed(chain))


def build_directory(root: Path, preset: str) -> Path:
    directory = None
    for record in preset_chain(root, preset):
        if "binaryDir" in record:
            directory = record["binaryDir"]
    if not directory:
        return root / "build" / preset
    value = directory.replace("${sourceDir}", str(root)).replace("${presetName}", preset)
    path = Path(value)
    return path if path.is_absolute() else root / path


def export_environment(cache_dir: Path) -> dict[str, str]:
    environment = dict(os.environ)
    environment.setdefault("KEEL_GLOBAL_CACHE_DIR", str(global_cas_dir(cache_dir)))
    environment["KEEL_CGU_CACHE"] = "1"
    return environment


def run_command(
    command: list[str],
    root: Path,
    environment: dict[str, str],
    *,
    capture: bool = False,
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            command, cwd=root, env=environment, text=True,
            capture_output=capture, check=False,
        )
    except OSError as error:
        raise DevCacheError(f"cannot run {command[0]}: {error}") from error


def compiler_version(compiler: Path) -> tuple[bool, str]:
    if not compiler.is_file():
        return False, f"missing cached compiler: {compiler}"
    if os.name != "nt" and not os.access(compiler, os.X_OK):
        return False, f"cached compiler is not executable: {compiler}"
    try:
        result = subprocess.run(
            [str(compiler), "--version"], text=True, capture_output=True,
            timeout=20, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        return False, f"cached compiler failed --version: {detail}"
    return True, result.stdout.strip()


def compiler_slot_binary(slot: Path, target: str) -> Path:
    names = compiler_names(target)
    cached = slot / names["kova"]
    return cached if cached.is_file() else slot / names["stage1"]


def native_slot_bridge(slot: Path, target: str) -> Path | None:
    name = bridge_library_name(target)
    for candidate in slot.rglob(name):
        if candidate.is_file():
            return candidate
    return None


def receipt_matches(build_dir: Path, keys: dict) -> bool:
    path = build_dir / "bootstrap-receipt.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return (
        document.get("compiler_cache_key") == keys["compiler_cache_key"]
        and document.get("runtime_cache_key") == keys["runtime_cache_key"]
    )


def write_receipt(root: Path, build_dir: Path, keys: dict | None = None) -> None:
    """Write a receipt, reusing keys already computed for the current tree."""
    path = build_dir / "bootstrap-receipt.json"
    if keys is None:
        bootstrap_lock.write_receipt(root, path)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "schema_version": 1,
        "compiler_cache_key": keys["compiler_cache_key"],
        "runtime_cache_key": keys["runtime_cache_key"],
    }
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_bytes(canonical_json(document))
    temporary.replace(path)


def compiler_cache_entries(build_dir: Path) -> list[tuple[Path, str]]:
    entries = []
    for relative in compiler_names().values():
        source = build_dir / relative
        if source.is_file() or source.is_symlink():
            entries.append((source, relative))
    return entries


def has_compiler_outputs(build_dir: Path) -> bool:
    names = compiler_names()
    return all((build_dir / names[key]).is_file() for key in ("kova", "stage1", "rsp"))


def runtime_cache_entries(build_dir: Path, target: str) -> list[tuple[Path, str]]:
    entries = []
    suffix = library_suffix(target)
    for source in sorted(build_dir.iterdir(), key=lambda item: item.name):
        if not source.is_file():
            continue
        name = source.name
        if suffix == ".a" and name.endswith(".a") and (
            name.startswith("libkeel_rt") or name == "libkeel_crypto_rt.a"
        ):
            entries.append((source, name))
        elif suffix == ".lib" and name.endswith(".lib") and (
            name.startswith("keel_rt") or name == "keel_crypto_rt.lib"
        ):
            entries.append((source, name))
    if suffix == ".lib":
        # Wasm packs stay in llvm-ar's .a format on every host.
        for source in sorted(build_dir.iterdir(), key=lambda item: item.name):
            if source.is_file() and source.name.endswith(".a") and (
                source.name.startswith("libkeel_rt")
            ):
                entries.append((source, source.name))
    for unit in ("keel_rt_arch.o", "keel_rt_atomic.o"):
        source = build_dir / unit
        if source.is_file():
            entries.append((source, unit))
    return entries


def has_runtime_outputs(build_dir: Path, target: str) -> bool:
    units = (
        "keel_rt", "keel_rt_sys", "keel_rt_compact", "keel_crypto_rt",
        "keel_rt_obs_stub",
    )
    return all((build_dir / runtime_names(unit, target)).is_file() for unit in units)


def populate_compiler(
    build_dir: Path, cache_dir: Path, key: str, preset: str,
) -> bool:
    if not has_compiler_outputs(build_dir):
        return False
    publish_slot(
        cache_dir, "compiler", key, compiler_cache_entries(build_dir), preset=preset
    )
    return True


def populate_runtime(
    build_dir: Path, cache_dir: Path, key: str, target: str, preset: str,
) -> bool:
    if not has_runtime_outputs(build_dir, target):
        return False
    publish_slot(
        cache_dir, "runtime", key, runtime_cache_entries(build_dir, target),
        preset=preset,
    )
    return True


def populate_native_sdk(
    root: Path,
    build_dir: Path,
    cache_dir: Path,
    key: str,
    target: str,
    abi_version: int,
    preset: str,
) -> tuple[bool, str | None]:
    try:
        with tempfile.TemporaryDirectory(
            dir=cache_dir, prefix=".native-sdk.", ignore_cleanup_errors=(os.name == "nt")
        ) as temporary:
            work = Path(temporary)
            archive = work / "native-sdk.tar.gz"
            manifest = native_sdk_pack.pack(
                root=root,
                build_dir=build_dir,
                target=target,
                abi_version=abi_version,
                out=archive,
            )
            package = native_sdk_pack.extract_directory(archive, work / "extract")
            entries = []
            for source in sorted(package.rglob("*"), key=lambda item: item.as_posix()):
                if source.is_dir() and not source.is_symlink():
                    continue
                entries.append((source, source.relative_to(package).as_posix()))
            publish_slot(
                cache_dir, "native_sdk", key, entries,
                extra={"target": manifest["target"], "abi_version": manifest["abi_version"]},
                preset=preset,
            )
        return True, None
    except native_sdk_pack.PackError as error:
        return False, str(error)


def build_plan(
    root: Path,
    preset: str,
    target: str,
    *,
    stage0: Path | None,
    compiler_slot: Path | None,
    runtime_slot: Path | None,
    native_slot: Path | None,
    cold_seed: bool,
    no_ccache: bool,
    extra: list[str],
) -> tuple[list[str], list[str]]:
    options: list[str] = []
    if cold_seed:
        options.extend([
            "-DKOVA_BOOTSTRAP=",
            "-DKEEL_BOOTSTRAP_FROM_SEED=ON",
            "-DKOVA_PREBUILT_COMPILER=",
            "-DKEEL_PREBUILT_LLVM_BRIDGE=",
        ])
        if cmake_option_supported(root, "KEEL_PREBUILT_STAGE1_COMPILER"):
            options.append("-DKEEL_PREBUILT_STAGE1_COMPILER=")
        if cmake_option_supported(root, "KEEL_PREBUILT_RUNTIME_DIR"):
            options.append("-DKEEL_PREBUILT_RUNTIME_DIR=")
    else:
        supports_stage1 = cmake_option_supported(root, "KEEL_PREBUILT_STAGE1_COMPILER")
        if compiler_slot is not None:
            names = compiler_names(target)
            cached = compiler_slot_binary(compiler_slot, target)
            staged = compiler_slot / names["stage1"]
            if supports_stage1 and (cached.is_file() or staged.is_file()):
                options.extend([
                    f"-DKEEL_PREBUILT_STAGE1_COMPILER={cached if cached.is_file() else staged}",
                    "-DKOVA_PREBUILT_COMPILER=",
                ])
            elif cached.is_file() or staged.is_file():
                options.append(
                    f"-DKOVA_PREBUILT_COMPILER={cached if cached.is_file() else staged}"
                )
            elif stage0 is not None:
                options.append(f"-DKOVA_PREBUILT_COMPILER={stage0}")
        elif stage0 is not None:
            options.append(f"-DKOVA_PREBUILT_COMPILER={stage0}")
            if supports_stage1:
                options.append("-DKEEL_PREBUILT_STAGE1_COMPILER=")
        if native_slot is not None:
            bridge = native_slot_bridge(native_slot, target)
            if bridge is not None:
                options.append(f"-DKEEL_PREBUILT_LLVM_BRIDGE={bridge}")
        else:
            options.append("-DKEEL_PREBUILT_LLVM_BRIDGE=")
        if cmake_option_supported(root, "KEEL_PREBUILT_RUNTIME_DIR"):
            if runtime_slot is not None:
                options.append(f"-DKEEL_PREBUILT_RUNTIME_DIR={runtime_slot}")
            else:
                options.append("-DKEEL_PREBUILT_RUNTIME_DIR=")
    if no_ccache:
        options.extend([
            "-DCMAKE_C_COMPILER_LAUNCHER=",
            "-DCMAKE_CXX_COMPILER_LAUNCHER=",
        ])
    else:
        launcher = compiler_launcher()
        if launcher:
            options.extend([
                f"-DCMAKE_C_COMPILER_LAUNCHER={launcher}",
                f"-DCMAKE_CXX_COMPILER_LAUNCHER={launcher}",
            ])
    options.extend(extra)
    configure = [
        "cmake", "--preset", preset, "-B", str(build_directory(root, preset)), *options,
    ]
    build = ["cmake", "--build", str(build_directory(root, preset)), "--preset", preset]
    return configure, build


def layer_states(
    cache_dir: Path, lock: dict, target: str, keys: dict, bridge_key: str,
    preset: str,
) -> dict[str, str]:
    return {
        "stage0": (
            "HIT" if stage0_path(cache_dir, lock, target) is not None else "MISS"
        ),
        "native_sdk": (
            "HIT"
            if find_slot(cache_dir, "native_sdk", bridge_key, target, preset) is not None
            else "MISS"
        ),
        "compiler": (
            "HIT"
            if find_slot(
                cache_dir, "compiler", keys["compiler_cache_key"], target, preset
            ) is not None
            else "MISS"
        ),
        "runtime": (
            "HIT"
            if find_slot(
                cache_dir, "runtime", keys["runtime_cache_key"], target, preset
            ) is not None
            else "MISS"
        ),
    }


def build_step(
    root: Path,
    cache_dir: Path,
    preset: str,
    *,
    offline: bool = False,
    no_cache: bool = False,
    cold_seed: bool = False,
    no_ccache: bool = False,
    configure: bool = False,
    force: bool = False,
    ensure_ctest: bool = False,
    dry_run: bool = False,
    json_output: bool = False,
    extra: list[str] | None = None,
) -> dict:
    started = time.monotonic()
    lock = load_lock(root)
    target = host_target()
    keys = cache_keys(root)
    bridge_key = native_bridge_key(root, lock)
    build_dir = build_directory(root, preset)
    environment = export_environment(cache_dir)
    states = layer_states(cache_dir, lock, target, keys, bridge_key, preset)
    summary = {
        "schema_version": SCHEMA_VERSION,
        "preset": preset,
        "build_dir": str(build_dir),
        "cache_dir": str(cache_dir),
        "global_cache_dir": environment["KEEL_GLOBAL_CACHE_DIR"],
        "compiler_cache_key": keys["compiler_cache_key"],
        "runtime_cache_key": keys["runtime_cache_key"],
        "native_bridge_key": bridge_key,
        "layers": states,
        "restored": False,
        "cmake": False,
        "dry_run": dry_run,
        "stage0": None,
    }
    if cold_seed:
        states = {name: "MISS" for name in states}
        summary["layers"] = states

    compiler_slot = None if cold_seed or no_cache else find_slot(
        cache_dir, "compiler", keys["compiler_cache_key"], target, preset
    )
    runtime_slot = None if cold_seed or no_cache else find_slot(
        cache_dir, "runtime", keys["runtime_cache_key"], target, preset
    )
    native_slot = None if cold_seed or no_cache else find_slot(
        cache_dir, "native_sdk", bridge_key, target, preset
    )

    if compiler_slot is not None and runtime_slot is not None and not configure and not force:
        try:
            issues = {"compiler": slot_integrity(compiler_slot),
                      "runtime": slot_integrity(runtime_slot)}
        except OSError as error:
            issues = {"compiler": str(error), "runtime": str(error)}
        if issues["compiler"] is not None or issues["runtime"] is not None:
            summary["repair"] = "; ".join(
                value for value in issues.values() if value
            )
            if issues["compiler"] is not None:
                shutil.rmtree(compiler_slot, ignore_errors=True)
                compiler_slot = None
                states["compiler"] = "MISS"
            if issues["runtime"] is not None:
                shutil.rmtree(runtime_slot, ignore_errors=True)
                runtime_slot = None
                states["runtime"] = "MISS"
            summary["layers"] = states
        if compiler_slot is not None and runtime_slot is not None:
            try:
                restore_slot(compiler_slot, build_dir)
                restore_slot(runtime_slot, build_dir)
                write_receipt(root, build_dir, keys)
                ok, detail = compiler_version(compiler_slot_binary(compiler_slot, target))
            except (DevCacheError, OSError) as error:
                ok, detail = False, str(error)
            if ok:
                summary["restored"] = True
                summary["version"] = detail
                if not ensure_ctest or (build_dir / "CTestTestfile.cmake").is_file():
                    if not dry_run:
                        summary["wall_ms"] = round((time.monotonic() - started) * 1000, 1)
                        summary["fast"] = True
                        return attach_cas(summary, cache_dir, write_stats=False)
                    summary["fast"] = True
                else:
                    summary["deferred_ctest"] = True
            else:
                summary["repair"] = detail
                shutil.rmtree(compiler_slot, ignore_errors=True)
                compiler_slot = runtime_slot = None
                states["compiler"] = "MISS"
                states["runtime"] = "MISS"
                summary["layers"] = states

    if dry_run:
        stage0 = stage0_path(cache_dir, lock, target)
        if stage0 is None and not cold_seed:
            stage0 = expected_stage0(cache_dir, lock, target)
        summary["stage0"] = str(stage0) if stage0 is not None else None
        planned, _ = build_plan(
            root, preset, target,
            stage0=stage0, compiler_slot=compiler_slot, runtime_slot=runtime_slot,
            native_slot=native_slot, cold_seed=cold_seed, no_ccache=no_ccache,
            extra=extra or [],
        )
        summary["command"] = planned
        summary["wall_ms"] = round((time.monotonic() - started) * 1000, 1)
        return attach_cas(summary, cache_dir, write_stats=False)

    stage0 = None
    if not cold_seed and compiler_slot is None:
        stage0 = ensure_stage0(cache_dir, lock, target, offline=offline)
        states["stage0"] = "HIT"
    summary["layers"] = states

    planned, build_command = build_plan(
        root, preset, target,
        stage0=stage0, compiler_slot=compiler_slot, runtime_slot=runtime_slot,
        native_slot=native_slot, cold_seed=cold_seed, no_ccache=no_ccache,
        extra=extra or [],
    )
    summary["command"] = planned
    result = run_command(planned, root, environment, capture=json_output)
    summary["cmake"] = True
    if result.returncode != 0:
        detail = f"{result.stdout}{result.stderr}" if json_output else ""
        raise DevCacheError(f"cmake configure failed ({result.returncode})\n{detail}".rstrip())
    result = run_command(build_command, root, environment, capture=json_output)
    summary.pop("deferred_ctest", None)
    if result.returncode != 0:
        detail = f"{result.stdout}{result.stderr}" if json_output else ""
        raise DevCacheError(f"cmake build failed ({result.returncode})\n{detail}".rstrip())

    populated: dict[str, bool] = {}
    if not no_cache:
        if states["compiler"] == "MISS":
            try:
                populated["compiler"] = populate_compiler(
                    build_dir, cache_dir, keys["compiler_cache_key"], preset
                )
            except (DevCacheError, OSError) as error:
                summary.setdefault("warnings", []).append(
                    f"compiler cache not published: {error}"
                )
        if states["runtime"] == "MISS":
            try:
                populated["runtime"] = populate_runtime(
                    build_dir, cache_dir, keys["runtime_cache_key"], target, preset
                )
            except (DevCacheError, OSError) as error:
                summary.setdefault("warnings", []).append(
                    f"runtime cache not published: {error}"
                )
        if states["native_sdk"] == "MISS":
            try:
                ok, warning = populate_native_sdk(
                    root, build_dir, cache_dir, bridge_key, target,
                    lock["native_abi_version"], preset,
                )
            except (DevCacheError, OSError) as error:
                ok, warning = False, str(error)
            if ok:
                populated["native_sdk"] = True
            elif warning:
                summary.setdefault("warnings", []).append(warning)
        write_receipt(root, build_dir, keys)
        for layer in ("compiler", "runtime", "native_sdk"):
            prune_layer(cache_dir, layer, KEEP_SLOTS)
    summary["populated"] = populated
    summary["stage0"] = str(stage0) if stage0 is not None else None
    summary["wall_ms"] = round((time.monotonic() - started) * 1000, 1)
    return attach_cas(summary, cache_dir, refresh=True)


def render_build_summary(summary: dict) -> str:
    layers = summary.get("layers", {})
    parts = [
        f"{name}={layers.get(name, 'MISS')}"
        for name in ("stage0", "native_sdk", "compiler", "runtime")
    ]
    cas = summary.get("cas", {})
    parts.append(
        f"cas={cas.get('files', 0)}f/{cas.get('bytes', 0)}b"
    )
    parts.append(f"wall={summary.get('wall_ms', 0)}ms")
    return " ".join(parts)


def attach_cas(
    summary: dict, cache_dir: Path, *, refresh: bool = False,
    write_stats: bool = True,
) -> dict:
    cas = global_cas_dir(cache_dir)
    stats_path = cache_dir / CAS_STATS
    size = files = None
    if not refresh:
        try:
            document = json.loads(stats_path.read_text(encoding="utf-8"))
            if document.get("path") == str(cas):
                size = int(document["bytes"])
                files = int(document["files"])
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            size = files = None
    if size is None or files is None:
        size, files = directory_size(cas)
        if write_stats and cache_dir.is_dir():
            try:
                stats_path.write_bytes(canonical_json({
                    "path": str(cas), "bytes": size, "files": files,
                }))
            except OSError:
                pass
    summary["cas"] = {"path": str(cas), "bytes": size, "files": files}
    return summary


def status_report(root: Path, cache_dir: Path, preset: str | None) -> dict:
    lock = load_lock(root)
    target = host_target()
    keys = cache_keys(root)
    bridge_key = native_bridge_key(root, lock)
    selected = preset or host_preset()
    build_dir = build_directory(root, selected)
    stage0 = stage0_path(cache_dir, lock, target, use_override=False)
    native = find_slot(cache_dir, "native_sdk", bridge_key, target, selected)
    compiler = find_slot(cache_dir, "compiler", keys["compiler_cache_key"], target, selected)
    runtime = find_slot(cache_dir, "runtime", keys["runtime_cache_key"], target, selected)
    cas = global_cas_dir(cache_dir)
    cas_size, cas_files = directory_size(cas)
    quota = cas_quota_report(scan_cas(cas))

    def layer(identifier: str, key: str, path: Path | None) -> dict:
        state = "HIT" if path is not None else "MISS"
        return {
            "layer": identifier,
            "key": key,
            "state": state,
            "status": state,
            "path": str(path) if path is not None else None,
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "root": str(root),
        "preset": selected,
        "build_dir": str(build_dir),
        "cache_dir": str(cache_dir),
        "compiler_cache_key": keys["compiler_cache_key"],
        "runtime_cache_key": keys["runtime_cache_key"],
        "native_bridge_key": bridge_key,
        "revision": keys.get("revision"),
        "keys": {
            "compiler_cache_key": keys["compiler_cache_key"],
            "runtime_cache_key": keys["runtime_cache_key"],
            "native_bridge_key": bridge_key,
        },
        "stage0": {
            "layer": "stage0",
            "target": target,
            "version": lock["stage0_version"],
            "state": "HIT" if stage0 is not None else "MISS",
            "status": "HIT" if stage0 is not None else "MISS",
            "path": str(stage0) if stage0 is not None else None,
        },
        "native_sdk": layer("native_sdk", bridge_key, native),
        "compiler": layer("compiler", keys["compiler_cache_key"], compiler),
        "runtime": layer("runtime", keys["runtime_cache_key"], runtime),
        "global_cas": {
            "field": "global_cas",
            "path": str(cas),
            "state": "HIT" if cas_files else "MISS",
            "status": "HIT" if cas_files else "MISS",
            "bytes": cas_size,
            "files": cas_files,
            "quota": quota,
            "active_lease_count": quota["active_lease_count"],
        },
        "receipt": {
            "path": str(build_dir / "bootstrap-receipt.json"),
            "matches": receipt_matches(build_dir, keys),
        },
    }


def render_status(document: dict) -> str:
    lines = [
        f"preset {document['preset']} ({document['build_dir']})",
        f"cache  {document['cache_dir']}",
    ]
    for name in ("stage0", "native_sdk", "compiler", "runtime"):
        record = document[name]
        detail = record.get("path") or record.get("key", "")
        lines.append(f"{record['state']:4} {name:10} {detail}")
    cas = document["global_cas"]
    lines.append(
        f"CAS  {cas['bytes']} bytes in {cas['files']} files ({cas['path']})"
    )
    quota = cas.get("quota", {})
    if quota:
        lines.append(
            f"leases {quota.get('active_lease_count', 0)} active; "
            f"pinned {quota.get('unreclaimable_pinned_bytes', 0)} bytes"
        )
        for row in quota.get("categories", []):
            lines.append(
                f"  {row['category']:20} {row['physical_bytes']} bytes / {row['files']} files"
            )
    return "\n".join(lines)


def run_ctest(
    root: Path,
    preset: str,
    parallel: int,
    timeout: int,
    environment: dict[str, str],
) -> subprocess.CompletedProcess:
    return run_command(
        ["ctest", "--preset", preset, "--parallel", str(parallel),
         "--timeout", str(timeout), "--output-on-failure"],
        root, environment,
    )


def run_kova_suites(
    root: Path,
    build_dir: Path,
    parallel: int,
    filter_glob: str | None,
    environment: dict[str, str],
) -> subprocess.CompletedProcess:
    suffix = executable_suffix()
    compiler = build_dir / f"kova{suffix}"
    command = [
        sys.executable, str(root / "scripts/discover_kova_tests.py"),
        "--compiler", str(compiler), "--parallel", str(parallel),
    ]
    if filter_glob:
        command.extend(["--filter", filter_glob])
    return run_command(command, root, environment)


def test_step(
    root: Path,
    cache_dir: Path,
    preset: str,
    *,
    parallel: int,
    timeout: int,
    suite: str,
    filter_glob: str | None,
    no_build: bool,
) -> dict:
    environment = export_environment(cache_dir)
    environment["CTEST_PARALLEL_LEVEL"] = str(parallel)
    build = None
    if not no_build:
        build = build_step(
            root, cache_dir, preset,
            ensure_ctest=suite in {"ctest", "all"},
        )
    results = {}
    if suite in {"ctest", "all"}:
        results["ctest"] = run_ctest(root, preset, parallel, timeout, environment)
    if suite in {"kova", "all"}:
        results["kova"] = run_kova_suites(
            root, build_directory(root, preset), parallel, filter_glob, environment
        )
    failures = {
        name: result.returncode
        for name, result in results.items()
        if result.returncode != 0
    }
    return {"build": build, "failures": failures}


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def nonnegative_mib(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if number < 0:
        raise argparse.ArgumentTypeError("must be at least 0 MiB")
    return number


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument(
        "--root", type=Path, default=None,
        help="repository root (default: the directory containing this script)",
    )
    commands = root.add_subparsers(dest="command", required=True)

    status = commands.add_parser("status", help="report local cache HIT/MISS state")
    status.add_argument("--preset")
    status.add_argument("--cache-dir", type=Path)
    status.add_argument("--json", action="store_true")

    cache_gc = commands.add_parser("cache-gc", help="evict old CAS entries down to a sliding budget")
    cache_gc.add_argument("--cache-dir", type=Path)
    cache_gc.add_argument("--max-mib", type=nonnegative_mib, default=DEFAULT_CAS_QUOTA_MIB)
    cache_gc.add_argument("--dry-run", action="store_true")
    cache_gc.add_argument("--json", action="store_true")

    stage0 = commands.add_parser("ensure-stage0", help="verify or download Stage-0")
    stage0.add_argument("--cache-dir", type=Path)
    stage0.add_argument("--offline", action="store_true")

    build = commands.add_parser("build", help="build through the local caches")
    build.add_argument("--preset")
    build.add_argument("--cache-dir", type=Path)
    build.add_argument("--no-cache", action="store_true")
    build.add_argument("--cold-seed", action="store_true")
    build.add_argument("--offline", action="store_true")
    build.add_argument("--no-ccache", action="store_true")
    build.add_argument("--configure", action="store_true")
    build.add_argument("--force", action="store_true",
                       help="run CMake even when both caches hit")
    build.add_argument("--ensure-ctest", action="store_true")
    build.add_argument("--dry-run", action="store_true")
    build.add_argument("--json", action="store_true")
    build.add_argument("extra", nargs=argparse.REMAINDER)

    test = commands.add_parser("test", help="build and run CTest and Kova suites")
    test.add_argument("--preset")
    test.add_argument("--cache-dir", type=Path)
    test.add_argument("--parallel", type=positive_int, default=max(1, os.cpu_count() or 1))
    test.add_argument("--timeout", type=positive_int, default=300)
    test.add_argument("--suite", choices=("all", "ctest", "kova"), default="all")
    test.add_argument("--filter", dest="filter_glob")
    test.add_argument("--no-build", action="store_true")

    clean = commands.add_parser("clean", help="prune stale cache slots")
    clean.add_argument("--cache-dir", type=Path)
    clean.add_argument("--all", action="store_true")
    clean.add_argument("--keep", type=positive_int, default=KEEP_SLOTS)
    return root


def main(argv: list[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    root = Path(
        arguments.root or os.environ.get("KOVA_DEV_ROOT") or ROOT
    ).expanduser().resolve()
    cache_dir = (arguments.cache_dir or default_cache_dir()).expanduser().resolve()
    try:
        if arguments.command == "status":
            document = status_report(root, cache_dir, arguments.preset)
            if arguments.json:
                print(canonical_json(document).decode(), end="")
            else:
                print(render_status(document))
            return 0
        if arguments.command == "cache-gc":
            cas = global_cas_dir(cache_dir)
            result = run_cas_gc(cas, arguments.max_mib, arguments.dry_run)
            if arguments.json:
                print(json.dumps(result, sort_keys=True, indent=2))
            elif result["status"] == "busy":
                print(f"CAS busy, could not acquire {result['lock']}")
            else:
                print(
                    f"CAS {result['status']}: "
                    f"{result['bytes_before']} -> {result['bytes_after']} bytes "
                    f"(budget {result['budget_bytes']}, "
                    f"removed {result['removed_files']} files, "
                    f"active leases {result['active_lease_count']})"
                )
            if result["status"] == "busy":
                return 75
            return 0 if not result.get("errors") else 1
        if arguments.command == "ensure-stage0":
            lock = load_lock(root)
            compiler = ensure_stage0(
                cache_dir, lock, host_target(), offline=arguments.offline
            )
            compiler, kova = stage0_binaries(compiler)
            print(f"compiler={compiler}")
            print(f"kova={kova}")
            return 0
        if arguments.command == "build":
            extra = list(arguments.extra or [])
            if extra[:1] == ["--"]:
                extra = extra[1:]
            preset = arguments.preset or host_preset()
            summary = build_step(
                root, cache_dir, preset,
                offline=arguments.offline,
                no_cache=arguments.no_cache,
                cold_seed=arguments.cold_seed,
                no_ccache=arguments.no_ccache,
                configure=arguments.configure,
                force=arguments.force,
                ensure_ctest=arguments.ensure_ctest,
                dry_run=arguments.dry_run,
                json_output=arguments.json,
                extra=extra,
            )
            if arguments.json:
                print(json.dumps(summary, sort_keys=True, indent=2))
            else:
                print(render_build_summary(summary))
            return 0
        if arguments.command == "test":
            preset = arguments.preset or host_preset()
            result = test_step(
                root, cache_dir, preset,
                parallel=arguments.parallel,
                timeout=arguments.timeout,
                suite=arguments.suite,
                filter_glob=arguments.filter_glob,
                no_build=arguments.no_build,
            )
            for name, code in result["failures"].items():
                print(f"{name} failed with exit code {code}", file=sys.stderr)
            return 1 if result["failures"] else 0
        if arguments.command == "clean":
            if arguments.all:
                if cache_dir in {Path("/"), Path.home()}:
                    raise DevCacheError(f"refusing to remove {cache_dir}")
                shutil.rmtree(cache_dir, ignore_errors=True)
                print(f"removed {cache_dir}")
                return 0
            removed = {}
            for layer in ("compiler", "runtime", "native_sdk"):
                entries = prune_layer(cache_dir, layer, arguments.keep)
                if entries:
                    removed[layer] = entries
            entries = prune_stage0(cache_dir, arguments.keep)
            if entries:
                removed["stage0"] = entries
            print(json.dumps(removed, sort_keys=True, indent=2) if removed
                  else "clean: nothing to prune")
            return 0
        return 2
    except (
        DevCacheError,
        bootstrap_lock.BootstrapError,
        native_sdk_pack.PackError,
        OSError,
    ) as error:
        print(f"kova_dev: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
