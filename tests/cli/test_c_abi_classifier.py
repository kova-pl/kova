"""Unit and CLI regression tests for unified C ABI aggregate classification (PR-04).

Covers:
1. Compiled C++ harness exercising the exact C ABI classification routines extracted
   verbatim from `compiler/backend/llvm/bridge/pir_lower_rt.cpp` against `cbpir_wire.h`:
   - `[32]u8` arrays, small/large payload-bearing enums, unit enums
   - 16-byte slices (`[]u8` / `[]mut u8`), closures, and `dyn` trait objects
   - `Option[T]` (value, mixed int+fp, nullable ref, nullable dyn) and `Result[T, E]`
   - `i128` / `u128` (Win64 indirect `sret`/`CallerCopy`, SysV 2-GPR + `byval` on
     register exhaustion, AAPCS64 & Wasm direct)
   - SysV x86_64 eightbyte GPR/FPR deduction and register-exhaustion spill to `byval`
   - C wrapper / declaration parameter/return types and `sret`/`byval`/`CallerCopy`/
     `zext`/`sext` attribute parity
   - Preservation of existing SysV, AAPCS64, Win64, and Wasm scalar rules
   - Backend diagnostic rejection of non-C-ABI internal types (`invalid`, `mem`,
     `internal_error`, `unknown`, `trait`, both top-level and nested)
2. End-to-end `kova check --emit-llvm` tests across target triples when `KOVA_BIN`
   or `build/kova` is available.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
PIR_LOWER_CPP = ROOT / "compiler" / "backend" / "llvm" / "bridge" / "pir_lower.cpp"
PIR_LOWER_RT_CPP = ROOT / "compiler" / "backend" / "llvm" / "bridge" / "pir_lower_rt.cpp"
BRIDGE_DIR = ROOT / "compiler" / "backend" / "llvm" / "bridge"


def resolve_kova_bin() -> Path | None:
    env_bin = os.environ.get("KOVA_BIN", "")
    if env_bin:
        cand = Path(env_bin).resolve()
        return cand if cand.is_file() else None
    for cand in (ROOT / "build" / "kova", ROOT / "build" / "kova-stage3"):
        if cand.is_file():
            return cand.resolve()
    return None


def _extract_balanced_block(src: str, anchor: str) -> str:
    start = src.find(anchor)
    if start < 0:
        raise AssertionError(f"Could not find anchor {anchor!r} in {PIR_LOWER_RT_CPP}")
    brace_open = src.find("{", start)
    if brace_open < 0:
        raise AssertionError(f"Could not find opening brace after {anchor!r}")
    depth = 0
    in_str = False
    escape = False
    i = brace_open
    while i < len(src):
        ch = src[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return src[start : i + 1]
        i += 1
    raise AssertionError(f"Unbalanced braces for {anchor!r}")


def _extract_c_abi_cpp_slice() -> str:
    src = PIR_LOWER_RT_CPP.read_text(encoding="utf-8")
    anchors = [
        "const char* c_abi_unsupported_internal_type_name(",
        "bool is_c_abi_scalar_kind(",
        "inline uint64_t c_abi_byval_align(",
        "bool validate_c_abi_type(",
        "template <typename Target, typename ArgT>\nbool apply_c_abi_target_attrs(",
        "PirLowerer::CAbiFamily PirLowerer::c_abi_family(",
        "bool PirLowerer::collect_c_abi_leaves(",
        "static bool transparent_field(",
        "bool PirLowerer::classify_c_abi(",
        "llvm::Type* PirLowerer::c_abi_ret_llvm_type(",
        "bool PirLowerer::build_c_abi_fn_type(",
        "void PirLowerer::apply_c_abi_fn_attrs(",
    ]
    return "\n\n".join(_extract_balanced_block(src, a) for a in anchors)


CPP_HARNESS_PREFIX = r"""
#include "cbpir_wire.h"

#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <iostream>
#include <map>
#include <memory>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace llvm {

struct LLVMContext {};

struct Align {
    uint64_t val = 1;
    explicit Align(uint64_t v) : val(v) {}
    uint64_t value() const { return val; }
};

struct Type {
    enum Kind { Void, Int, Float, Double, Ptr, Array, FixedVec, Struct };
    Kind kind = Void;
    unsigned bits = 0;
    uint64_t count = 0;
    Type* elem = nullptr;
    std::vector<Type*> elems;
    bool is_packed = false;
    std::string label;

    bool isVoidTy() const { return kind == Void; }
    bool isFloatTy() const { return kind == Float; }
    bool isDoubleTy() const { return kind == Double; }
    bool isIntegerTy() const { return kind == Int; }
    bool isIntegerTy(unsigned b) const { return kind == Int && bits == b; }
    unsigned getIntegerBitWidth() const { return bits; }

    static Type* intern(const std::string& key, Type proto) {
        static std::vector<std::unique_ptr<Type>> pool;
        for (auto& p : pool) {
            if (p->label == key) return p.get();
        }
        proto.label = key;
        pool.push_back(std::make_unique<Type>(std::move(proto)));
        return pool.back().get();
    }

    static Type* getVoidTy(LLVMContext&) { return intern("void", Type{Void, 0, 0, nullptr, {}, false, ""}); }
    static Type* getInt1Ty(LLVMContext& c) { return getIntNTy(c, 1); }
    static Type* getInt8Ty(LLVMContext& c) { return getIntNTy(c, 8); }
    static Type* getInt16Ty(LLVMContext& c) { return getIntNTy(c, 16); }
    static Type* getInt32Ty(LLVMContext& c) { return getIntNTy(c, 32); }
    static Type* getInt64Ty(LLVMContext& c) { return getIntNTy(c, 64); }
    static Type* getInt128Ty(LLVMContext& c) { return getIntNTy(c, 128); }
    static Type* getIntNTy(LLVMContext&, unsigned b) {
        return intern("i" + std::to_string(b), Type{Int, b, 0, nullptr, {}, false, ""});
    }
    static Type* getFloatTy(LLVMContext&) { return intern("float", Type{Float, 32, 0, nullptr, {}, false, ""}); }
    static Type* getDoubleTy(LLVMContext&) { return intern("double", Type{Double, 64, 0, nullptr, {}, false, ""}); }
    static Type* getPtrTy(LLVMContext&) { return intern("ptr", Type{Ptr, 0, 0, nullptr, {}, false, ""}); }
};

struct ArrayType : Type {
    static Type* get(Type* el, uint64_t n) {
        std::string key = "[" + std::to_string(n) + " x " + el->label + "]";
        return intern(key, Type{Array, 0, n, el, {}, false, ""});
    }
};

struct FixedVectorType : Type {
    static Type* get(Type* el, unsigned n) {
        std::string key = "<" + std::to_string(n) + " x " + el->label + ">";
        return intern(key, Type{FixedVec, 0, n, el, {}, false, ""});
    }
};

template <typename T>
using SmallVectorImpl = std::vector<T>;

template <typename T, unsigned N>
using SmallVector = std::vector<T>;

struct StructType : Type {
    size_t getNumElements() const { return elems.size(); }
    Type* getElementType(unsigned i) const { return elems[i]; }

    static Type* get(LLVMContext&, const std::vector<Type*>& els, bool packed) {
        std::string key = packed ? "<{" : "{";
        for (size_t i = 0; i < els.size(); ++i) {
            if (i) key += ", ";
            key += els[i]->label;
        }
        key += packed ? "}>" : "}";
        return intern(key, Type{Struct, 0, els.size(), nullptr, els, packed, ""});
    }
};

template <typename To, typename From>
To* cast(From* p) {
    return static_cast<To*>(p);
}

struct TypeSize {
    uint64_t val = 0;
    uint64_t getFixedValue() const { return val; }
};

struct StructLayout {
    std::vector<uint64_t> offsets;
    TypeSize getElementOffset(unsigned i) const { return {offsets[i]}; }
};

struct DataLayout {
    uint64_t ptr_bytes = 8;
    mutable std::map<const StructType*, StructLayout> cache;

    std::pair<uint64_t, uint64_t> size_align(const Type* ty) const {
        if (!ty) return {0, 1};
        switch (ty->kind) {
        case Type::Void: return {0, 1};
        case Type::Int: {
            uint64_t b = std::max<uint64_t>(1, (ty->bits + 7u) / 8u);
            return {b, b};
        }
        case Type::Float: return {4, 4};
        case Type::Double: return {8, 8};
        case Type::Ptr: return {ptr_bytes, ptr_bytes};
        case Type::Array: {
            auto [es, ea] = size_align(ty->elem);
            return {es * ty->count, ea};
        }
        case Type::FixedVec: {
            auto [es, ea] = size_align(ty->elem);
            uint64_t sz = es * ty->count;
            return {sz, std::max<uint64_t>(ea, sz)};
        }
        case Type::Struct: {
            uint64_t off = 0, al = 1;
            for (const Type* el : ty->elems) {
                auto [es, ea] = size_align(el);
                uint64_t use_a = ty->is_packed ? 1u : std::max<uint64_t>(1u, ea);
                off = ((off + use_a - 1u) / use_a) * use_a;
                off += es;
                al = std::max(al, use_a);
            }
            if (!ty->is_packed) off = ((off + al - 1u) / al) * al;
            return {off, al};
        }
        }
        return {0, 1};
    }

    const StructLayout* getStructLayout(const StructType* st) const {
        auto it = cache.find(st);
        if (it != cache.end()) return &it->second;
        StructLayout sl;
        sl.offsets.reserve(st->elems.size());
        uint64_t off = 0;
        for (const Type* el : st->elems) {
            auto [es, ea] = size_align(el);
            uint64_t use_a = st->is_packed ? 1u : std::max<uint64_t>(1u, ea);
            off = ((off + use_a - 1u) / use_a) * use_a;
            sl.offsets.push_back(off);
            off += es;
        }
        auto [ins, _] = cache.emplace(st, std::move(sl));
        return &ins->second;
    }
};

struct Module {
    DataLayout dl;
    explicit Module(uint64_t pb) : dl{pb, {}} {}
    const DataLayout& getDataLayout() const { return dl; }
};

struct FunctionType {
    Type* ret_ty = nullptr;
    std::vector<Type*> param_tys;
    bool vararg = false;

    static FunctionType* get(Type* ret, const std::vector<Type*>& params, bool is_vararg) {
        static std::vector<std::unique_ptr<FunctionType>> pool;
        pool.push_back(std::make_unique<FunctionType>(FunctionType{ret, params, is_vararg}));
        return pool.back().get();
    }
};

struct Attribute {
    enum AttrKind { None, ZExt, SExt, NoAlias, NonNull, NoUndef };
    std::string text;

    static Attribute getWithStructRetType(LLVMContext&, Type* ty) {
        return {"sret(" + ty->label + ")"};
    }
    static Attribute getWithByValType(LLVMContext&, Type* ty) {
        return {"byval(" + ty->label + ")"};
    }
    static Attribute getWithAlignment(LLVMContext&, Align a) {
        return {"align(" + std::to_string(a.value()) + ")"};
    }
    static std::string kind_str(AttrKind k) {
        switch (k) {
        case ZExt: return "zext";
        case SExt: return "sext";
        case NoAlias: return "noalias";
        case NonNull: return "nonnull";
        case NoUndef: return "noundef";
        default: return "none";
        }
    }
};

