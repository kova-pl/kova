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

bool is_valid_alignment(uint64_t a) noexcept {
    return a >= 1u && a <= 4096u && (a & (a - 1u)) == 0u;
}

bool is_storage_void_type(const cbpir::CbpirView& view, uint32_t type_id) noexcept {
    if (type_id == cbpir::CBPIR_NONE) return true;
    return type_id < view.type_count && view.types[type_id].kind == cbpir::CBPIR_TY_VOID;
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
    const size_t ext_n = view_.extra_u32_count;
    if (ext_n < cbpir::CBPIR_TYLAYOUT_FOOTER_WORDS) {
        err = "cbpir: truncated type layout footer";
        return false;
    }
    const uint32_t* foot = view_.extra_u32 + (ext_n - cbpir::CBPIR_TYLAYOUT_FOOTER_WORDS);
    const uint32_t magic0 = foot[0];
    const uint32_t version = foot[1];
    const uint32_t tcnt = foot[2];
    const uint32_t fl64 = foot[3];
    const uint32_t fl32 = foot[4];
    const uint32_t start64 = foot[5];
    const uint32_t start32 = foot[6];
    const uint32_t magic1 = foot[7];
    if (magic0 != cbpir::CBPIR_TYLAYOUT_MAGIC || magic1 != cbpir::CBPIR_TYLAYOUT_MAGIC ||
        version != cbpir::CBPIR_TYLAYOUT_VERSION || tcnt != view_.type_count) {
        err = "cbpir: invalid type layout footer";
        return false;
    }
    const size_t body_end = ext_n - cbpir::CBPIR_TYLAYOUT_FOOTER_WORDS;
    const uint64_t twords = uint64_t(tcnt) * 6u;
    const uint64_t end64 = uint64_t(start64) + twords + uint64_t(fl64) * 4u;
    const uint64_t end32 = uint64_t(start32) + twords + uint64_t(fl32) * 4u;
    if (end64 > start32 || end32 > body_end) {
        err = "cbpir: type layout table out of bounds";
        return false;
    }
    const bool use32 = (config_.pointer_bits == 32u);
    const uint32_t start = use32 ? start32 : start64;
    const uint32_t fl_cnt = use32 ? fl32 : fl64;
    layouts_.resize(tcnt);
    const uint32_t* tp = view_.extra_u32 + start;
    for (uint32_t i = 0; i < tcnt; ++i) {
        std::memcpy(&layouts_[i], tp + size_t(i) * 6u, sizeof(cbpir::CbpirTypeLayout));
        if (!is_valid_alignment(layouts_[i].align)) {
            err = "cbpir: invalid precomputed type alignment";
            return false;
        }
    }
    field_layouts_.resize(fl_cnt);
    const uint32_t* fp = tp + twords;
    for (uint32_t i = 0; i < fl_cnt; ++i) {
        std::memcpy(&field_layouts_[i], fp + size_t(i) * 4u, sizeof(cbpir::CbpirFieldLayout));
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

bool PirTypeCache::define_named_types(std::string& err) {
    if (!load_type_layouts(err)) return false;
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
    // Validate LLVM DataLayout against Kova's precomputed layouts only after ALL
    // struct/enum bodies are populated (forward-referenced field types are opaque
    // during Pass 2).
    if (has_layouts_) {
        for (uint32_t i = 0; i < view_.type_count; ++i) {
            const auto& t = view_.types[i];
            if (t.kind != cbpir::CBPIR_TY_STRUCT && t.kind != cbpir::CBPIR_TY_ENUM) continue;
            auto* st = llvm::cast<llvm::StructType>(cache_[i]);
            const auto& tl = layouts_[i];
            if (dl_.getTypeAllocSize(st).getFixedValue() != tl.size ||
                dl_.getABITypeAlign(st).value() != tl.align) {
                const char* kind = (t.kind == cbpir::CBPIR_TY_ENUM) ? "enum" : "struct";
                err = std::string("cbpir: ") + kind +
                      " LLVM DataLayout mismatch against Kova layout for " +
                      std::string(view_.sym_str(t.name_sym)) + " (kova=" +
                      std::to_string(tl.size) + "/" + std::to_string(tl.align) + " llvm=" +
                      std::to_string(dl_.getTypeAllocSize(st).getFixedValue()) + "/" +
                      std::to_string(dl_.getABITypeAlign(st).value()) + ")";
                if (t.kind == cbpir::CBPIR_TY_STRUCT) {
                    const auto* sinfo = struct_info_.count(i) ? &struct_info_.at(i) : nullptr;
                    const auto* sl = dl_.getStructLayout(st);
                    const bool custom = (tl.layout_flags & cbpir::CBPIR_TLF_CUSTOM) != 0u;
                    auto* inner = custom ? llvm::cast<llvm::StructType>(st->getElementType(0)) : st;
                    const auto* isl = custom ? dl_.getStructLayout(inner) : sl;
                    if (sinfo) {
                        for (uint32_t oi = 0; oi < tl.payload_or_fields_len; ++oi) {
                            const auto& fl = field_layouts_[tl.payload_or_fields_start + oi];
                            if (fl.flags & cbpir::CBPIR_FLF_OMITTED_ZST) continue;
                            const auto& fi = sinfo->fields[fl.decl_index];
                            const uint64_t loff = isl->getElementOffset(fi.phys_index);
                            const uint64_t lsz = dl_.getTypeAllocSize(inner->getElementType(fi.phys_index)).getFixedValue();
                            if (loff != fl.byte_offset || lsz != fl.size) {
                                err += " [field " + std::string(fi.name) + " kova=" +
                                       std::to_string(fl.byte_offset) + "+" + std::to_string(fl.size) +
                                       " llvm=" + std::to_string(loff) + "+" + std::to_string(lsz) +
                                       " tid=" + std::to_string(fi.type_id) + " kind=" +
                                       std::to_string(view_.types[fi.type_id].kind) + " tyname=" +
                                       std::string(view_.sym_str(view_.types[fi.type_id].name_sym)) + "]";
                                break;
                            }
                        }
                    }
                }
                return false;
            }
        }
    }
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
    const bool transparent = (tl.layout_flags & cbpir::CBPIR_TLF_TRANSPARENT) != 0u;
    const bool packed = (tl.layout_flags & cbpir::CBPIR_TLF_PACKED) != 0u;
    const bool custom = (tl.layout_flags & cbpir::CBPIR_TLF_CUSTOM) != 0u;
    const uint64_t type_align = !transparent && t.align > 0u ? t.align : 1u;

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
        seen[fl.decl_index] = 1u;
        const auto& fld = view_.fields[t.extra_start + fl.decl_index];
        const uint32_t eff_align = (fl.flags & cbpir::CBPIR_FLF_ALIGN_MASK) >> cbpir::CBPIR_FLF_ALIGN_SHIFT;
        if (!is_valid_alignment(eff_align)) {
            err = "cbpir: invalid precomputed field alignment";
            return false;
        }
        auto& finfo = sinfo.fields[fl.decl_index];
        finfo.name = view_.sym_str(fld.name_sym);
        finfo.type_id = fld.type_id;
        finfo.field_align = (fl.flags & cbpir::CBPIR_FLF_EXPLICIT_ALIGN) ? fld.align : 1u;
        finfo.custom_layout = custom;
        finfo.omitted_zst = (fl.flags & cbpir::CBPIR_FLF_OMITTED_ZST) != 0u;
        if (finfo.omitted_zst) continue;

        if (fl.byte_offset < cursor || uint64_t(fl.byte_offset) + fl.size > tl.size) {
            err = "cbpir: field layout offset/size out of bounds";
            return false;
        }
        llvm::Type* fty = nullptr;
        if ((fl.flags & cbpir::CBPIR_FLF_TRAP_MESSAGE) != 0u) fty = ptr_ty_;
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
    return layouts_[type_id].payload_or_fields_start;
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
    return layouts_[type_id].payload_or_fields_start;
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
