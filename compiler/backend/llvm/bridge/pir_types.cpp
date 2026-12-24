#include "pir_lower_internal.h"

#include <llvm/IR/Constants.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/GlobalVariable.h>

#include <algorithm>
#include <functional>
#include <limits>

namespace keel::pir {

namespace {

uint64_t align_up(uint64_t value, uint64_t alignment) noexcept {
    if (alignment <= 1u) return value;
    return ((value + alignment - 1u) / alignment) * alignment;
}

bool checked_add_u64(uint64_t lhs, uint64_t rhs, uint64_t& out) noexcept {
    if (rhs > std::numeric_limits<uint64_t>::max() - lhs) return false;
    out = lhs + rhs;
    return true;
}

bool checked_align_up_u64(uint64_t value, uint64_t alignment, uint64_t& out) noexcept {
    if (alignment <= 1u) {
        out = value;
        return true;
    }
    const uint64_t rem = value % alignment;
    if (rem == 0u) {
        out = value;
        return true;
    }
    const uint64_t pad = alignment - rem;
    return checked_add_u64(value, pad, out);
}

bool is_storage_void_type(const cbpir::CbpirView& view, uint32_t type_id) noexcept {
    if (type_id == cbpir::CBPIR_NONE) return true;
    return type_id < view.type_count && view.types[type_id].kind == cbpir::CBPIR_TY_VOID;
}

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

} // namespace

PirTypeCache::PirTypeCache(const cbpir::CbpirView& view, const PirLowerConfig& config,
                           llvm::LLVMContext& ctx, llvm::Module& mod)
    : view_(view),
      config_(config),
      ctx_(ctx),
      mod_(mod),
      dl_(mod.getDataLayout()),
      cache_(view.type_count, nullptr),
      layout_done_(view.type_count, 0u),
      layout_cache_(view.type_count) {
    word_ty_ = llvm::Type::getIntNTy(ctx_, config_.pointer_bits);
    ptr_ty_ = llvm::PointerType::get(ctx_, 0);

    // %keel.text layout matches llvm_lower_func.kova:545-549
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

    dyn_trait_ty_ = llvm::StructType::create(ctx_, "keel.dyn_trait");
    dyn_trait_ty_->setBody({ptr_ty_, ptr_ty_}, false);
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

bool PirTypeCache::is_niche_opt(uint32_t type_id) const noexcept { const auto* t = raw_type(type_id); return t && t->kind == cbpir::CBPIR_TY_OPT && t->tag_bits >= 1u && t->tag_bits <= 5u; }

bool PirTypeCache::is_aggregate_for_sret(uint32_t type_id) const noexcept {
    const auto* t = raw_type(type_id);
    if (!t) return false;
    if (t->kind == cbpir::CBPIR_TY_STRUCT && (t->flags & cbpir::CBPIR_TYF_TRANSPARENT)) {
        std::string err;
        PirTypeLayout layout;
        // Layout lookup populates the cache even for this const query.
        auto& cache = *const_cast<PirTypeCache*>(this);
        if (!cache.get_layout(type_id, layout, err)) return false;
        for (uint32_t i = 0; i < t->extra_len; ++i) {
            const auto tid = view_.fields[t->extra_start + i].type_id;
            if (!cache.get_layout(tid, layout, err)) return false;
            if (layout.size) return is_aggregate_for_sret(tid);
        }
        return false;
    }
    switch (t->kind) {
    case cbpir::CBPIR_TY_STRUCT:
    case cbpir::CBPIR_TY_ARRAY:
    case cbpir::CBPIR_TY_ENUM:
    case cbpir::CBPIR_TY_RES:
        return true;
    case cbpir::CBPIR_TY_OPT: {
        if (is_nullable_opt(type_id)) return false;
        if (is_niche_opt(type_id)) {
            const auto* inner = raw_type(t->first);
            return inner && inner->kind == cbpir::CBPIR_TY_STRUCT;
        }
        return true;
    }
    default:
        return false;
    }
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

bool PirTypeCache::get_option_payload_layout(uint32_t inner_id, PirTypeLayout& out,
                                             std::string& err, unsigned depth) {
    if (is_void(inner_id)) {
        out = {1u, 1u};
        return true;
    }
    return get_layout(inner_id, out, err, depth);
}

bool PirTypeCache::define_named_types(std::string& err) {
    // Pass 1: create opaque named struct/enum types so self-referential / mutually recursive
    // pointer fields can resolve without cycles.
    for (uint32_t i = 0; i < view_.type_count; ++i) {
        const auto& t = view_.types[i];
        if (t.kind != cbpir::CBPIR_TY_STRUCT && t.kind != cbpir::CBPIR_TY_ENUM) continue;
        std::string_view raw_name = view_.sym_str(t.name_sym);
        std::string llvm_name = (t.kind == cbpir::CBPIR_TY_ENUM ? "enum." : "struct.");
        if (!raw_name.empty()) {
            llvm_name.append(raw_name.data(), raw_name.size());
        } else {
            llvm_name += "anon_" + std::to_string(i);
        }
        cache_[i] = llvm::StructType::create(ctx_, llvm_name);
    }

    // Pass 2: populate bodies for all named structs and enums.
    for (uint32_t i = 0; i < view_.type_count; ++i) {
        const auto& t = view_.types[i];
        if (t.kind == cbpir::CBPIR_TY_STRUCT) {
            auto* st = llvm::cast<llvm::StructType>(cache_[i]);
            if (!build_struct_body(i, st, err)) return false;
        } else if (t.kind == cbpir::CBPIR_TY_ENUM) {
            auto* st = llvm::cast<llvm::StructType>(cache_[i]);
            if (!build_enum_body(i, st, err)) return false;
        }
    }
    // Pass 3: detect any cyclic by-value StructType before LLVM TypeFinder/BitcodeWriter.
    {
        std::unordered_map<const llvm::Type*, int> color;
        std::function<bool(const llvm::Type*, std::string&)> dfs = [&](const llvm::Type* ty, std::string& cycle_name) -> bool {
            if (!ty) return false;
            int& c = color[ty];
            if (c == 1) {
                if (auto* st = llvm::dyn_cast<llvm::StructType>(ty)) {
                    cycle_name = st->hasName() ? st->getName().str() : "<anon-struct>";
                } else {
                    cycle_name = "<non-struct>";
                }
                return true;
            }
            if (c == 2) return false;
            c = 1;
            for (const llvm::Type* sub : ty->subtypes()) {
                if (dfs(sub, cycle_name)) return true;
            }
            c = 2;
            return false;
        };
        for (uint32_t i = 0; i < view_.type_count; ++i) {
            if (!cache_[i]) continue;
            std::string cname;
            if (dfs(cache_[i], cname)) {
                err = "cbpir: cyclic by-value LLVM type detected: " + cname;
                return false;
            }
        }
    }
    return true;
}

struct OrderedField {
    uint32_t index;
    PirTypeLayout layout;
    uint64_t align;
    uint32_t requested;
    bool trap_message;
};
using FieldOrder = llvm::SmallVector<OrderedField, 16>;

static bool compute_struct_field_order(PirTypeCache& types, const cbpir::CbpirType& t,
                                       uint64_t ptr_bytes, unsigned depth, FieldOrder& order, std::string& err) {
    const auto& view = types.view();
    if (static_cast<size_t>(t.extra_start) + static_cast<size_t>(t.extra_len) > view.field_count) {
        err = "cbpir: struct field range out of bounds";
        return false;
    }
    const bool transparent = (t.flags & cbpir::CBPIR_TYF_TRANSPARENT) != 0u;
    const bool packed = !transparent && (t.flags & cbpir::CBPIR_TYF_PACKED) != 0u;
    if (!transparent && t.align > 0u && !is_valid_alignment(t.align)) {
        err = "cbpir: invalid struct alignment";
        return false;
    }

    const auto name = view.sym_str(t.name_sym);
    const bool trap = name == "$isolate.native_trap";
    for (uint32_t fi = 0; fi < t.extra_len; ++fi) {
        const auto& fld = view.fields[t.extra_start + fi];
        if (!transparent && fld.align && !is_valid_alignment(fld.align)) {
            err = "cbpir: invalid field alignment";
            return false;
        }
        const bool message = trap && view.sym_str(fld.name_sym) == "message" && types.is_text(fld.type_id);
        PirTypeLayout fl{};
        if (message) fl = {ptr_bytes, ptr_bytes};
        else if (is_storage_void_type(view, fld.type_id)) fl = {transparent ? 0u : 1u, 1u};
        else if (!types.get_layout(fld.type_id, fl, err, depth + 1u)) return false;
        const uint32_t requested = !transparent && fld.align ? fld.align : 1u;
        if (transparent && !fl.size) fl.align = 1u;
        order.push_back({fi, fl, std::max<uint64_t>(packed ? 1u : fl.align, requested), requested, message});
    }
    constexpr auto fixed = cbpir::CBPIR_TYF_PACKED | cbpir::CBPIR_TYF_STRUCT_C |
                           cbpir::CBPIR_TYF_TRANSPARENT | cbpir::CBPIR_TYF_EXPLICIT_TAG;
    // Stage-0 tuples use positional extracts even when STRUCT_C is absent.
    if (!(t.flags & fixed) && t.extra_len > 1u && !name.starts_with("$tuple_")) {
        std::stable_sort(order.begin(), order.end(), [](const OrderedField& a, const OrderedField& b) {
            return a.align > b.align;
        });
    }
    return true;
}

bool PirTypeCache::build_struct_body(uint32_t type_id, llvm::StructType* st, std::string& err) {
    if (!st->isOpaque()) return true;
    const auto& t = view_.types[type_id];
    FieldOrder order;
    if (!compute_struct_field_order(*this, t, config_.pointer_bits / 8u, 0, order, err)) return false;
    const bool transparent = (t.flags & cbpir::CBPIR_TYF_TRANSPARENT) != 0u;
    const bool packed = !transparent && (t.flags & cbpir::CBPIR_TYF_PACKED) != 0u;
    const uint64_t type_align = !transparent && t.align > 0u ? t.align : 1u;
    const bool custom = (packed && type_align > 1u) ||
        std::any_of(order.begin(), order.end(), [](const OrderedField& f) { return f.requested > 1u; });
    PirStructLayoutInfo sinfo;
    sinfo.custom = custom;
    sinfo.fields.resize(t.extra_len);
    llvm::SmallVector<llvm::Type*, 16> physical;
    uint64_t offset = 0u;
    uint64_t max_align = type_align;
    for (const auto& field : order) {
        const auto fi = field.index;
        const auto& fld = view_.fields[t.extra_start + fi];
        auto& finfo = sinfo.fields[fi];
        finfo.name = view_.sym_str(fld.name_sym);
        finfo.type_id = fld.type_id;
        finfo.field_align = field.requested;
        finfo.custom_layout = custom;
        finfo.omitted_zst = transparent && !field.layout.size;
        if (finfo.omitted_zst) continue;
        llvm::Type* fty = nullptr;
        if (field.trap_message) fty = ptr_ty_;
        else if (is_storage_void_type(view_, fld.type_id)) fty = llvm::Type::getInt8Ty(ctx_);
        else fty = get_type(fld.type_id, err);
        if (!fty) return false;
        if (custom) {
            const auto eff_align = field.align;
            uint64_t start = 0u;
            if (!checked_align_up_u64(offset, eff_align, start)) {
                err = "cbpir: struct layout overflow";
                return false;
            }
            if (start > offset) {
                const uint64_t pad = start - offset;
                physical.push_back(llvm::ArrayType::get(llvm::Type::getInt8Ty(ctx_), pad));
            }
            if (!checked_add_u64(start, field.layout.size, offset)) {
                err = "cbpir: struct layout overflow";
                return false;
            }
            max_align = std::max(max_align, eff_align);
        }
        finfo.phys_index = static_cast<unsigned>(physical.size());
        physical.push_back(fty);
    }

    if (custom) {
        uint64_t total_size = 0u;
        if (!checked_align_up_u64(offset, max_align, total_size)) {
            err = "cbpir: struct layout overflow";
            return false;
        }
        auto* inner = llvm::StructType::get(ctx_, physical, /*isPacked=*/true);
        st->setBody({inner, make_align_field(max_align)}, /*isPacked=*/false);
    } else {
        if (!packed && type_align > 1u) {
            physical.push_back(make_align_field(type_align));
        }
        st->setBody(physical, packed);
    }
    struct_info_[type_id] = std::move(sinfo);
    return true;
}

bool PirTypeCache::build_enum_body(uint32_t type_id, llvm::StructType* st, std::string& err) {
    if (!st->isOpaque()) return true;
    const auto& t = view_.types[type_id];
    llvm::Type* tag_ty = get_enum_tag_type(t);
    const uint64_t payload_bytes = get_enum_payload_size(type_id, err, 0u);
    if (!err.empty()) return false;
    llvm::SmallVector<llvm::Type*, 3> elems;
    elems.push_back(tag_ty);
    elems.push_back(llvm::ArrayType::get(llvm::Type::getInt8Ty(ctx_), payload_bytes));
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

uint64_t PirTypeCache::get_enum_payload_size(uint32_t type_id, std::string& err, unsigned depth) {
    if (depth > 96u) {
        err = "cbpir: recursive enum layout";
        return 0u;
    }
    const auto* t = raw_type(type_id);
    if (!t || t->kind != cbpir::CBPIR_TY_ENUM) {
        err = "cbpir: invalid enum type id";
        return 0u;
    }
    if (static_cast<size_t>(t->extra_start) + static_cast<size_t>(t->extra_len) > view_.variant_count) {
        err = "cbpir: enum variant range out of bounds";
        return 0u;
    }
    uint64_t capacity = (t->tag_bits == 0u) ? 32u : 0u;
    for (uint32_t vi = 0; vi < t->extra_len; ++vi) {
        const auto& v = view_.variants[t->extra_start + vi];
        if (static_cast<size_t>(v.params_start) + static_cast<size_t>(v.params_len) > view_.field_count) {
            err = "cbpir: enum variant payload range out of bounds";
            return 0u;
        }
        uint64_t v_size = 0u;
        for (uint32_t pi = 0; pi < v.params_len; ++pi) {
            const auto& p = view_.fields[v.params_start + pi];
            PirTypeLayout pl{};
            if (!get_layout(p.type_id, pl, err, depth + 1u)) return 0u;
            v_size += align_up(std::max<uint64_t>(8u, pl.size), 8u);
        }
        capacity = std::max(capacity, v_size);
    }
    return capacity;
}

uint64_t PirTypeCache::get_errunion_payload_size(uint32_t type_id, std::string& err, unsigned depth) {
    if (depth > 96u) {
        err = "cbpir: recursive error union layout";
        return 0u;
    }
    const auto* t = raw_type(type_id);
    if (!t || t->kind != cbpir::CBPIR_TY_ERRUNION) {
        err = "cbpir: invalid error union type id";
        return 0u;
    }
    if (static_cast<size_t>(t->extra_start) + static_cast<size_t>(t->extra_len) > view_.extra_u32_count) {
        err = "cbpir: errunion member range out of bounds";
        return 0u;
    }
    uint64_t size = 40u;
    for (uint32_t i = 0; i < t->extra_len; ++i) {
        uint32_t member_tid = view_.extra_u32[t->extra_start + i];
        PirTypeLayout ml{};
        if (!get_layout(member_tid, ml, err, depth + 1u)) return 0u;
        size = std::max(size, ml.size);
    }
    return size;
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
    case cbpir::CBPIR_TY_VOID:
        result = llvm::Type::getVoidTy(ctx_);
        break;
    case cbpir::CBPIR_TY_BOOL:
        result = llvm::Type::getInt1Ty(ctx_);
        break;
    case cbpir::CBPIR_TY_I8:
    case cbpir::CBPIR_TY_U8:
        result = llvm::Type::getInt8Ty(ctx_);
        break;
    case cbpir::CBPIR_TY_I16:
    case cbpir::CBPIR_TY_U16:
        result = llvm::Type::getInt16Ty(ctx_);
        break;
    case cbpir::CBPIR_TY_I32:
    case cbpir::CBPIR_TY_U32:
    case cbpir::CBPIR_TY_CHAR:
        result = llvm::Type::getInt32Ty(ctx_);
        break;
    case cbpir::CBPIR_TY_I64:
    case cbpir::CBPIR_TY_U64:
        result = llvm::Type::getInt64Ty(ctx_);
        break;
    case cbpir::CBPIR_TY_I128:
    case cbpir::CBPIR_TY_U128:
        result = llvm::Type::getInt128Ty(ctx_);
        break;
    case cbpir::CBPIR_TY_ISIZE:
    case cbpir::CBPIR_TY_USIZE:
        result = word_ty_;
        break;
    case cbpir::CBPIR_TY_F32:
        result = llvm::Type::getFloatTy(ctx_);
        break;
    case cbpir::CBPIR_TY_F64:
        result = llvm::Type::getDoubleTy(ctx_);
        break;
    case cbpir::CBPIR_TY_STRING:
    case cbpir::CBPIR_TY_BYTES:
        result = text_ty_;
        break;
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
        if (t.second < view_.const_count) {
            len = view_.consts[t.second].bits_or_off;
        } else if (t.second != cbpir::CBPIR_NONE) {
            err = "cbpir: array length const_id out of bounds";
            return nullptr;
        }
        result = llvm::ArrayType::get(elem, len);
        break;
    }
    case cbpir::CBPIR_TY_OPT: {
        if (is_niche_opt(type_id)) {
            const auto* inner = raw_type(t.first);
            if (inner && inner->kind == cbpir::CBPIR_TY_BOOL) {
                result = llvm::Type::getInt8Ty(ctx_);
            } else if (inner && inner->kind == cbpir::CBPIR_TY_ENUM) {
                result = get_enum_tag_type(*inner);
            } else {
                result = get_type(t.first, err);
            }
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
        if (!ok_ty) return nullptr;
        llvm::Type* err_ty = get_option_payload_type(t.second, err);
        if (!err_ty) return nullptr;
        result = llvm::StructType::get(ctx_, {llvm::Type::getInt1Ty(ctx_), ok_ty, err_ty}, false);
        break;
    }
    case cbpir::CBPIR_TY_ERRUNION: {
        uint64_t payload_sz = get_errunion_payload_size(type_id, err, 0u);
        if (!err.empty()) return nullptr;
        result = llvm::StructType::get(
            ctx_,
            {llvm::Type::getInt32Ty(ctx_),
             llvm::ArrayType::get(llvm::Type::getInt8Ty(ctx_), payload_sz)},
            false);
        break;
    }
    case cbpir::CBPIR_TY_STRUCT:
    case cbpir::CBPIR_TY_ENUM:
        // Created in define_named_types; fallback if called before define_named_types.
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

bool PirTypeCache::get_layout(uint32_t type_id, PirTypeLayout& out, std::string& err, unsigned depth) {
    if (depth > 96u) {
        err = "cbpir: recursive or excessively nested type layout";
        return false;
    }
    if (type_id == cbpir::CBPIR_NONE) {
        out = {0u, 1u};
        return true;
    }
    if (type_id >= view_.type_count) {
        err = "cbpir: layout type_id out of range";
        return false;
    }
    if (layout_done_[type_id]) {
        out = layout_cache_[type_id];
        return true;
    }

    const auto& t = view_.types[type_id];
    const uint64_t ptr_bytes = config_.pointer_bits / 8u;
    PirTypeLayout res{0u, 1u};

    switch (t.kind) {
    case cbpir::CBPIR_TY_VOID:
        res = {0u, 1u};
        break;
    case cbpir::CBPIR_TY_BOOL:
    case cbpir::CBPIR_TY_I8:
    case cbpir::CBPIR_TY_U8:
        res = {1u, 1u};
        break;
    case cbpir::CBPIR_TY_I16:
    case cbpir::CBPIR_TY_U16:
        res = {2u, 2u};
        break;
    case cbpir::CBPIR_TY_I32:
    case cbpir::CBPIR_TY_U32:
    case cbpir::CBPIR_TY_CHAR:
    case cbpir::CBPIR_TY_F32:
        res = {4u, 4u};
        break;
    case cbpir::CBPIR_TY_I64:
    case cbpir::CBPIR_TY_U64:
    case cbpir::CBPIR_TY_F64: {
        llvm::Type* ty = get_type(type_id, err);
        if (!ty) return false;
        uint64_t a = dl_.getABITypeAlign(ty).value();
        res = {align_up(8u, a), a};
        break;
    }
    case cbpir::CBPIR_TY_I128:
    case cbpir::CBPIR_TY_U128: {
        llvm::Type* ty = get_type(type_id, err);
        if (!ty) return false;
        uint64_t a = dl_.getABITypeAlign(ty).value();
        res = {align_up(16u, a), a};
        break;
    }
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
        res = {ptr_bytes, ptr_bytes};
        break;
    case cbpir::CBPIR_TY_STRING:
    case cbpir::CBPIR_TY_BYTES:
        res = {24u, 8u};
        break;
    case cbpir::CBPIR_TY_DYN:
    case cbpir::CBPIR_TY_CLOSURE:
    case cbpir::CBPIR_TY_SLICE:
    case cbpir::CBPIR_TY_SLICE_MUT:
        res = {ptr_bytes * 2u, ptr_bytes};
        break;
    case cbpir::CBPIR_TY_ARRAY: {
        PirTypeLayout elem{};
        if (is_storage_void_type(view_, t.first)) {
            if (depth + 1u > 96u) {
                err = "cbpir: recursive or excessively nested type layout";
                return false;
            }
            elem = {1u, 1u};
        } else if (!get_layout(t.first, elem, err, depth + 1u)) {
            return false;
        }
        uint64_t count = 0u;
        if (t.second < view_.const_count) {
            count = view_.consts[t.second].bits_or_off;
        } else if (t.second != cbpir::CBPIR_NONE) {
            err = "cbpir: array length const_id out of bounds";
            return false;
        }
        if (elem.size > 0u && count > std::numeric_limits<uint64_t>::max() / elem.size) {
            err = "cbpir: array layout overflow";
            return false;
        }
        res = {elem.size * count, elem.align};
        break;
    }
    case cbpir::CBPIR_TY_OPT: {
        if (is_niche_opt(type_id)) {
            if (!get_layout(t.first, res, err, depth + 1u)) return false;
        } else if (is_nullable_opt(type_id)) {
            if (!get_layout(t.first, res, err, depth + 1u)) return false;
        } else {
            PirTypeLayout p{};
            if (!get_option_payload_layout(t.first, p, err, depth + 1u)) return false;
            uint64_t a = std::max<uint64_t>(1u, p.align);
            uint64_t sz = align_up(1u, p.align) + p.size;
            res = {align_up(sz, a), a};
        }
        break;
    }
    case cbpir::CBPIR_TY_RES: {
        PirTypeLayout ok{}, er{};
        if (!get_option_payload_layout(t.first, ok, err, depth + 1u)) return false;
        if (!get_option_payload_layout(t.second, er, err, depth + 1u)) return false;
        uint64_t sz = align_up(1u, ok.align) + ok.size;
        uint64_t a = std::max<uint64_t>(1u, ok.align);
        sz = align_up(sz, er.align) + er.size;
        a = std::max(a, er.align);
        res = {align_up(sz, a), a};
        break;
    }
    case cbpir::CBPIR_TY_ERRUNION: {
        uint64_t psz = get_errunion_payload_size(type_id, err, depth + 1u);
        if (!err.empty()) return false;
        res = {align_up(4u + psz, 4u), 4u};
        break;
    }
    case cbpir::CBPIR_TY_ENUM: {
        llvm::Type* tag_ty = get_enum_tag_type(t);
        uint64_t tag_sz = dl_.getTypeAllocSize(tag_ty).getFixedValue();
        uint64_t tag_al = dl_.getABITypeAlign(tag_ty).value();
        uint64_t psz = get_enum_payload_size(type_id, err, depth + 1u);
        if (!err.empty()) return false;
        uint64_t a = std::max<uint64_t>(tag_al, t.align > 0u ? t.align : 1u);
        res = {align_up(tag_sz + psz, a), a};
        break;
    }
    case cbpir::CBPIR_TY_STRUCT: {
        FieldOrder order;
        if (!compute_struct_field_order(*this, t, ptr_bytes, depth, order, err)) return false;
        uint64_t sz = 0u;
        uint64_t al = !(t.flags & cbpir::CBPIR_TYF_TRANSPARENT) && t.align > 0u ? t.align : 1u;
        for (const auto& field : order) {
            const auto fa = field.align;
            uint64_t start = 0u;
            if (!checked_align_up_u64(sz, fa, start)) {
                err = "cbpir: struct layout overflow";
                return false;
            }
            if (!checked_add_u64(start, field.layout.size, sz)) {
                err = "cbpir: struct layout overflow";
                return false;
            }
            al = std::max(al, fa);
        }
        uint64_t total_size = 0u;
        if (!checked_align_up_u64(sz, al, total_size)) {
            err = "cbpir: struct layout overflow";
            return false;
        }
        res = {total_size, al};
        break;
    }
    default:
        err = "cbpir: unsupported type kind for layout";
        return false;
    }

    layout_cache_[type_id] = res;
    layout_done_[type_id] = 1u;
    out = res;
    return true;
}

const PirStructLayoutInfo* PirTypeCache::get_struct_fields(uint32_t type_id, std::string& err) {
    auto it = struct_info_.find(type_id);
    if (it != struct_info_.end()) return &it->second;
    llvm::Type* ty = get_type(type_id, err);
    if (!ty) return nullptr;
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
    if (!ok_ty) return nullptr;
    return llvm::StructType::get(ctx_, {ok_ty, llvm::Type::getInt64Ty(ctx_)}, false);
}

bool PirTypeCache::is_dps_sret_eligible(uint32_t fn_id, std::string& err) {
    if (fn_id >= view_.func_count) return false;
    const auto& f = view_.funcs[fn_id];
    if ((f.flags & cbpir::CBPIR_FN_DPS_SRET) != 0u) return true;
    if (!config_.optimized || config_.has_shard || config_.shared() || config_.package_object() ||
        config_.is_wasm || config_.is_windows) {
        return false;
    }
    if ((f.flags & (cbpir::CBPIR_FN_EXTERN | cbpir::CBPIR_FN_IMPORTED | cbpir::CBPIR_FN_PACKAGE_ABI |
                    cbpir::CBPIR_FN_MAY_SUSPEND | cbpir::CBPIR_FN_COMPACT_RESULT)) != 0u) {
        return false;
    }
    if (f.export_sym != cbpir::CBPIR_NONE) return false;
    if (!is_aggregate_for_sret(f.ret_type)) return false;
    PirTypeLayout layout{};
    if (!get_layout(f.ret_type, layout, err)) return false;
    return layout.size > 16u;
}

bool PirTypeCache::is_compact_result_eligible(uint32_t fn_id, std::string& err) {
    (void)err;
    if (fn_id >= view_.func_count) return false;
    const auto& f = view_.funcs[fn_id];
    return (f.flags & cbpir::CBPIR_FN_COMPACT_RESULT) != 0u;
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
        uint64_t stable = fnv1a_64(fp.empty() ? pkg_name : fp);
        stable = fnv1a_64("::", stable);
        stable = fnv1a_64(tname, stable);

        std::string gv_name = "keel_type_meta_";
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

} // namespace keel::pir