struct Function {
    FunctionType* ft = nullptr;
    std::vector<std::string> ret_attrs;
    std::vector<std::vector<std::string>> param_attrs;

    explicit Function(FunctionType* f) : ft(f), param_attrs(f->param_tys.size()) {}
    Type* getReturnType() const { return ft->ret_ty; }
    size_t arg_size() const { return ft->param_tys.size(); }
    void addRetAttr(Attribute::AttrKind k) { ret_attrs.push_back(Attribute::kind_str(k)); }
    void addParamAttr(unsigned idx, Attribute::AttrKind k) {
        if (idx < param_attrs.size()) param_attrs[idx].push_back(Attribute::kind_str(k));
    }
    void addParamAttr(unsigned idx, const Attribute& a) {
        if (idx < param_attrs.size()) param_attrs[idx].push_back(a.text);
    }
};

} // namespace llvm

namespace kova::pir {

using namespace kova::cbpir;

static bool starts_with(std::string_view s, std::string_view p) noexcept {
    return s.size() >= p.size() && s.substr(0, p.size()) == p;
}

static uint64_t align_up_u64(uint64_t v, uint64_t a) noexcept {
    if (a <= 1u) return v;
    return ((v + a - 1u) / a) * a;
}

struct PirTypeLayout {
    uint64_t size = 0;
    uint64_t align = 1;
};

struct PirStructFieldInfo {
    std::string_view name;
    uint32_t type_id = CBPIR_NONE;
    uint32_t field_align = 1;
    bool custom_layout = false;
    unsigned phys_index = 0;
    bool omitted_zst = false;
};

struct PirStructLayoutInfo {
    bool custom = false;
    std::vector<PirStructFieldInfo> fields;
};

struct PirLowerConfig {
    std::string triple = "x86_64-unknown-linux-gnu";
    unsigned pointer_bits = 64u;
    bool is_wasm = false;
    bool is_wasm32 = false;
    bool is_windows = false;
    bool is_macos = false;
};

class PirTypeCache {
public:
    PirTypeCache(const CbpirView& view, const PirLowerConfig& config, llvm::LLVMContext& ctx)
        : view_(view), config_(config), ctx_(ctx) {
        word_ty_ = llvm::Type::getIntNTy(ctx_, config_.pointer_bits);
        ptr_ty_ = llvm::Type::getPtrTy(ctx_);
    }

    llvm::Type* word_type() const noexcept { return word_ty_; }
    llvm::Type* ptr_type() const noexcept { return ptr_ty_; }

    const CbpirType* raw_type(uint32_t type_id) const noexcept {
        return type_id < view_.type_count ? &view_.types[type_id] : nullptr;
    }

    bool is_void(uint32_t type_id) const noexcept {
        const auto* t = raw_type(type_id);
        return !t || t->kind == CBPIR_TY_VOID;
    }

    bool is_text(uint32_t type_id) const noexcept {
        const auto* t = raw_type(type_id);
        return t && (t->kind == CBPIR_TY_STRING || t->kind == CBPIR_TY_BYTES);
    }

    bool is_nullable_opt(uint32_t type_id) const noexcept {
        const auto* t = raw_type(type_id);
        if (!t || t->kind != CBPIR_TY_OPT) return false;
        const auto* inner = raw_type(t->first);
        return inner && (inner->kind == CBPIR_TY_REF || inner->kind == CBPIR_TY_DYN);
    }

    bool is_niche_opt(uint32_t type_id) const noexcept {
        const auto* t = raw_type(type_id);
        return t && t->kind == CBPIR_TY_OPT && t->tag_bits >= 1u && t->tag_bits <= 5u;
    }

    unsigned integer_bits(uint32_t type_id) const noexcept {
        const auto* t = raw_type(type_id);
        if (!t) return 0u;
        switch (t->kind) {
        case CBPIR_TY_BOOL:  return 1u;
        case CBPIR_TY_I8:
        case CBPIR_TY_U8:    return 8u;
        case CBPIR_TY_I16:
        case CBPIR_TY_U16:   return 16u;
        case CBPIR_TY_I32:
        case CBPIR_TY_U32:
        case CBPIR_TY_CHAR:  return 32u;
        case CBPIR_TY_I64:
        case CBPIR_TY_U64:   return 64u;
        case CBPIR_TY_I128:
        case CBPIR_TY_U128:  return 128u;
        case CBPIR_TY_ISIZE:
        case CBPIR_TY_USIZE: return config_.pointer_bits;
        default:             return 0u;
        }
    }

    bool is_integer(uint32_t type_id) const noexcept { return integer_bits(type_id) > 0u; }

    bool is_unsigned(uint32_t type_id) const noexcept {
        const auto* t = raw_type(type_id);
        if (!t) return false;
        switch (t->kind) {
        case CBPIR_TY_BOOL:
        case CBPIR_TY_U8:
        case CBPIR_TY_U16:
        case CBPIR_TY_U32:
        case CBPIR_TY_U64:
        case CBPIR_TY_U128:
        case CBPIR_TY_USIZE:
        case CBPIR_TY_CHAR:
            return true;
        default:
            return false;
        }
    }

    bool is_float(uint32_t type_id) const noexcept {
        const auto* t = raw_type(type_id);
        return t && (t->kind == CBPIR_TY_F32 || t->kind == CBPIR_TY_F64);
    }

    llvm::Type* get_enum_tag_type(const CbpirType& t) const noexcept {
        switch (t.tag_bits) {
        case 8:  return llvm::Type::getInt8Ty(ctx_);
        case 16: return llvm::Type::getInt16Ty(ctx_);
        case 64: return llvm::Type::getInt64Ty(ctx_);
        default: return llvm::Type::getInt32Ty(ctx_);
        }
    }

    uint64_t get_enum_payload_size(uint32_t type_id, std::string& err, unsigned depth = 0u) {
        if (depth > 96u) { err = "recursive enum"; return 0u; }
        const auto* t = raw_type(type_id);
        if (!t || t->kind != CBPIR_TY_ENUM) { err = "invalid enum"; return 0u; }
        uint64_t cap = (t->tag_bits == 0u) ? 32u : 0u;
        for (uint32_t vi = 0; vi < t->extra_len; ++vi) {
            const auto& v = view_.variants[t->extra_start + vi];
            uint64_t vsz = 0u;
            for (uint32_t pi = 0; pi < v.params_len; ++pi) {
                PirTypeLayout pl{};
                if (!get_layout(view_.fields[v.params_start + pi].type_id, pl, err, depth + 1u)) return 0u;
                vsz += align_up_u64(std::max<uint64_t>(8u, pl.size), 8u);
            }
            cap = std::max(cap, vsz);
        }
        return cap;
    }

    uint64_t get_errunion_payload_size(uint32_t type_id, std::string& err, unsigned depth = 0u) {
        (void)depth;
        const auto* t = raw_type(type_id);
        if (!t || t->kind != CBPIR_TY_ERRUNION) { err = "invalid errunion"; return 0u; }
        return 40u;
    }

    llvm::Type* get_type(uint32_t type_id, std::string& err) {
        if (type_id == CBPIR_NONE) return llvm::Type::getVoidTy(ctx_);
        const auto* t = raw_type(type_id);
        if (!t) { err = "type_id out of range"; return nullptr; }
        switch (t->kind) {
        case CBPIR_TY_VOID: return llvm::Type::getVoidTy(ctx_);
        case CBPIR_TY_BOOL: return llvm::Type::getInt1Ty(ctx_);
        case CBPIR_TY_I8:
        case CBPIR_TY_U8:   return llvm::Type::getInt8Ty(ctx_);
        case CBPIR_TY_I16:
        case CBPIR_TY_U16:  return llvm::Type::getInt16Ty(ctx_);
        case CBPIR_TY_I32:
        case CBPIR_TY_U32:
        case CBPIR_TY_CHAR: return llvm::Type::getInt32Ty(ctx_);
        case CBPIR_TY_I64:
        case CBPIR_TY_U64:  return llvm::Type::getInt64Ty(ctx_);
        case CBPIR_TY_I128:
        case CBPIR_TY_U128: return llvm::Type::getInt128Ty(ctx_);
        case CBPIR_TY_ISIZE:
        case CBPIR_TY_USIZE: return word_ty_;
        case CBPIR_TY_F32:  return llvm::Type::getFloatTy(ctx_);
        case CBPIR_TY_F64:  return llvm::Type::getDoubleTy(ctx_);
        case CBPIR_TY_PTR:
        case CBPIR_TY_PTR_MUT:
        case CBPIR_TY_REF:
        case CBPIR_TY_FNPTR:
        case CBPIR_TY_MEM:
        case CBPIR_TY_INTERNAL_ERROR:
        case CBPIR_TY_UNKNOWN:
        case CBPIR_TY_TRAIT:
            return ptr_ty_;
        case CBPIR_TY_STRING:
        case CBPIR_TY_BYTES:
            return llvm::ArrayType::get(llvm::Type::getInt8Ty(ctx_), 24);
        case CBPIR_TY_SLICE:
        case CBPIR_TY_SLICE_MUT:
            return llvm::StructType::get(ctx_, {ptr_ty_, word_ty_}, false);
        case CBPIR_TY_CLOSURE:
        case CBPIR_TY_DYN:
            return llvm::StructType::get(ctx_, {ptr_ty_, ptr_ty_}, false);
        case CBPIR_TY_ARRAY: {
            llvm::Type* el = is_void(t->first) ? llvm::Type::getInt8Ty(ctx_) : get_type(t->first, err);
            if (!el) return nullptr;
            uint64_t len = (t->second < view_.const_count) ? view_.consts[t->second].bits_or_off : 0u;
            return llvm::ArrayType::get(el, len);
        }
        case CBPIR_TY_OPT: {
            if (is_niche_opt(type_id)) {
                const auto* inner = raw_type(t->first);
                if (inner && inner->kind == CBPIR_TY_BOOL) return llvm::Type::getInt8Ty(ctx_);
                if (inner && inner->kind == CBPIR_TY_ENUM) return get_enum_tag_type(*inner);
                return get_type(t->first, err);
            }
            if (is_nullable_opt(type_id)) return get_type(t->first, err);
            llvm::Type* p = is_void(t->first) ? llvm::Type::getInt8Ty(ctx_) : get_type(t->first, err);
            if (!p) return nullptr;
            return llvm::StructType::get(ctx_, {llvm::Type::getInt1Ty(ctx_), p}, false);
        }
        case CBPIR_TY_RES: {
            llvm::Type* ok = is_void(t->first) ? llvm::Type::getInt8Ty(ctx_) : get_type(t->first, err);
            llvm::Type* er = is_void(t->second) ? llvm::Type::getInt8Ty(ctx_) : get_type(t->second, err);
            if (!ok || !er) return nullptr;
            return llvm::StructType::get(ctx_, {llvm::Type::getInt1Ty(ctx_), ok, er}, false);
        }
        case CBPIR_TY_ENUM: {
            llvm::Type* tag = get_enum_tag_type(*t);
            uint64_t psz = get_enum_payload_size(type_id, err);
            if (!err.empty()) return nullptr;
            return llvm::StructType::get(ctx_, {tag, llvm::ArrayType::get(llvm::Type::getInt8Ty(ctx_), psz)}, false);
        }
        case CBPIR_TY_ERRUNION: {
            uint64_t psz = get_errunion_payload_size(type_id, err);
            if (!err.empty()) return nullptr;
            return llvm::StructType::get(ctx_, {llvm::Type::getInt32Ty(ctx_), llvm::ArrayType::get(llvm::Type::getInt8Ty(ctx_), psz)}, false);
        }
        case CBPIR_TY_STRUCT: {
            const auto* info = get_struct_fields(type_id, err);
            if (!info) return nullptr;
            size_t nphys = 0;
            for (const auto& f : info->fields) {
                if (!f.omitted_zst) nphys = std::max<size_t>(nphys, f.phys_index + 1u);
            }
            std::vector<llvm::Type*> els(nphys, nullptr);
            for (const auto& f : info->fields) {
                if (f.omitted_zst) continue;
                llvm::Type* ft = is_void(f.type_id) ? llvm::Type::getInt8Ty(ctx_) : get_type(f.type_id, err);
                if (!ft) return nullptr;
                els[f.phys_index] = ft;
            }
            return llvm::StructType::get(ctx_, els, (t->flags & CBPIR_TYF_PACKED) != 0u);
        }
        default:
            err = "unsupported type kind";
            return nullptr;
        }
    }

