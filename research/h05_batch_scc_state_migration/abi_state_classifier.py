#!/usr/bin/env python3
"""Three-tier ABI signature & StateRoot layout drift classifier + C projector synthesizer (KOV-344 / H-05)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FieldSpec:
    name: str
    c_type: str  # "int32_t", "int64_t", "raw_handle_t"
    offset: int
    size: int
    has_default: bool = False
    default_val: int = 0


@dataclass(frozen=True)
class StructSchema:
    name: str
    total_size: int
    fields: tuple[FieldSpec, ...]


def compute_recompilation_closure(
    edited_bodies: set[str],
    old_abi_sigs: dict[str, str],
    new_abi_sigs: dict[str, str],
    callers_of: dict[str, set[str]],
    dto_users: set[str] | None = None,
) -> dict[str, Any]:
    """Compute minimal function recompilation set K under body edits, signature edits, and DTO layout edits."""
    sig_changed = {
        fn for fn in (set(old_abi_sigs) & set(new_abi_sigs)) if old_abi_sigs[fn] != new_abi_sigs[fn]
    }
    added_fns = set(new_abi_sigs) - set(old_abi_sigs)
    recompile = set(edited_bodies) | sig_changed | added_fns | (dto_users or set())
    for fn in sig_changed:
        recompile |= callers_of.get(fn, set())
    return {
        "signature_changed_fns": sorted(sig_changed),
        "added_fns": sorted(added_fns),
        "recompile_closure": sorted(recompile),
        "recompile_count": len(recompile),
        "total_functions": len(new_abi_sigs),
    }


def classify_and_synthesize_state_migration(
    old_schema: StructSchema,
    new_schema: StructSchema,
    *,
    external_c_abi_broken: bool = False,
) -> dict[str, Any]:
    """Classify persistent StateRoot change into Tier 1 (in-place), Tier 2 (projected), or Tier 3 (reject)."""
    if external_c_abi_broken:
        return {
            "tier": "TIER3_FAIL_CLOSED_REJECT",
            "diagnostic_code": "E_HOTPATCH_PINNED_C_ABI_BREAK",
            "reason": "Pinned @export(\"c\") callback signature changed; warm restart required.",
            "projector_c_source": None,
        }

    if old_schema == new_schema:
        return {
            "tier": "TIER1_IN_PLACE",
            "diagnostic_code": None,
            "reason": "Identical StateRoot layout; zero-copy in-place reuse.",
            "projector_c_source": None,
        }

    old_map = {f.name: f for f in old_schema.fields}
    copy_stmts: list[str] = []

    for nf in new_schema.fields:
        if nf.name in old_map:
            of = old_map[nf.name]
            if of.c_type == nf.c_type and of.size == nf.size:
                copy_stmts.append(
                    f"    __builtin_memcpy((char *)dst + {nf.offset}, (const char *)src + {of.offset}, {nf.size});"
                )
            elif of.c_type == "int32_t" and nf.c_type == "int64_t":
                copy_stmts.append(
                    f"    *(int64_t *)((char *)dst + {nf.offset}) = (int64_t)(*(const int32_t *)((const char *)src + {of.offset}));"
                )
            else:
                return {
                    "tier": "TIER3_FAIL_CLOSED_REJECT",
                    "diagnostic_code": "E_HOTPATCH_INCOMPATIBLE_FIELD_TYPE",
                    "reason": f"Field '{nf.name}' changed incompatibly ({of.c_type} -> {nf.c_type}).",
                    "projector_c_source": None,
                }
        else:
            if not nf.has_default or nf.c_type == "raw_handle_t":
                return {
                    "tier": "TIER3_FAIL_CLOSED_REJECT",
                    "diagnostic_code": "E_HOTPATCH_NON_DEFAULT_RESOURCE_FIELD",
                    "reason": f"Added field '{nf.name}' ({nf.c_type}) has no safe default initializer.",
                    "projector_c_source": None,
                }
            c_cast = "int64_t" if nf.size == 8 else "int32_t"
            copy_stmts.append(
                f"    *({c_cast} *)((char *)dst + {nf.offset}) = ({c_cast}){nf.default_val}LL;"
            )

    c_src = (
        "#include <stdint.h>\n"
        "void keel_state_projector(const void *src, void *dst) {\n"
        f"    __builtin_memset(dst, 0, {new_schema.total_size});\n"
        + "\n".join(copy_stmts)
        + "\n}\n"
    )
    return {
        "tier": "TIER2_PROJECTED_MIGRATE",
        "diagnostic_code": None,
        "reason": f"Synthesized projector ({old_schema.total_size}B -> {new_schema.total_size}B).",
        "projector_c_source": c_src,
    }
