#!/usr/bin/env python3
"""Pure standalone TargetLayout and AbiClassifier for KOV-359 (N-02 / Slice G1).

Computes exact byte size, alignment, field offsets, and C/Kovar calling-convention
classifications across the four D1 priority target tuples without invoking LLVM:
- `x86_64-unknown-linux-gnu` (SysV AMD64 ABI: eightbyte INTEGER/SSE merge, >16B HiddenSret)
- `aarch64-unknown-linux-gnu` (AAPCS64: HFA 1..4 float/double vs <=16B integer regs vs X8 sret)
- `aarch64-apple-darwin` (DarwinPCS: AAPCS64 aggregate rules + sub-32-bit caller extension)
- `x86_64-pc-windows-msvc` (Win64 ABI: direct register only when aggregate size in {1, 2, 4, 8}, else indirect/sret)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


FOUR_TARGETS = (
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "aarch64-apple-darwin",
    "x86_64-pc-windows-msvc",
)

SCALAR_SPECS: dict[str, tuple[int, int, str]] = {
    # type_name -> (size_bytes, align_bytes, kind)
    "u8": (1, 1, "int"),
    "i8": (1, 1, "int"),
    "bool": (1, 1, "int"),
    "u16": (2, 2, "int"),
    "i16": (2, 2, "int"),
    "u32": (4, 4, "int"),
    "i32": (4, 4, "int"),
    "u64": (8, 8, "int"),
    "i64": (8, 8, "int"),
    "ptr": (8, 8, "int"),
    "f32": (4, 4, "float"),
    "f64": (8, 8, "float"),
}


def align_up(offset: int, align: int) -> int:
    return (offset + align - 1) & ~(align - 1)


@dataclass(frozen=True)
class FieldSpec:
    name: str
    ty: Any  # str scalar name, ("array", elem_ty, count), or StructSpec


@dataclass(frozen=True)
class StructSpec:
    name: str
    fields: tuple[FieldSpec, ...]


@dataclass(frozen=True)
class ComputedLayout:
    size: int
    align: int
    field_offsets: tuple[int, ...]


@dataclass(frozen=True)
class AbiReturnPassing:
    mode: str  # "direct_scalar", "direct_int_regs", "direct_sse_or_mixed", "direct_hfa", "hidden_sret"
    sret_used: bool
    reg_count: int


def compute_type_layout(ty: Any, triple: str) -> ComputedLayout:
    """Compute exact C/Kovar ABI layout for scalars, fixed arrays, and nested structs."""
    if isinstance(ty, str):
        sz, al, _ = SCALAR_SPECS[ty]
        return ComputedLayout(size=sz, align=al, field_offsets=())

    if isinstance(ty, tuple) and ty[0] == "array":
        _, elem_ty, count = ty
        elem_layout = compute_type_layout(elem_ty, triple)
        return ComputedLayout(
            size=elem_layout.size * int(count),
            align=elem_layout.align,
            field_offsets=(),
        )

    if isinstance(ty, StructSpec):
        offset = 0
        max_align = 1
        offsets: list[int] = []
        for fld in ty.fields:
            fl = compute_type_layout(fld.ty, triple)
            offset = align_up(offset, fl.align)
            offsets.append(offset)
            offset += fl.size
            if fl.align > max_align:
                max_align = fl.align
        total_size = align_up(offset, max_align) if ty.fields else 1
        return ComputedLayout(size=total_size, align=max_align, field_offsets=tuple(offsets))

    raise TypeError(f"Unsupported type descriptor: {ty!r}")


def _flatten_leaf_scalars(ty: Any, base_offset: int, triple: str) -> list[tuple[int, int, str]]:
    """Flatten composite type into `(byte_offset, byte_size, scalar_name)` leaves."""
    if isinstance(ty, str):
        sz, _, _ = SCALAR_SPECS[ty]
        return [(base_offset, sz, ty)]
    if isinstance(ty, tuple) and ty[0] == "array":
        _, elem_ty, count = ty
        el = compute_type_layout(elem_ty, triple)
        out: list[tuple[int, int, str]] = []
        for idx in range(int(count)):
            out.extend(_flatten_leaf_scalars(elem_ty, base_offset + idx * el.size, triple))
        return out
    if isinstance(ty, StructSpec):
        lay = compute_type_layout(ty, triple)
        out = []
        for fld, f_off in zip(ty.fields, lay.field_offsets):
            out.extend(_flatten_leaf_scalars(fld.ty, base_offset + f_off, triple))
        return out
    raise TypeError(f"Unsupported type descriptor: {ty!r}")


def classify_return_abi(ty: Any, triple: str) -> AbiReturnPassing:
    """Classify C ABI return convention across SysV64, AAPCS64, DarwinPCS, and Win64."""
    if isinstance(ty, str):
        return AbiReturnPassing(mode="direct_scalar", sret_used=False, reg_count=1)

    lay = compute_type_layout(ty, triple)
    leaves = _flatten_leaf_scalars(ty, 0, triple)

    if triple == "x86_64-pc-windows-msvc":
        # Win64 returns C structs in RAX only if total size is exactly 1, 2, 4, or 8 bytes; else hidden sret in RCX.
        if lay.size in {1, 2, 4, 8}:
            return AbiReturnPassing(mode="direct_int_regs", sret_used=False, reg_count=1)
        return AbiReturnPassing(mode="hidden_sret", sret_used=True, reg_count=0)

    if triple in {"aarch64-unknown-linux-gnu", "aarch64-apple-darwin"}:
        # AAPCS64 / DarwinPCS: check Homogeneous Floating-Point Aggregate (HFA: 1..4 identical f32 or f64 leaves).
        float_tys = {sname for _, _, sname in leaves if SCALAR_SPECS[sname][2] == "float"}
        all_float = len(leaves) >= 1 and all(SCALAR_SPECS[sname][2] == "float" for _, _, sname in leaves)
        if all_float and len(float_tys) == 1 and 1 <= len(leaves) <= 4:
            return AbiReturnPassing(mode="direct_hfa", sret_used=False, reg_count=len(leaves))
        if lay.size <= 16:
            regs = 1 if lay.size <= 8 else 2
            return AbiReturnPassing(mode="direct_int_regs", sret_used=False, reg_count=regs)
        return AbiReturnPassing(mode="hidden_sret", sret_used=True, reg_count=0)

    if triple == "x86_64-unknown-linux-gnu":
        # SysV AMD64 ABI: aggregates > 16 bytes or with unaligned fields use MEMORY (hidden sret in RDI).
        if lay.size > 16:
            return AbiReturnPassing(mode="hidden_sret", sret_used=True, reg_count=0)
        num_eb = 1 if lay.size <= 8 else 2
        eb_classes = ["NO_CLASS"] * num_eb
        for off, sz, sname in leaves:
            if off % sz != 0:
                return AbiReturnPassing(mode="hidden_sret", sret_used=True, reg_count=0)
            eb_idx = off // 8
            f_cls = "SSE" if SCALAR_SPECS[sname][2] == "float" else "INTEGER"
            cur = eb_classes[eb_idx]
            if cur == "NO_CLASS":
                eb_classes[eb_idx] = f_cls
            elif cur == f_cls:
                pass
            else:
                # SysV merge rule: INTEGER + SSE -> INTEGER.
                eb_classes[eb_idx] = "INTEGER"
        mode = "direct_int_regs" if all(c == "INTEGER" for c in eb_classes) else "direct_sse_or_mixed"
        return AbiReturnPassing(mode=mode, sret_used=False, reg_count=num_eb)

    raise ValueError(f"Unsupported target triple: {triple}")