    bool get_layout(uint32_t type_id, PirTypeLayout& out, std::string& err, unsigned depth = 0u) {
        if (depth > 96u) { err = "recursive layout"; return false; }
        if (type_id == CBPIR_NONE) { out = {0u, 1u}; return true; }
        const auto* t = raw_type(type_id);
        if (!t) { err = "layout type_id out of range"; return false; }
        const uint64_t pb = config_.pointer_bits / 8u;
        switch (t->kind) {
        case CBPIR_TY_VOID: out = {0u, 1u}; return true;
        case CBPIR_TY_BOOL:
        case CBPIR_TY_I8:
        case CBPIR_TY_U8:   out = {1u, 1u}; return true;
        case CBPIR_TY_I16:
        case CBPIR_TY_U16:  out = {2u, 2u}; return true;
        case CBPIR_TY_I32:
        case CBPIR_TY_U32:
        case CBPIR_TY_CHAR:
        case CBPIR_TY_F32:  out = {4u, 4u}; return true;
        case CBPIR_TY_I64:
        case CBPIR_TY_U64:
        case CBPIR_TY_F64:  out = {8u, 8u}; return true;
        case CBPIR_TY_I128:
        case CBPIR_TY_U128: out = {16u, 16u}; return true;
        case CBPIR_TY_ISIZE:
        case CBPIR_TY_USIZE:
        case CBPIR_TY_PTR:
        case CBPIR_TY_PTR_MUT:
        case CBPIR_TY_REF:
        case CBPIR_TY_FNPTR:
        case CBPIR_TY_MEM:
        case CBPIR_TY_INTERNAL_ERROR:
        case CBPIR_TY_UNKNOWN:
        case CBPIR_TY_TRAIT:
            out = {pb, pb}; return true;
        case CBPIR_TY_STRING:
        case CBPIR_TY_BYTES:
            out = {24u, 8u}; return true;
        case CBPIR_TY_SLICE:
        case CBPIR_TY_SLICE_MUT:
        case CBPIR_TY_CLOSURE:
        case CBPIR_TY_DYN:
            out = {pb * 2u, pb}; return true;
        case CBPIR_TY_ARRAY: {
            PirTypeLayout el{1u, 1u};
            if (!is_void(t->first) && !get_layout(t->first, el, err, depth + 1u)) return false;
            uint64_t count = (t->second < view_.const_count) ? view_.consts[t->second].bits_or_off : 0u;
            out = {el.size * count, el.align};
            return true;
        }
        case CBPIR_TY_OPT: {
            if (is_niche_opt(type_id) || is_nullable_opt(type_id)) return get_layout(t->first, out, err, depth + 1u);
            PirTypeLayout p{1u, 1u};
            if (!is_void(t->first) && !get_layout(t->first, p, err, depth + 1u)) return false;
            uint64_t a = std::max<uint64_t>(1u, p.align);
            uint64_t sz = align_up_u64(1u, a) + p.size;
            out = {align_up_u64(sz, a), a};
            return true;
        }
        case CBPIR_TY_RES: {
            PirTypeLayout ok{1u, 1u}, er{1u, 1u};
            if (!is_void(t->first) && !get_layout(t->first, ok, err, depth + 1u)) return false;
            if (!is_void(t->second) && !get_layout(t->second, er, err, depth + 1u)) return false;
            uint64_t a = std::max<uint64_t>(1u, ok.align);
            uint64_t sz = align_up_u64(1u, ok.align) + ok.size;
            sz = align_up_u64(sz, er.align) + er.size;
            a = std::max(a, er.align);
            out = {align_up_u64(sz, a), a};
            return true;
        }
        case CBPIR_TY_ENUM: {
            llvm::Type* tag = get_enum_tag_type(*t);
            uint64_t tsz = std::max<uint64_t>(1u, tag->getIntegerBitWidth() / 8u);
            uint64_t psz = get_enum_payload_size(type_id, err, depth + 1u);
            if (!err.empty()) return false;
            uint64_t a = std::max<uint64_t>(tsz, t->align > 0u ? t->align : 1u);
            out = {align_up_u64(tsz + psz, a), a};
            return true;
        }
        case CBPIR_TY_ERRUNION: {
            uint64_t psz = get_errunion_payload_size(type_id, err, depth + 1u);
            if (!err.empty()) return false;
            out = {align_up_u64(4u + psz, 4u), 4u};
            return true;
        }
        case CBPIR_TY_STRUCT: {
            const bool transparent = (t->flags & CBPIR_TYF_TRANSPARENT) != 0u;
            const bool packed = !transparent && (t->flags & CBPIR_TYF_PACKED) != 0u;
            struct Ord { uint32_t fi; PirTypeLayout fl; uint64_t fa; };
            std::vector<Ord> ord;
            for (uint32_t fi = 0; fi < t->extra_len; ++fi) {
                const auto& fld = view_.fields[t->extra_start + fi];
                PirTypeLayout fl{transparent ? 0u : 1u, 1u};
                if (!is_void(fld.type_id) && !get_layout(fld.type_id, fl, err, depth + 1u)) return false;
                if (transparent && fl.size == 0u) fl.align = 1u;
                uint64_t fa = std::max(packed ? uint64_t{1u} : fl.align,
                                       (!transparent && fld.align > 0u) ? static_cast<uint64_t>(fld.align) : uint64_t{1u});
                ord.push_back({fi, fl, fa});
            }
            constexpr uint8_t fixed = CBPIR_TYF_PACKED | CBPIR_TYF_STRUCT_C |
                                      CBPIR_TYF_TRANSPARENT | CBPIR_TYF_EXPLICIT_TAG;
            if (!(t->flags & fixed) && ord.size() > 1u) {
                std::stable_sort(ord.begin(), ord.end(), [](const Ord& a, const Ord& b) {
                    return a.fa > b.fa;
                });
            }
            uint64_t sz = 0u;
            uint64_t al = (!transparent && t->align > 0u) ? t->align : 1u;
            for (const auto& o : ord) {
                if (transparent && o.fl.size == 0u) continue;
                sz = align_up_u64(sz, o.fa) + o.fl.size;
                al = std::max(al, o.fa);
            }
            out = {align_up_u64(sz, al), al};
            return true;
        }
        default:
            err = "unsupported layout kind";
            return false;
        }
    }

    const PirStructLayoutInfo* get_struct_fields(uint32_t type_id, std::string& err) {
        auto it = struct_info_.find(type_id);
        if (it != struct_info_.end()) return &it->second;
        const auto* t = raw_type(type_id);
        if (!t || t->kind != CBPIR_TY_STRUCT) { err = "not a struct"; return nullptr; }
        const bool transparent = (t->flags & CBPIR_TYF_TRANSPARENT) != 0u;
        const bool packed = !transparent && (t->flags & CBPIR_TYF_PACKED) != 0u;
        struct Ord { uint32_t fi; PirTypeLayout fl; uint64_t fa; };
        std::vector<Ord> ord;
        for (uint32_t fi = 0; fi < t->extra_len; ++fi) {
            const auto& fld = view_.fields[t->extra_start + fi];
            PirTypeLayout fl{transparent ? 0u : 1u, 1u};
            if (!is_void(fld.type_id) && !get_layout(fld.type_id, fl, err)) return nullptr;
            if (transparent && fl.size == 0u) fl.align = 1u;
            uint64_t fa = std::max(packed ? uint64_t{1u} : fl.align,
                                   (!transparent && fld.align > 0u) ? static_cast<uint64_t>(fld.align) : uint64_t{1u});
            ord.push_back({fi, fl, fa});
        }
        constexpr uint8_t fixed = CBPIR_TYF_PACKED | CBPIR_TYF_STRUCT_C |
                                  CBPIR_TYF_TRANSPARENT | CBPIR_TYF_EXPLICIT_TAG;
        if (!(t->flags & fixed) && ord.size() > 1u) {
            std::stable_sort(ord.begin(), ord.end(), [](const Ord& a, const Ord& b) {
                return a.fa > b.fa;
            });
        }
        PirStructLayoutInfo sinfo;
        sinfo.custom = false;
        sinfo.fields.resize(t->extra_len);
        unsigned phys = 0;
        for (const auto& o : ord) {
            const auto& fld = view_.fields[t->extra_start + o.fi];
            auto& fi_out = sinfo.fields[o.fi];
            fi_out.name = view_.sym_str(fld.name_sym);
            fi_out.type_id = fld.type_id;
            fi_out.omitted_zst = transparent && o.fl.size == 0u;
            if (!fi_out.omitted_zst) fi_out.phys_index = phys++;
        }
        auto [ins, _] = struct_info_.emplace(type_id, std::move(sinfo));
        return &ins->second;
    }

private:
    const CbpirView& view_;
    const PirLowerConfig& config_;
    llvm::LLVMContext& ctx_;
    llvm::Type* word_ty_ = nullptr;
    llvm::Type* ptr_ty_ = nullptr;
    std::map<uint32_t, PirStructLayoutInfo> struct_info_;
};

class PirLowerer {
public:
    enum class CAbiFamily { SysV, Aapcs64, Win64, Wasm };
    enum class CAbiPass { Direct, Sret, CallerCopy, Byval };
    struct CAbiPiece {
        llvm::Type* llvm_ty = nullptr;
        uint64_t offset = 0;
        uint64_t size = 0;
    };
    struct CAbiLeaf {
        llvm::Type* llvm_ty = nullptr;
        uint64_t offset = 0;
        uint64_t size = 0;
        uint64_t align = 1;
    };
    struct CAbiArg {
        CAbiPass mode = CAbiPass::Direct;
        llvm::Attribute::AttrKind extend = llvm::Attribute::None;
        PirTypeLayout layout{};
        uint32_t orig_type_id = CBPIR_NONE;
        bool is_text = false;
        llvm::Type* enum_tag_ty = nullptr;
        std::vector<CAbiPiece> pieces;
    };

