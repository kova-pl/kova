#include "pir_lower_internal.h"

#include <llvm/IR/Constants.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/GlobalVariable.h>

#include <algorithm>
#include <cstring>
#include <functional>

namespace kova::pir {

namespace {

uint64_t fnv1a_64(std::string_view s, uint64_t seed = 0xcbf29ce484222325ull) noexcept {
    uint64_t h = seed;
    for (unsigned char c : s) {
        h ^= static_cast<uint64_t>(c);
        h *= 0x00000100000001b3ull;
    }
    return h;
}

bool is_valid_alignment(uint64_t a) noexcept { return a >= 1u && a <= 4096u && (a & (a - 1u)) == 0u; }
bool checked_add_u64(uint64_t a, uint64_t b, uint64_t& out) noexcept { if (b > UINT64_MAX - a) return false; out = a + b; return true; }
bool checked_align_up(uint64_t val, uint64_t align, uint64_t& out) noexcept {
    if (align <= 1u || val % align == 0u) { out = val; return true; }
    return checked_add_u64(val, align - (val % align), out);
}
uint64_t enum_tag_bytes(uint16_t b) noexcept { return b == 8u ? 1u : b == 16u ? 2u : b == 64u ? 8u : 4u; }
bool is_storage_void_type(const cbpir::CbpirView& v, uint32_t id) noexcept {
    return id == cbpir::CBPIR_NONE || (id < v.type_count && v.types[id].kind == cbpir::CBPIR_TY_VOID);
}
bool is_struct_fixed_order(const cbpir::CbpirType& t, std::string_view name) noexcept {
    return (t.flags & (cbpir::CBPIR_TYF_PACKED | cbpir::CBPIR_TYF_STRUCT_C |
                       cbpir::CBPIR_TYF_TRANSPARENT | cbpir::CBPIR_TYF_EXPLICIT_TAG)) != 0u ||
           starts_with(name, "$tuple_");
}
bool compute_sret_agg(const cbpir::CbpirView& view, const std::vector<cbpir::CbpirTypeLayout>& layouts,
                      uint32_t tid, unsigned depth = 0u) noexcept {
    if (depth > 64u || tid >= view.type_count) return false;
    const auto& t = view.types[tid];
    if (t.kind == cbpir::CBPIR_TY_STRUCT && (t.flags & cbpir::CBPIR_TYF_TRANSPARENT) != 0u) {
        if (static_cast<size_t>(t.extra_start) + t.extra_len > view.field_count) return false;
        for (uint32_t i = 0; i < t.extra_len; ++i) {
            const uint32_t ftid = view.fields[t.extra_start + i].type_id;
            if (ftid < layouts.size() && layouts[ftid].size != 0u)
                return compute_sret_agg(view, layouts, ftid, depth + 1u);
        }
        return false;
    }
    if (t.kind == cbpir::CBPIR_TY_STRUCT || t.kind == cbpir::CBPIR_TY_ARRAY ||
        t.kind == cbpir::CBPIR_TY_ENUM || t.kind == cbpir::CBPIR_TY_RES) return true;
    if (t.kind != cbpir::CBPIR_TY_OPT) return false;
    const auto* inner = t.first < view.type_count ? &view.types[t.first] : nullptr;
    if (inner && (inner->kind == cbpir::CBPIR_TY_REF || inner->kind == cbpir::CBPIR_TY_DYN)) return false;
    return (t.tag_bits >= 1u && t.tag_bits <= 5u) ? (inner && inner->kind == cbpir::CBPIR_TY_STRUCT) : true;
}
bool validate_layout_flags(const cbpir::CbpirType& t, const cbpir::CbpirTypeLayout& tl, std::string& err) {
    const uint32_t f = tl.layout_flags;
    if ((f & ~cbpir::CBPIR_TLF_FLAGS_MASK) != 0u) { err = "cbpir: unknown type layout flag bits"; return false; }
    const bool s = t.kind == cbpir::CBPIR_TY_STRUCT, o = t.kind == cbpir::CBPIR_TY_OPT;
    const bool tr = (f & cbpir::CBPIR_TLF_TRANSPARENT) != 0u, pk = (f & cbpir::CBPIR_TLF_PACKED) != 0u;
    const bool cu = (f & cbpir::CBPIR_TLF_CUSTOM) != 0u, re = (f & cbpir::CBPIR_TLF_REORDERED) != 0u;
    const bool ni = (f & cbpir::CBPIR_TLF_NICHE_OPT) != 0u, nu = (f & cbpir::CBPIR_TLF_NULLABLE_OPT) != 0u;
    if (!s && (tr || pk || cu || re)) { err = "cbpir: struct layout flags on non-struct"; return false; }
    if (tr && (pk || cu)) { err = "cbpir: contradictory transparent struct layout flags"; return false; }
    if (!o && (ni || nu)) { err = "cbpir: option layout flags on non-option"; return false; }
    if (ni && nu) { err = "cbpir: contradictory niche and nullable option flags"; return false; }
    return true;
}
bool checked_enum_payload(const cbpir::CbpirView& view, const std::vector<cbpir::CbpirTypeLayout>& layouts,
                          uint32_t type_id, uint64_t& out_cap, std::string& err) {
    const auto& t = view.types[type_id];
    if (static_cast<size_t>(t.extra_start) + t.extra_len > view.variant_count) { err = "cbpir: enum variant range out of bounds"; return false; }
    if (t.align > 1u && !is_valid_alignment(t.align)) { err = "cbpir: invalid enum alignment"; return false; }
    uint64_t cap = t.tag_bits == 0u ? 32u : 0u;
    for (uint32_t vi = 0; vi < t.extra_len; ++vi) {
        const auto& v = view.variants[t.extra_start + vi];
        if (static_cast<size_t>(v.params_start) + v.params_len > view.field_count) { err = "cbpir: enum variant payload range out of bounds"; return false; }
        uint64_t vsize = 0u;
        for (uint32_t pi = 0; pi < v.params_len; ++pi) {
            const uint32_t ptid = view.fields[v.params_start + pi].type_id;
            if (ptid != cbpir::CBPIR_NONE && ptid >= view.type_count) { err = "cbpir: enum payload type_id out of bounds"; return false; }
            uint64_t item = std::max<uint64_t>(8u, ptid == cbpir::CBPIR_NONE ? 0u : layouts[ptid].size);
            if (!checked_align_up(item, 8u, item) || !checked_add_u64(vsize, item, vsize)) { err = "cbpir: enum payload overflow"; return false; }
        }
        cap = std::max(cap, vsize);
    }
    if (cap > UINT32_MAX) { err = "cbpir: enum payload exceeds 4GiB"; return false; }
    out_cap = cap;
    return true;
}
bool checked_errunion_payload(const cbpir::CbpirView& view, const std::vector<cbpir::CbpirTypeLayout>& layouts,
                              uint32_t type_id, uint64_t& out_cap, std::string& err) {
    const auto& t = view.types[type_id];
    if (static_cast<size_t>(t.extra_start) + t.extra_len > view.extra_u32_count) { err = "cbpir: errunion member range out of bounds"; return false; }
    uint64_t cap = 40u;
    for (uint32_t mi = 0; mi < t.extra_len; ++mi) {
        const uint32_t mtid = view.extra_u32[t.extra_start + mi];
        if (mtid >= view.type_count) { err = "cbpir: errunion member type_id out of bounds"; return false; }
        cap = std::max<uint64_t>(cap, layouts[mtid].size);
    }
    if (cap > UINT32_MAX) { err = "cbpir: errunion payload exceeds 4GiB"; return false; }
    out_cap = cap;
    return true;
}

} // namespace

PirTypeCache::PirTypeCache(const cbpir::CbpirView& view, const PirLowerConfig& config,
                           llvm::LLVMContext& ctx, llvm::Module& mod)
    : view_(view),
      config_(config),
      ctx_(ctx),
      mod_(mod),
      dl_(mod.getDataLayout()),
      cache_(view.type_count, nullptr) {
    word_ty_ = llvm::Type::getIntNTy(ctx_, config_.pointer_bits);
    ptr_ty_ = llvm::PointerType::get(ctx_, 0);

    auto* i8_ty = llvm::Type::getInt8Ty(ctx_);
    auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
    auto* pad4 = llvm::ArrayType::get(i8_ty, 4);
    auto* align8_arr = llvm::ArrayType::get(i64_ty, 0);
    text_ty_ = llvm::StructType::create(ctx_, "keel.text");
    if (config_.is_wasm32) {
        text_ty_->setBody({ptr_ty_, i32_ty, ptr_ty_, i32_ty, i32_ty, pad4, align8_arr}, false);
    } else {
        text_ty_->setBody({ptr_ty_, ptr_ty_, i32_ty, pad4, align8_arr}, false);
    }

    dyn_trait_ty_ = llvm::StructType::create(ctx_, "kova.dyn_trait");
    dyn_trait_ty_->setBody({ptr_ty_, ptr_ty_}, false);
}

bool PirTypeCache::load_type_layouts(std::string& err) {
    if (layouts_loaded_) return true;
    layouts_loaded_ = true;
    if ((view_.header->module_flags & cbpir::CBPIR_MOD_HAS_TYPE_LAYOUTS) == 0u) {
        has_layouts_ = false;
        return true;
    }
    uint32_t start64 = 0, start32 = 0, fl64 = 0, fl32 = 0;
    const char* ferr = nullptr;
    if (!cbpir::CbpirView::parse_layout_footer(view_.extra_u32, view_.raw_extra_u32_count,
                                               static_cast<uint32_t>(view_.type_count),
                                               start64, start32, fl64, fl32, &ferr)) {
        err = ferr ? ferr : "cbpir: invalid type layout footer";
        return false;
    }
    if (static_cast<size_t>(start64) != view_.extra_u32_count) {
        err = "cbpir: logical extra_u32_count mismatch against type layout start";
        return false;
    }
    const bool use32 = (config_.pointer_bits == 32u);
    const uint32_t start = use32 ? start32 : start64, fl_cnt = use32 ? fl32 : fl64;
    const uint64_t twords = uint64_t(view_.type_count) * 6u;
    layouts_.resize(view_.type_count);
    const uint32_t* tp = view_.extra_u32 + start;
    for (uint32_t i = 0; i < view_.type_count; ++i) {
        std::memcpy(&layouts_[i], tp + size_t(i) * 6u, sizeof(cbpir::CbpirTypeLayout));
        if (!is_valid_alignment(layouts_[i].align)) { err = "cbpir: invalid precomputed type alignment"; return false; }
        if (!validate_layout_flags(view_.types[i], layouts_[i], err)) return false;
    }
    field_layouts_.resize(fl_cnt);
    const uint32_t* fp = tp + twords;
    for (uint32_t i = 0; i < fl_cnt; ++i) {
        std::memcpy(&field_layouts_[i], fp + size_t(i) * 4u, sizeof(cbpir::CbpirFieldLayout));
        if ((field_layouts_[i].flags & ~cbpir::CBPIR_FLF_FLAGS_MASK) != 0u) { err = "cbpir: unknown field layout flag bits"; return false; }
    }
    has_layouts_ = true;
    return true;
}

bool PirTypeCache::is_void(uint32_t type_id) const noexcept {
    const auto* t = raw_type(type_id);
    return !t || t->kind == cbpir::CBPIR_TY_VOID;
}

unsigned PirTypeCache::integer_bits(uint32_t type_id) const noexcept {
    const auto* t = raw_type(type_id);
    if (!t) return 0u;
    switch (t->kind) {
    case cbpir::CBPIR_TY_BOOL:  return 1u;
    case cbpir::CBPIR_TY_I8:
    case cbpir::CBPIR_TY_U8:    return 8u;
    case cbpir::CBPIR_TY_I16:
    case cbpir::CBPIR_TY_U16:   return 16u;
    case cbpir::CBPIR_TY_I32:
    case cbpir::CBPIR_TY_U32:
    case cbpir::CBPIR_TY_CHAR:  return 32u;
    case cbpir::CBPIR_TY_I64:
    case cbpir::CBPIR_TY_U64:   return 64u;
    case cbpir::CBPIR_TY_I128:
    case cbpir::CBPIR_TY_U128:  return 128u;
    case cbpir::CBPIR_TY_ISIZE:
    case cbpir::CBPIR_TY_USIZE: return config_.pointer_bits;
    default:                    return 0u;
    }
}

bool PirTypeCache::is_integer(uint32_t type_id) const noexcept {
    return integer_bits(type_id) > 0u;
}

bool PirTypeCache::is_unsigned(uint32_t type_id) const noexcept {
    const auto* t = raw_type(type_id);
    if (!t) return false;
    switch (t->kind) {
    case cbpir::CBPIR_TY_BOOL:
    case cbpir::CBPIR_TY_U8:
    case cbpir::CBPIR_TY_U16:
    case cbpir::CBPIR_TY_U32:
    case cbpir::CBPIR_TY_U64:
    case cbpir::CBPIR_TY_U128:
    case cbpir::CBPIR_TY_USIZE:
    case cbpir::CBPIR_TY_CHAR:
        return true;
    default:
        return false;
    }
}

bool PirTypeCache::is_float(uint32_t type_id) const noexcept {
    const auto* t = raw_type(type_id);
    return t && (t->kind == cbpir::CBPIR_TY_F32 || t->kind == cbpir::CBPIR_TY_F64);
}

bool PirTypeCache::is_text(uint32_t type_id) const noexcept {
    const auto* t = raw_type(type_id);
    return t && (t->kind == cbpir::CBPIR_TY_STRING || t->kind == cbpir::CBPIR_TY_BYTES);
}

bool PirTypeCache::is_nullable_opt(uint32_t type_id) const noexcept {
    const auto* t = raw_type(type_id);
    if (!t || t->kind != cbpir::CBPIR_TY_OPT) return false;
    const auto* inner = raw_type(t->first);
    return inner && (inner->kind == cbpir::CBPIR_TY_REF || inner->kind == cbpir::CBPIR_TY_DYN);
}

bool PirTypeCache::is_niche_opt(uint32_t type_id) const noexcept {
    const auto* t = raw_type(type_id);
    return t && t->kind == cbpir::CBPIR_TY_OPT && t->tag_bits >= 1u && t->tag_bits <= 5u;
}

bool PirTypeCache::is_aggregate_for_sret(uint32_t type_id) const noexcept {
    if (has_layouts_ && type_id < layouts_.size()) {
        return (layouts_[type_id].layout_flags & cbpir::CBPIR_TLF_SRET_AGG) != 0u;
    }
    const auto* t = raw_type(type_id);
    if (!t) return false;
    if (t->kind == cbpir::CBPIR_TY_OPT) {
        if (is_nullable_opt(type_id)) return false;
        if (is_niche_opt(type_id)) {
            const auto* inner = raw_type(t->first);
            return inner && inner->kind == cbpir::CBPIR_TY_STRUCT;
        }
        return true;
    }
    return t->kind == cbpir::CBPIR_TY_STRUCT || t->kind == cbpir::CBPIR_TY_ARRAY ||
           t->kind == cbpir::CBPIR_TY_ENUM || t->kind == cbpir::CBPIR_TY_RES;
}

llvm::Type* PirTypeCache::get_enum_tag_type(const cbpir::CbpirType& t) const noexcept {
    switch (t.tag_bits) {
    case 8:  return llvm::Type::getInt8Ty(ctx_);
    case 16: return llvm::Type::getInt16Ty(ctx_);
    case 64: return llvm::Type::getInt64Ty(ctx_);
    default: return llvm::Type::getInt32Ty(ctx_);
    }
}

llvm::Type* PirTypeCache::make_align_field(uint64_t align) {
    auto* vec = llvm::FixedVectorType::get(llvm::Type::getInt8Ty(ctx_), static_cast<unsigned>(align));
    return llvm::ArrayType::get(vec, 0);
}

llvm::Type* PirTypeCache::get_option_payload_type(uint32_t inner_id, std::string& err) {
    if (is_void(inner_id)) return llvm::Type::getInt8Ty(ctx_);
    return get_type(inner_id, err);
}

bool PirTypeCache::check_byvalue_cycles(std::string& err) {
    std::vector<uint8_t> color(view_.type_count, 0u);
    auto fail = [&](std::string m) { err = std::move(m); return false; };
    std::function<bool(uint32_t, unsigned)> dfs = [&](uint32_t tid, unsigned depth) -> bool {
        if (tid == cbpir::CBPIR_NONE) return true;
        if (tid >= view_.type_count) return fail("cbpir: type_id out of range");
        if (depth > 128u) return fail("cbpir: recursive by-value type depth exceeded");
        if (color[tid] == 2u) return true;
        if (color[tid] == 1u) return fail("cbpir: cyclic by-value type detected (type_id=" + std::to_string(tid) + ")");
        color[tid] = 1u;
        const auto& t = view_.types[tid];
        switch (t.kind) {
        case cbpir::CBPIR_TY_ARRAY:
            if (t.second != cbpir::CBPIR_NONE && t.second >= view_.const_count) return fail("cbpir: array length const_id out of bounds");
            if (!dfs(t.first, depth + 1u)) return false;
            break;
        case cbpir::CBPIR_TY_OPT:
            if (t.first != cbpir::CBPIR_NONE && t.first >= view_.type_count) return fail("cbpir: option inner type_id out of bounds");
            if (!is_nullable_opt(tid) && !dfs(t.first, depth + 1u)) return false;
            break;
        case cbpir::CBPIR_TY_RES:
            if (!dfs(t.first, depth + 1u) || !dfs(t.second, depth + 1u)) return false;
            break;
        case cbpir::CBPIR_TY_ERRUNION:
            if (static_cast<size_t>(t.extra_start) + t.extra_len > view_.extra_u32_count) return fail("cbpir: errunion member range out of bounds");
            for (uint32_t i = 0; i < t.extra_len; ++i) {
                const uint32_t m = view_.extra_u32[t.extra_start + i];
                if (m == cbpir::CBPIR_NONE || m >= view_.type_count) return fail("cbpir: errunion member type_id out of bounds");
                if (!dfs(m, depth + 1u)) return false;
            }
            break;
        case cbpir::CBPIR_TY_ENUM:
            if (static_cast<size_t>(t.extra_start) + t.extra_len > view_.variant_count) return fail("cbpir: enum variant range out of bounds");
            for (uint32_t vi = 0; vi < t.extra_len; ++vi) {
                const auto& v = view_.variants[t.extra_start + vi];
                if (static_cast<size_t>(v.params_start) + v.params_len > view_.field_count) return fail("cbpir: enum variant payload range out of bounds");
                for (uint32_t pi = 0; pi < v.params_len; ++pi)
                    if (!dfs(view_.fields[v.params_start + pi].type_id, depth + 1u)) return false;
            }
            break;
        case cbpir::CBPIR_TY_STRUCT:
            if (static_cast<size_t>(t.extra_start) + t.extra_len > view_.field_count) return fail("cbpir: struct field range out of bounds");
            for (uint32_t fi = 0; fi < t.extra_len; ++fi)
                if (!dfs(view_.fields[t.extra_start + fi].type_id, depth + 1u)) return false;
            break;
        default: break;
        }
        color[tid] = 2u;
        return true;
    };
    for (uint32_t i = 0; i < view_.type_count; ++i) if (!dfs(i, 0u)) return false;
    return true;
}

bool PirTypeCache::verify_all_type_layouts(std::string& err) {
    if (!has_layouts_) return true;
    auto fail = [&](std::string m) { err = std::move(m); return false; };
    for (uint32_t i = 0; i < view_.type_count; ++i) {
        const auto& t = view_.types[i];
        const auto& tl = layouts_[i];
        if (!validate_layout_flags(t, tl, err)) return false;
        if (((tl.layout_flags & cbpir::CBPIR_TLF_SRET_AGG) != 0u) != compute_sret_agg(view_, layouts_, i))
            return fail("cbpir: sret layout flag mismatch for type_id=" + std::to_string(i));
        llvm::Type* ty = get_type(i, err);
        if (!ty) return false;
        if (t.kind == cbpir::CBPIR_TY_VOID) {
            if (!ty->isVoidTy() || tl.size != 0u || tl.align != 1u) return fail("cbpir: void type layout mismatch");
            continue;
        }
        if (!ty->isSized()) return fail("cbpir: unsized LLVM type for type_id=" + std::to_string(i));
        const uint64_t lsz = dl_.getTypeAllocSize(ty).getFixedValue(), lal = dl_.getABITypeAlign(ty).value();
        if (lsz != tl.size || lal != tl.align) {
            return fail("cbpir: LLVM DataLayout mismatch against Kova layout for type_id=" + std::to_string(i) +
                        " kind=" + std::to_string(t.kind) + " (kova=" + std::to_string(tl.size) + "/" +
                        std::to_string(tl.align) + " llvm=" + std::to_string(lsz) + "/" + std::to_string(lal) + ")");
        }
        if (t.kind == cbpir::CBPIR_TY_STRUCT) {
            auto* st = llvm::cast<llvm::StructType>(ty);
            const auto it = struct_info_.find(i);
            if (it == struct_info_.end()) return fail("cbpir: missing struct field info");
            auto* inner = (tl.layout_flags & cbpir::CBPIR_TLF_CUSTOM) ? llvm::cast<llvm::StructType>(st->getElementType(0)) : st;
            const auto* isl = dl_.getStructLayout(inner);
            for (uint32_t oi = 0; oi < tl.payload_or_fields_len; ++oi) {
                const auto& fl = field_layouts_[tl.payload_or_fields_start + oi];
                if ((fl.flags & cbpir::CBPIR_FLF_OMITTED_ZST) != 0u) continue;
                const auto& fi = it->second.fields[fl.decl_index];
                const uint64_t loff = isl->getElementOffset(fi.phys_index);
                const uint64_t fsz = dl_.getTypeAllocSize(inner->getElementType(fi.phys_index)).getFixedValue();
                if (loff != fl.byte_offset || fsz != fl.size) {
                    const auto* fty_row = raw_type(fi.type_id);
                    return fail("cbpir: struct field layout mismatch for " + std::string(view_.sym_str(t.name_sym)) +
                                " [field " + std::string(fi.name) + " kova=" + std::to_string(fl.byte_offset) + "+" +
                                std::to_string(fl.size) + " llvm=" + std::to_string(loff) + "+" + std::to_string(fsz) +
                                " tid=" + std::to_string(fi.type_id) + " kind=" +
                                (fty_row ? std::to_string(fty_row->kind) : "<invalid>") + " tyname=" +
                                (fty_row ? std::string(view_.sym_str(fty_row->name_sym)) : "<none>") + "]");
                }
            }
        } else if (t.kind == cbpir::CBPIR_TY_ENUM || t.kind == cbpir::CBPIR_TY_ERRUNION) {
            auto* st = llvm::cast<llvm::StructType>(ty);
            const auto* sl = dl_.getStructLayout(st);
            const uint64_t tag_sz = t.kind == cbpir::CBPIR_TY_ENUM ? enum_tag_bytes(t.tag_bits) : 4u;
            if (sl->getElementOffset(0) != 0u || sl->getElementOffset(1) != tag_sz ||
                dl_.getTypeAllocSize(st->getElementType(1)).getFixedValue() != tl.payload_or_fields_start)
                return fail("cbpir: enum/errunion payload layout mismatch for type_id=" + std::to_string(i));
        } else if (t.kind == cbpir::CBPIR_TY_OPT) {
            const bool ni = is_niche_opt(i), nu = is_nullable_opt(i);
            if (ni != ((tl.layout_flags & cbpir::CBPIR_TLF_NICHE_OPT) != 0u) ||
                nu != ((tl.layout_flags & cbpir::CBPIR_TLF_NULLABLE_OPT) != 0u))
                return fail("cbpir: option representation flag mismatch for type_id=" + std::to_string(i));
            if (!ni && !nu && dl_.getStructLayout(llvm::cast<llvm::StructType>(ty))->getElementOffset(1) != tl.payload_or_fields_start)
                return fail("cbpir: option payload offset mismatch for type_id=" + std::to_string(i));
        } else if (t.kind == cbpir::CBPIR_TY_RES) {
            const auto* sl = dl_.getStructLayout(llvm::cast<llvm::StructType>(ty));
            if (sl->getElementOffset(1) != tl.payload_or_fields_start || sl->getElementOffset(2) != tl.payload_or_fields_len)
                return fail("cbpir: result payload offset mismatch for type_id=" + std::to_string(i));
        }
    }
    return true;
}

bool PirTypeCache::define_named_types(std::string& err) {
    if (named_types_defined_ || defining_named_types_) return true;
    defining_named_types_ = true;
    struct ResetGuard {
        bool& flag;
        ~ResetGuard() { flag = false; }
    } guard{defining_named_types_};

    if (!load_type_layouts(err)) return false;
    // P1 #9: reject by-value cycles (including unnamed array/tuple/option/errunion cycles)
    // BEFORE any recursive LLVM type materialization.
    if (!check_byvalue_cycles(err)) return false;
    for (uint32_t i = 0; i < view_.type_count; ++i) {
        const auto& t = view_.types[i];
        if (t.kind != cbpir::CBPIR_TY_STRUCT && t.kind != cbpir::CBPIR_TY_ENUM) continue;
        std::string_view raw_name = view_.sym_str(t.name_sym);
        std::string llvm_name = (t.kind == cbpir::CBPIR_TY_ENUM ? "enum." : "struct.");
        if (!raw_name.empty()) llvm_name.append(raw_name.data(), raw_name.size());
        else llvm_name += "anon_" + std::to_string(i);
        cache_[i] = llvm::StructType::create(ctx_, llvm_name);
    }
    for (uint32_t i = 0; i < view_.type_count; ++i) {
        const auto& t = view_.types[i];
        if (t.kind == cbpir::CBPIR_TY_STRUCT) {
            if (!build_struct_body(i, llvm::cast<llvm::StructType>(cache_[i]), err)) return false;
        } else if (t.kind == cbpir::CBPIR_TY_ENUM) {
            if (!build_enum_body(i, llvm::cast<llvm::StructType>(cache_[i]), err)) return false;
        }
    }
    std::unordered_map<const llvm::Type*, int> color;
    std::function<bool(const llvm::Type*, std::string&)> dfs = [&](const llvm::Type* ty, std::string& cname) {
        if (!ty) return false;
        int& c = color[ty];
        if (c == 1) {
            if (auto* st = llvm::dyn_cast<llvm::StructType>(ty))
                cname = st->hasName() ? st->getName().str() : "<anon-struct>";
            else
                cname = "<non-struct>";
            return true;
        }
        if (c == 2) return false;
        c = 1;
        for (const llvm::Type* sub : ty->subtypes()) {
            if (dfs(sub, cname)) return true;
        }
        c = 2;
        return false;
    };
    for (uint32_t i = 0; i < view_.type_count; ++i) {
        std::string cname;
        if (cache_[i] && dfs(cache_[i], cname)) {
            err = "cbpir: cyclic by-value LLVM type detected: " + cname;
            return false;
        }
    }
    if (!verify_all_type_layouts(err)) return false;
    named_types_defined_ = true;
    return true;
}

bool PirTypeCache::build_struct_body(uint32_t type_id, llvm::StructType* st, std::string& err) {
    if (!st->isOpaque()) return true;
    if (!load_type_layouts(err)) return false;
    if (!has_layouts_) {
        err = "cbpir: missing required Kova type layout table";
        return false;
    }
    const auto& t = view_.types[type_id];
    const auto& tl = layouts_[type_id];
    if (static_cast<size_t>(t.extra_start) + t.extra_len > view_.field_count ||
        tl.payload_or_fields_len != t.extra_len ||
        static_cast<size_t>(tl.payload_or_fields_start) + tl.payload_or_fields_len > field_layouts_.size()) {
        err = "cbpir: struct field layout range out of bounds";
        return false;
    }
    const bool t_transparent = (t.flags & cbpir::CBPIR_TYF_TRANSPARENT) != 0u;
    const bool t_packed = !t_transparent && (t.flags & cbpir::CBPIR_TYF_PACKED) != 0u;
    if (!t_transparent && t.align > 0u && !is_valid_alignment(t.align)) {
        err = "cbpir: invalid struct alignment";
        return false;
    }
    const bool transparent = (tl.layout_flags & cbpir::CBPIR_TLF_TRANSPARENT) != 0u;
    const bool packed = (tl.layout_flags & cbpir::CBPIR_TLF_PACKED) != 0u;
    const bool custom = (tl.layout_flags & cbpir::CBPIR_TLF_CUSTOM) != 0u;
    if (transparent != t_transparent || packed != t_packed) {
        err = "cbpir: struct layout flags disagree with type declaration flags";
        return false;
    }
    const std::string_view tname = view_.sym_str(t.name_sym);
    const bool fixed_order = is_struct_fixed_order(t, tname);
    if (fixed_order && (tl.layout_flags & cbpir::CBPIR_TLF_REORDERED) != 0u) {
        err = "cbpir: fixed-order struct cannot be reordered";
        return false;
    }
    const bool is_trap = (tname == "$isolate.native_trap");
    const uint64_t type_align = !transparent && t.align > 0u ? t.align : 1u;
    bool expected_custom = (packed && type_align > 1u);
    bool saw_reordered = false;

    PirStructLayoutInfo sinfo;
    sinfo.custom = custom;
    sinfo.fields.resize(t.extra_len);
    std::vector<uint8_t> seen(t.extra_len, 0u);
    llvm::SmallVector<llvm::Type*, 16> physical;
    uint64_t cursor = 0u;

    for (uint32_t oi = 0; oi < tl.payload_or_fields_len; ++oi) {
        const auto& fl = field_layouts_[tl.payload_or_fields_start + oi];
        if (fl.decl_index >= t.extra_len || seen[fl.decl_index]) {
            err = "cbpir: invalid or duplicate field layout decl_index";
            return false;
        }
        if (fixed_order && fl.decl_index != oi) {
            err = "cbpir: fixed-order struct field order violation";
            return false;
        }
        if (fl.decl_index != oi) saw_reordered = true;
        seen[fl.decl_index] = 1u;
        const auto& fld = view_.fields[t.extra_start + fl.decl_index];
        if (fld.type_id != cbpir::CBPIR_NONE && fld.type_id >= view_.type_count) {
            err = "cbpir: struct field type_id out of bounds";
            return false;
        }
        if (!transparent && fld.align != 0u && !is_valid_alignment(fld.align)) {
            err = "cbpir: invalid struct field alignment";
            return false;
        }
        const bool is_trap_flag = (fl.flags & cbpir::CBPIR_FLF_TRAP_MESSAGE) != 0u;
        const bool is_omitted_flag = (fl.flags & cbpir::CBPIR_FLF_OMITTED_ZST) != 0u;
        const bool is_exp_align_flag = (fl.flags & cbpir::CBPIR_FLF_EXPLICIT_ALIGN) != 0u;
        if (is_omitted_flag && (is_trap_flag || is_exp_align_flag)) {
            err = "cbpir: contradictory omitted ZST field layout flags";
            return false;
        }
        const bool want_trap_msg = is_trap && view_.sym_str(fld.name_sym) == "message" && is_text(fld.type_id);
        if (is_trap_flag != want_trap_msg) {
            err = "cbpir: invalid CBPIR_FLF_TRAP_MESSAGE flag on field";
            return false;
        }
        const bool field_is_zst = !want_trap_msg &&
            (is_storage_void_type(view_, fld.type_id) ||
             (fld.type_id < layouts_.size() && layouts_[fld.type_id].size == 0u));
        const bool want_omitted_zst = transparent && field_is_zst;
        if (is_omitted_flag != want_omitted_zst) {
            err = "cbpir: invalid CBPIR_FLF_OMITTED_ZST flag on field";
            return false;
        }
        const uint32_t requested = (!transparent && fld.align != 0u) ? fld.align : 1u;
        if (is_exp_align_flag != (requested > 1u)) {
            err = "cbpir: invalid CBPIR_FLF_EXPLICIT_ALIGN flag on field";
            return false;
        }
        if (requested > 1u) expected_custom = true;

        const uint32_t eff_align = (fl.flags & cbpir::CBPIR_FLF_ALIGN_MASK) >> cbpir::CBPIR_FLF_ALIGN_SHIFT;
        if (!is_valid_alignment(eff_align)) {
            err = "cbpir: invalid precomputed field alignment";
            return false;
        }
        uint32_t nat_al = 1u;
        if (want_trap_msg) {
            nat_al = packed ? 1u : (config_.pointer_bits / 8u);
        } else if (!is_storage_void_type(view_, fld.type_id) && !(transparent && field_is_zst) && !packed) {
            nat_al = layouts_[fld.type_id].align;
        }
        if (eff_align != std::max(requested, nat_al)) {
            err = "cbpir: field effective alignment mismatch";
            return false;
        }

        auto& finfo = sinfo.fields[fl.decl_index];
        finfo.name = view_.sym_str(fld.name_sym);
        finfo.type_id = fld.type_id;
        finfo.field_align = is_exp_align_flag ? fld.align : 1u;
        finfo.custom_layout = custom;
        finfo.omitted_zst = is_omitted_flag;
        if (finfo.omitted_zst) continue;

        if (fl.byte_offset < cursor || fl.size > tl.size || fl.byte_offset > tl.size - fl.size) {
            err = "cbpir: field layout offset/size out of bounds";
            return false;
        }
        llvm::Type* fty = nullptr;
        if (is_trap_flag) fty = ptr_ty_;
        else if (is_storage_void_type(view_, fld.type_id)) fty = llvm::Type::getInt8Ty(ctx_);
        else fty = get_type(fld.type_id, err);
        if (!fty) return false;

        if (custom && fl.byte_offset > cursor) {
            physical.push_back(llvm::ArrayType::get(llvm::Type::getInt8Ty(ctx_), fl.byte_offset - cursor));
        }
        finfo.phys_index = static_cast<unsigned>(physical.size());
        physical.push_back(fty);
        cursor = uint64_t(fl.byte_offset) + fl.size;
    }

    if (custom != expected_custom) {
        err = "cbpir: struct custom layout flag mismatch";
        return false;
    }
    if (((tl.layout_flags & cbpir::CBPIR_TLF_REORDERED) != 0u) != saw_reordered) {
        err = "cbpir: struct reordered layout flag mismatch";
        return false;
    }

    if (custom) {
        auto* inner = llvm::StructType::get(ctx_, physical, /*isPacked=*/true);
        st->setBody({inner, make_align_field(tl.align)}, /*isPacked=*/false);
    } else {
        if (!packed && type_align > 1u) physical.push_back(make_align_field(type_align));
        st->setBody(physical, packed);
    }
    struct_info_[type_id] = std::move(sinfo);
    return true;
}

bool PirTypeCache::build_enum_body(uint32_t type_id, llvm::StructType* st, std::string& err) {
    if (!st->isOpaque()) return true;
    const uint64_t payload_bytes = get_enum_payload_size(type_id, err, 0u);
    if (!err.empty()) return false;
    const auto& t = view_.types[type_id];
    llvm::SmallVector<llvm::Type*, 3> elems{
        get_enum_tag_type(t),
        llvm::ArrayType::get(llvm::Type::getInt8Ty(ctx_), payload_bytes),
    };
    if (t.align > 1u) {
        if (!is_valid_alignment(t.align)) {
            err = "cbpir: invalid enum alignment";
            return false;
        }
        elems.push_back(make_align_field(t.align));
    }
    st->setBody(elems, /*isPacked=*/false);
    return true;
}

uint64_t PirTypeCache::get_enum_payload_size(uint32_t type_id, std::string& err, unsigned) {
    if (!load_type_layouts(err)) return 0u;
    const auto* t = raw_type(type_id);
    if (!t || t->kind != cbpir::CBPIR_TY_ENUM) {
        err = "cbpir: invalid enum type id";
        return 0u;
    }
    if (!has_layouts_) {
        err = "cbpir: missing required Kova type layout table";
        return 0u;
    }
    uint64_t expected_cap = 0u;
    if (!checked_enum_payload(view_, layouts_, type_id, expected_cap, err)) return 0u;
    const auto& tl = layouts_[type_id];
    const uint64_t tag_sz = enum_tag_bytes(t->tag_bits);
    const uint64_t want_align = std::max<uint64_t>(tag_sz, t->align > 0u ? t->align : 1u);
    uint64_t want_size = 0u;
    if (!checked_add_u64(tag_sz, expected_cap, want_size) ||
        !checked_align_up(want_size, want_align, want_size)) {
        err = "cbpir: enum total size overflow";
        return 0u;
    }
    if (tl.payload_or_fields_start != expected_cap || tl.align != want_align || tl.size != want_size) {
        err = "cbpir: enum layout payload capacity or size/align mismatch";
        return 0u;
    }
    return expected_cap;
}

uint64_t PirTypeCache::get_errunion_payload_size(uint32_t type_id, std::string& err, unsigned) {
    if (!load_type_layouts(err)) return 0u;
    const auto* t = raw_type(type_id);
    if (!t || t->kind != cbpir::CBPIR_TY_ERRUNION) {
        err = "cbpir: invalid error union type id";
        return 0u;
    }
    if (!has_layouts_) {
        err = "cbpir: missing required Kova type layout table";
        return 0u;
    }
    uint64_t expected_cap = 0u;
    if (!checked_errunion_payload(view_, layouts_, type_id, expected_cap, err)) return 0u;
    const auto& tl = layouts_[type_id];
    uint64_t want_size = 0u;
    if (!checked_add_u64(4u, expected_cap, want_size) ||
        !checked_align_up(want_size, 4u, want_size)) {
        err = "cbpir: errunion total size overflow";
        return 0u;
    }
    if (tl.payload_or_fields_start != expected_cap || tl.align != 4u || tl.size != want_size) {
        err = "cbpir: errunion layout payload capacity or size/align mismatch";
        return 0u;
    }
    return expected_cap;
}

llvm::Type* PirTypeCache::get_type(uint32_t type_id, std::string& err) {
    if (type_id == cbpir::CBPIR_NONE) return llvm::Type::getVoidTy(ctx_);
    if (type_id >= view_.type_count) {
        err = "cbpir: type_id out of range";
        return nullptr;
    }
    if (cache_[type_id]) return cache_[type_id];

    const auto& t = view_.types[type_id];
    llvm::Type* result = nullptr;
    switch (t.kind) {
    case cbpir::CBPIR_TY_VOID:  result = llvm::Type::getVoidTy(ctx_); break;
    case cbpir::CBPIR_TY_BOOL:  result = llvm::Type::getInt1Ty(ctx_); break;
    case cbpir::CBPIR_TY_I8:
    case cbpir::CBPIR_TY_U8:    result = llvm::Type::getInt8Ty(ctx_); break;
    case cbpir::CBPIR_TY_I16:
    case cbpir::CBPIR_TY_U16:   result = llvm::Type::getInt16Ty(ctx_); break;
    case cbpir::CBPIR_TY_I32:
    case cbpir::CBPIR_TY_U32:
    case cbpir::CBPIR_TY_CHAR:  result = llvm::Type::getInt32Ty(ctx_); break;
    case cbpir::CBPIR_TY_I64:
    case cbpir::CBPIR_TY_U64:   result = llvm::Type::getInt64Ty(ctx_); break;
    case cbpir::CBPIR_TY_I128:
    case cbpir::CBPIR_TY_U128:  result = llvm::Type::getInt128Ty(ctx_); break;
    case cbpir::CBPIR_TY_ISIZE:
    case cbpir::CBPIR_TY_USIZE: result = word_ty_; break;
    case cbpir::CBPIR_TY_F32:   result = llvm::Type::getFloatTy(ctx_); break;
    case cbpir::CBPIR_TY_F64:   result = llvm::Type::getDoubleTy(ctx_); break;
    case cbpir::CBPIR_TY_STRING:
    case cbpir::CBPIR_TY_BYTES: result = text_ty_; break;
    case cbpir::CBPIR_TY_MEM:
    case cbpir::CBPIR_TY_INTERNAL_ERROR:
    case cbpir::CBPIR_TY_UNKNOWN:
    case cbpir::CBPIR_TY_PTR:
    case cbpir::CBPIR_TY_PTR_MUT:
    case cbpir::CBPIR_TY_REF:
    case cbpir::CBPIR_TY_FNPTR:
    case cbpir::CBPIR_TY_TRAIT:
        result = ptr_ty_;
        break;
    case cbpir::CBPIR_TY_CLOSURE:
        result = llvm::StructType::get(ctx_, {ptr_ty_, ptr_ty_}, false);
        break;
    case cbpir::CBPIR_TY_DYN:
        result = dyn_trait_ty_;
        break;
    case cbpir::CBPIR_TY_SLICE:
    case cbpir::CBPIR_TY_SLICE_MUT:
        result = llvm::StructType::get(ctx_, {ptr_ty_, word_ty_}, false);
        break;
    case cbpir::CBPIR_TY_ARRAY: {
        llvm::Type* elem = get_type(t.first, err);
        if (!elem) return nullptr;
        if (elem->isVoidTy()) elem = llvm::Type::getInt8Ty(ctx_);
        uint64_t len = 0u;
        if (t.second < view_.const_count) len = view_.consts[t.second].bits_or_off;
        else if (t.second != cbpir::CBPIR_NONE) {
            err = "cbpir: array length const_id out of bounds";
            return nullptr;
        }
        result = llvm::ArrayType::get(elem, len);
        break;
    }
    case cbpir::CBPIR_TY_OPT: {
        if (is_niche_opt(type_id)) {
            const auto* inner = raw_type(t.first);
            if (inner && inner->kind == cbpir::CBPIR_TY_BOOL) result = llvm::Type::getInt8Ty(ctx_);
            else if (inner && inner->kind == cbpir::CBPIR_TY_ENUM) result = get_enum_tag_type(*inner);
            else result = get_type(t.first, err);
        } else if (is_nullable_opt(type_id)) {
            result = get_type(t.first, err);
        } else {
            llvm::Type* payload = get_option_payload_type(t.first, err);
            if (!payload) return nullptr;
            result = llvm::StructType::get(ctx_, {llvm::Type::getInt1Ty(ctx_), payload}, false);
        }
        break;
    }
    case cbpir::CBPIR_TY_RES: {
        llvm::Type* ok_ty = get_option_payload_type(t.first, err);
        llvm::Type* err_ty = ok_ty ? get_option_payload_type(t.second, err) : nullptr;
        if (!err_ty) return nullptr;
        result = llvm::StructType::get(ctx_, {llvm::Type::getInt1Ty(ctx_), ok_ty, err_ty}, false);
        break;
    }
    case cbpir::CBPIR_TY_ERRUNION: {
        uint64_t payload_sz = get_errunion_payload_size(type_id, err, 0u);
        if (!err.empty()) return nullptr;
        result = llvm::StructType::get(
            ctx_, {llvm::Type::getInt32Ty(ctx_), llvm::ArrayType::get(llvm::Type::getInt8Ty(ctx_), payload_sz)}, false);
        break;
    }
    case cbpir::CBPIR_TY_STRUCT:
    case cbpir::CBPIR_TY_ENUM:
        if (!define_named_types(err)) return nullptr;
        result = cache_[type_id];
        break;
    default:
        err = "cbpir: unsupported type kind " + std::to_string(t.kind);
        return nullptr;
    }
    cache_[type_id] = result;
    return result;
}

bool PirTypeCache::get_layout(uint32_t type_id, PirTypeLayout& out, std::string& err, unsigned) {
    if (type_id == cbpir::CBPIR_NONE) {
        out = {0u, 1u};
        return true;
    }
    if (type_id >= view_.type_count) {
        err = "cbpir: layout type_id out of range";
        return false;
    }
    if (!load_type_layouts(err)) return false;
    if (has_layouts_) {
        out = {layouts_[type_id].size, layouts_[type_id].align};
        return true;
    }
    // Minimal primitive-only fallback for legacy synthetic test blobs without type layout tables.
    const uint64_t ptr_bytes = config_.pointer_bits / 8u;
    switch (view_.types[type_id].kind) {
    case cbpir::CBPIR_TY_VOID:  out = {0u, 1u}; return true;
    case cbpir::CBPIR_TY_BOOL:
    case cbpir::CBPIR_TY_I8:
    case cbpir::CBPIR_TY_U8:    out = {1u, 1u}; return true;
    case cbpir::CBPIR_TY_I16:
    case cbpir::CBPIR_TY_U16:   out = {2u, 2u}; return true;
    case cbpir::CBPIR_TY_I32:
    case cbpir::CBPIR_TY_U32:
    case cbpir::CBPIR_TY_CHAR:
    case cbpir::CBPIR_TY_F32:   out = {4u, 4u}; return true;
    case cbpir::CBPIR_TY_I64:
    case cbpir::CBPIR_TY_U64:
    case cbpir::CBPIR_TY_F64:   out = {8u, 8u}; return true;
    case cbpir::CBPIR_TY_I128:
    case cbpir::CBPIR_TY_U128:  out = {16u, 16u}; return true;
    case cbpir::CBPIR_TY_STRING:
    case cbpir::CBPIR_TY_BYTES: out = {24u, 8u}; return true;
    case cbpir::CBPIR_TY_DYN:
    case cbpir::CBPIR_TY_CLOSURE:
    case cbpir::CBPIR_TY_SLICE:
    case cbpir::CBPIR_TY_SLICE_MUT:
        out = {ptr_bytes * 2u, ptr_bytes}; return true;
    case cbpir::CBPIR_TY_ISIZE:
    case cbpir::CBPIR_TY_USIZE:
    case cbpir::CBPIR_TY_MEM:
    case cbpir::CBPIR_TY_PTR:
    case cbpir::CBPIR_TY_PTR_MUT:
    case cbpir::CBPIR_TY_REF:
    case cbpir::CBPIR_TY_FNPTR:
    case cbpir::CBPIR_TY_INTERNAL_ERROR:
    case cbpir::CBPIR_TY_UNKNOWN:
    case cbpir::CBPIR_TY_TRAIT:
        out = {ptr_bytes, ptr_bytes}; return true;
    default:
        err = "cbpir: missing required Kova type layout table";
        return false;
    }
}

const PirStructLayoutInfo* PirTypeCache::get_struct_fields(uint32_t type_id, std::string& err) {
    auto it = struct_info_.find(type_id);
    if (it != struct_info_.end()) return &it->second;
    if (!get_type(type_id, err)) return nullptr;
    it = struct_info_.find(type_id);
    if (it != struct_info_.end()) return &it->second;
    const auto* rt = raw_type(type_id);
    err = "cbpir: type is not a struct (type_id=" + std::to_string(type_id) +
          ", kind=" + std::to_string(rt ? static_cast<unsigned>(rt->kind) : 999u) +
          ", name=" + std::string(rt ? view_.sym_str(rt->name_sym) : "<null>") + ")";
    return nullptr;
}

llvm::Type* PirTypeCache::get_compact_result_type(uint32_t res_type_id, std::string& err) {
    const auto* t = raw_type(res_type_id);
    if (!t || t->kind != cbpir::CBPIR_TY_RES) {
        err = "cbpir: compact result requires RES type";
        return nullptr;
    }
    llvm::Type* ok_ty = get_type(t->first, err);
    return ok_ty ? llvm::StructType::get(ctx_, {ok_ty, llvm::Type::getInt64Ty(ctx_)}, false) : nullptr;
}

bool PirTypeCache::is_dps_sret_eligible(uint32_t fn_id, std::string& err) {
    if (fn_id >= view_.func_count) return false;
    const auto& f = view_.funcs[fn_id];
    if ((f.flags & cbpir::CBPIR_FN_DPS_SRET) != 0u) return true;
    if (!config_.optimized || config_.has_shard || config_.shared() || config_.package_object() ||
        config_.is_wasm || config_.is_windows || f.export_sym != cbpir::CBPIR_NONE ||
        (f.flags & (cbpir::CBPIR_FN_EXTERN | cbpir::CBPIR_FN_IMPORTED | cbpir::CBPIR_FN_PACKAGE_ABI |
                    cbpir::CBPIR_FN_MAY_SUSPEND | cbpir::CBPIR_FN_COMPACT_RESULT)) != 0u ||
        !is_aggregate_for_sret(f.ret_type)) {
        return false;
    }
    PirTypeLayout layout{};
    return get_layout(f.ret_type, layout, err) && layout.size > 16u;
}

bool PirTypeCache::is_compact_result_eligible(uint32_t fn_id, std::string&) {
    return fn_id < view_.func_count && (view_.funcs[fn_id].flags & cbpir::CBPIR_FN_COMPACT_RESULT) != 0u;
}

bool PirTypeCache::emit_debug_type_metadata(std::string& err) {
    if (config_.optimized || !config_.defines_vtables()) return true;
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
    auto* meta_ty = llvm::StructType::get(ctx_, {i64_ty, i64_ty, i64_ty, ptr_ty_}, false);
    std::string_view pkg_name = view_.sym_str(view_.header->pkg_name_sym);
    for (uint32_t i = 0; i < view_.type_count; ++i) {
        const auto& t = view_.types[i];
        if (t.kind != cbpir::CBPIR_TY_STRUCT || t.name_sym == cbpir::CBPIR_NONE) continue;
        std::string_view tname = view_.sym_str(t.name_sym);
        if (tname.empty()) continue;
        PirTypeLayout layout{};
        if (!get_layout(i, layout, err)) return false;
        std::string_view fp = view_.sym_str(t.pkg_fp_sym);
        uint64_t stable = fnv1a_64(tname, fnv1a_64("::", fnv1a_64(fp.empty() ? pkg_name : fp)));
        std::string gv_name = "kova_type_meta_";
        gv_name.append(tname.data(), tname.size());
        if (mod_.getNamedGlobal(gv_name)) continue;
        auto* init = llvm::ConstantStruct::get(
            meta_ty,
            {llvm::ConstantInt::get(i64_ty, layout.size),
             llvm::ConstantInt::get(i64_ty, layout.align),
             llvm::ConstantInt::get(i64_ty, stable),
             llvm::ConstantPointerNull::get(ptr_ty_)});
        new llvm::GlobalVariable(mod_, meta_ty, /*isConstant=*/true,
                                 llvm::GlobalValue::InternalLinkage, init, gv_name);
    }
    return true;
}

} // namespace kova::pir
