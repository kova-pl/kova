#!/usr/bin/env python3
"""Validator and glue generator for typed JS/Wasm ABI exports (KOV-698 / Web C4)."""

from __future__ import annotations


class WasmAbiGenError(Exception):
    def __init__(self, code: str, symbol: str, message: str) -> None:
        super().__init__(f"[{code}] {symbol}: {message}")
        self.code = code


def generate_wasm_abi_descriptor(spec: dict) -> dict:
    name = spec["export_name"]
    if spec.get("abi_version", 1) != 1:
        raise WasmAbiGenError("KC4_0003", name, "Unsupported ABI version")
    if spec.get("touches_dom_directly_from_wasm"):
        raise WasmAbiGenError("KC4_0004", name, "Wasm cannot touch DOM directly; JS holds UI authority")
    if spec.get("call_kind") == "sync" and spec.get("may_suspend"):
        raise WasmAbiGenError("KC4_0002", name, "Sync ABI cannot wrap may_suspend export")
    if spec.get("has_js_fallback") and not spec.get("js_fallback_verified_equivalent"):
        raise WasmAbiGenError("KC4_0001", name, "Unverified JS fallback is forbidden")
    return {
        "schema_version": "kova-wasm-abi.v1",
        "export_name": name,
        "call_kind": spec["call_kind"],
        "i64_wire_type": "BigInt",
        "dom_authority": "js_host_only",
    }