    PirLowerer(const CbpirView& view, const PirLowerConfig& config, llvm::LLVMContext& ctx)
        : view_(view), config_(config), ctx_(ctx), mod_(config.pointer_bits / 8u), types_(view, config, ctx) {}

    CAbiFamily c_abi_family() const noexcept;
    bool collect_c_abi_leaves(uint32_t type_id, uint64_t offset,
                              std::vector<CAbiLeaf>& leaves, size_t limit, std::string& err);
    bool classify_c_abi(uint32_t type_id, bool is_ret, int& gpr_left, int& fpr_left,
                        CAbiArg& out, std::string& err);
    llvm::Type* c_abi_ret_llvm_type(const CAbiArg& arg);
    bool build_c_abi_fn_type(const CbpirFuncDecl& f, bool include_attrs,
                             llvm::FunctionType*& out_ft, CAbiArg& out_ret,
                             std::vector<CAbiArg>& out_params, std::string& err);
    void apply_c_abi_fn_attrs(llvm::Function* fn, const CAbiArg& ret_abi,
                              const std::vector<CAbiArg>& param_abis);

private:
    const CbpirView& view_;
    const PirLowerConfig& config_;
    llvm::LLVMContext& ctx_;
    llvm::Module mod_;
    PirTypeCache types_;
};

// --- BEGIN VERBATIM EXTRACTED CODE FROM pir_lower_rt.cpp ---
"""

CPP_HARNESS_SUFFIX = r"""
// --- END VERBATIM EXTRACTED CODE ---

struct Builder {
    std::vector<CbpirType> types;
    std::vector<CbpirField> fields;
    std::vector<CbpirVariant> variants;
    std::vector<CbpirConst> consts;

    uint32_t add_const(uint64_t v) {
        CbpirConst c{};
        c.bits_or_off = v;
        consts.push_back(c);
        return static_cast<uint32_t>(consts.size() - 1u);
    }
    uint32_t add_prim(uint8_t kind) {
        CbpirType t{};
        t.kind = kind;
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }
    uint32_t add_array(uint32_t elem, uint64_t count) {
        CbpirType t{};
        t.kind = CBPIR_TY_ARRAY;
        t.first = elem;
        t.second = add_const(count);
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }
    uint32_t add_unary(uint8_t kind, uint32_t inner) {
        CbpirType t{};
        t.kind = kind;
        t.first = inner;
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }
    uint32_t add_opt(uint32_t inner, uint16_t niche_tag_bits = 0u) {
        CbpirType t{};
        t.kind = CBPIR_TY_OPT;
        t.tag_bits = niche_tag_bits;
        t.first = inner;
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }
    uint32_t add_res(uint32_t ok, uint32_t er) {
        CbpirType t{};
        t.kind = CBPIR_TY_RES;
        t.first = ok;
        t.second = er;
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }
    uint32_t reserve_struct(uint8_t flags = 0u) {
        CbpirType t{};
        t.kind = CBPIR_TY_STRUCT;
        t.flags = flags;
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }
    void set_struct_fields(uint32_t tid, const std::vector<uint32_t>& ftids) {
        uint32_t start = static_cast<uint32_t>(fields.size());
        for (uint32_t ftid : ftids) {
            CbpirField f{};
            f.type_id = ftid;
            fields.push_back(f);
        }
        types[tid].extra_start = start;
        types[tid].extra_len = static_cast<uint32_t>(ftids.size());
    }
    uint32_t add_struct(const std::vector<uint32_t>& ftids, uint8_t flags = 0u) {
        uint32_t start = static_cast<uint32_t>(fields.size());
        for (uint32_t tid : ftids) {
            CbpirField f{};
            f.type_id = tid;
            fields.push_back(f);
        }
        CbpirType t{};
        t.kind = CBPIR_TY_STRUCT;
        t.flags = flags;
        t.extra_start = start;
        t.extra_len = static_cast<uint32_t>(ftids.size());
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }
    uint32_t add_enum(uint8_t tag_bits, const std::vector<std::vector<uint32_t>>& var_payloads) {
        uint32_t vstart = static_cast<uint32_t>(variants.size());
        for (const auto& vp : var_payloads) {
            uint32_t pstart = static_cast<uint32_t>(fields.size());
            for (uint32_t tid : vp) {
                CbpirField f{};
                f.type_id = tid;
                fields.push_back(f);
            }
            CbpirVariant v{};
            v.params_start = pstart;
            v.params_len = static_cast<uint32_t>(vp.size());
            variants.push_back(v);
        }
        CbpirType t{};
        t.kind = CBPIR_TY_ENUM;
        t.tag_bits = tag_bits;
        t.extra_start = vstart;
        t.extra_len = static_cast<uint32_t>(var_payloads.size());
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }
    CbpirFuncDecl make_fn(uint32_t ret_tid, const std::vector<uint32_t>& param_tids) {
        uint32_t pstart = static_cast<uint32_t>(fields.size());
        for (uint32_t tid : param_tids) {
            CbpirField f{};
            f.type_id = tid;
            fields.push_back(f);
        }
        CbpirFuncDecl fd{};
        fd.ret_type = ret_tid;
        fd.params_start = pstart;
        fd.params_len = static_cast<uint32_t>(param_tids.size());
        fd.flags = CBPIR_FN_EXTERN;
        return fd;
    }
    CbpirView view() const {
        CbpirView v{};
        v.types = types.data();
        v.type_count = static_cast<uint32_t>(types.size());
        v.fields = fields.data();
        v.field_count = static_cast<uint32_t>(fields.size());
        v.variants = variants.data();
        v.variant_count = static_cast<uint32_t>(variants.size());
        v.consts = consts.data();
        v.const_count = static_cast<uint32_t>(consts.size());
        return v;
    }
};

static const char* pass_name(PirLowerer::CAbiPass m) {
    switch (m) {
    case PirLowerer::CAbiPass::Direct: return "Direct";
    case PirLowerer::CAbiPass::Sret: return "Sret";
    case PirLowerer::CAbiPass::CallerCopy: return "CallerCopy";
    case PirLowerer::CAbiPass::Byval: return "Byval";
    }
    return "?";
}

static std::string json_escape(const std::string& s) {
    std::string out = "\"";
    for (char c : s) {
        if (c == '"' || c == '\\') out.push_back('\\');
        out.push_back(c);
    }
    out.push_back('"');
    return out;
}

static std::string emit_fn_json(const PirLowerConfig& cfg, Builder& b, const CbpirFuncDecl& fd) {
    llvm::LLVMContext ctx;
    CbpirView v = b.view();
    PirLowerer lowerer(v, cfg, ctx);
    llvm::FunctionType* ft = nullptr;
    PirLowerer::CAbiArg ret_abi{};
    std::vector<PirLowerer::CAbiArg> param_abis;
    std::string err;
    if (!lowerer.build_c_abi_fn_type(fd, true, ft, ret_abi, param_abis, err)) {
        return "{\"ok\":false,\"err\":" + json_escape(err) + "}";
    }
    llvm::Function fn(ft);
    lowerer.apply_c_abi_fn_attrs(&fn, ret_abi, param_abis);

    std::string out = "{\"ok\":true";
    out += ",\"ret_mode\":" + json_escape(pass_name(ret_abi.mode));
    out += ",\"ret_ty\":" + json_escape(ft->ret_ty->label);
    out += ",\"ret_attrs\":[";
    for (size_t i = 0; i < fn.ret_attrs.size(); ++i) {
        if (i) out += ",";
        out += json_escape(fn.ret_attrs[i]);
    }
    out += "],\"param_modes\":[";
    for (size_t i = 0; i < param_abis.size(); ++i) {
        if (i) out += ",";
        out += json_escape(pass_name(param_abis[i].mode));
    }
    out += "],\"llvm_params\":[";
    for (size_t i = 0; i < ft->param_tys.size(); ++i) {
        if (i) out += ",";
        out += json_escape(ft->param_tys[i]->label);
    }
    out += "],\"param_attrs\":[";
    for (size_t i = 0; i < fn.param_attrs.size(); ++i) {
        if (i) out += ",";
        out += "[";
        for (size_t j = 0; j < fn.param_attrs[i].size(); ++j) {
            if (j) out += ",";
            out += json_escape(fn.param_attrs[i][j]);
        }
        out += "]";
    }
    out += "]}";
    return out;
}

} // namespace kova::pir

