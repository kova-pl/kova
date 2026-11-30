#!/usr/bin/env python3
"""Verify the Keel target descriptor contract and relocatable SDK gates."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent
KEEL_ABI_VERSION = 2
COMPILER_PROBE = ["{keelc}", "--version"]
COMPILER_VERSION_PATTERN = (
    r"^keelc ([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)"
    r"(?: \([^\r\n()]+\))?$"
)
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)

REQUIRED_TARGETS = (
    "aarch64-apple-darwin",
    "aarch64-unknown-linux-musl",
    "wasm32-wasip2",
    "x86_64-apple-darwin",
    "x86_64-pc-windows-msvc",
    "x86_64-unknown-linux-gnu",
    "x86_64-unknown-linux-musl",
)
MUSL_TARGETS = (
    "aarch64-unknown-linux-musl",
    "x86_64-unknown-linux-musl",
)
HOST_TARGETS = (
    "aarch64-apple-darwin",
    "x86_64-apple-darwin",
    "x86_64-pc-windows-msvc",
    "x86_64-unknown-linux-gnu",
)

EXPECTED_TARGETS: dict[str, dict[str, Any]] = {
    "x86_64-unknown-linux-musl": {
        "kind": "native",
        "arch": "x86_64",
        "llvm_target": "X86",
        "os": "linux",
        "environment": "musl",
        "object_format": "ELF",
        "object_class": "ELF64",
        "executable_format": "ELF",
        "sysroot_id": "musl-1.2.5-x86_64-sysroot-v1",
        "crt_id": "musl-1.2.5-x86_64-static-crt-v1",
        "libc": "musl",
        "libc_version": "1.2.5",
        "libc_linkage": "static",
        "pointer_width": 64,
        "endianness": "little",
        "data_layout": "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128",
        "calling_convention": "sysv-amd64",
        "target_abi": "sysv-musl",
        "fingerprint": "0x8c0b7bee4888350f",
        "char_signed": True,
        "long_width": 64,
        "wchar_width": 32,
        "backend": "X86",
        "cpu": "generic",
        "features": ("+sse2",),
        "driver": "ld.lld",
        "linkage": "static",
        "pie": False,
        "runner": "linux-x86_64",
        "artifact_format": "ELF",
        "sdk_mode": "relocatable",
        "bundle_id": "keel-musl-1.2.5-x86_64-abi2",
        "host_sdk_forbidden": True,
        "digest_required": True,
    },
    "aarch64-unknown-linux-musl": {
        "kind": "native",
        "arch": "aarch64",
        "llvm_target": "AArch64",
        "os": "linux",
        "environment": "musl",
        "object_format": "ELF",
        "object_class": "ELF64",
        "executable_format": "ELF",
        "sysroot_id": "musl-1.2.5-aarch64-sysroot-v1",
        "crt_id": "musl-1.2.5-aarch64-static-crt-v1",
        "libc": "musl",
        "libc_version": "1.2.5",
        "libc_linkage": "static",
        "pointer_width": 64,
        "endianness": "little",
        "data_layout": "e-m:e-p270:32:32-p271:32:32-p272:64:64-i8:8:32-i16:16:32-i64:64-i128:128-n32:64-S128-Fn32",
        "calling_convention": "aapcs64",
        "target_abi": "aapcs64-musl",
        "fingerprint": "0x066ee7b26a82c683",
        "char_signed": False,
        "long_width": 64,
        "wchar_width": 32,
        "backend": "AArch64",
        "cpu": "generic",
        "features": ("+neon",),
        "driver": "ld.lld",
        "linkage": "static",
        "pie": False,
        "runner": "linux-aarch64",
        "artifact_format": "ELF",
        "sdk_mode": "relocatable",
        "bundle_id": "keel-musl-1.2.5-aarch64-abi2",
        "host_sdk_forbidden": True,
        "digest_required": True,
    },
    "x86_64-apple-darwin": {
        "kind": "native",
        "arch": "x86_64",
        "llvm_target": "X86",
        "os": "macos",
        "environment": "darwin",
        "object_format": "Mach-O",
        "object_class": "Mach-O 64",
        "executable_format": "Mach-O",
        "sysroot_id": "macos-sdk-14.0-x86_64",
        "crt_id": "libsystem-14.0-x86_64",
        "libc": "libSystem",
        "libc_version": "14.0",
        "libc_linkage": "dynamic",
        "pointer_width": 64,
        "endianness": "little",
        "data_layout": "e-m:o-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128",
        "calling_convention": "darwin-amd64",
        "target_abi": "darwin",
        "fingerprint": "0x9b964686e06ed9f6",
        "char_signed": True,
        "long_width": 64,
        "wchar_width": 32,
        "backend": "X86",
        "cpu": "generic",
        "features": ("+sse2",),
        "driver": "ld64.lld",
        "linkage": "dynamic",
        "pie": True,
        "runner": "native",
        "artifact_format": "Mach-O",
        "sdk_mode": "host-system",
        "bundle_id": "macos-14.0-sdk",
        "host_sdk_forbidden": False,
        "digest_required": False,
    },
    "aarch64-apple-darwin": {
        "kind": "native",
        "arch": "aarch64",
        "llvm_target": "AArch64",
        "os": "macos",
        "environment": "darwin",
        "object_format": "Mach-O",
        "object_class": "Mach-O 64",
        "executable_format": "Mach-O",
        "sysroot_id": "macos-sdk-14.0-aarch64",
        "crt_id": "libsystem-14.0-aarch64",
        "libc": "libSystem",
        "libc_version": "14.0",
        "libc_linkage": "dynamic",
        "pointer_width": 64,
        "endianness": "little",
        "data_layout": "e-m:o-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-n32:64-S128-Fn32",
        "calling_convention": "darwin-aapcs64",
        "target_abi": "darwin-aapcs64",
        "fingerprint": "0x9207ecee2a121fbb",
        "char_signed": True,
        "long_width": 64,
        "wchar_width": 32,
        "backend": "AArch64",
        "cpu": "apple-m1",
        "features": ("+neon",),
        "driver": "ld64.lld",
        "linkage": "dynamic",
        "pie": True,
        "runner": "native",
        "artifact_format": "Mach-O",
        "sdk_mode": "host-system",
        "bundle_id": "macos-14.0-sdk",
        "host_sdk_forbidden": False,
        "digest_required": False,
    },
    "x86_64-unknown-linux-gnu": {
        "kind": "native",
        "arch": "x86_64",
        "llvm_target": "X86",
        "os": "linux",
        "environment": "gnu",
        "object_format": "ELF",
        "object_class": "ELF64",
        "executable_format": "ELF",
        "sysroot_id": "glibc-2.17-x86_64-sysroot-v1",
        "crt_id": "glibc-2.17-x86_64-crt-v1",
        "libc": "glibc",
        "libc_version": "2.17",
        "libc_linkage": "dynamic",
        "pointer_width": 64,
        "endianness": "little",
        "data_layout": "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128",
        "calling_convention": "sysv-amd64",
        "target_abi": "sysv-gnu",
        "fingerprint": "0x79bbc591f9465113",
        "char_signed": True,
        "long_width": 64,
        "wchar_width": 32,
        "backend": "X86",
        "cpu": "generic",
        "features": ("+sse2",),
        "driver": "ld.lld",
        "linkage": "dynamic",
        "pie": True,
        "runner": "native",
        "artifact_format": "ELF",
        "sdk_mode": "host-system",
        "bundle_id": "host-glibc-2.17-x86_64",
        "host_sdk_forbidden": False,
        "digest_required": False,
    },
    "x86_64-pc-windows-msvc": {
        "kind": "native",
        "arch": "x86_64",
        "llvm_target": "X86",
        "os": "windows",
        "environment": "msvc",
        "object_format": "COFF",
        "object_class": "PE32+",
        "executable_format": "PE32+",
        "sysroot_id": "windows-sdk-10.0-x86_64-sysroot",
        "crt_id": "msvc-ucrt-10.0-x86_64-crt",
        "libc": "ucrt",
        "libc_version": "10.0",
        "libc_linkage": "dynamic",
        "pointer_width": 64,
        "endianness": "little",
        "data_layout": "e-m:w-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128",
        "calling_convention": "microsoft-x64",
        "target_abi": "msvc",
        "fingerprint": "0xde835bb6a9245ab0",
        "char_signed": True,
        "long_width": 32,
        "wchar_width": 16,
        "backend": "X86",
        "cpu": "generic",
        "features": ("+sse2",),
        "driver": "lld-link",
        "linkage": "dynamic",
        "pie": False,
        "runner": "native",
        "artifact_format": "PE32+",
        "sdk_mode": "host-system",
        "bundle_id": "windows-sdk-10.0-x86_64",
        "host_sdk_forbidden": False,
        "digest_required": False,
    },
    "wasm32-wasip2": {
        "kind": "wasm",
        "arch": "wasm32",
        "llvm_target": "WebAssembly",
        "os": "wasip2",
        "environment": "wasip2",
        "object_format": "WebAssembly",
        "object_class": "wasm32",
        "executable_format": "WASM",
        "sysroot_id": "wasip2-preview2-sysroot",
        "crt_id": "wasi-libc-preview2-static-crt",
        "libc": "wasi-libc",
        "libc_version": "preview2",
        "libc_linkage": "static",
        "pointer_width": 32,
        "endianness": "little",
        "data_layout": "e-m:e-p:32:32-p10:8:8-p20:8:8-i64:64-i128:128-n32:64-S128-ni:1:10:20",
        "calling_convention": "wasm-c",
        "target_abi": "wasip2",
        "fingerprint_abi": "",
        "fingerprint": "0xee7ecc489bc44dec",
        "char_signed": True,
        "long_width": 32,
        "wchar_width": 32,
        "backend": "WebAssembly",
        "cpu": "generic",
        "features": ("+bulk-memory", "+nontrapping-fptoint", "+sign-ext"),
        "driver": "wasm-ld",
        "linkage": "static",
        "pie": False,
        "runner": "node-v8",
        "artifact_format": "WASM",
        "sdk_mode": "compiler-package",
        "bundle_id": "keel-wasip2-preview2-abi2",
        "host_sdk_forbidden": True,
        "digest_required": True,
    },
}

MUSL_ASSET_PATHS = {
    "x86_64-unknown-linux-musl": {
        "crt-start": "lib/crt1.o",
        "crt-init": "lib/crti.o",
        "crt-fini": "lib/crtn.o",
        "crt-begin": "lib/crtbegin.o",
        "crt-end": "lib/crtend.o",
        "libc-static": "lib/libc.a",
        "libm-static": "lib/libm.a",
        "compiler-builtins": "lib/clang/23/lib/linux/libclang_rt.builtins-x86_64.a",
        "headers": "include",
    },
    "aarch64-unknown-linux-musl": {
        "crt-start": "lib/crt1.o",
        "crt-init": "lib/crti.o",
        "crt-fini": "lib/crtn.o",
        "crt-begin": "lib/crtbegin.o",
        "crt-end": "lib/crtend.o",
        "libc-static": "lib/libc.a",
        "libm-static": "lib/libm.a",
        "compiler-builtins": "lib/clang/23/lib/linux/libclang_rt.builtins-aarch64.a",
        "headers": "include",
    },
}

MUSL_PATH_CHECKS = {
    "rooted",
    "canonical-contained",
    "no-symlink-escape",
    "exact-bundle-id",
    "tree-digest",
    "role-set",
    "object-arch",
    "no-host-sdk-probe",
}
MUSL_ELF_MACHINES = {"x86_64": 62, "aarch64": 183}
MUSL_DENY_FALLBACKS = {
    "SYSROOT",
    "CPATH",
    "C_INCLUDE_PATH",
    "LIBRARY_PATH",
    "SDKROOT",
    "LIB",
    "xcrun",
    "host-default-search",
}


class Findings:
    def __init__(self) -> None:
        self.checks = 0
        self.errors: list[str] = []

    def require(self, condition: bool, message: str) -> None:
        self.checks += 1
        if not condition:
            self.errors.append(message)

    def equal(self, actual: Any, expected: Any, label: str) -> None:
        self.require(actual == expected, f"{label}: expected {expected!r}, got {actual!r}")

    def extend(self, prefix: str, errors: Iterable[str]) -> None:
        for error in errors:
            self.checks += 1
            self.errors.append(f"{prefix}: {error}")


class SdkError(RuntimeError):
    pass


class SchemaValidator:
    """Small JSON Schema 2020-12 subset used by the contract fixtures."""

    def __init__(self, schema: dict[str, Any]) -> None:
        self.schema = schema

    def errors(self, instance: Any) -> list[str]:
        found: list[str] = []
        self._validate(instance, self.schema, "$", found)
        return found

    def _resolve(self, ref: str) -> dict[str, Any]:
        if not ref.startswith("#/"):
            raise ValueError(f"unsupported $ref: {ref}")
        target: Any = self.schema
        for part in ref[2:].split("/"):
            key = part.replace("~1", "/").replace("~0", "~")
            target = target[key]
        if not isinstance(target, dict):
            raise ValueError(f"$ref does not resolve to an object: {ref}")
        return target

    def _validate(self, value: Any, schema: Any, path: str, found: list[str]) -> None:
        if schema is True or schema == {}:
            return
        if schema is False:
            found.append(f"{path}: value is forbidden")
            return
        if not isinstance(schema, dict):
            return

        if "$ref" in schema:
            self._validate(value, self._resolve(schema["$ref"]), path, found)
            return

        for branch in schema.get("allOf", []):
            self._validate(value, branch, path, found)

        if "oneOf" in schema:
            matches = 0
            branch_errors: list[list[str]] = []
            for branch in schema["oneOf"]:
                local: list[str] = []
                self._validate(value, branch, path, local)
                branch_errors.append(local)
                if not local:
                    matches += 1
            if matches != 1:
                found.append(f"{path}: expected exactly one oneOf branch, matched {matches}")

        if "const" in schema and value != schema["const"]:
            found.append(f"{path}: expected constant {schema['const']!r}, got {value!r}")
        if "enum" in schema and value not in schema["enum"]:
            found.append(f"{path}: {value!r} is not one of {schema['enum']!r}")

        declared_type = schema.get("type")
        if declared_type is not None:
            types = declared_type if isinstance(declared_type, list) else [declared_type]
            if not any(self._is_type(value, name) for name in types):
                found.append(f"{path}: expected type {declared_type!r}, got {type(value).__name__}")
                return

        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                found.append(f"{path}: string is shorter than {schema['minLength']}")
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                found.append(f"{path}: string is longer than {schema['maxLength']}")
            if "pattern" in schema and re.search(schema["pattern"], value) is None:
                found.append(f"{path}: string does not match {schema['pattern']!r}")

        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in schema and value < schema["minimum"]:
                found.append(f"{path}: value is below {schema['minimum']}")
            if "maximum" in schema and value > schema["maximum"]:
                found.append(f"{path}: value is above {schema['maximum']}")
            if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
                found.append(f"{path}: value must exceed {schema['exclusiveMinimum']}")
            if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
                found.append(f"{path}: value must be below {schema['exclusiveMaximum']}")

        if isinstance(value, list):
            if "minItems" in schema and len(value) < schema["minItems"]:
                found.append(f"{path}: fewer than {schema['minItems']} items")
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                found.append(f"{path}: more than {schema['maxItems']} items")
            if schema.get("uniqueItems"):
                rendered = [
                    json.dumps(item, sort_keys=True, separators=(",", ":"))
                    for item in value
                ]
                if len(set(rendered)) != len(rendered):
                    found.append(f"{path}: items are not unique")
            if "items" in schema:
                for index, item in enumerate(value):
                    self._validate(item, schema["items"], f"{path}[{index}]", found)

        if isinstance(value, dict):
            required = schema.get("required", [])
            for key in required:
                if key not in value:
                    found.append(f"{path}: missing required property {key!r}")
            properties = schema.get("properties", {})
            for key, item in value.items():
                if key in properties:
                    self._validate(item, properties[key], f"{path}.{key}", found)
                    continue
                extra = schema.get("additionalProperties", True)
                if extra is False:
                    found.append(f"{path}: unexpected property {key!r}")
                elif isinstance(extra, dict):
                    self._validate(item, extra, f"{path}.{key}", found)
            if "minProperties" in schema and len(value) < schema["minProperties"]:
                found.append(f"{path}: fewer than {schema['minProperties']} properties")
            if "maxProperties" in schema and len(value) > schema["maxProperties"]:
                found.append(f"{path}: more than {schema['maxProperties']} properties")

    @staticmethod
    def _is_type(value: Any, name: str) -> bool:
        if name == "object":
            return isinstance(value, dict)
        if name == "array":
            return isinstance(value, list)
        if name == "string":
            return isinstance(value, str)
        if name == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if name == "number":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if name == "boolean":
            return isinstance(value, bool)
        if name == "null":
            return value is None
        return True


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def at(value: Any, *parts: str, default: Any = None) -> Any:
    current = value
    for part in parts:
        if not isinstance(current, dict) or part not in current:
            return default
        current = current[part]
    return current


def safe_relative(path: str) -> bool:
    pure = PurePosixPath(path)
    return bool(path) and not pure.is_absolute() and all(
        part not in ("", ".", "..") for part in pure.parts
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def target_fingerprint(
    triple: str,
    os_name: str,
    arch: str,
    abi: str,
    pointer_width: int,
    endianness: str,
    abi_version: int,
    kir_version: int,
) -> int:
    value = 14695981039346656037
    mask = (1 << 64) - 1

    def byte(item: int) -> None:
        nonlocal value
        value = ((value ^ item) * 1099511628211) & mask

    def integer(item: int, width: int) -> None:
        for _ in range(width):
            byte(item & 0xFF)
            item >>= 8

    for field_value in (triple, os_name, arch, abi):
        encoded = field_value.encode("utf-8")
        integer(len(encoded), 8)
        for item in encoded:
            byte(item)
    integer(pointer_width, 2)
    byte(0 if endianness == "little" else 1)
    integer(abi_version, 4)
    integer(kir_version, 4)
    return value


def semver_key(version: str) -> tuple[int, int, int, bool, tuple[tuple[bool, int | str], ...]]:
    match = SEMVER.fullmatch(version)
    if match is None:
        raise ValueError(f"invalid semantic version {version!r}")
    major, minor, patch, prerelease = match.groups()
    identifiers = []
    for part in prerelease.split(".") if prerelease else ():
        if part.isdigit():
            if len(part) > 1 and part.startswith("0"):
                raise ValueError(f"invalid semantic version {version!r}")
            identifiers.append((False, int(part)))
        else:
            identifiers.append((True, part))
    return int(major), int(minor), int(patch), prerelease is None, tuple(identifiers)


def check_compiler_version(findings: Findings, descriptor: dict[str, Any], banner: str) -> None:
    compiler = descriptor["compiler"]
    prefix = f"{descriptor['id']} compiler version"
    match = re.fullmatch(compiler["identity"]["version_pattern"], banner.strip())
    findings.require(match is not None, f"{prefix}: invalid banner {banner.strip()!r}")
    if match is None:
        return
    version = match[1]
    minimum = compiler["minimum_version"]
    try:
        meets_minimum = semver_key(version) >= semver_key(minimum)
    except ValueError as error:
        findings.require(False, f"{prefix}: {error}")
        return
    findings.require(meets_minimum, f"{prefix}: {version} is below the minimum {minimum}")


def check_llvm_ir(findings: Findings, descriptor: dict[str, Any], path: Path) -> None:
    prefix = f"{descriptor['id']} LLVM IR"
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        findings.require(False, f"{prefix}: cannot read {path}: {error}")
        return
    triple = re.findall(r'^target triple = "([^"]+)"$', source, re.MULTILINE)
    findings.equal(triple, [descriptor["llvm_triple"]], f"{prefix} target triple")
    module_flags = re.search(r"^!llvm\.module\.flags = !\{([^\n]*)\}$", source, re.MULTILINE)
    flag_ids = set(re.findall(r"!(\d+)", module_flags[1])) if module_flags else set()
    fingerprints = [
        int(value)
        for node, value in re.findall(
            r'^!(\d+) = !\{i32 1, !"keel\.abi\.fingerprint", i64 (-?\d+)\}$',
            source,
            re.MULTILINE,
        )
        if node in flag_ids
    ]
    if len(fingerprints) != 1 or not -(1 << 63) <= fingerprints[0] < (1 << 64):
        findings.require(False, f"{prefix}: expected one i64 keel.abi.fingerprint module flag")
        return
    fingerprint = fingerprints[0] % (1 << 64)
    findings.equal(
        f"0x{fingerprint:016x}",
        descriptor["abi"]["compatibility_fingerprint"],
        f"{prefix} ABI fingerprint",
    )


def _resolve_sdk_path(path: Path, root: Path) -> Path:
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as error:
        raise SdkError(f"cannot resolve SDK path {path}: {error}") from error
    if not resolved.is_relative_to(root):
        raise SdkError(f"asset escapes bundle root: {path}")
    if path.is_symlink() and resolved.is_dir():
        raise SdkError(f"SDK directory symlink is forbidden: {path}")
    return resolved


def _asset_fingerprint(path: Path, root: Path) -> tuple[str, int]:
    root = root.resolve()
    resolved = _resolve_sdk_path(path, root)
    if resolved.is_dir():
        records = []
        total = 0
        pending = list(resolved.iterdir())
        while pending:
            child = pending.pop()
            child_resolved = _resolve_sdk_path(child, root)
            if child_resolved.is_dir():
                pending.extend(child.iterdir())
                continue
            if not child_resolved.is_file():
                raise SdkError(f"SDK asset entry is not a regular file: {child}")
            size = child_resolved.stat().st_size
            total += size
            records.append(
                {
                    "path": child.relative_to(resolved).as_posix(),
                    "sha256": sha256_file(child_resolved),
                    "size": size,
                }
            )
        records.sort(key=lambda item: PurePosixPath(item["path"]))
        payload = json.dumps(records, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return sha256_bytes(payload), total
    if not resolved.is_file():
        raise SdkError(f"SDK asset is not a regular file: {path}")
    return sha256_file(resolved), resolved.stat().st_size


def _check_elf_object(data: bytes, machine: int, label: str) -> None:
    if len(data) < 64 or data[:7] != b"\x7fELF\x02\x01\x01":
        raise SdkError(f"{label}: expected a little-endian ELF64 object")
    elf_type, elf_machine, version = struct.unpack_from("<HHI", data, 16)
    header_size = struct.unpack_from("<H", data, 52)[0]
    if elf_type != 1 or version != 1 or header_size != 64:
        raise SdkError(f"{label}: invalid ELF64 relocatable object header")
    if elf_machine != machine:
        raise SdkError(f"{label}: ELF object architecture {elf_machine} does not match {machine}")


def _check_sdk_archive(data: bytes, machine: int, label: str, *, allow_empty: bool) -> None:
    if not data.startswith(b"!<arch>\n"):
        raise SdkError(f"{label}: expected a regular ar archive")
    offset = 8
    object_count = 0
    while offset < len(data):
        header = data[offset : offset + 60]
        size_field = header[48:58].strip()
        if len(header) != 60 or header[58:] != b"`\n" or not size_field.isdigit():
            raise SdkError(f"{label}: invalid ar member header")
        size = int(size_field)
        start = offset + 60
        end = start + size
        offset = end + (size & 1)
        if offset > len(data):
            raise SdkError(f"{label}: truncated ar member")
        name = header[:16].rstrip()
        if name in (b"/", b"//", b"/SYM64/"):
            continue  # GNU symbol and long-name tables.
        if name.startswith(b"#1/"):
            length = name[3:]
            if not length.isdigit() or not 0 < int(length) <= size:
                raise SdkError(f"{label}: invalid BSD ar member name length")
            name_end = start + int(length)
            name = data[start:name_end].rstrip(b"\0")
            start = name_end
        if name.rstrip(b"/") in (b"__.SYMDEF", b"__.SYMDEF SORTED", b"__.SYMDEF_64", b"__.SYMDEF_64 SORTED"):
            continue  # BSD symbol tables.
        _check_elf_object(data[start:end], machine, f"{label} member {name!r}")
        object_count += 1
    if object_count == 0 and not allow_empty:
        raise SdkError(f"{label}: archive contains no ELF objects")


def tree_digest(assets: list[dict[str, Any]]) -> str:
    canonical = json.dumps(
        sorted(assets, key=lambda item: item["path"]),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256_bytes(canonical)


def verify_sdk_bundle(descriptor: dict[str, Any], bundle: Path, lock_schema: dict[str, Any]) -> dict[str, Any]:
    target = descriptor["id"]
    sdk = descriptor["sdk"]
    if not bundle.is_dir():
        raise SdkError(f"{target}: SDK bundle is not a directory: {bundle}")
    root = bundle.resolve()
    lock_path = _resolve_sdk_path(bundle / sdk["lock_name"], root)
    if not lock_path.is_file():
        raise SdkError(f"{target}: missing SDK lock {lock_path.name}")
    try:
        lock = load_json(lock_path)
    except (OSError, json.JSONDecodeError) as error:
        raise SdkError(f"{target}: invalid SDK lock: {error}") from error
    schema_errors = SchemaValidator(lock_schema).errors(lock)
    if schema_errors:
        raise SdkError(f"{target}: SDK lock schema failure: {schema_errors[0]}")
    if lock["target"] != target:
        raise SdkError(f"{target}: SDK lock names target {lock['target']}")
    if lock["bundle_id"] != sdk["bundle_id"]:
        raise SdkError(f"{target}: SDK lock names bundle {lock['bundle_id']}")

    expected = {
        asset["role"]: asset
        for asset in sdk["assets"]
        if asset["provider"] == "sdk" and asset["required"]
    }
    actual: dict[str, dict[str, Any]] = {}
    paths = [record["path"] for record in lock["assets"]]
    if len(set(paths)) != len(paths):
        raise SdkError(f"{target}: duplicate SDK asset path")
    resolved_paths: set[Path] = set()
    machine = MUSL_ELF_MACHINES[descriptor["arch"]["name"]]
    for record in lock["assets"]:
        role = record["role"]
        if role in actual:
            raise SdkError(f"{target}: duplicate SDK role {role}")
        actual[role] = record
        if not safe_relative(record["path"]):
            raise SdkError(f"{target}: unsafe SDK asset path {record['path']!r}")
        if role not in expected:
            raise SdkError(f"{target}: unexpected SDK role {role}")
        if record["path"] != expected[role]["path"]:
            raise SdkError(f"{target}: role {role} must use SDK path {expected[role]['path']}")
        kind = record["kind"]
        if kind != expected[role]["kind"]:
            raise SdkError(f"{target}: role {role} has kind {record['kind']!r}")
        asset_path = bundle / record["path"]
        resolved = _resolve_sdk_path(asset_path, root)
        if resolved in resolved_paths:
            raise SdkError(f"{target}: duplicate resolved SDK asset path {resolved}")
        resolved_paths.add(resolved)
        try:
            if kind == "directory":
                if not resolved.is_dir():
                    raise SdkError(f"{role}: expected an SDK directory at {asset_path}")
            elif not resolved.is_file():
                raise SdkError(f"{role}: expected a regular SDK file at {asset_path}")
            digest, size = _asset_fingerprint(asset_path, root)
            if kind == "object":
                with resolved.open("rb") as handle:
                    _check_elf_object(handle.read(64), machine, role)
            elif kind == "archive":
                _check_sdk_archive(resolved.read_bytes(), machine, role, allow_empty=role == "libm-static")
            elif kind != "directory":
                raise SdkError(f"{role}: unsupported relocatable SDK asset kind {kind!r}")
        except OSError as error:
            raise SdkError(f"{role}: cannot read {asset_path}: {error}") from error
        if digest != record["sha256"]:
            raise SdkError(f"{target}: digest mismatch for {record['path']}")
        if size != record["size"]:
            raise SdkError(f"{target}: size mismatch for {record['path']}")
    if set(actual) != set(expected):
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        raise SdkError(f"{target}: SDK role mismatch; missing={missing}, extra={extra}")
    digest = tree_digest(lock["assets"])
    if digest != lock["tree_digest"]:
        raise SdkError(f"{target}: SDK tree digest mismatch")
    return {
        "root": bundle,
        "lock": lock,
        "assets": {role: bundle / record["path"] for role, record in actual.items()},
        "tree_digest": digest,
    }


def discover_sdk(
    descriptor: dict[str, Any],
    lock_schema: dict[str, Any],
    *,
    flag_root: Path | None = None,
    environment: dict[str, str] | None = None,
    compiler_prefix: Path | None = None,
) -> dict[str, Any]:
    sdk = descriptor["sdk"]
    if not sdk["host_sdk_forbidden"]:
        raise SdkError(f"{descriptor['id']}: relocation test requires host SDK fallback to be forbidden")
    env = environment or {}
    groups: list[tuple[str, list[Path]]] = []
    for source in ("flag", "env", "compiler-relative"):
        group: list[Path] = []
        for entry in sdk["search"]:
            if entry["source"] != source:
                continue
            value = entry["value"]
            if source == "flag" and flag_root is not None:
                group.append(flag_root)
            elif source == "env" and value in env and env[value]:
                group.append(Path(env[value]))
            elif source == "compiler-relative" and compiler_prefix is not None:
                relative = (
                    value.replace("${TARGET}", descriptor["id"])
                    .replace("${BUNDLE_ID}", sdk["bundle_id"])
                )
                group.append(compiler_prefix / relative)
        if group:
            groups.append((source, group))

    if not groups:
        raise SdkError(
            f"{descriptor['id']}: no explicit, environment, or compiler-relative SDK candidate; "
            "host SDK fallback is forbidden"
        )
    source, candidates = groups[0]
    failures: list[str] = []
    for candidate in candidates:
        try:
            return verify_sdk_bundle(descriptor, candidate, lock_schema)
        except SdkError as error:
            failures.append(str(error))
    detail = "; ".join(failures)
    raise SdkError(
        f"{descriptor['id']}: selected {source} SDK root failed verification ({detail}); "
        "lower-priority roots and host SDK fallback are forbidden"
    )


def _write_fixture_assets(
    bundle: Path,
    descriptor: dict[str, Any],
) -> list[dict[str, Any]]:
    machine = MUSL_ELF_MACHINES[descriptor["arch"]["name"]]
    elf = struct.pack(
        "<16sHHIQQQIHHHHHH", b"\x7fELF\x02\x01\x01", 1, machine, 1,
        0, 0, 0, 0, 64, 0, 0, 0, 0, 0,
    )
    member_header = f"{'probe.o/':<16}{0:<12}{0:<6}{0:<6}{644:<8}{len(elf):<10}`\n"
    archive = b"!<arch>\n" + member_header.encode("ascii") + elf
    records: list[dict[str, Any]] = []
    for asset in descriptor["sdk"]["assets"]:
        if asset["provider"] != "sdk":
            continue
        path = bundle / asset["path"]
        if asset["kind"] == "directory":
            path.mkdir(parents=True, exist_ok=True)
            child = path / "target_probe.h"
            child.write_text(
                f"/* relocation fixture: {descriptor['id']}:{asset['role']} */\n",
                encoding="utf-8",
            )
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(elf if asset["kind"] == "object" else archive)
        digest, size = _asset_fingerprint(path, bundle)
        records.append(
            {
                "role": asset["role"],
                "path": asset["path"],
                "kind": asset["kind"],
                "sha256": digest,
                "size": size,
            }
        )
    return records


def make_fixture_sdk(base: Path, descriptor: dict[str, Any]) -> Path:
    bundle = base / descriptor["id"] / descriptor["sdk"]["bundle_id"]
    bundle.mkdir(parents=True, exist_ok=True)
    assets = _write_fixture_assets(bundle, descriptor)
    lock = {
        "$schema": "https://keel.dev/contracts/targets/sdk-lock.schema.json",
        "schema": "keel.target-sdk-lock.v1",
        "target": descriptor["id"],
        "bundle_id": descriptor["sdk"]["bundle_id"],
        "tree_digest": tree_digest(assets),
        "assets": assets,
    }
    lock_path = bundle / descriptor["sdk"]["lock_name"]
    lock_path.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    return bundle


def _schema_validate(
    findings: Findings,
    label: str,
    instance: Any,
    schema: dict[str, Any],
) -> None:
    findings.extend(label, SchemaValidator(schema).errors(instance))


def check_descriptor(
    findings: Findings,
    root: Path,
    descriptor: dict[str, Any],
    expected_fixture: dict[str, Any],
    schema: dict[str, Any],
) -> None:
    target = descriptor.get("id", "<missing-id>")
    prefix = f"target {target}"
    _schema_validate(findings, f"{prefix} schema", descriptor, schema)
    findings.equal(descriptor.get("schema"), "keel.target-descriptor.v1", f"{prefix} schema tag")
    findings.equal(descriptor.get("qualification"), "required", f"{prefix} qualification")

    if target not in EXPECTED_TARGETS:
        findings.require(False, f"{prefix}: target is not part of the canonical contract")
        return
    expected = EXPECTED_TARGETS[target]
    findings.equal(descriptor.get("llvm_triple"), target if target != "wasm32-wasip2" else "wasm32-unknown-wasip2", f"{prefix} LLVM triple")
    findings.equal(descriptor.get("kind"), expected["kind"], f"{prefix} kind")
    aliases = descriptor.get("aliases", [])
    findings.require(target not in aliases, f"{prefix}: canonical id must not be repeated as an alias")
    findings.require(
        all(alias and alias != target for alias in aliases),
        f"{prefix}: aliases must be distinct from the canonical id",
    )

    arch = descriptor.get("arch", {})
    findings.equal(arch.get("name"), expected["arch"], f"{prefix} arch")
    findings.equal(arch.get("llvm_target"), expected["llvm_target"], f"{prefix} LLVM target")
    findings.equal(arch.get("pointer_width_bits"), expected["pointer_width"], f"{prefix} pointer width")
    findings.equal(arch.get("pointer_alignment_bits"), expected["pointer_width"], f"{prefix} pointer alignment")
    findings.equal(arch.get("endianness"), expected["endianness"], f"{prefix} endianness")
    findings.equal(arch.get("data_layout"), expected["data_layout"], f"{prefix} data layout")

    platform = descriptor.get("platform", {})
    findings.equal(platform.get("os"), expected["os"], f"{prefix} OS")
    findings.equal(platform.get("environment"), expected["environment"], f"{prefix} environment")
    findings.equal(platform.get("object_format"), expected["object_format"], f"{prefix} object format")
    findings.equal(platform.get("object_class"), expected["object_class"], f"{prefix} object class")
    findings.equal(platform.get("executable_format"), expected["executable_format"], f"{prefix} executable format")
    findings.equal(platform.get("sysroot_id"), expected["sysroot_id"], f"{prefix} sysroot identity")
    findings.equal(platform.get("crt_id"), expected["crt_id"], f"{prefix} CRT identity")
    libc = platform.get("libc", {})
    findings.equal(libc.get("implementation"), expected["libc"], f"{prefix} libc")
    findings.equal(libc.get("minimum_version"), expected["libc_version"], f"{prefix} libc version")
    findings.equal(libc.get("linkage"), expected["libc_linkage"], f"{prefix} libc linkage")

    abi = descriptor.get("abi", {})
    findings.equal(abi.get("calling_convention"), expected["calling_convention"], f"{prefix} calling convention")
    findings.equal(abi.get("target_abi"), expected["target_abi"], f"{prefix} target ABI")
    findings.equal(abi.get("char_signed"), expected["char_signed"], f"{prefix} char signedness")
    findings.equal(abi.get("long_width_bits"), expected["long_width"], f"{prefix} long width")
    findings.equal(abi.get("wchar_width_bits"), expected["wchar_width"], f"{prefix} wchar width")
    fingerprint_abi = abi.get("fingerprint_abi", abi.get("target_abi", ""))
    findings.equal(fingerprint_abi, expected.get("fingerprint_abi", expected["target_abi"]), f"{prefix} fingerprint ABI")
    findings.equal(abi.get("keel_abi_version"), KEEL_ABI_VERSION, f"{prefix} Keel ABI version")
    findings.equal(abi.get("kir_version"), 2, f"{prefix} KIR version")
    recomputed = target_fingerprint(
        descriptor.get("llvm_triple", ""),
        platform.get("os", ""),
        arch.get("name", ""),
        fingerprint_abi,
        arch.get("pointer_width_bits", 0),
        arch.get("endianness", ""),
        abi.get("keel_abi_version", 0),
        abi.get("kir_version", 0),
    )
    findings.equal(f"0x{recomputed:016x}", expected["fingerprint"], f"{prefix} fingerprint oracle")
    findings.equal(abi.get("compatibility_fingerprint"), expected["fingerprint"], f"{prefix} fingerprint field")

    compiler = descriptor.get("compiler", {})
    findings.equal(compiler.get("product"), "keelc", f"{prefix} compiler product")
    findings.equal(compiler.get("minimum_version"), "0.5.0", f"{prefix} compiler minimum version")
    findings.require(
        isinstance(compiler.get("llvm_major"), int) and compiler["llvm_major"] >= 23,
        f"{prefix}: LLVM major must be at least 23",
    )
    findings.equal(compiler.get("target_backend"), expected["backend"], f"{prefix} compiler backend")
    findings.equal(compiler.get("target_cpu"), expected["cpu"], f"{prefix} compiler CPU")
    findings.equal(tuple(compiler.get("target_features", [])), expected["features"], f"{prefix} compiler features")
    identity = compiler.get("identity", {})
    findings.equal(identity.get("kind"), "content", f"{prefix} compiler identity kind")
    findings.equal(identity.get("digest"), "sha256", f"{prefix} compiler digest")
    findings.equal(identity.get("scope"), "keelc-executable-bytes", f"{prefix} compiler digest scope")
    findings.equal(identity.get("probe"), COMPILER_PROBE, f"{prefix} compiler version probe")
    findings.equal(identity.get("version_pattern"), COMPILER_VERSION_PATTERN, f"{prefix} compiler version pattern")

    linker = descriptor.get("linker", {})
    findings.equal(linker.get("identity"), "lld", f"{prefix} linker identity")
    findings.equal(linker.get("driver"), expected["driver"], f"{prefix} linker driver")
    findings.require(
        isinstance(linker.get("major"), int) and linker["major"] >= 23,
        f"{prefix}: linker major must be at least 23",
    )
    findings.equal(linker.get("selection"), "embedded", f"{prefix} linker selection")
    findings.equal(linker.get("linkage"), expected["linkage"], f"{prefix} linker linkage")
    findings.equal(linker.get("pie"), expected["pie"], f"{prefix} PIE mode")
    findings.equal(linker.get("system_fallback", {}).get("allowed"), False, f"{prefix} system linker fallback")
    required_flags = set(linker.get("required_flags", []))
    if target in MUSL_TARGETS:
        findings.require("-static" in required_flags, f"{prefix}: musl link requires -static")
        findings.require("--no-pie" in required_flags, f"{prefix}: musl link requires --no-pie")
        forbidden = set(linker.get("forbidden_flags", []))
        findings.require(
            "-dynamic-linker" in forbidden,
            f"{prefix}: musl link must forbid -dynamic-linker",
        )
    if target == "wasm32-wasip2":
        findings.require("--no-entry" in required_flags, f"{prefix}: WASI link requires --no-entry")
        findings.require(
            "--export-if-defined=keel_fn_main" in required_flags,
            f"{prefix}: WASI link must export keel_fn_main when present",
        )

    runtime = descriptor.get("runtime", {})
    findings.equal(runtime.get("abi"), "keel.runtime.v1", f"{prefix} runtime ABI")
    findings.equal(runtime.get("keel_abi_version"), KEEL_ABI_VERSION, f"{prefix} runtime ABI version")
    findings.equal(runtime.get("kir_version"), 2, f"{prefix} runtime KIR version")
    archives = runtime.get("archives", [])
    names = [archive.get("name") for archive in archives]
    if target == "wasm32-wasip2":
        findings.equal(names, ["libkeel_rt_wasip2.a"], f"{prefix} WASI runtime archive")
    else:
        findings.require("libkeel_rt.a" in names, f"{prefix}: missing default runtime archive")
        default_archives = [archive for archive in archives if archive.get("profile") == "default"]
        findings.require(len(default_archives) == 1, f"{prefix}: exactly one default runtime archive is required")
    findings.require(bool(runtime.get("required_symbols")), f"{prefix}: runtime symbols are required")
    for archive in archives:
        findings.equal(archive.get("provider"), "compiler-package", f"{prefix} runtime provider")
        findings.equal(archive.get("digest"), "sha256", f"{prefix} runtime digest")
        findings.require(
            "compiler-adjacent" in archive.get("search", []),
            f"{prefix}: runtime discovery must include the compiler-adjacent location",
        )
        if target in MUSL_TARGETS:
            findings.require(
                archive.get("search", [None])[0] == "compiler-target/lib",
                f"{prefix}: musl runtime discovery must prefer the target-scoped library",
            )

    sdk = descriptor.get("sdk", {})
    findings.equal(sdk.get("mode"), expected["sdk_mode"], f"{prefix} SDK mode")
    findings.equal(sdk.get("bundle_id"), expected["bundle_id"], f"{prefix} SDK bundle")
    findings.equal(sdk.get("lock_name"), "keel-target-sdk.lock.json", f"{prefix} SDK lock name")
    findings.equal(sdk.get("lock_schema"), "keel.target-sdk-lock.v1", f"{prefix} SDK lock schema")
    findings.equal(sdk.get("host_sdk_forbidden"), expected["host_sdk_forbidden"], f"{prefix} host SDK policy")
    findings.equal(
        sdk.get("digest", {}).get("required"),
        expected["digest_required"],
        f"{prefix} SDK digest requirement",
    )
    assets = sdk.get("assets", [])
    roles = [asset.get("role") for asset in assets]
    paths = [asset.get("path") for asset in assets]
    findings.require(len(roles) == len(set(roles)), f"{prefix}: duplicate SDK asset roles")
    findings.require(len(paths) == len(set(paths)), f"{prefix}: duplicate SDK asset paths")
    findings.require(
        all(safe_relative(path) for path in paths if isinstance(path, str)),
        f"{prefix}: every SDK asset path must be relative and contained",
    )
    if target in MUSL_TARGETS:
        expected_paths = MUSL_ASSET_PATHS[target]
        findings.equal(set(roles), set(expected_paths), f"{prefix} musl SDK roles")
        findings.equal(
            {asset["role"]: asset["path"] for asset in assets},
            expected_paths,
            f"{prefix} musl SDK paths",
        )
        findings.require(
            all(asset.get("provider") == "sdk" for asset in assets),
            f"{prefix}: musl SDK roles must all come from the relocated SDK",
        )
        findings.require(
            all(asset.get("required") is True for asset in assets),
            f"{prefix}: all musl SDK roles are required",
        )
        sources = {entry.get("source") for entry in sdk.get("search", [])}
        findings.require(
            sources <= {"flag", "env", "compiler-relative"},
            f"{prefix}: musl SDK discovery must not use host-wide sources",
        )
        findings.require(
            {"flag", "env", "compiler-relative"} <= sources,
            f"{prefix}: musl SDK discovery must cover flag, env, and compiler-relative roots",
        )
        findings.require(
            MUSL_DENY_FALLBACKS <= set(sdk.get("deny_fallbacks", [])),
            f"{prefix}: musl SDK must deny every host SDK fallback",
        )
        findings.require(
            MUSL_PATH_CHECKS <= set(sdk.get("path_checks", [])),
            f"{prefix}: musl SDK containment checks are incomplete",
        )
        serialized = json.dumps(sdk)
        findings.require(
            "/Users/" not in serialized and "/private/" not in serialized,
            f"{prefix}: relocatable musl SDK must not contain a host checkout path",
        )
    if target == "wasm32-wasip2":
        findings.require(
            all(asset.get("provider") == "compiler-package" for asset in assets),
            f"{prefix}: WASI SDK roles must come from the compiler package",
        )
        findings.require(
            all(entry.get("source") != "host-sdk" for entry in sdk.get("search", [])),
            f"{prefix}: WASI discovery must not probe a host target SDK",
        )

    gates = descriptor.get("gates", {})
    findings.equal(gates.get("expected_key"), target, f"{prefix} expected fixture key")
    fixture_path = root / gates.get("fixture", "")
    expected_path = root / gates.get("expected", "")
    findings.require(fixture_path.is_file(), f"{prefix}: missing reference fixture {gates.get('fixture')!r}")
    findings.require(expected_path.is_file(), f"{prefix}: missing expected fixture {gates.get('expected')!r}")
    build = gates.get("build", {})
    command = build.get("command", [])
    findings.require(len(command) >= 2, f"{prefix}: build command is incomplete")
    findings.equal(command[:2], ["{keelc}", "build"], f"{prefix} build command prefix")
    findings.require("--target={target}" in command, f"{prefix}: build command must bind the target")
    findings.require("{artifact}" in command, f"{prefix}: build command must bind the artifact")
    findings.require(
        isinstance(build.get("timeout_seconds"), int) and build["timeout_seconds"] > 0,
        f"{prefix}: build timeout must be positive",
    )
    if target in MUSL_TARGETS:
        findings.require(
            build.get("environment", {}).get("KEEL_TARGET_SDK") == "{sdk}",
            f"{prefix}: musl build must pass the verified SDK root",
        )
    execute = gates.get("execute", {})
    findings.equal(execute.get("runner"), expected["runner"], f"{prefix} execution runner")
    findings.require(
        "{artifact}" in execute.get("command", []),
        f"{prefix}: execution command must bind the artifact",
    )
    if target == "wasm32-wasip2":
        findings.require(
            any("run_wasm.mjs" in item for item in execute.get("command", [])),
            f"{prefix}: WASI execution must use the checked-in V8 harness",
        )
        findings.require(
            "keel_fn_main" in execute.get("command", []),
            f"{prefix}: WASI execution must invoke keel_fn_main",
        )
    assertions = gates.get("link", {}).get("assertions", {})
    findings.equal(assertions.get("artifact_kind"), artifact_kind(expected["artifact_format"]), f"{prefix} artifact kind")
    findings.equal(assertions.get("static"), expected["linkage"] == "static", f"{prefix} static gate")
    if target in MUSL_TARGETS:
        findings.equal(assertions.get("elf_type"), "ET_EXEC", f"{prefix} ELF type")
        findings.equal(assertions.get("pt_interp"), "absent", f"{prefix} program interpreter")
        findings.equal(assertions.get("dynamic_entries"), "absent", f"{prefix} dynamic section")
        findings.equal(assertions.get("needed_allowlist"), [], f"{prefix} dynamic dependencies")
        findings.equal(assertions.get("machine"), "EM_X86_64" if expected["arch"] == "x86_64" else "EM_AARCH64", f"{prefix} ELF machine")
        findings.equal(assertions.get("crt_linkage"), "static", f"{prefix} CRT linkage")
    elif target == "x86_64-pc-windows-msvc":
        findings.equal(assertions.get("pe_machine"), "IMAGE_FILE_MACHINE_AMD64", f"{prefix} PE machine")
        findings.equal(assertions.get("pe_subsystem"), "IMAGE_SUBSYSTEM_WINDOWS_CUI", f"{prefix} PE subsystem")
        findings.equal(assertions.get("crt_linkage"), "dynamic", f"{prefix} CRT linkage")
    elif target == "wasm32-wasip2":
        findings.equal(assertions.get("wasm_version"), 1, f"{prefix} WASM version")
        findings.equal(assertions.get("wasm_imports"), "none", f"{prefix} WASM imports")
        findings.require(
            "keel_fn_main" in assertions.get("wasm_exports_required", []),
            f"{prefix}: WASM export gate is missing keel_fn_main",
        )

    expected_target = at(expected_fixture, "targets", target, default={})
    findings.require(bool(expected_target), f"{prefix}: missing expected fixture entry")
    if expected_target:
        findings.equal(expected_target.get("arch"), expected["arch"], f"{prefix} fixture arch")
        findings.equal(expected_target.get("os"), expected["os"], f"{prefix} fixture OS")
        findings.equal(
            expected_target.get("pointer_width_bits"),
            expected["pointer_width"],
            f"{prefix} fixture pointer width",
        )
        findings.equal(expected_target.get("endianness"), expected["endianness"], f"{prefix} fixture endianness")
        findings.equal(
            expected_target.get("artifact_format"),
            expected["artifact_format"],
            f"{prefix} fixture artifact format",
        )
        execution = expected_target.get("execution", {})
        if target == "wasm32-wasip2":
            findings.equal(execution.get("kind"), "wasm-export", f"{prefix} fixture execution kind")
            findings.equal(execution.get("export"), "keel_fn_main", f"{prefix} fixture WASM export")
            findings.equal(execution.get("return"), 0, f"{prefix} fixture WASM return")
        else:
            findings.equal(execution.get("kind"), "process", f"{prefix} fixture execution kind")
            findings.equal(execution.get("exit_code"), 0, f"{prefix} fixture exit code")
            findings.equal(execution.get("stdout"), "", f"{prefix} fixture stdout")
            findings.equal(execution.get("stderr"), "", f"{prefix} fixture stderr")


def artifact_kind(format_name: str) -> str:
    return {
        "ELF": "elf",
        "Mach-O": "macho",
        "PE32+": "pe",
        "WASM": "wasm",
    }[format_name]


def check_matrix(
    findings: Findings,
    matrix: dict[str, Any],
    descriptors: dict[str, dict[str, Any]],
    schema: dict[str, Any],
) -> None:
    _schema_validate(findings, "host matrix schema", matrix, schema)
    findings.equal(matrix.get("contract_version"), "0.5.0", "host matrix contract version")
    hosts = matrix.get("hosts", [])
    host_ids = [host.get("id") for host in hosts]
    findings.equal(set(host_ids), set(HOST_TARGETS), "host matrix host set")
    findings.require(len(host_ids) == len(set(host_ids)), "host matrix: duplicate host IDs")
    for host in hosts:
        findings.equal(host.get("target"), host.get("id"), f"host {host.get('id')} target identity")
        family = {
            "darwin": "darwin",
            "linux": "linux",
            "windows": "windows",
        }.get(host.get("family"))
        findings.require(family is not None, f"host {host.get('id')}: unknown family")
        if family is not None:
            findings.equal(host.get("family"), family, f"host {host.get('id')} family")

    rows = matrix.get("rows", [])
    actual: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (row.get("host"), row.get("target"))
        findings.require(key not in actual, f"host matrix: duplicate row {key}")
        actual[key] = row

    expected: dict[tuple[str, str], dict[str, Any]] = {}
    for host in HOST_TARGETS:
        expected[(host, host)] = {
            "build": "native",
            "execute": "native",
        }
        for target in MUSL_TARGETS:
            expected[(host, target)] = {
                "build": "cross",
                "execute": "linux-x86_64" if target.startswith("x86_64") else "linux-aarch64",
            }
        expected[(host, "wasm32-wasip2")] = {
            "build": "cross",
            "execute": "node-v8",
        }
    findings.equal(set(actual), set(expected), "host matrix row set")

    for key, wanted in expected.items():
        row = actual.get(key)
        if row is None:
            continue
        findings.equal(row.get("build"), wanted["build"], f"host matrix {key} build")
        findings.equal(row.get("execute"), wanted["execute"], f"host matrix {key} execute")
        findings.equal(row.get("link"), "embedded-lld", f"host matrix {key} linker")
        findings.equal(row.get("qualification"), "required", f"host matrix {key} qualification")
        target = key[1]
        descriptor = descriptors.get(target)
        if descriptor is None:
            continue
        findings.equal(
            row.get("execute"),
            at(descriptor, "gates", "execute", "runner"),
            f"host matrix {key} descriptor runner",
        )
        if target in MUSL_TARGETS:
            findings.require(
                at(descriptor, "sdk", "mode") == "relocatable",
                f"host matrix {key}: cross musl requires a relocatable SDK",
            )
            findings.require(
                at(descriptor, "sdk", "host_sdk_forbidden") is True,
                f"host matrix {key}: cross musl must forbid the host SDK",
            )
            findings.require(
                row.get("build") == "cross",
                f"host matrix {key}: musl rows must be cross builds",
            )

    for host in HOST_TARGETS:
        descriptor = descriptors.get(host)
        findings.require(descriptor is not None, f"host matrix: missing descriptor for host {host}")
        if descriptor is not None:
            findings.equal(
                at(descriptor, "gates", "execute", "runner"),
                "native",
                f"host {host} native runner",
            )


def check_relocation(
    findings: Findings,
    descriptors: dict[str, dict[str, Any]],
    lock_schema: dict[str, Any],
) -> None:
    for target in MUSL_TARGETS:
        descriptor = descriptors[target]
        with tempfile.TemporaryDirectory(prefix="keel-target-sdk-a-") as first_name:
            first_root = Path(first_name)
            first_bundle = make_fixture_sdk(first_root, descriptor)
            first = discover_sdk(
                descriptor,
                lock_schema,
                flag_root=first_bundle,
                environment={"SYSROOT": str(first_root / "host-sdk")},
            )
            first_contents = {
                role: (
                    path.read_bytes()
                    if path.is_file()
                    else _asset_fingerprint(path, first_bundle)[0]
                )
                for role, path in first["assets"].items()
            }
            findings.require(bool(first["tree_digest"]), f"{target}: relocation fixture produced no digest")
            findings.require(
                all(path.resolve().is_relative_to(first_bundle.resolve()) for path in first["assets"].values()),
                f"{target}: relocated asset escaped its bundle",
            )
        with tempfile.TemporaryDirectory(prefix="keel-target-sdk-b-") as second_name:
            second_root = Path(second_name)
            second_bundle = make_fixture_sdk(second_root, descriptor)
            second = discover_sdk(
                descriptor,
                lock_schema,
                environment={"KEEL_TARGET_SDK": str(second_bundle)},
            )
            findings.equal(first["tree_digest"], second["tree_digest"], f"{target} relocation digest")
            findings.require(
                first_bundle != second_bundle,
                f"{target}: relocation fixture must use different roots",
            )
            serialized = second_bundle / descriptor["sdk"]["lock_name"]
            findings.require(
                str(first_bundle) not in serialized.read_text(encoding="utf-8")
                and str(second_bundle) not in serialized.read_text(encoding="utf-8"),
                f"{target}: SDK lock must not embed a discovery root",
            )
            findings.require(
                all(
                    first_contents[role]
                    == (
                        second["assets"][role].read_bytes()
                        if second["assets"][role].is_file()
                        else _asset_fingerprint(second["assets"][role], second_bundle)[0]
                    )
                    for role in first_contents
                ),
                f"{target}: relocated assets changed content",
            )

        with tempfile.TemporaryDirectory(prefix="keel-target-sdk-prefix-") as prefix_name:
            prefix = Path(prefix_name)
            (prefix / "bin").mkdir(parents=True)
            make_fixture_sdk(prefix / "lib" / "keel" / "sdk", descriptor)
            compiler_relative = discover_sdk(
                descriptor,
                lock_schema,
                compiler_prefix=prefix / "bin",
            )
            findings.equal(
                compiler_relative["tree_digest"],
                first["tree_digest"],
                f"{target} compiler-relative relocation digest",
            )

        try:
            discover_sdk(
                descriptor,
                lock_schema,
                environment={"SYSROOT": "/definitely-not-a-target-sdk"},
            )
        except SdkError as error:
            findings.require(
                "host SDK fallback is forbidden" in str(error),
                f"{target}: host fallback failure must name the denied fallback",
            )
        else:
            findings.require(False, f"{target}: host SDK fallback unexpectedly succeeded")

        with tempfile.TemporaryDirectory(prefix="keel-target-sdk-bad-") as bad_name:
            bad_root = Path(bad_name)
            bad_bundle = make_fixture_sdk(bad_root, descriptor)
            first_asset = sorted(
                (path for path in bad_bundle.rglob("*") if path.is_file()),
                key=lambda path: path.as_posix(),
            )[0]
            first_asset.write_bytes(first_asset.read_bytes() + b"corrupt")
            try:
                discover_sdk(descriptor, lock_schema, flag_root=bad_bundle)
            except SdkError:
                findings.require(True, f"{target}: digest drift is rejected")
            else:
                findings.require(False, f"{target}: digest drift was accepted")

        with tempfile.TemporaryDirectory(prefix="keel-target-sdk-missing-") as missing_name:
            missing_root = Path(missing_name)
            missing_bundle = make_fixture_sdk(missing_root, descriptor)
            lock = load_json(missing_bundle / descriptor["sdk"]["lock_name"])
            missing_record = next(asset for asset in lock["assets"] if asset["kind"] == "archive")
            (missing_bundle / missing_record["path"]).unlink()
            try:
                discover_sdk(descriptor, lock_schema, flag_root=missing_bundle)
            except SdkError:
                findings.require(True, f"{target}: missing role is rejected")
            else:
                findings.require(False, f"{target}: missing role was accepted")

        with tempfile.TemporaryDirectory(prefix="keel-target-sdk-escape-") as escape_name:
            escape_root = Path(escape_name)
            escape_bundle = make_fixture_sdk(escape_root, descriptor)
            lock_path = escape_bundle / descriptor["sdk"]["lock_name"]
            lock = load_json(lock_path)
            lock["assets"][0]["path"] = "../escape"
            lock_path.write_text(json.dumps(lock), encoding="utf-8")
            try:
                discover_sdk(descriptor, lock_schema, flag_root=escape_bundle)
            except SdkError:
                findings.require(True, f"{target}: path traversal is rejected")
            else:
                findings.require(False, f"{target}: path traversal was accepted")


def check_reference_sources(findings: Findings, root: Path) -> None:
    fixture = root / "fixtures" / "reference.keel"
    harness = root / "fixtures" / "run_wasm.mjs"
    findings.require(fixture.is_file(), "reference fixture source is missing")
    findings.require(harness.is_file(), "WASM execution harness is missing")
    if fixture.is_file():
        source = fixture.read_text(encoding="utf-8")
        for predicate in (
            "sizeof[usize]",
            "alignof[usize]",
            'target_arch: "x86_64"',
            'target_arch: "aarch64"',
            'target_arch: "wasm32"',
            'target_os: "macos"',
            'target_os: "linux"',
            'target_os: "windows"',
            'target_os: "wasip2"',
            "fn main() -> i64",
        ):
            findings.require(predicate in source, f"reference fixture must contain {predicate!r}")
    if harness.is_file():
        source = harness.read_text(encoding="utf-8")
        findings.require("WebAssembly.Module.imports" in source, "WASM harness must inspect imports")
        findings.require("options.exportName" in source, "WASM harness must invoke an explicit export")


def _read_uleb(data: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while offset < len(data):
        item = data[offset]
        offset += 1
        result |= (item & 0x7F) << shift
        if item & 0x80 == 0:
            return result, offset
        shift += 7
        if shift > 63:
            break
    raise ValueError("invalid unsigned LEB128 value")


def _read_wasm_name(data: bytes, offset: int, end: int) -> tuple[str, int]:
    length, offset = _read_uleb(data, offset)
    next_offset = offset + length
    if next_offset > end:
        raise ValueError("WASM name extends past its section")
    try:
        value = data[offset:next_offset].decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("WASM name is not UTF-8") from error
    return value, next_offset


def parse_wasm_artifact(data: bytes) -> dict[str, Any]:
    if len(data) < 8 or data[:4] != b"\0asm":
        raise ValueError("missing WebAssembly magic")
    version = struct.unpack_from("<I", data, 4)[0]
    offset = 8
    imports = 0
    exports: dict[str, int] = {}
    while offset < len(data):
        section_id = data[offset]
        offset += 1
        size, offset = _read_uleb(data, offset)
        end = offset + size
        if end > len(data):
            raise ValueError("WASM section extends past the file")
        if section_id == 2:
            imports, _ = _read_uleb(data, offset)
        elif section_id == 7:
            count, cursor = _read_uleb(data, offset)
            for _ in range(count):
                name, cursor = _read_wasm_name(data, cursor, end)
                if cursor >= end:
                    raise ValueError("truncated WASM export descriptor")
                kind = data[cursor]
                cursor += 1
                _, cursor = _read_uleb(data, cursor)
                if name in exports:
                    raise ValueError(f"duplicate WASM export {name!r}")
                exports[name] = kind
            if cursor != end:
                raise ValueError("invalid WASM export section size")
        offset = end
    return {
        "artifact_kind": "wasm",
        "version": version,
        "imports": imports,
        "exports": list(exports),
        "export_kinds": exports,
    }


def parse_elf_artifact(data: bytes) -> dict[str, Any]:
    if len(data) < 64 or data[:4] != b"\x7fELF":
        raise ValueError("missing ELF magic")
    elf_class = data[4]
    elf_data = data[5]
    if elf_class != 2 or elf_data != 1:
        raise ValueError("only little-endian ELF64 is valid for these targets")
    endian = "<"
    e_type = struct.unpack_from(f"{endian}H", data, 16)[0]
    machine = struct.unpack_from(f"{endian}H", data, 18)[0]
    phoff = struct.unpack_from(f"{endian}Q", data, 32)[0]
    phentsize = struct.unpack_from(f"{endian}H", data, 54)[0]
    phnum = struct.unpack_from(f"{endian}H", data, 56)[0]
    if phentsize < 56 or phoff + phentsize * phnum > len(data):
        raise ValueError("truncated ELF program header table")

    loads: list[tuple[int, int, int]] = []
    interp = False
    dynamic: tuple[int, int] | None = None
    for index in range(phnum):
        base = phoff + index * phentsize
        p_type = struct.unpack_from(f"{endian}I", data, base)[0]
        p_offset = struct.unpack_from(f"{endian}Q", data, base + 8)[0]
        p_vaddr = struct.unpack_from(f"{endian}Q", data, base + 16)[0]
        p_filesz = struct.unpack_from(f"{endian}Q", data, base + 32)[0]
        if p_type == 1:
            loads.append((p_offset, p_vaddr, p_filesz))
        elif p_type == 2:
            dynamic = (p_offset, p_filesz)
        elif p_type == 3:
            interp = True

    def virtual_to_file(address: int) -> int | None:
        for file_offset, virtual, size in loads:
            if virtual <= address < virtual + size:
                return file_offset + address - virtual
        return None

    needed: list[str] = []
    if dynamic is not None:
        dynamic_offset, dynamic_size = dynamic
        if dynamic_offset + dynamic_size > len(data):
            raise ValueError("truncated ELF dynamic section")
        needed_offsets: list[int] = []
        strtab = None
        strsz = 0
        for offset in range(dynamic_offset, dynamic_offset + dynamic_size, 16):
            if offset + 16 > len(data):
                break
            tag, value = struct.unpack_from(f"{endian}QQ", data, offset)
            if tag == 0:
                break
            if tag == 1:
                needed_offsets.append(value)
            elif tag == 5:
                strtab = value
            elif tag == 10:
                strsz = value
        if needed_offsets:
            if strtab is None:
                raise ValueError("ELF DT_NEEDED has no DT_STRTAB")
            table = virtual_to_file(strtab)
            if table is None or table + strsz > len(data):
                raise ValueError("ELF string table is not file-backed")
            for relative in needed_offsets:
                if relative >= strsz:
                    raise ValueError("ELF DT_NEEDED string offset is out of range")
                start = table + relative
                stop = data.find(b"\0", start, table + strsz)
                if stop < 0:
                    raise ValueError("unterminated ELF DT_NEEDED string")
                needed.append(data[start:stop].decode("utf-8", errors="replace"))

    machine_name = {
        62: "EM_X86_64",
        183: "EM_AARCH64",
    }.get(machine, f"EM_{machine}")
    type_name = {
        2: "ET_EXEC",
        3: "ET_DYN",
    }.get(e_type, f"ET_{e_type}")
    return {
        "artifact_kind": "elf",
        "elf_class": 64,
        "endianness": "little",
        "machine": machine_name,
        "elf_type": type_name,
        "pt_interp": interp,
        "dynamic_entries": dynamic is not None,
        "needed": sorted(needed),
        "static": not interp and dynamic is None,
    }


def parse_macho_artifact(data: bytes) -> dict[str, Any]:
    if len(data) < 32:
        raise ValueError("truncated Mach-O header")
    magic = struct.unpack_from("<I", data, 0)[0]
    if magic != 0xFEEDFACF:
        raise ValueError("expected little-endian 64-bit Mach-O")
    cputype = struct.unpack_from("<i", data, 4)[0]
    filetype = struct.unpack_from("<I", data, 12)[0]
    ncmds = struct.unpack_from("<I", data, 16)[0]
    offset = 32
    dylibs: list[str] = []
    for _ in range(ncmds):
        if offset + 8 > len(data):
            raise ValueError("truncated Mach-O load command")
        command, command_size = struct.unpack_from("<II", data, offset)
        if command_size < 8 or offset + command_size > len(data):
            raise ValueError("invalid Mach-O load command size")
        if command == 0xC:
            if command_size < 24:
                raise ValueError("invalid LC_LOAD_DYLIB command")
            name_offset = struct.unpack_from("<I", data, offset + 8)[0]
            name_start = offset + name_offset
            name_end = data.find(b"\0", name_start, offset + command_size)
            if name_start < offset or name_end < 0:
                raise ValueError("invalid Mach-O dylib name")
            dylibs.append(data[name_start:name_end].decode("utf-8", errors="replace"))
        offset += command_size
    cpu = {
        0x01000007: "CPU_TYPE_X86_64",
        0x0100000C: "CPU_TYPE_ARM64",
    }.get(cputype, f"CPU_TYPE_{cputype}")
    file_type = {
        2: "MH_EXECUTE",
        6: "MH_DYLIB",
    }.get(filetype, f"MH_{filetype}")
    return {
        "artifact_kind": "macho",
        "macho_filetype": file_type,
        "macho_cpu": cpu,
        "dylibs": sorted(dylibs),
    }


def _pe_imports(data: bytes, optional: int, optional_size: int, section_count: int) -> list[str]:
    # PE32+ stores the directory count at offset 108 and the import entry at 120.
    if optional_size < 112:
        raise ValueError("truncated PE32+ data directory count")
    directory_count = struct.unpack_from("<I", data, optional + 108)[0]
    if directory_count > (optional_size - 112) // 8:
        raise ValueError("truncated PE32+ data directories")
    if directory_count < 2:
        return []
    import_rva, import_size = struct.unpack_from("<II", data, optional + 120)
    if import_rva == import_size == 0:
        return []
    if not import_rva or import_size < 20:
        raise ValueError("invalid PE import directory")

    section_table = optional + optional_size
    if section_table + 40 * section_count > len(data):
        raise ValueError("truncated PE section table")
    sections = [
        struct.unpack_from("<III", data, section_table + 40 * i + 12)
        for i in range(section_count)
    ]

    def file_span(rva: int, size: int) -> tuple[int, int]:
        for section_rva, raw_size, raw_start in sections:
            delta = rva - section_rva
            if 0 <= delta and delta + size <= raw_size:
                raw_end = raw_start + raw_size
                if raw_end > len(data):
                    raise ValueError("truncated PE section data")
                return raw_start + delta, raw_end
        raise ValueError(f"PE import RVA 0x{rva:x} has no file-backed section")

    offset, _ = file_span(import_rva, import_size)
    imports = []
    for cursor in range(offset, offset + import_size - 19, 20):
        entry = struct.unpack_from("<IIIII", data, cursor)
        if not any(entry):
            return imports
        name_rva = entry[3]
        if not name_rva:
            raise ValueError("missing PE import DLL name RVA")
        start, limit = file_span(name_rva, 1)
        end = data.find(b"\0", start, limit)
        if end <= start:
            raise ValueError("missing or unterminated PE import DLL name")
        try:
            imports.append(data[start:end].decode("ascii").lower())
        except UnicodeDecodeError as error:
            raise ValueError("PE import DLL name is not ASCII") from error
    raise ValueError("unterminated PE import directory")


def parse_pe_artifact(data: bytes) -> dict[str, Any]:
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise ValueError("missing DOS MZ header")
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 24 > len(data) or data[pe_offset : pe_offset + 4] != b"PE\0\0":
        raise ValueError("missing PE signature")
    machine, section_count = struct.unpack_from("<HH", data, pe_offset + 4)
    optional_size = struct.unpack_from("<H", data, pe_offset + 20)[0]
    optional = pe_offset + 24
    if optional_size < 70 or optional + optional_size > len(data):
        raise ValueError("truncated PE optional header")
    if struct.unpack_from("<H", data, optional)[0] != 0x20B:
        raise ValueError("expected PE32+ optional header")
    subsystem = struct.unpack_from("<H", data, optional + 68)[0]
    return {
        "artifact_kind": "pe",
        "pe_machine": {
            0x8664: "IMAGE_FILE_MACHINE_AMD64",
        }.get(machine, f"IMAGE_FILE_MACHINE_{machine:04X}"),
        "pe_subsystem": {
            3: "IMAGE_SUBSYSTEM_WINDOWS_CUI",
        }.get(subsystem, f"IMAGE_SUBSYSTEM_{subsystem}"),
        "imports": _pe_imports(data, optional, optional_size, section_count),
    }


def inspect_artifact(path: Path, kind: str) -> dict[str, Any]:
    data = path.read_bytes()
    if kind == "elf":
        return parse_elf_artifact(data)
    if kind == "macho":
        return parse_macho_artifact(data)
    if kind == "pe":
        return parse_pe_artifact(data)
    if kind == "wasm":
        return parse_wasm_artifact(data)
    raise ValueError(f"unknown artifact kind {kind!r}")


def artifact_path(root: Path, target: str, descriptor: dict[str, Any]) -> Path:
    if target == "wasm32-wasip2":
        name = "reference.wasm"
    elif target == "x86_64-pc-windows-msvc":
        name = "reference.exe"
    else:
        name = "reference"
    return root / target / name


def check_artifact(
    findings: Findings,
    target: str,
    descriptor: dict[str, Any],
    artifact: Path,
) -> None:
    prefix = f"artifact {target}"
    findings.require(artifact.is_file(), f"{prefix}: missing {artifact}")
    if not artifact.is_file():
        return
    assertions = at(descriptor, "gates", "link", "assertions", default={})
    kind = assertions.get("artifact_kind")
    findings.require(artifact.stat().st_size > 0, f"{prefix}: artifact is empty")
    try:
        info = inspect_artifact(artifact, kind)
    except (OSError, ValueError, struct.error) as error:
        findings.require(False, f"{prefix}: cannot inspect artifact: {error}")
        return

    findings.equal(info.get("artifact_kind"), kind, f"{prefix} kind")
    if kind == "elf":
        findings.equal(info["elf_class"], assertions.get("elf_class"), f"{prefix} class")
        findings.equal(info["endianness"], assertions.get("endianness"), f"{prefix} endianness")
        findings.equal(info["machine"], assertions.get("machine"), f"{prefix} machine")
        findings.equal(info["elf_type"], assertions.get("elf_type"), f"{prefix} type")
        findings.equal(
            "present" if info["pt_interp"] else "absent",
            assertions.get("pt_interp"),
            f"{prefix} interpreter",
        )
        findings.equal(
            "present" if info["dynamic_entries"] else "absent",
            assertions.get("dynamic_entries"),
            f"{prefix} dynamic section",
        )
        findings.equal(info["static"], assertions.get("static"), f"{prefix} static linkage")
        allowlist = set(assertions.get("needed_allowlist", []))
        findings.require(
            set(info["needed"]) <= allowlist,
            f"{prefix}: unexpected dynamic dependencies {sorted(set(info['needed']) - allowlist)}",
        )
    elif kind == "macho":
        findings.equal(info["macho_filetype"], assertions.get("macho_filetype"), f"{prefix} Mach-O type")
        findings.equal(info["macho_cpu"], assertions.get("macho_cpu"), f"{prefix} Mach-O CPU")
        allowlist = set(assertions.get("dylib_allowlist", []))
        findings.require(
            set(info["dylibs"]) <= allowlist,
            f"{prefix}: unexpected dylibs {sorted(set(info['dylibs']) - allowlist)}",
        )
    elif kind == "pe":
        findings.equal(info["pe_machine"], assertions.get("pe_machine"), f"{prefix} PE machine")
        findings.equal(info["pe_subsystem"], assertions.get("pe_subsystem"), f"{prefix} PE subsystem")
        if assertions.get("crt_linkage") == "dynamic":
            findings.require(
                any(
                    dll in ("ucrtbase.dll", "ucrtbased.dll") or re.fullmatch(r"api-ms-win-crt-[a-z0-9-]+\.dll", dll)
                    for dll in info["imports"]
                ),
                f"{prefix}: missing dynamic UCRT import (found {info['imports']})",
            )
    elif kind == "wasm":
        findings.equal(info["version"], assertions.get("wasm_version"), f"{prefix} WASM version")
        if assertions.get("wasm_imports") == "none":
            findings.equal(info["imports"], 0, f"{prefix} WASM imports")
        required_exports = set(assertions.get("wasm_exports_required", []))
        function_exports = {name for name, export_kind in info["export_kinds"].items() if export_kind == 0}
        findings.require(
            required_exports <= function_exports,
            f"{prefix}: missing WASM function exports {sorted(required_exports - function_exports)}",
        )


def check_artifact_root(
    findings: Findings,
    contract: Contract,
    artifact_root: Path,
    targets: Iterable[str],
) -> None:
    for target in targets:
        descriptor = contract.descriptors.get(target)
        if descriptor is None:
            findings.require(False, f"artifact target {target} has no descriptor")
            continue
        check_artifact(findings, target, descriptor, artifact_path(artifact_root, target, descriptor))


@dataclass
class Contract:
    root: Path
    descriptors: dict[str, dict[str, Any]] = field(default_factory=dict)
    expected: dict[str, Any] = field(default_factory=dict)
    matrix: dict[str, Any] = field(default_factory=dict)


def verify_contract(root: Path = ROOT) -> tuple[Findings, Contract]:
    findings = Findings()
    contract = Contract(root=root)
    schema_dir = root / "schema"
    target_schema_path = schema_dir / "target-descriptor.schema.json"
    matrix_schema_path = schema_dir / "host-target-matrix.schema.json"
    sdk_schema_path = schema_dir / "sdk-lock.schema.json"
    expected_schema_path = schema_dir / "fixture-expectations.schema.json"

    schemas: dict[str, dict[str, Any]] = {}
    for name, path in (
        ("target", target_schema_path),
        ("matrix", matrix_schema_path),
        ("sdk", sdk_schema_path),
        ("expected", expected_schema_path),
    ):
        try:
            schemas[name] = load_json(path)
            findings.require(isinstance(schemas[name], dict), f"{path.name}: schema must be an object")
        except (OSError, json.JSONDecodeError) as error:
            findings.require(False, f"{path}: cannot load schema: {error}")
    if len(schemas) != 4:
        return findings, contract

    target_dir = root / "targets"
    paths = sorted(target_dir.glob("*.json"))
    file_ids = {path.stem for path in paths}
    findings.equal(file_ids, set(REQUIRED_TARGETS), "target descriptor file set")
    aliases: dict[str, str] = {}
    for path in paths:
        try:
            descriptor = load_json(path)
        except (OSError, json.JSONDecodeError) as error:
            findings.require(False, f"{path}: cannot load descriptor: {error}")
            continue
        if not isinstance(descriptor, dict):
            findings.require(False, f"{path}: descriptor must be an object")
            continue
        target = descriptor.get("id")
        findings.equal(path.stem, target, f"{path.name} filename")
        if target in contract.descriptors:
            findings.require(False, f"{path}: duplicate target id {target!r}")
            continue
        contract.descriptors[target] = descriptor
        for alias in descriptor.get("aliases", []):
            if alias in aliases:
                findings.require(False, f"alias {alias!r} is used by {aliases[alias]} and {target}")
            aliases[alias] = target

    expected_path = root / "fixtures" / "reference.expected.json"
    try:
        contract.expected = load_json(expected_path)
        _schema_validate(findings, "reference expectations schema", contract.expected, schemas["expected"])
        findings.equal(
            set(at(contract.expected, "targets", default={})),
            set(REQUIRED_TARGETS),
            "reference expectation target set",
        )
        findings.equal(at(contract.expected, "fixture"), "fixtures/reference.keel", "reference fixture path")
    except (OSError, json.JSONDecodeError) as error:
        findings.require(False, f"{expected_path}: cannot load expected fixture: {error}")

    for target in REQUIRED_TARGETS:
        descriptor = contract.descriptors.get(target)
        if descriptor is None:
            findings.require(False, f"missing descriptor for required target {target}")
            continue
        check_descriptor(findings, root, descriptor, contract.expected, schemas["target"])

    matrix_path = root / "host-target-matrix.json"
    try:
        contract.matrix = load_json(matrix_path)
        check_matrix(findings, contract.matrix, contract.descriptors, schemas["matrix"])
    except (OSError, json.JSONDecodeError) as error:
        findings.require(False, f"{matrix_path}: cannot load host matrix: {error}")

    check_reference_sources(findings, root)
    try:
        check_relocation(findings, contract.descriptors, schemas["sdk"])
    except (KeyError, OSError, SdkError) as error:
        findings.require(False, f"relocation gate failed: {error}")

    findings.require(len(contract.descriptors) == len(REQUIRED_TARGETS), "canonical target count")
    findings.require(len(MUSL_TARGETS) == 2, "static musl target count")
    return findings, contract


def print_report(findings: Findings, contract: Contract, as_json: bool, verbose: bool) -> int:
    if as_json:
        payload = {
            "ok": not findings.errors,
            "checks": findings.checks,
            "targets": sorted(contract.descriptors),
            "errors": findings.errors,
        }
        print(json.dumps(payload, indent=2))
    elif findings.errors:
        print(f"FAIL contracts/targets: {len(findings.errors)} of {findings.checks} checks failed")
        for error in findings.errors:
            print(f"- {error}")
    else:
        if verbose:
            print("PASS target descriptor schema and canonical identity")
            print("PASS static musl linker, CRT, libc, and executable gates")
            print("PASS relocatable SDK discovery, containment, and digest checks")
            print("PASS host/target matrix consistency")
            print("PASS reference fixture expectations")
        print(
            "PASS contracts/targets: "
            f"{len(contract.descriptors)} descriptors, "
            f"{len(MUSL_TARGETS)} static musl targets, "
            f"{len(HOST_TARGETS)} hosts, "
            f"{len(at(contract.matrix, 'rows', default=[]))} matrix rows, "
            f"{findings.checks} checks"
        )
    return 0 if not findings.errors else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="contract root (default: this directory)")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable report")
    parser.add_argument("--verbose", action="store_true", help="print each passing gate family")
    parser.add_argument("--keelc", type=Path, help="compare the compiler's version banner with the declared minimum")
    parser.add_argument("--llvm-ir", type=Path, help="check compiler-produced module flags in <dir>/<target>/reference.ll")
    parser.add_argument(
        "--artifacts",
        type=Path,
        help="also inspect built reference artifacts under <dir>/<target>/",
    )
    parser.add_argument(
        "--target",
        action="append",
        choices=REQUIRED_TARGETS,
        help="limit evidence checks to this target (repeatable)",
    )
    args = parser.parse_args(argv)
    if args.target and not (args.artifacts or args.llvm_ir or args.keelc):
        parser.error("--target requires --artifacts, --llvm-ir, or --keelc")
    findings, contract = verify_contract(args.root.resolve())
    targets = args.target or REQUIRED_TARGETS
    if args.keelc is not None and not findings.errors:
        try:
            result = subprocess.run(
                [str(args.keelc.resolve()), *COMPILER_PROBE[1:]],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, UnicodeError, subprocess.SubprocessError) as error:
            findings.require(False, f"compiler version probe failed: {error}")
        else:
            for target in targets:
                check_compiler_version(findings, contract.descriptors[target], result.stdout)
    if args.llvm_ir is not None:
        for target in targets:
            if target in contract.descriptors:
                check_llvm_ir(findings, contract.descriptors[target], args.llvm_ir / target / "reference.ll")
    if args.artifacts is not None:
        check_artifact_root(
            findings,
            contract,
            args.artifacts.resolve(),
            targets,
        )
    return print_report(findings, contract, args.json, args.verbose)


if __name__ == "__main__":
    sys.exit(main())
