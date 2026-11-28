"""Pinned-WIT manifest construction and verification."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import __version__
from .model import InterfaceId, PackageId, WorldId
from .registry import Registry


UPSTREAM = {
    "wasi:io@0.2.0": "https://github.com/WebAssembly/wasi-io/tree/v0.2.0",
    "wasi:clocks@0.2.0": "https://github.com/WebAssembly/wasi-clocks/tree/v0.2.0",
    "wasi:cli@0.2.0": "https://github.com/WebAssembly/wasi-cli/tree/v0.2.0",
    "wasi:filesystem@0.2.0": "https://github.com/WebAssembly/wasi-filesystem/tree/v0.2.0",
    "wasi:http@0.2.0": "https://github.com/WebAssembly/wasi-http/tree/v0.2.0",
    "wasi:random@0.2.0": "https://github.com/WebAssembly/wasi-random/tree/v0.2.0",
    "keel:wit-bindgen-fixtures@0.1.0": "local DWU 158 lifecycle fixture",
}

COVERAGE = {
    "wasi:io": ("error", "poll", "streams"),
    "wasi:clocks": ("monotonic-clock", "wall-clock"),
    "wasi:cli": (
        "environment",
        "exit",
        "run",
        "stderr",
        "stdin",
        "stdout",
        "terminal-input",
        "terminal-output",
        "terminal-stderr",
        "terminal-stdin",
        "terminal-stdout",
    ),
    "wasi:filesystem": ("preopens", "types"),
    "wasi:http": (
        "incoming-handler",
        "outgoing-handler",
        "types",
    ),
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _world_members(
    registry: Registry,
    world_id: WorldId,
) -> tuple[list[str], list[str]]:
    world = registry.resolve_world(world_id)
    imports: list[str] = []
    exports: list[str] = []
    for items, target in (
        (world.imports, imports),
        (world.exports, exports),
    ):
        for item in items:
            if item.interface is not None:
                target.append(str(item.interface))
            else:
                target.append(f"function:{item.name}")
    return sorted(imports), sorted(exports)


def _component_members(items: list[str]) -> list[str]:
    values = []
    for item in items:
        if item.startswith("function:"):
            values.append(item)
        else:
            values.append(InterfaceId.parse(item).component_id)
    return sorted(values)


def build_manifest(registry: Registry, wit_root: Path) -> dict[str, object]:
    wit_root = wit_root.resolve()
    package_files = registry.package_files()
    interface_ids: dict[PackageId, list[str]] = {}
    world_ids: dict[PackageId, list[str]] = {}
    for interface_id in registry.interfaces:
        interface_ids.setdefault(interface_id.package, []).append(str(interface_id))
    for world_id in registry.worlds:
        world_ids.setdefault(world_id.package, []).append(str(world_id))

    packages = []
    for package_id in sorted(package_files, key=str):
        files = []
        for relative in sorted(package_files[package_id]):
            data = (wit_root / relative).read_bytes()
            files.append({"path": relative, "sha256": _sha256(data)})
        packages.append(
            {
                "id": str(package_id),
                "upstream": UPSTREAM.get(str(package_id), "local"),
                "interfaces": sorted(interface_ids.get(package_id, [])),
                "worlds": sorted(world_ids.get(package_id, [])),
                "files": files,
            }
        )

    worlds = []
    for world_id in sorted(registry.worlds, key=str):
        path = registry.worlds[world_id].location.file
        imports, exports = _world_members(registry, world_id)
        worlds.append(
            {
                "id": str(world_id),
                "component_id": world_id.component_id,
                "package": str(world_id.package),
                "name": world_id.name,
                "path": path,
                "sha256": _sha256((wit_root / path).read_bytes()),
                "imports": imports,
                "exports": exports,
                "component_imports": _component_members(imports),
                "component_exports": _component_members(exports),
            }
        )

    return {
        "schema_version": 1,
        "format": "keel-wit-pins",
        "generator": {
            "name": "keel-wit-bindgen",
            "version": __version__,
        },
        "packages": packages,
        "worlds": worlds,
        "coverage": {
            package: list(values) for package, values in sorted(COVERAGE.items())
        },
    }


def manifest_bytes(document: dict[str, object]) -> bytes:
    return (
        json.dumps(
            document,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")


def load_manifest(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot load WIT pin manifest: {error}") from error
    if not isinstance(value, dict):
        raise ValueError("WIT pin manifest must be a JSON object")
    return value


def validate_manifest(registry: Registry, wit_root: Path, document: dict[str, object]) -> list[str]:
    problems: list[str] = []
    if document.get("schema_version") != 1:
        problems.append("manifest schema_version must be 1")
    if document.get("format") != "keel-wit-pins":
        problems.append("manifest format must be keel-wit-pins")
    expected = build_manifest(registry, wit_root)
    if document.get("coverage") != expected["coverage"]:
        problems.append("manifest coverage does not match the pinned contract set")
    expected_worlds = {
        item["id"]: item for item in expected["worlds"]  # type: ignore[index]
    }
    actual_worlds = document.get("worlds")
    if not isinstance(actual_worlds, list):
        problems.append("manifest worlds must be a list")
        return problems
    actual_ids = set()
    for item in actual_worlds:
        if not isinstance(item, dict) or "id" not in item:
            problems.append("manifest world entry is malformed")
            continue
        world_id = str(item["id"])
        actual_ids.add(world_id)
        if world_id not in expected_worlds:
            problems.append(f"manifest contains unknown world {world_id}")
            continue
        if item != expected_worlds[world_id]:
            problems.append(f"manifest world pin differs for {world_id}")
    for world_id in sorted(set(expected_worlds) - actual_ids):
        problems.append(f"manifest is missing world {world_id}")

    expected_packages = {
        item["id"]: item for item in expected["packages"]  # type: ignore[index]
    }
    actual_packages = document.get("packages")
    if not isinstance(actual_packages, list):
        problems.append("manifest packages must be a list")
        return problems
    actual_package_ids = set()
    for item in actual_packages:
        if not isinstance(item, dict) or "id" not in item:
            problems.append("manifest package entry is malformed")
            continue
        package_id = str(item["id"])
        actual_package_ids.add(package_id)
        if package_id not in expected_packages:
            problems.append(f"manifest contains unknown package {package_id}")
        elif item != expected_packages[package_id]:
            problems.append(f"manifest package pin differs for {package_id}")
    for package_id in sorted(set(expected_packages) - actual_package_ids):
        problems.append(f"manifest is missing package {package_id}")
    return problems


def write_manifest(path: Path, document: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(manifest_bytes(document))
    temporary.replace(path)