int main() {
    using namespace kova::pir;
    using namespace kova::cbpir;

    Builder b;
    const uint32_t t_void = b.add_prim(CBPIR_TY_VOID);
    const uint32_t t_bool = b.add_prim(CBPIR_TY_BOOL);
    const uint32_t t_i8   = b.add_prim(CBPIR_TY_I8);
    const uint32_t t_u8   = b.add_prim(CBPIR_TY_U8);
    const uint32_t t_i16  = b.add_prim(CBPIR_TY_I16);
    const uint32_t t_u16  = b.add_prim(CBPIR_TY_U16);
    const uint32_t t_i32  = b.add_prim(CBPIR_TY_I32);
    const uint32_t t_i64  = b.add_prim(CBPIR_TY_I64);
    const uint32_t t_i128 = b.add_prim(CBPIR_TY_I128);
    const uint32_t t_u128 = b.add_prim(CBPIR_TY_U128);
    const uint32_t t_f32  = b.add_prim(CBPIR_TY_F32);
    const uint32_t t_f64  = b.add_prim(CBPIR_TY_F64);
    const uint32_t t_ptr  = b.add_prim(CBPIR_TY_PTR);
    const uint32_t t_ref  = b.add_prim(CBPIR_TY_REF);
    const uint32_t t_str  = b.add_prim(CBPIR_TY_STRING);
    const uint32_t t_slice     = b.add_prim(CBPIR_TY_SLICE);
    const uint32_t t_slice_mut = b.add_prim(CBPIR_TY_SLICE_MUT);
    const uint32_t t_closure   = b.add_prim(CBPIR_TY_CLOSURE);
    const uint32_t t_dyn       = b.add_prim(CBPIR_TY_DYN);

    const uint32_t t_arr32_u8 = b.add_array(t_u8, 32);
    const uint32_t t_arr2_f32 = b.add_array(t_f32, 2);
    const uint32_t t_arr4_f32 = b.add_array(t_f32, 4);

    const uint32_t t_unit_enum = b.add_enum(32, {{}, {}});
    const uint32_t t_payload_enum_large = b.add_enum(0, {{t_i64}, {t_i32}});
    const uint32_t t_payload_enum_small = b.add_enum(8, {{t_i32}, {}});

    const uint32_t t_opt_i32 = b.add_opt(t_i32);
    const uint32_t t_opt_f64 = b.add_opt(t_f64);
    const uint32_t t_opt_ref = b.add_opt(t_ref);
    const uint32_t t_opt_dyn = b.add_opt(t_dyn);

    const uint32_t t_res_i32_f32 = b.add_res(t_i32, t_f32);
    const uint32_t t_res_i64_i64 = b.add_res(t_i64, t_i64);

    const uint32_t t_invalid = b.add_prim(CBPIR_TY_INVALID);
    const uint32_t t_mem     = b.add_prim(CBPIR_TY_MEM);
    const uint32_t t_interr  = b.add_prim(CBPIR_TY_INTERNAL_ERROR);
    const uint32_t t_unknown = b.add_prim(CBPIR_TY_UNKNOWN);
    const uint32_t t_trait   = b.add_prim(CBPIR_TY_TRAIT);
    const uint32_t t_errunion   = b.add_prim(CBPIR_TY_ERRUNION);
    const uint32_t t_bad_struct = b.add_struct({t_i64, t_mem});
    const uint32_t t_bad_opt    = b.add_opt(t_trait);
    const uint32_t t_bad_slice_mem = b.add_unary(CBPIR_TY_SLICE, t_mem);
    const uint32_t t_bad_ptr_inv   = b.add_unary(CBPIR_TY_PTR, t_invalid);
    const uint32_t t_bad_ref_trait = b.add_unary(CBPIR_TY_REF, t_trait);
    const uint32_t t_struct_void_only = b.add_struct({t_void}, CBPIR_TYF_STRUCT_C);
    const uint32_t t_struct_void_f64  = b.add_struct({t_void, t_f64}, CBPIR_TYF_STRUCT_C);
    const uint32_t t_struct_reordered_u8_f64 = b.add_struct({t_u8, t_f64});
    const uint32_t t_transparent_f64 = b.add_struct({t_void, t_f64}, CBPIR_TYF_TRANSPARENT);
    const uint32_t t_transparent_arr32 = b.add_struct({t_arr32_u8}, CBPIR_TYF_TRANSPARENT);
    const uint32_t t_unit_enum_u8 = b.add_enum(8, {{}, {}, {}});
    const uint32_t t_nonzero_u64 = b.add_struct({b.add_prim(CBPIR_TY_U64)});
    const uint32_t t_char = b.add_prim(CBPIR_TY_CHAR);
    const uint32_t t_niche_opt_bool = b.add_opt(t_bool, 1u);
    const uint32_t t_niche_opt_char = b.add_opt(t_char, 2u);
    const uint32_t t_niche_opt_enum = b.add_opt(t_unit_enum_u8, 3u);
    const uint32_t t_niche_opt_struct = b.add_opt(t_nonzero_u64, 4u);
    const uint32_t t_struct_niche_bool_f64 = b.add_struct({t_niche_opt_bool, t_f64}, CBPIR_TYF_STRUCT_C);
    const uint32_t t_node = b.reserve_struct(CBPIR_TYF_STRUCT_C);
    const uint32_t t_ptr_node = b.add_unary(CBPIR_TY_PTR, t_node);
    b.set_struct_fields(t_node, {t_ptr_node, t_i64});
    const uint32_t t_tree = b.reserve_struct(CBPIR_TYF_STRUCT_C);
    const uint32_t t_slice_tree = b.add_unary(CBPIR_TY_SLICE, t_tree);
    b.set_struct_fields(t_tree, {t_slice_tree});
    const uint32_t t_bad_node = b.reserve_struct(CBPIR_TYF_STRUCT_C);
    const uint32_t t_ptr_bad_node = b.add_unary(CBPIR_TY_PTR, t_bad_node);
    b.set_struct_fields(t_bad_node, {t_ptr_bad_node, t_mem});
    const uint32_t t_direct_cycle = b.reserve_struct(CBPIR_TYF_STRUCT_C);
    b.set_struct_fields(t_direct_cycle, {t_direct_cycle});
    const uint32_t t_mixed_root = b.reserve_struct(CBPIR_TYF_STRUCT_C);
    const uint32_t t_mixed_sub = b.reserve_struct(CBPIR_TYF_STRUCT_C);
    const uint32_t t_ptr_mixed_sub = b.add_unary(CBPIR_TY_PTR, t_mixed_sub);
    b.set_struct_fields(t_mixed_root, {t_ptr_mixed_sub, t_mixed_sub});
    b.set_struct_fields(t_mixed_sub, {t_mixed_root});
    const uint32_t t_arr1_str         = b.add_array(t_str, 1);
    const uint32_t t_struct_str       = b.add_struct({t_str});

    PirLowerConfig sysv{"x86_64-unknown-linux-gnu", 64u, false, false, false, false};
    PirLowerConfig win64{"x86_64-pc-windows-msvc", 64u, false, false, true, false};
    PirLowerConfig aapcs{"aarch64-unknown-linux-gnu", 64u, false, false, false, false};
    PirLowerConfig aapcs_mac{"arm64-apple-darwin", 64u, false, false, false, true};
    PirLowerConfig wasm{"wasm32-unknown-unknown", 32u, true, true, false, false};

    std::vector<std::pair<std::string, std::string>> results;
    auto record = [&](const std::string& name, const PirLowerConfig& cfg,
                      uint32_t ret, const std::vector<uint32_t>& params) {
        CbpirFuncDecl fd = b.make_fn(ret, params);
        results.emplace_back(name, emit_fn_json(cfg, b, fd));
    };

    // [32]u8 across all 4 ABIs
    record("sysv_arr32", sysv, t_arr32_u8, {t_arr32_u8});
    record("win64_arr32", win64, t_arr32_u8, {t_arr32_u8});
    record("aapcs_arr32", aapcs, t_arr32_u8, {t_arr32_u8});
    record("wasm_arr32", wasm, t_arr32_u8, {t_arr32_u8});

    // Payload-bearing enums + unit enum
    record("sysv_enum_large", sysv, t_payload_enum_large, {t_payload_enum_large});
    record("win64_enum_large", win64, t_payload_enum_large, {t_payload_enum_large});
    record("aapcs_enum_large", aapcs, t_payload_enum_large, {t_payload_enum_large});
    record("sysv_enum_small", sysv, t_payload_enum_small, {t_payload_enum_small});
    record("win64_enum_small", win64, t_payload_enum_small, {t_payload_enum_small});
    record("sysv_enum_unit", sysv, t_unit_enum, {t_unit_enum});

    // 16-byte slice, closure, dyn
    record("sysv_slice", sysv, t_slice, {t_slice, t_slice_mut});
    record("win64_slice", win64, t_slice, {t_slice});
    record("aapcs_slice", aapcs, t_slice, {t_slice});
    record("wasm_slice", wasm, t_slice, {t_slice});
    record("sysv_closure", sysv, t_closure, {t_closure});
    record("win64_closure", win64, t_closure, {t_closure});
    record("sysv_dyn", sysv, t_dyn, {t_dyn});
    record("win64_dyn", win64, t_dyn, {t_dyn});

    // Option & Result
    record("sysv_opt_f64", sysv, t_opt_f64, {t_opt_f64});
    record("win64_opt_f64", win64, t_opt_f64, {t_opt_f64});
    record("sysv_opt_i32", sysv, t_opt_i32, {t_opt_i32});
    record("win64_opt_i32", win64, t_opt_i32, {t_opt_i32});
    record("sysv_opt_ref", sysv, t_opt_ref, {t_opt_ref});
    record("win64_opt_ref", win64, t_opt_ref, {t_opt_ref});
    record("sysv_opt_dyn", sysv, t_opt_dyn, {t_opt_dyn});
    record("win64_opt_dyn", win64, t_opt_dyn, {t_opt_dyn});
    record("sysv_res_i32_f32", sysv, t_res_i32_f32, {t_res_i32_f32});
    record("win64_res_i32_f32", win64, t_res_i32_f32, {t_res_i32_f32});
    record("sysv_res_i64_i64", sysv, t_res_i64_i64, {t_res_i64_i64});
    record("win64_res_i64_i64", win64, t_res_i64_i64, {t_res_i64_i64});

    // i128 / u128 across all 4 ABIs
    record("win64_i128", win64, t_i128, {t_i128, t_u128});
    record("sysv_i128_direct", sysv, t_i128, {t_i128, t_u128});
    record("sysv_i128_exhaust", sysv, t_void, {t_i64, t_i64, t_i64, t_i64, t_i64, t_i128, t_i64});
    record("aapcs_i128", aapcs, t_i128, {t_i128});
    record("wasm_i128", wasm, t_i128, {t_i128});

    // SysV register exhaustion (sret + GPR + FPR)
    record("sysv_sret_gpr_exhaust", sysv, t_arr32_u8, {t_i64, t_i64, t_i64, t_i64, t_slice, t_i64});
    record("sysv_fpr_exhaust_opt", sysv, t_void,
           {t_f64, t_f64, t_f64, t_f64, t_f64, t_f64, t_f64, t_f64, t_opt_f64, t_i64});
    record("sysv_fpr_exhaust_arr", sysv, t_void,
           {t_f64, t_f64, t_f64, t_f64, t_f64, t_f64, t_f64, t_arr4_f32, t_arr2_f32});
    record("aapcs_hfa_arr4_f32", aapcs, t_arr4_f32, {t_arr4_f32});

    // Existing scalar rules preserved
    record("sysv_scalars", sysv, t_bool, {t_bool, t_i8, t_u8, t_i16, t_u16, t_i32, t_f32, t_f64, t_ptr, t_str});
    record("win64_scalars", win64, t_bool, {t_bool, t_i8, t_u8, t_i16, t_u16, t_f32, t_f64, t_ptr});
    record("aapcs_linux_scalars", aapcs, t_i8, {t_bool, t_i8, t_u16});
    record("aapcs_mac_scalars", aapcs_mac, t_i8, {t_bool, t_i8, t_u16});
    record("wasm_scalars", wasm, t_i8, {t_bool, t_i8, t_u16, t_ptr});

    // Internal non-C-ABI types rejected with diagnostics
    record("reject_invalid", sysv, t_void, {t_invalid});
    record("reject_mem", sysv, t_void, {t_mem});
    record("reject_internal_error", win64, t_interr, {});
    record("reject_unknown", aapcs, t_void, {t_unknown});
    record("reject_trait", wasm, t_void, {t_trait});
    record("reject_errunion", sysv, t_void, {t_errunion});
    record("reject_nested_struct_mem", sysv, t_void, {t_bad_struct});
    record("reject_nested_opt_trait", win64, t_bad_opt, {});
    record("reject_slice_mem", sysv, t_void, {t_bad_slice_mem});
    record("reject_ptr_invalid", win64, t_void, {t_bad_ptr_inv});
    record("reject_ref_trait", aapcs, t_void, {t_bad_ref_trait});
    record("reject_oob_ret_tid", sysv, 999999u, {});
    record("reject_oob_param_tid", sysv, t_void, {999999u});
    {
        CbpirFuncDecl bad_fd{};
        bad_fd.ret_type = t_void;
        bad_fd.params_start = 99999u;
        bad_fd.params_len = 2u;
        bad_fd.flags = CBPIR_FN_EXTERN;
        results.emplace_back("reject_oob_param_range", emit_fn_json(sysv, b, bad_fd));
    }

    // Struct void storage field, #843 reordered/transparent structs, niche Option[T], & nested String/Bytes
    record("sysv_struct_void_only", sysv, t_struct_void_only, {t_struct_void_only});
    record("sysv_struct_void_f64", sysv, t_struct_void_f64, {t_struct_void_f64});
    record("sysv_struct_reordered_u8_f64", sysv, t_struct_reordered_u8_f64, {t_struct_reordered_u8_f64});
    record("sysv_transparent_f64", sysv, t_transparent_f64, {t_transparent_f64});
    record("sysv_transparent_arr32", sysv, t_transparent_arr32, {t_transparent_arr32});
    record("sysv_niche_opt_bool", sysv, t_niche_opt_bool, {t_niche_opt_bool});
    record("win64_niche_opt_bool", win64, t_niche_opt_bool, {t_niche_opt_bool});
    record("sysv_niche_opt_char", sysv, t_niche_opt_char, {t_niche_opt_char});
    record("sysv_niche_opt_enum", sysv, t_niche_opt_enum, {t_niche_opt_enum});
    record("sysv_niche_opt_struct", sysv, t_niche_opt_struct, {t_niche_opt_struct});
    record("win64_niche_opt_struct", win64, t_niche_opt_struct, {t_niche_opt_struct});
    record("sysv_struct_niche_bool_f64", sysv, t_struct_niche_bool_f64, {t_struct_niche_bool_f64});
    record("sysv_ptr_node", sysv, t_i64, {t_ptr_node});
    record("sysv_node_byval", sysv, t_node, {t_node});
    record("win64_node_byval", win64, t_node, {t_node});
    record("sysv_slice_tree", sysv, t_slice_tree, {t_slice_tree});
    record("reject_ptr_bad_node", sysv, t_void, {t_ptr_bad_node});
    record("reject_bad_node_byval", sysv, t_void, {t_bad_node});
    record("reject_direct_cycle", sysv, t_void, {t_direct_cycle});
    record("reject_mixed_byval_cycle", sysv, t_void, {t_mixed_root});
    record("wasm_arr1_str", wasm, t_arr1_str, {t_arr1_str});
    record("wasm_struct_str", wasm, t_struct_str, {t_struct_str});

    std::cout << "{";
    for (size_t i = 0; i < results.size(); ++i) {
        if (i) std::cout << ",";
        std::cout << json_escape(results[i].first) << ":" << results[i].second;
    }
    std::cout << "}\n";
    return 0;
}
"""


class CAbiClassifierCppHarnessTests(unittest.TestCase):
    """Compile and run the real C ABI classifier extracted from pir_lower_rt.cpp."""

    @classmethod
    def setUpClass(cls) -> None:
        cxx = shutil.which("g++") or shutil.which("clang++") or shutil.which("c++")
        if not cxx:
            raise unittest.SkipTest("C++ compiler required to run C ABI classifier harness")
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="kova-c-abi-harness-")
        work = Path(cls._tmpdir.name)
        src_path = work / "c_abi_harness.cpp"
        bin_path = work / "c_abi_harness"
        src_path.write_text(
            CPP_HARNESS_PREFIX + _extract_c_abi_cpp_slice() + CPP_HARNESS_SUFFIX,
            encoding="utf-8",
        )
        compile_res = subprocess.run(
            [
                cxx,
                "-std=c++20",
                "-Wall",
                "-Wextra",
                "-Werror",
                f"-I{BRIDGE_DIR}",
                str(src_path),
                "-o",
                str(bin_path),
            ],
            capture_output=True,
            text=True,
        )
        if compile_res.returncode != 0:
            raise AssertionError(
                f"Failed to compile C ABI harness:\nstdout:\n{compile_res.stdout}\nstderr:\n{compile_res.stderr}"
            )
        run_res = subprocess.run([str(bin_path)], capture_output=True, text=True, check=True)
        cls.cases = json.loads(run_res.stdout)

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "_tmpdir"):
            cls._tmpdir.cleanup()

    def test_array_32_u8_all_abis(self) -> None:
        # SysV: 32B > 16B -> sret return + byval param with matching attributes
        sysv = self.cases["sysv_arr32"]
        self.assertTrue(sysv["ok"])
        self.assertEqual(sysv["ret_mode"], "Sret")
        self.assertEqual(sysv["ret_ty"], "void")
        self.assertEqual(sysv["param_modes"], ["Byval"])
        self.assertEqual(sysv["llvm_params"], ["ptr", "ptr"])
        self.assertIn("noalias", sysv["param_attrs"][0])
        self.assertIn("sret([32 x i8])", sysv["param_attrs"][0])
        self.assertIn("byval([32 x i8])", sysv["param_attrs"][1])
        self.assertIn("align(8)", sysv["param_attrs"][1])

        # Win64: 32B > 8B -> sret return + caller-copy ptr (no byval)
        win64 = self.cases["win64_arr32"]
        self.assertEqual(win64["ret_mode"], "Sret")
        self.assertEqual(win64["param_modes"], ["CallerCopy"])
        self.assertEqual(win64["llvm_params"], ["ptr", "ptr"])
        self.assertIn("sret([32 x i8])", win64["param_attrs"][0])
        self.assertEqual(win64["param_attrs"][1], [])

        # AAPCS64: 32B non-HFA -> sret + caller-copy
        aapcs = self.cases["aapcs_arr32"]
        self.assertEqual(aapcs["ret_mode"], "Sret")
        self.assertEqual(aapcs["param_modes"], ["CallerCopy"])

        # Wasm: multi-leaf -> sret + byval with natural align(1), NOT align(8)
        wasm = self.cases["wasm_arr32"]
        self.assertEqual(wasm["ret_mode"], "Sret")
        self.assertEqual(wasm["param_modes"], ["Byval"])
        self.assertIn("byval([32 x i8])", wasm["param_attrs"][1])
        self.assertIn("align(1)", wasm["param_attrs"][1])
        self.assertNotIn("align(8)", wasm["param_attrs"][1])

    def test_payload_and_unit_enums(self) -> None:
        # Large payload enum (36B) -> indirect everywhere
        for key, exp_param in (
            ("sysv_enum_large", "Byval"),
            ("win64_enum_large", "CallerCopy"),
            ("aapcs_enum_large", "CallerCopy"),
        ):
            c = self.cases[key]
            self.assertTrue(c["ok"], key)
            self.assertEqual(c["ret_mode"], "Sret", key)
            self.assertEqual(c["param_modes"], [exp_param], key)

        # Small payload enum (9B, tag_bits=8, payload=8B):
        # SysV -> 2 GPRs ({i64, i8}); Win64 -> 9B not pow2 <= 8 -> Sret + CallerCopy
        sysv_sm = self.cases["sysv_enum_small"]
        self.assertEqual(sysv_sm["ret_mode"], "Direct")
        self.assertEqual(sysv_sm["ret_ty"], "{i64, i8}")
        self.assertEqual(sysv_sm["param_modes"], ["Direct"])
        self.assertEqual(sysv_sm["llvm_params"], ["i64", "i8"])

        win64_sm = self.cases["win64_enum_small"]
        self.assertEqual(win64_sm["ret_mode"], "Sret")
        self.assertEqual(win64_sm["param_modes"], ["CallerCopy"])

        # Unit enum stays direct scalar tag
        unit = self.cases["sysv_enum_unit"]
        self.assertEqual(unit["ret_mode"], "Direct")
        self.assertEqual(unit["ret_ty"], "i32")
        self.assertEqual(unit["llvm_params"], ["i32"])

    def test_slice_closure_dyn_aggregates(self) -> None:
        # SysV: 16B two-word aggregates -> Direct {i64, i64} (2 GPRs each)
        sysv_sl = self.cases["sysv_slice"]
        self.assertEqual(sysv_sl["ret_mode"], "Direct")
        self.assertEqual(sysv_sl["ret_ty"], "{i64, i64}")
        self.assertEqual(sysv_sl["param_modes"], ["Direct", "Direct"])
        self.assertEqual(sysv_sl["llvm_params"], ["i64", "i64", "i64", "i64"])

        for key in ("sysv_closure", "sysv_dyn"):
            c = self.cases[key]
            self.assertEqual(c["ret_mode"], "Direct", key)
            self.assertEqual(c["ret_ty"], "{i64, i64}", key)
            self.assertEqual(c["llvm_params"], ["i64", "i64"], key)

        # Win64: 16B > 8B -> Sret + CallerCopy
        for key in ("win64_slice", "win64_closure", "win64_dyn"):
            c = self.cases[key]
            self.assertEqual(c["ret_mode"], "Sret", key)
            self.assertEqual(c["param_modes"], ["CallerCopy"], key)
            self.assertEqual(c["llvm_params"], ["ptr", "ptr"], key)

        # AAPCS64: 16B align 8 -> [2 x i64]
        aapcs_sl = self.cases["aapcs_slice"]
        self.assertEqual(aapcs_sl["ret_mode"], "Direct")
        self.assertEqual(aapcs_sl["ret_ty"], "[2 x i64]")
        self.assertEqual(aapcs_sl["llvm_params"], ["[2 x i64]"])

        # Wasm: 2 leaves -> Sret + Byval with natural align(4), NOT align(8)
        wasm_sl = self.cases["wasm_slice"]
        self.assertEqual(wasm_sl["ret_mode"], "Sret")
        self.assertEqual(wasm_sl["param_modes"], ["Byval"])
        self.assertIn("byval({ptr, i32})", wasm_sl["param_attrs"][1])
        self.assertIn("align(4)", wasm_sl["param_attrs"][1])
        self.assertNotIn("align(8)", wasm_sl["param_attrs"][1])

    def test_option_and_result_aggregates(self) -> None:
        # Option[f64]: SysV {i8, double} (1 GPR + 1 FPR); Win64 Sret + CallerCopy
        sysv_of = self.cases["sysv_opt_f64"]
        self.assertEqual(sysv_of["ret_mode"], "Direct")
        self.assertEqual(sysv_of["ret_ty"], "{i8, double}")
        self.assertEqual(sysv_of["llvm_params"], ["i8", "double"])

        win64_of = self.cases["win64_opt_f64"]
        self.assertEqual(win64_of["ret_mode"], "Sret")
        self.assertEqual(win64_of["param_modes"], ["CallerCopy"])

        # Option[i32] (8B): Direct i64 on both SysV and Win64
        self.assertEqual(self.cases["sysv_opt_i32"]["ret_ty"], "i64")
        self.assertEqual(self.cases["win64_opt_i32"]["ret_ty"], "i64")

        # Nullable Option[&T] -> ptr scalar; Nullable Option[dyn T] -> 16B aggregate
        self.assertEqual(self.cases["sysv_opt_ref"]["ret_ty"], "ptr")
        self.assertEqual(self.cases["win64_opt_ref"]["ret_ty"], "ptr")
        self.assertEqual(self.cases["sysv_opt_dyn"]["ret_ty"], "{i64, i64}")
        self.assertEqual(self.cases["win64_opt_dyn"]["ret_mode"], "Sret")
        self.assertEqual(self.cases["win64_opt_dyn"]["param_modes"], ["CallerCopy"])

        # Result[i32, f32] (12B): SysV {i64, float} (1 GPR + 1 FPR); Win64 Sret + CallerCopy
        sysv_r = self.cases["sysv_res_i32_f32"]
        self.assertEqual(sysv_r["ret_mode"], "Direct")
        self.assertEqual(sysv_r["ret_ty"], "{i64, float}")
        self.assertEqual(sysv_r["llvm_params"], ["i64", "float"])

        win64_r = self.cases["win64_res_i32_f32"]
        self.assertEqual(win64_r["ret_mode"], "Sret")
        self.assertEqual(win64_r["param_modes"], ["CallerCopy"])

        # Result[i64, i64] (24B): indirect on both SysV and Win64
        self.assertEqual(self.cases["sysv_res_i64_i64"]["ret_mode"], "Sret")
        self.assertEqual(self.cases["sysv_res_i64_i64"]["param_modes"], ["Byval"])
        self.assertEqual(self.cases["win64_res_i64_i64"]["ret_mode"], "Sret")
        self.assertEqual(self.cases["win64_res_i64_i64"]["param_modes"], ["CallerCopy"])

    def test_i128_and_u128_across_abis(self) -> None:
        # Win64: 16-byte i128/u128 MUST be indirect (Sret + CallerCopy)
        win64 = self.cases["win64_i128"]
        self.assertEqual(win64["ret_mode"], "Sret")
        self.assertEqual(win64["ret_ty"], "void")
        self.assertEqual(win64["param_modes"], ["CallerCopy", "CallerCopy"])
        self.assertEqual(win64["llvm_params"], ["ptr", "ptr", "ptr"])
        self.assertIn("sret(i128)", win64["param_attrs"][0])
        self.assertEqual(win64["param_attrs"][1], [])
        self.assertEqual(win64["param_attrs"][2], [])

        # SysV: Direct i128 when >= 2 GPRs available
        sysv_d = self.cases["sysv_i128_direct"]
        self.assertEqual(sysv_d["ret_mode"], "Direct")
        self.assertEqual(sysv_d["ret_ty"], "i128")
        self.assertEqual(sysv_d["param_modes"], ["Direct", "Direct"])
        self.assertEqual(sysv_d["llvm_params"], ["i128", "i128"])

        # SysV: after 5 GPRs (gpr_left=1), i128 spills to Byval(align 16) and leaves 1 GPR for trailing i64
        sysv_e = self.cases["sysv_i128_exhaust"]
        self.assertEqual(
            sysv_e["param_modes"],
            ["Direct", "Direct", "Direct", "Direct", "Direct", "Byval", "Direct"],
        )
        self.assertIn("byval(i128)", sysv_e["param_attrs"][5])
        self.assertIn("align(16)", sysv_e["param_attrs"][5])

        # AAPCS64 & Wasm: direct i128 preserved
        self.assertEqual(self.cases["aapcs_i128"]["ret_ty"], "i128")
        self.assertEqual(self.cases["aapcs_i128"]["llvm_params"], ["i128"])
        self.assertEqual(self.cases["wasm_i128"]["ret_ty"], "i128")
        self.assertEqual(self.cases["wasm_i128"]["llvm_params"], ["i128"])

    def test_sysv_register_exhaustion_and_aapcs_hfa(self) -> None:
        # sret takes RDI (gpr_left: 6->5), 4 i64s take 4 GPRs (gpr_left: 5->1),
        # 16B slice needs 2 GPRs -> spills to Byval, trailing i64 still Direct
        sret_ex = self.cases["sysv_sret_gpr_exhaust"]
        self.assertEqual(sret_ex["ret_mode"], "Sret")
        self.assertEqual(
            sret_ex["param_modes"],
            ["Direct", "Direct", "Direct", "Direct", "Byval", "Direct"],
        )

        # 8 f64s exhaust FPRs (fpr_left: 8->0); Option[f64] needs 1 GPR + 1 FPR -> Byval
        fpr_opt = self.cases["sysv_fpr_exhaust_opt"]
        self.assertEqual(fpr_opt["param_modes"][8], "Byval")
        self.assertEqual(fpr_opt["param_modes"][9], "Direct")

        # 7 f64s leave fpr_left=1; [4]f32 needs 2 FPRs -> spills to Byval WITHOUT consuming
        # the last FPR, so trailing [2]f32 (needs 1 FPR) still passes Direct as <2 x float>!
        fpr_arr = self.cases["sysv_fpr_exhaust_arr"]
        self.assertEqual(fpr_arr["param_modes"][7], "Byval")
        self.assertEqual(fpr_arr["param_modes"][8], "Direct")
        self.assertEqual(fpr_arr["llvm_params"][8], "<2 x float>")

        # AAPCS64 HFA for [4]f32
        hfa = self.cases["aapcs_hfa_arr4_f32"]
        self.assertEqual(hfa["ret_mode"], "Direct")
        self.assertEqual(hfa["ret_ty"], "[4 x float]")
        self.assertEqual(hfa["llvm_params"], ["[4 x float]"])

    def test_existing_scalar_rules_preserved(self) -> None:
        sysv = self.cases["sysv_scalars"]
        self.assertEqual(sysv["ret_attrs"], ["zext"])
        self.assertEqual(sysv["param_attrs"][0], ["zext"])   # bool
        self.assertEqual(sysv["param_attrs"][1], ["sext"])   # i8
        self.assertEqual(sysv["param_attrs"][2], ["zext"])   # u8
        self.assertEqual(sysv["param_attrs"][3], ["sext"])   # i16
        self.assertEqual(sysv["param_attrs"][4], ["zext"])   # u16
        self.assertEqual(sysv["param_attrs"][5], [])         # i32
        self.assertEqual(sysv["llvm_params"][9], "ptr")      # String -> cstr ptr

        win64 = self.cases["win64_scalars"]
        self.assertEqual(win64["ret_attrs"], ["zext"])       # bool zext on Win64
        self.assertEqual(win64["param_attrs"][0], ["zext"])
        self.assertEqual(win64["param_attrs"][1], [])        # i8 no sext on Win64
        self.assertEqual(win64["param_attrs"][2], [])        # u8 no zext on Win64

        aapcs_linux = self.cases["aapcs_linux_scalars"]
        self.assertEqual(aapcs_linux["ret_attrs"], [])
        self.assertEqual(aapcs_linux["param_attrs"], [[], [], []])

        aapcs_mac = self.cases["aapcs_mac_scalars"]
        self.assertEqual(aapcs_mac["ret_attrs"], ["sext"])
        self.assertEqual(aapcs_mac["param_attrs"], [["zext"], ["sext"], ["zext"]])

        wasm = self.cases["wasm_scalars"]
        self.assertEqual(wasm["ret_attrs"], ["sext"])
        self.assertEqual(wasm["param_attrs"], [["zext"], ["sext"], ["zext"], []])

    def test_internal_non_c_abi_types_rejected(self) -> None:
        for key, token in (
            ("reject_invalid", "invalid"),
            ("reject_mem", "mem"),
            ("reject_internal_error", "internal_error"),
            ("reject_unknown", "unknown"),
            ("reject_trait", "trait"),
            ("reject_errunion", "errunion"),
            ("reject_nested_struct_mem", "mem"),
            ("reject_nested_opt_trait", "trait"),
            ("reject_slice_mem", "mem"),
            ("reject_ptr_invalid", "invalid"),
            ("reject_ref_trait", "trait"),
        ):
            c = self.cases[key]
            self.assertFalse(c["ok"], key)
            self.assertIn("unsupported internal type in C ABI", c["err"], key)
            self.assertIn(token, c["err"], key)

        for key in ("reject_oob_ret_tid", "reject_oob_param_tid"):
            c = self.cases[key]
            self.assertFalse(c["ok"], key)
            self.assertIn("invalid C ABI type id", c["err"], key)

        oob_rng = self.cases["reject_oob_param_range"]
        self.assertFalse(oob_rng["ok"])
        self.assertIn("param range out of bounds", oob_rng["err"])

    def test_struct_void_fields_and_nested_text_aggregates(self) -> None:
        # struct { u: void } -> 1-byte i8 storage leaf (NOT empty/void!)
        sv = self.cases["sysv_struct_void_only"]
        self.assertTrue(sv["ok"])
        self.assertEqual(sv["ret_mode"], "Direct")
        self.assertEqual(sv["ret_ty"], "i8")
        self.assertEqual(sv["llvm_params"], ["i8"])

        # struct { u: void, x: f64 } -> {i8, double} (1 GPR + 1 FPR, NOT single double!)
        svf = self.cases["sysv_struct_void_f64"]
        self.assertTrue(svf["ok"])
        self.assertEqual(svf["ret_mode"], "Direct")
        self.assertEqual(svf["ret_ty"], "{i8, double}")
        self.assertEqual(svf["llvm_params"], ["i8", "double"])

        # Nested String/Bytes in aggregates on Wasm32 -> Sret + Byval(align 8), NOT single 4B ptr!
        for key in ("wasm_arr1_str", "wasm_struct_str"):
            c = self.cases[key]
            self.assertTrue(c["ok"], key)
            self.assertEqual(c["ret_mode"], "Sret", key)
            self.assertEqual(c["param_modes"], ["Byval"], key)
            self.assertIn("align(8)", c["param_attrs"][1], key)

    def test_reordered_transparent_and_niche_option(self) -> None:
        # #843: default unannotated struct { u8, f64 } reorders f64 to offset 0 -> {double, i8}
        reo = self.cases["sysv_struct_reordered_u8_f64"]
        self.assertTrue(reo["ok"])
        self.assertEqual(reo["ret_mode"], "Direct")
        self.assertEqual(reo["ret_ty"], "{double, i8}")
        self.assertEqual(reo["llvm_params"], ["double", "i8"])

        # #843: @repr(transparent) with ZST + f64 classifies identically to f64
        tf = self.cases["sysv_transparent_f64"]
        self.assertTrue(tf["ok"])
        self.assertEqual(tf["ret_mode"], "Direct")
        self.assertEqual(tf["ret_ty"], "double")
        self.assertEqual(tf["llvm_params"], ["double"])

        # #843: @repr(transparent) wrapping [32]u8 stays Sret + Byval with wrapper struct type
        ta = self.cases["sysv_transparent_arr32"]
        self.assertTrue(ta["ok"])
        self.assertEqual(ta["ret_mode"], "Sret")
        self.assertEqual(ta["param_modes"], ["Byval"])
        self.assertIn("sret({[32 x i8]})", ta["param_attrs"][0])
        self.assertIn("byval({[32 x i8]})", ta["param_attrs"][1])

        # Niche Option[bool] -> Direct i8 (with zext on SysV, no zext on Win64)
        nb_sysv = self.cases["sysv_niche_opt_bool"]
        self.assertEqual(nb_sysv["ret_mode"], "Direct")
        self.assertEqual(nb_sysv["ret_ty"], "i8")
        self.assertEqual(nb_sysv["ret_attrs"], ["zext"])
        self.assertEqual(nb_sysv["llvm_params"], ["i8"])
        self.assertEqual(nb_sysv["param_attrs"], [["zext"]])

        nb_win = self.cases["win64_niche_opt_bool"]
        self.assertEqual(nb_win["ret_mode"], "Direct")
        self.assertEqual(nb_win["ret_ty"], "i8")
        self.assertEqual(nb_win["ret_attrs"], [])
        self.assertEqual(nb_win["llvm_params"], ["i8"])

        # Niche Option[char] -> Direct i32
        nc = self.cases["sysv_niche_opt_char"]
        self.assertEqual(nc["ret_mode"], "Direct")
        self.assertEqual(nc["ret_ty"], "i32")
        self.assertEqual(nc["llvm_params"], ["i32"])

        # Niche Option[UnitEnum(u8)] -> Direct i8 with zext
        ne = self.cases["sysv_niche_opt_enum"]
        self.assertEqual(ne["ret_mode"], "Direct")
        self.assertEqual(ne["ret_ty"], "i8")
        self.assertEqual(ne["ret_attrs"], ["zext"])
        self.assertEqual(ne["llvm_params"], ["i8"])
        self.assertEqual(ne["param_attrs"], [["zext"]])

        # Niche Option[NonZeroU64] (8B struct) -> Direct i64 on both SysV and Win64
        for key in ("sysv_niche_opt_struct", "win64_niche_opt_struct"):
            ns = self.cases[key]
            self.assertEqual(ns["ret_mode"], "Direct", key)
            self.assertEqual(ns["ret_ty"], "i64", key)
            self.assertEqual(ns["llvm_params"], ["i64"], key)

        # @repr(C) struct { Option[bool] (niche), f64 } -> {i8, double}
        sn = self.cases["sysv_struct_niche_bool_f64"]
        self.assertEqual(sn["ret_mode"], "Direct")
        self.assertEqual(sn["ret_ty"], "{i8, double}")
        self.assertEqual(sn["llvm_params"], ["i8", "double"])

    def test_recursive_c_abi_types(self) -> None:
        # Self-referential pointer / by-value struct / slice must succeed
        pn = self.cases["sysv_ptr_node"]
        self.assertTrue(pn["ok"], pn)
        self.assertEqual(pn["ret_ty"], "i64")
        self.assertEqual(pn["llvm_params"], ["ptr"])

        nb = self.cases["sysv_node_byval"]
        self.assertTrue(nb["ok"], nb)
        self.assertEqual(nb["ret_mode"], "Direct")
        self.assertEqual(nb["ret_ty"], "{i64, i64}")
        self.assertEqual(nb["llvm_params"], ["i64", "i64"])

        nb_win = self.cases["win64_node_byval"]
        self.assertTrue(nb_win["ok"], nb_win)
        self.assertEqual(nb_win["ret_mode"], "Sret")
        self.assertEqual(nb_win["param_modes"], ["CallerCopy"])

        st = self.cases["sysv_slice_tree"]
        self.assertTrue(st["ok"], st)
        self.assertEqual(st["ret_mode"], "Direct")
        self.assertEqual(st["ret_ty"], "{i64, i64}")
        self.assertEqual(st["llvm_params"], ["i64", "i64"])

        # Self-referential struct with nested internal type (Mem) must still be rejected
        for key in ("reject_ptr_bad_node", "reject_bad_node_byval"):
            c = self.cases[key]
            self.assertFalse(c["ok"], key)
            self.assertIn("unsupported internal type in C ABI", c["err"], key)
            self.assertIn("mem", c["err"], key)

        # Direct by-value cycle (and mixed pointer + by-value cycle) must be rejected
        for key in ("reject_direct_cycle", "reject_mixed_byval_cycle"):
            c = self.cases[key]
            self.assertFalse(c["ok"], key)
            self.assertIn("recursive C ABI type", c["err"], key)

    def test_emit_foreign_call_applies_matching_call_site_attrs(self) -> None:
        src = PIR_LOWER_RT_CPP.read_text(encoding="utf-8")
        fn_body = _extract_balanced_block(src, "bool PirLowerer::emit_foreign_call(")
        helper_body = _extract_balanced_block(
            src, "template <typename Target, typename ArgT>\nbool apply_c_abi_target_attrs("
        )
        self.assertIn("apply_c_abi_target_attrs(call, true,", fn_body)
        self.assertIn("ConstantAggregateZero::get(buf_ty)", fn_body)
        self.assertIn("0u < target->arg_size()", helper_body)
        self.assertIn("target->addRetAttr(ret_abi.extend)", helper_body)
        self.assertIn("llvm::Attribute::getWithByValType(ctx, bty)", helper_body)
        self.assertIn("c_abi_byval_align(is_sysv, pa.layout.align)", helper_body)
        self.assertIn("target->addParamAttr(idx, pa.extend)", helper_body)
        lower_src = PIR_LOWER_CPP.read_text(encoding="utf-8")
        self.assertIn('"cabi.retpack"', lower_src)
        retpack_idx = lower_src.index('"cabi.retpack"')
        self.assertIn("ConstantAggregateZero::get(buf_ty)", lower_src[retpack_idx : retpack_idx + 240])


E2E_C_ABI_SOURCE = """\
package c_abi_classifier_e2e

