#!/usr/bin/env python3
"""Validate Kovar FunctionArtifact v0.1 JSON fixtures and D1 ABI/capability matrices.

Implemented strictly with the Python 3.11 standard library so CI, Swarm workers,
and isolated research harnesses can verify D1 contract invariants with zero external deps.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any


SHA256_TAG_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
ITEM_ID_RE = re.compile(r"^item:[a-z0-9_.:#$]+$")
INST_ID_RE = re.compile(r"^inst:[a-z0-9_.:#$\[\],-]+$")
GROUP_ID_RE = re.compile(r"^grp:[a-z0-9_.:#$\[\],-]+$")
SREG_ID_RE = re.compile(r"^sreg:[0-9]+$")
MBB_ID_RE = re.compile(r"^mbb:[0-9]+$")

# Patterns forbidden inside cacheable FunctionArtifacts (worktree paths & live pointers).
FORBIDDEN_WORKTREE_PATTERNS = (
    re.compile(r"(^|[\s\"'])/(Users|home|working_dir|tmp|var/folders|private/tmp)/"),
    re.compile(r"[A-Za-z]:\\\\"),
    re.compile(r"^file://"),
)
FORBIDDEN_PROCESS_ADDR_RE = re.compile(r"\b0x(?:7f|55|56)[0-9a-fA-F]{8,12}\b")

VALID_GRANULARITIES = {
    "function",
    "closure_entry",
    "coroutine_ramp",
    "coroutine_resume",
    "coroutine_destroy",
    "evacuation_thunk",
    "cleanup_callback",
}

TARGET_CONVENTIONS: dict[str, tuple[str, str, str, str, bool]] = {
    # triple -> (arch, os, env, object_format, red_zone_allowed_by_abi)
    "x86_64-unknown-linux-gnu": ("x86_64", "linux", "gnu", "elf64", True),
    "aarch64-unknown-linux-gnu": ("aarch64", "linux", "gnu", "elf64", False),
    "aarch64-apple-darwin": ("aarch64", "macos", "none", "macho64", True),
    "x86_64-apple-darwin": ("x86_64", "macos", "none", "macho64", True),
    "x86_64-pc-windows-msvc": ("x86_64", "windows", "msvc", "coff64", False),
    "aarch64-pc-windows-msvc": ("aarch64", "windows", "msvc", "coff64", False),
}

EXPECTED_CC_BY_TRIPLE: dict[str, set[str]] = {
    "x86_64-unknown-linux-gnu": {"sysv64", "kovar_internal_v0"},
    "aarch64-unknown-linux-gnu": {"aapcs64", "kovar_internal_v0"},
    "aarch64-apple-darwin": {"darwinpcs", "kovar_internal_v0"},
    "x86_64-apple-darwin": {"sysv64", "kovar_internal_v0"},
    "x86_64-pc-windows-msvc": {"win64", "kovar_internal_v0"},
    "aarch64-pc-windows-msvc": {"win64", "kovar_internal_v0"},
}


def _scan_hygiene_violations(value: Any, path: str = "$") -> list[str]:
    """Ensure no host worktree paths or raw process addresses leak into artifacts."""
    errors: list[str] = []
    if isinstance(value, str):
        for pat in FORBIDDEN_WORKTREE_PATTERNS:
            if pat.search(value):
                errors.append(f"{path}: forbidden host worktree path leak in '{value}'")
                break
        if FORBIDDEN_PROCESS_ADDR_RE.search(value):
            errors.append(f"{path}: forbidden live process address leak in '{value}'")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            errors.extend(_scan_hygiene_violations(item, f"{path}[{idx}]"))
    elif isinstance(value, dict):
        for k, v in value.items():
            errors.extend(_scan_hygiene_violations(v, f"{path}.{k}"))
    return errors


def validate_function_artifact(data: dict[str, Any]) -> list[str]:
    """Validate all structural and semantic invariants of a FunctionArtifact v0.1 dict."""
    errors: list[str] = []
    if data.get("schema_version") != "kovar.native.function-artifact.v0.1":
        errors.append("schema_version must equal 'kovar.native.function-artifact.v0.1'")

    required_top = (
        "schema_version",
        "granularity",
        "identity",
        "producer",
        "target",
        "contracts",
        "payload",
        "dependency_summary",
        "grouping",
    )
    for key in required_top:
        if key not in data:
            errors.append(f"missing top-level field '{key}'")
    if errors:
        return errors

    errors.extend(_scan_hygiene_violations(data))

    granularity = data["granularity"]
    if granularity not in VALID_GRANULARITIES:
        errors.append(f"invalid granularity '{granularity}'; machine basic blocks or source blocks cannot be standalone artifacts")

    # 1. Identity separation checks.
    ident = data["identity"]
    for req in (
        "logical_item_id",
        "instance_id",
        "symbol_name",
        "symbol_visibility",
        "linkage_kind",
        "body_revision",
        "public_contract_digest",
        "action_key",
        "artifact_digest",
    ):
        if req not in ident:
            errors.append(f"identity missing '{req}'")
    if errors:
        return errors

    logical_id = str(ident["logical_item_id"])
    instance_id = str(ident["instance_id"])
    if not ITEM_ID_RE.match(logical_id):
        errors.append(f"identity.logical_item_id '{logical_id}' must match {ITEM_ID_RE.pattern}")
    if not INST_ID_RE.match(instance_id):
        errors.append(f"identity.instance_id '{instance_id}' must match {INST_ID_RE.pattern}")

    for digest_key in ("body_revision", "public_contract_digest", "action_key", "artifact_digest"):
        dval = str(ident[digest_key])
        if not SHA256_TAG_RE.match(dval):
            errors.append(f"identity.{digest_key} must be sha256:<64-hex>")
        else:
            raw_hex = dval.split(":", 1)[1][:16]
            if raw_hex in logical_id or raw_hex in instance_id:
                errors.append(
                    f"identity.{digest_key} content hash fragment leaked into stable logical_item_id or instance_id"
                )

    # 2. Producer checks.
    prod = data["producer"]
    if prod.get("backend_kind") not in {"kovar-native-direct", "llvm-bridge"}:
        errors.append("producer.backend_kind must be 'kovar-native-direct' or 'llvm-bridge'")
    if not HEX40_RE.match(str(prod.get("compiler_revision", ""))):
        errors.append("producer.compiler_revision must be a 40-char lowercase hex commit SHA")
    if prod.get("lowering_contract_version") != "lowered-function.v0.1":
        errors.append("producer.lowering_contract_version must equal 'lowered-function.v0.1'")
    if not isinstance(prod.get("local_passes"), list):
        errors.append("producer.local_passes must be a list")

    # 3. Target & ABI consistency checks.
    target = data["target"]
    triple = str(target.get("triple", ""))
    if triple not in TARGET_CONVENTIONS:
        errors.append(f"target.triple '{triple}' is not in registered D1 target matrix")
    else:
        exp_arch, exp_os, exp_env, exp_obj, abi_allows_red_zone = TARGET_CONVENTIONS[triple]
        if target.get("arch") != exp_arch:
            errors.append(f"target.arch '{target.get('arch')}' mismatches '{exp_arch}' for {triple}")
        if target.get("os") != exp_os:
            errors.append(f"target.os '{target.get('os')}' mismatches '{exp_os}' for {triple}")
        if target.get("env") != exp_env:
            errors.append(f"target.env '{target.get('env')}' mismatches '{exp_env}' for {triple}")
        if target.get("object_format") != exp_obj:
            errors.append(f"target.object_format '{target.get('object_format')}' mismatches '{exp_obj}' for {triple}")
        if target.get("red_zone_allowed") is True and not abi_allows_red_zone:
            errors.append(f"target.red_zone_allowed cannot be true on {triple}")
        if target.get("calling_convention") not in EXPECTED_CC_BY_TRIPLE[triple]:
            errors.append(
                f"target.calling_convention '{target.get('calling_convention')}' invalid for {triple}"
            )

    # 4. Contracts: ABI signature, hidden params, layout, cleanup, closure, coroutine, coverage.
    contracts = data["contracts"]
    abi = contracts.get("abi_signature", {})
    src_sig_dig = str(abi.get("source_signature_digest", ""))
    abi_sig_dig = str(abi.get("abi_signature_digest", ""))
    if not SHA256_TAG_RE.match(src_sig_dig):
        errors.append("contracts.abi_signature.source_signature_digest must be sha256:<64-hex>")
    if not SHA256_TAG_RE.match(abi_sig_dig):
        errors.append("contracts.abi_signature.abi_signature_digest must be sha256:<64-hex>")
    if src_sig_dig == abi_sig_dig:
        errors.append(
            "contracts.abi_signature.abi_signature_digest must incorporate target CC, layout, and hidden params rather than duplicating source_signature_digest"
        )

    hidden_roles = [hp.get("role") for hp in abi.get("hidden_params", []) if isinstance(hp, dict)]
    ret_kind = abi.get("return_classification", {}).get("kind")
    if ret_kind == "HiddenSret" and "sret_ptr" not in hidden_roles:
        errors.append("return_classification.kind='HiddenSret' requires an explicit 'sret_ptr' entry in hidden_params")
    if "sret_ptr" in hidden_roles and ret_kind != "HiddenSret":
        errors.append("hidden_params contains 'sret_ptr' but return_classification.kind is not 'HiddenSret'")

    if granularity == "closure_entry":
        if "closure_env_ptr" not in hidden_roles:
            errors.append("closure_entry artifact must declare 'closure_env_ptr' in hidden_params")
        if not isinstance(contracts.get("closure_descriptor"), dict):
            errors.append("closure_entry artifact requires a non-null contracts.closure_descriptor")

    if granularity.startswith("coroutine_"):
        if not isinstance(contracts.get("coroutine_descriptor"), dict):
            errors.append(f"{granularity} artifact requires a non-null contracts.coroutine_descriptor")

    rt_proto = contracts.get("runtime_protocol", {})
    if rt_proto.get("cleanup_chain_protocol") == "unwind_chain_4word_header_v1":
        if not isinstance(contracts.get("cleanup_descriptor"), dict):
            errors.append(
                "cleanup_chain_protocol='unwind_chain_4word_header_v1' requires a non-null contracts.cleanup_descriptor"
            )

    # Validate layout descriptors.
    layouts = contracts.get("layout_descriptors", [])
    if not isinstance(layouts, list) or not layouts:
        errors.append("contracts.layout_descriptors must be a non-empty list")
    else:
        for ldesc in layouts:
            if not SHA256_TAG_RE.match(str(ldesc.get("layout_digest", ""))):
                errors.append(f"layout_descriptor for {ldesc.get('type_ref')} missing valid layout_digest")

    coverage = contracts.get("semantic_coverage", {})
    cov_status = coverage.get("status")
    if cov_status not in {"supported", "experimental", "unsupported", "unimplemented"}:
        errors.append(f"invalid semantic_coverage.status '{cov_status}'")
    if coverage.get("silent_llvm_fallback_forbidden") is not True:
        errors.append("semantic_coverage.silent_llvm_fallback_forbidden must be true")

    # 5. Payload & three-granularity source_map invariants.
    payload = data["payload"]
    code_sections = payload.get("code_sections", [])
    if cov_status in {"unsupported", "unimplemented"}:
        if code_sections:
            errors.append(
                f"semantic_coverage.status='{cov_status}' must keep payload.code_sections empty (no fabricated machine code)"
            )
        if not coverage.get("unsupported_features"):
            errors.append(f"semantic_coverage.status='{cov_status}' must list unsupported_features")
        if not coverage.get("followup_issue_or_experiment"):
            errors.append(
                f"semantic_coverage.status='{cov_status}' must cite followup_issue_or_experiment"
            )
    else:
        if not code_sections:
            errors.append(f"semantic_coverage.status='{cov_status}' requires non-empty payload.code_sections")

    smap = payload.get("source_map", {})
    logical_src = str(smap.get("logical_source_id", ""))
    if not logical_src or logical_src.startswith("/") or ".." in logical_src:
        errors.append("payload.source_map.logical_source_id must be a clean package-relative logical path")

    regions = smap.get("regions", [])
    region_ids: set[str] = set()
    for reg in regions:
        rid = str(reg.get("region_id", ""))
        if not SREG_ID_RE.match(rid):
            errors.append(f"invalid source region_id '{rid}'")
        region_ids.add(rid)
        if int(reg.get("line_end", 0)) < int(reg.get("line_start", 1)):
            errors.append(f"source region {rid}: line_end < line_start")

    mbbs = smap.get("machine_blocks", [])
    if cov_status in {"supported", "experimental"} and not mbbs:
        errors.append("materialized FunctionArtifact must record machine_blocks in payload.source_map")
    for mbb in mbbs:
        mid = str(mbb.get("mbb_id", ""))
        if not MBB_ID_RE.match(mid):
            errors.append(f"invalid machine block id '{mid}'")
        orig = str(mbb.get("origin_region_id", ""))
        if orig not in region_ids:
            errors.append(f"machine block {mid} references unknown origin_region_id '{orig}'")
        if int(mbb.get("code_offset_end", -1)) < int(mbb.get("code_offset_start", 0)):
            errors.append(f"machine block {mid}: code_offset_end < code_offset_start")

    # 6. Grouping checks.
    grouping = data["grouping"]
    if not GROUP_ID_RE.match(str(grouping.get("artifact_group_id", ""))):
        errors.append("grouping.artifact_group_id must match grp:<id>")

    return errors


def validate_abi_matrix(data: dict[str, Any]) -> list[str]:
    """Validate D1 ABI and capability matrix completeness."""
    errors: list[str] = []
    if data.get("schema_version") != "kovar.native.abi-and-capability-matrix.v0.1":
        errors.append("invalid schema_version for abi_and_capability_matrix.json")
    if data.get("issue_id") != "KOV-343":
        errors.append("issue_id must equal 'KOV-343'")
    audit = data.get("pinned_source_audit", {})
    if not HEX40_RE.match(str(audit.get("commit_sha", ""))):
        errors.append("pinned_source_audit.commit_sha must be 40-char hex SHA")
    profiles = data.get("target_profile_matrix", [])
    if len(profiles) < 6:
        errors.append("target_profile_matrix must cover at least 6 x86_64/AArch64 OS/ABI profiles")
    ledger = data.get("semantic_producer_audit_ledger", [])
    if len(ledger) < 12:
        errors.append("semantic_producer_audit_ledger must cover all 12 semantic extraction domains")
    axes = data.get("capability_and_packaging_matrix", {}).get("axes", {})
    for req_axis in ("code_generation", "linking_paths", "install_footprint_profiles"):
        if not axes.get(req_axis):
            errors.append(f"capability_and_packaging_matrix.axes missing '{req_axis}'")
    return errors


def validate_d1_directory(d1_dir: Path) -> list[str]:
    """Validate all JSON schemas, matrices, and golden examples in research/d1_native_debug."""
    errors: list[str] = []
    schema_path = d1_dir / "function_artifact_v0_1.schema.json"
    if not schema_path.is_file():
        errors.append("missing function_artifact_v0_1.schema.json")
    else:
        schema_obj = json.loads(schema_path.read_text(encoding="utf-8"))
        if schema_obj.get("properties", {}).get("schema_version", {}).get("const") != "kovar.native.function-artifact.v0.1":
            errors.append("schema const version mismatch")

    matrix_path = d1_dir / "abi_and_capability_matrix.json"
    if not matrix_path.is_file():
        errors.append("missing abi_and_capability_matrix.json")
    else:
        matrix_obj = json.loads(matrix_path.read_text(encoding="utf-8"))
        for err in validate_abi_matrix(matrix_obj):
            errors.append(f"abi_and_capability_matrix.json: {err}")

    examples_dir = d1_dir / "examples"
    example_files = sorted(examples_dir.glob("*.json")) if examples_dir.is_dir() else []
    if len(example_files) < 3:
        errors.append("examples/ must contain at least 3 golden FunctionArtifact JSON fixtures")
    for ex_file in example_files:
        ex_obj = json.loads(ex_file.read_text(encoding="utf-8"))
        for err in validate_function_artifact(ex_obj):
            errors.append(f"{ex_file.name}: {err}")

    adr_path = d1_dir / "ADR-D1-native-debug-and-function-artifact.md"
    if not adr_path.is_file():
        errors.append("missing ADR-D1-native-debug-and-function-artifact.md")

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dir",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="Path to research/d1_native_debug directory",
    )
    args = parser.parse_args(argv)
    errs = validate_d1_directory(args.dir)
    if errs:
        for e in errs:
            print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(f"d1_native_debug validator: OK ({args.dir})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