pub enum PayloadMsg {
    Small(i32),
    Big(i64, i64),
}

@export("c_arr32")
pub fn c_arr32(a: [32]u8) -> [32]u8 {
    return a
}

@export("c_payload_enum")
pub fn c_payload_enum(m: PayloadMsg) -> PayloadMsg {
    return m
}

@export("c_slice")
pub fn c_slice(s: []u8) -> []u8 {
    return s
}

@export("c_opt_f64")
pub fn c_opt_f64(v: Option[f64]) -> Option[f64] {
    return v
}

@export("c_res_i32_f32")
pub fn c_res_i32_f32(v: Result[i32, f32]) -> Result[i32, f32] {
    return v
}

@repr(transparent)
pub struct WrapF64 {
    _z: (),
    val: f64,
}

@repr(C)
pub struct CNode {
    pub next: *const CNode,
    pub val: i64,
}

extern "C" fn ext_walk_node(n: *const CNode) -> i64

@export("c_i128")
pub fn c_i128(v: i128) -> i128 {
    return v
}

@export("c_opt_bool")
pub fn c_opt_bool(v: Option[bool]) -> Option[bool] {
    return v
}

@export("c_wrap_f64")
pub fn c_wrap_f64(v: WrapF64) -> WrapF64 {
    return v
}

@export("c_node_ptr")
pub fn c_node_ptr(n: *const CNode) -> i64 {
    return unsafe { ext_walk_node(n) }
}

@export("c_node_byval")
pub fn c_node_byval(n: CNode) -> CNode {
    return n
}

fn main() -> i64 {
    return 0
}
"""


@unittest.skipUnless(resolve_kova_bin(), "Set KOVA_BIN or build build/kova to run E2E IR tests")
class CAbiClassifierCliEmitTests(unittest.TestCase):
    """Verify actual emitted LLVM IR for @export C wrappers when kova is available."""

    def _emit_ir(self, target: str) -> str:
        kova = resolve_kova_bin()
        assert kova is not None
        with tempfile.TemporaryDirectory(prefix="kova-c-abi-e2e-") as td:
            src = Path(td) / "c_abi.kova"
            src.write_text(E2E_C_ABI_SOURCE, encoding="utf-8")
            env = {
                **os.environ,
                "KOVA_SOURCE_ROOT": str(ROOT),
                "KOVA_STD_DIR": str(ROOT / "std"),
                "KOVA_NO_CACHE": "1",
            }
            res = subprocess.run(
                [str(kova), "check", str(src), "--emit-llvm", "--opt=0", f"--target={target}"],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            return res.stdout

    def test_sysv_x86_64_ir_signatures(self) -> None:
        ir = self._emit_ir("x86_64-unknown-linux-gnu")
        self.assertRegex(ir, r"define[^\n]*void @c_arr32\([^\n]*sret\(\[32 x i8\]\)[^\n]*byval\(\[32 x i8\]\)")
        self.assertRegex(ir, r"define[^\n]*void @c_payload_enum\([^\n]*sret\([^\)]+\)[^\n]*byval\([^\)]+\)")
        self.assertRegex(ir, r"define[^\n]*\{\s*i64,\s*i64\s*\} @c_slice\(i64[^\n]*i64")
        self.assertRegex(ir, r"define[^\n]*\{\s*i8,\s*double\s*\} @c_opt_f64\(i8[^\n]*double")
        self.assertRegex(ir, r"define[^\n]*\{\s*i64,\s*float\s*\} @c_res_i32_f32\(i64[^\n]*float")
        self.assertRegex(ir, r"define[^\n]*i128 @c_i128\(i128")
        self.assertRegex(ir, r"define[^\n]*zeroext i8 @c_opt_bool\(i8 zeroext")
        self.assertRegex(ir, r"define[^\n]*double @c_wrap_f64\(double")
        self.assertRegex(ir, r"declare[^\n]*i64 @ext_walk_node\(ptr\)")
        self.assertRegex(ir, r"define[^\n]*\{\s*i64,\s*i64\s*\} @c_node_byval\(i64[^\n]*i64")

    def test_win64_ir_signatures(self) -> None:
        ir = self._emit_ir("x86_64-pc-windows-msvc")
        self.assertRegex(ir, r"define[^\n]*void @c_arr32\([^\n]*sret\(\[32 x i8\]\)[^\n]*ptr")
        self.assertRegex(ir, r"define[^\n]*void @c_slice\([^\n]*sret\([^\)]+\)[^\n]*ptr")
        self.assertRegex(ir, r"define[^\n]*void @c_opt_f64\([^\n]*sret\([^\)]+\)[^\n]*ptr")
        self.assertRegex(ir, r"define[^\n]*void @c_res_i32_f32\([^\n]*sret\([^\)]+\)[^\n]*ptr")
        self.assertRegex(ir, r"define[^\n]*void @c_i128\([^\n]*sret\(i128\)[^\n]*ptr")
        self.assertRegex(ir, r"define[^\n]*i8 @c_opt_bool\(i8")
        self.assertRegex(ir, r"define[^\n]*double @c_wrap_f64\(double")
        self.assertRegex(ir, r"declare[^\n]*i64 @ext_walk_node\(ptr\)")
        self.assertRegex(ir, r"define[^\n]*void @c_node_byval\([^\n]*sret\([^\)]+\)[^\n]*ptr")
        # Win64 caller-copy params must NOT use byval
        m = re.search(r"define[^\n]*void @c_i128\([^\n]*\)", ir)
        self.assertIsNotNone(m)
        self.assertNotIn("byval", m.group(0))


if __name__ == "__main__":
    unittest.main()
