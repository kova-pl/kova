#include "pir_lower_internal.h"
#include <llvm/ADT/APInt.h>
#include <llvm/IR/Attributes.h>
#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/DataLayout.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/GlobalVariable.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/InlineAsm.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/Intrinsics.h>
#include <llvm/IR/MDBuilder.h>
#include <llvm/IR/Metadata.h>
#include <algorithm>
#include <bit>
#include <cmath>
#include <cstring>
#include <limits>
#include <optional>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <vector>
namespace kova::pir {
using namespace kova::cbpir;
namespace {
bool has_type_niche(PirTypeCache& types, uint32_t type_id, std::string& err, unsigned depth = 0u);
llvm::Value* niche_is_none_depth(llvm::IRBuilder<>& builder, PirTypeCache& types, uint32_t type_id, llvm::Value* value, std::string& err, unsigned depth) {
    if (depth > 64u) return nullptr;
    const auto* t = types.raw_type(type_id);
    if (!t) return nullptr;
    if (t->kind == CBPIR_TY_BOOL) { if (depth > 0u) return nullptr; if (value->getType()->isIntegerTy(1)) value = builder.CreateZExt(value, llvm::Type::getInt8Ty(builder.getContext())); return builder.CreateICmpEQ(value, llvm::ConstantInt::get(value->getType(), 2u)); }
    if (t->kind == CBPIR_TY_CHAR) { if (value->getType()->isIntegerTy() && value->getType()->getIntegerBitWidth() != 32u) value = builder.CreateIntCast(value, llvm::Type::getInt32Ty(builder.getContext()), false); return builder.CreateICmpEQ(value, llvm::ConstantInt::get(value->getType(), 0x110000u)); }
    if (t->kind == CBPIR_TY_ENUM) {
        if (t->extra_len == 0u || t->extra_len >= 256u) return nullptr;
        for (uint32_t vi = 0; vi < t->extra_len; ++vi) if (types.view().variants[t->extra_start + vi].params_len != 0u) return nullptr;
        if (value->getType()->isStructTy()) value = builder.CreateExtractValue(value, {0u}); auto* tag_ty = types.get_enum_tag_type(*t); if (value->getType() != tag_ty) value = builder.CreateIntCast(value, tag_ty, false); return builder.CreateICmpEQ(value, llvm::ConstantInt::get(tag_ty, t->extra_len));
    }
    if (t->kind == CBPIR_TY_PTR || t->kind == CBPIR_TY_PTR_MUT) return builder.CreateICmpEQ(value, llvm::ConstantPointerNull::get(types.ptr_type()));
    const auto* fields = (t->kind == CBPIR_TY_STRUCT) ? types.get_struct_fields(type_id, err) : nullptr; if (!fields) return nullptr;
    const auto name = types.type_name(type_id);
    for (size_t i = 0; i < fields->fields.size(); ++i) {
        const auto& field = fields->fields[i]; const auto* ft = types.raw_type(field.type_id);
        const bool named_field = (name.starts_with("ScopeRef") && i == 1u) || ((name.starts_with("NonZeroU32") || name.starts_with("NonZeroU64") || name.starts_with("NonNull")) && i == 0u);
        const bool zero_carrier = ft && (ft->kind == CBPIR_TY_U32 || ft->kind == CBPIR_TY_U64 || ft->kind == CBPIR_TY_PTR || ft->kind == CBPIR_TY_PTR_MUT);
        const bool selected = named_field && zero_carrier;
        if (!selected && (named_field || !has_type_niche(types, field.type_id, err, depth + 1u))) continue;
        llvm::SmallVector<unsigned, 2> path; if (field.custom_layout) path.push_back(0u); path.push_back(field.phys_index);
        auto* fv = builder.CreateExtractValue(value, path);
        if (selected) return fv->getType()->isPointerTy() ? builder.CreateICmpEQ(fv, llvm::ConstantPointerNull::get(types.ptr_type())) : builder.CreateICmpEQ(fv, llvm::ConstantInt::get(fv->getType(), 0u));
        if (llvm::Value* res = niche_is_none_depth(builder, types, field.type_id, fv, err, depth + 1u)) return res;
    }
    return nullptr;
}
} // namespace
llvm::Value* niche_is_none(llvm::IRBuilder<>& builder, PirTypeCache& types, uint32_t type_id, llvm::Value* value, std::string& err) { return niche_is_none_depth(builder, types, type_id, value, err, 0u); }
llvm::Value* niche_payload(llvm::IRBuilder<>& builder, PirTypeCache& types, uint32_t inner_id,
                           llvm::Value* value, std::string& err) {
    const auto* inner = types.raw_type(inner_id);
    if (inner && inner->kind == CBPIR_TY_BOOL && value->getType()->isIntegerTy() && value->getType()->getIntegerBitWidth() != 1u) return builder.CreateTrunc(value, llvm::Type::getInt1Ty(builder.getContext())); if (inner && inner->kind == CBPIR_TY_CHAR && value->getType()->isIntegerTy() && value->getType()->getIntegerBitWidth() != 32u) return builder.CreateIntCast(value, llvm::Type::getInt32Ty(builder.getContext()), false);
    if (inner && inner->kind == CBPIR_TY_ENUM && value->getType()->isIntegerTy()) {
        auto* et = types.get_type(inner_id, err); if (!et) return nullptr; auto* tag_ty = types.get_enum_tag_type(*inner); if (value->getType() != tag_ty) value = builder.CreateIntCast(value, tag_ty, false);
        return builder.CreateInsertValue(llvm::Constant::getNullValue(et), value, {0u});
    }
    return value;
}
namespace {
llvm::Value* fail_null(std::string& err, std::string_view op, uint32_t type_id) {
    if (err.empty()) err = "cbpir: " + std::string(op) + " failed for type_id=" + std::to_string(type_id);
    return nullptr;
}
bool has_type_niche(PirTypeCache& types, uint32_t type_id, std::string& err, unsigned depth) {
    if (depth > 64u) return false;
    const auto* t = types.raw_type(type_id);
    if (!t || (t->flags & (CBPIR_TYF_PACKED | CBPIR_TYF_STRUCT_C | CBPIR_TYF_TRANSPARENT | CBPIR_TYF_EXPLICIT_TAG)) != 0u) return false;
    if (t->kind == CBPIR_TY_BOOL) return depth == 0u;
    if (t->kind == CBPIR_TY_CHAR) return true;
    if (t->kind == CBPIR_TY_ENUM) {
        if (t->extra_len == 0u || t->extra_len >= 256u) return false;
        for (uint32_t vi = 0; vi < t->extra_len; ++vi)
            if (types.view().variants[t->extra_start + vi].params_len != 0u) return false;
        return true;
    }
    if (t->kind != CBPIR_TY_STRUCT) return false;
    const auto fields = types.get_struct_fields(type_id, err);
    if (!fields) return false;
    const auto name = types.type_name(type_id);
    for (size_t i = 0; i < fields->fields.size(); ++i) {
        const auto& field = fields->fields[i];
        const auto* ft = types.raw_type(field.type_id);
        const bool named_field = (name.starts_with("ScopeRef") && i == 1u) || ((name.starts_with("NonZeroU32") || name.starts_with("NonZeroU64") || name.starts_with("NonNull")) && i == 0u);
        const bool zero_carrier = ft && (ft->kind == CBPIR_TY_U32 || ft->kind == CBPIR_TY_U64 || ft->kind == CBPIR_TY_PTR || ft->kind == CBPIR_TY_PTR_MUT);
        if ((named_field && zero_carrier) || (!named_field && has_type_niche(types, field.type_id, err, depth + 1u))) return true;
    }
    return false;
}
llvm::Value* make_niche_none(llvm::IRBuilder<>& builder, PirTypeCache& types, uint32_t type_id,
                             std::string& err, unsigned depth = 0u, bool option_storage = true) {
    if (depth > 64u) {
        llvm::Type* ty = types.get_type(type_id, err);
        return ty ? llvm::Constant::getNullValue(ty) : nullptr;
    }
    const auto* t = types.raw_type(type_id);
    if (!t) return nullptr;
    if (t->kind == CBPIR_TY_BOOL) return llvm::ConstantInt::get(llvm::Type::getInt8Ty(builder.getContext()), 2u);
    if (t->kind == CBPIR_TY_CHAR) return llvm::ConstantInt::get(llvm::Type::getInt32Ty(builder.getContext()), 0x110000u);
    if (t->kind == CBPIR_TY_ENUM && t->extra_len > 0u && t->extra_len < 256u) {
        auto* tag = llvm::ConstantInt::get(types.get_enum_tag_type(*t), t->extra_len);
        if (option_storage) return tag;
        auto* enum_ty = types.get_type(type_id, err);
        return enum_ty ? builder.CreateInsertValue(llvm::Constant::getNullValue(enum_ty), tag, {0u}) : nullptr;
    }
    if (t->kind != CBPIR_TY_STRUCT) return llvm::Constant::getNullValue(types.get_type(type_id, err));
    const auto* fields = types.get_struct_fields(type_id, err);
    if (!fields) return nullptr;
    llvm::Value* value = llvm::Constant::getNullValue(types.get_type(type_id, err));
    const auto name = types.type_name(type_id);
    for (size_t i = 0; i < fields->fields.size(); ++i) {
        const auto& field = fields->fields[i];
        const auto* ft = types.raw_type(field.type_id);
        const bool named_field = (name.starts_with("ScopeRef") && i == 1u) || ((name.starts_with("NonZeroU32") || name.starts_with("NonZeroU64") || name.starts_with("NonNull")) && i == 0u);
        const bool zero_carrier = ft && (ft->kind == CBPIR_TY_U32 || ft->kind == CBPIR_TY_U64 || ft->kind == CBPIR_TY_PTR || ft->kind == CBPIR_TY_PTR_MUT);
        const bool selected = named_field && zero_carrier;
        if (!selected && (named_field || !has_type_niche(types, field.type_id, err, depth + 1u))) continue;
        llvm::Value* child = selected && ft && (ft->kind == CBPIR_TY_PTR || ft->kind == CBPIR_TY_PTR_MUT)
                                 ? llvm::ConstantPointerNull::get(types.ptr_type())
                                 : make_niche_none(builder, types, field.type_id, err, depth + 1u, false);
        if (!child) return nullptr;
        llvm::SmallVector<unsigned, 2> path;
        if (field.custom_layout) path.push_back(0u);
        path.push_back(field.phys_index);
        return builder.CreateInsertValue(value, child, path);
    }
    return nullptr;
}
llvm::Value* make_default_value(llvm::IRBuilder<>& builder, PirTypeCache& types, uint32_t type_id, std::string& err, unsigned depth = 0u) {
    auto* ty = types.get_type(type_id, err);
    if (depth > 64u) return ty ? llvm::Constant::getNullValue(ty) : nullptr;
    const auto* t = types.raw_type(type_id);
    if (!t || types.is_void(type_id)) return nullptr;
    if (!ty) return nullptr;
    if (t->kind == CBPIR_TY_OPT && types.is_niche_opt(type_id)) return make_niche_none(builder, types, t->first, err, depth + 1u);
    llvm::Value* value = llvm::Constant::getNullValue(ty);
    if (t->kind == CBPIR_TY_STRUCT) {
        const auto* fields = types.get_struct_fields(type_id, err);
        if (!fields) return nullptr;
        for (const auto& field : fields->fields) {
            if (field.omitted_zst || types.is_void(field.type_id)) continue;
            auto* child = make_default_value(builder, types, field.type_id, err, depth + 1u);
            if (!child) return fail_null(err, "make_default_value", field.type_id);
            value = builder.CreateInsertValue(value, child, field.custom_layout ? llvm::ArrayRef<unsigned>{0u, field.phys_index} : llvm::ArrayRef<unsigned>{field.phys_index});
        }
    } else if (t->kind == CBPIR_TY_ARRAY && t->second < types.view().const_count) {
        const uint64_t len = types.view().consts[t->second].bits_or_off;
        if (!types.is_void(t->first)) for (uint64_t i = 0; i < len; ++i)
            if (auto* child = make_default_value(builder, types, t->first, err, depth + 1u))
                value = builder.CreateInsertValue(value, child, {static_cast<unsigned>(i)});
    }
    return value;
}
llvm::Type* resolve_struct_field_type(llvm::Type* struct_ty, const PirStructFieldInfo& fld,
                                      llvm::Type* fallback) {
    llvm::Type* field_ty = fallback;
    if (auto* sty = llvm::dyn_cast_or_null<llvm::StructType>(struct_ty)) {
        llvm::StructType* container = sty;
        if (fld.custom_layout && container->getNumElements() > 0u) {
            container = llvm::dyn_cast<llvm::StructType>(container->getElementType(0u));
        }
        if (container && fld.phys_index < container->getNumElements()) {
            field_ty = container->getElementType(fld.phys_index);
        }
    }
    return field_ty;
}
// Direct field lowering bypasses the extractvalue/insertvalue rewrites.
// Include every enclosing GEP: two packed offsets of one byte can together
// reach a two-byte-aligned address in an aligned stack allocation or aligned
// by-ref argument. When the base is neither an AllocaInst nor an aligned
// Argument with a non-negative 64-bit constant offset, cap alignment to 1.
llvm::Align field_access_align(const llvm::DataLayout& dl, llvm::Value* ptr,
                               llvm::Type* field) {
    if (!ptr || !field || !field->isSized()) {
        return llvm::Align(1);
    }
    llvm::APInt offset(dl.getIndexTypeSizeInBits(ptr->getType()), 0);
    const auto* base = ptr->stripAndAccumulateConstantOffsets(dl, offset, false);
    if (const auto* slot = llvm::dyn_cast<llvm::AllocaInst>(base)) {
        if (offset.isNegative() || offset.getActiveBits() > 64u) {
            return llvm::Align(1);
        }
        const auto guaranteed = llvm::commonAlignment(slot->getAlign(), offset.getZExtValue());
        return std::min(guaranteed, dl.getABITypeAlign(field));
    }
    if (const auto* arg = llvm::dyn_cast<llvm::Argument>(base)) {
        if (auto param_align = arg->getParamAlign()) {
            if (offset.isNegative() || offset.getActiveBits() > 64u) {
                return llvm::Align(1);
            }
            const auto guaranteed = llvm::commonAlignment(*param_align, offset.getZExtValue());
            return std::min(guaranteed, dl.getABITypeAlign(field));
        }
    }
    return llvm::Align(1);
}
struct CheckedIndex {
    llvm::Value* idx_cmp = nullptr;
    llvm::Value* oob = nullptr;
};
struct CheckedSubslice {
    llvm::Value* start_cmp = nullptr;
    llvm::Value* end_cmp = nullptr;
    llvm::Value* oob = nullptr;
};
llvm::Value* extend_index_to_width(llvm::IRBuilder<>& builder,
                                   llvm::Value* val,
                                   bool is_unsigned,
                                   llvm::Type* dst_ty) {
    if (val->getType() == dst_ty) return val;
    return is_unsigned ? builder.CreateZExt(val, dst_ty)
                       : builder.CreateSExt(val, dst_ty);
}
bool prepare_index_bounds(llvm::LLVMContext& ctx,
                          llvm::IRBuilder<>& builder,
                          const PirTypeCache& types,
                          const PirVal& idx,
                          llvm::Value* len,
                          CheckedIndex& out,
                          std::string& err) {
    const auto* idx_type = types.raw_type(idx.type_id);
    llvm::Value* idx_value = idx.v && idx.v->getType()->isStructTy() && idx_type && idx_type->kind == CBPIR_TY_ENUM ?
        builder.CreateExtractValue(idx.v, {0u}) : idx.v;
    if (!idx_value || !idx_value->getType()->isIntegerTy()) { err = "cbpir: index operand must be an integer"; return false; }
    if (!len || !len->getType()->isIntegerTy()) { err = "cbpir: length operand must be an integer"; return false; }
    const unsigned idx_bits = idx_value->getType()->getIntegerBitWidth();
    const unsigned len_bits = len->getType()->getIntegerBitWidth();
    const unsigned word_bits = types.word_type()->getIntegerBitWidth();
    const unsigned cmp_bits = std::max<unsigned>({64u, len_bits, idx_bits});
    llvm::Type* cmp_ty = llvm::Type::getIntNTy(ctx, cmp_bits);
    const bool is_unsigned = types.is_unsigned(idx.type_id) || (idx_type && idx_type->kind == CBPIR_TY_ENUM);
    llvm::Value* idx_cmp = extend_index_to_width(builder, idx_value, is_unsigned, cmp_ty);
    llvm::Value* len_cmp = (len->getType() == cmp_ty) ? len : builder.CreateZExt(len, cmp_ty);
    llvm::Value* oob = builder.CreateICmpUGE(idx_cmp, len_cmp);
    if (!is_unsigned) {
        llvm::Value* is_neg = builder.CreateICmpSLT(idx_cmp, llvm::ConstantInt::get(cmp_ty, 0));
        oob = builder.CreateOr(is_neg, oob);
    }
    if (cmp_bits > word_bits) {
        llvm::Value* word_max = llvm::ConstantInt::get(
            ctx, llvm::APInt::getMaxValue(word_bits).zext(cmp_bits));
        oob = builder.CreateOr(oob, builder.CreateICmpUGT(idx_cmp, word_max));
    }
    out = {idx_cmp, oob};
    return true;
}
bool prepare_subslice_bounds(llvm::LLVMContext& ctx,
                             llvm::IRBuilder<>& builder,
                             const PirTypeCache& types,
                             const PirVal& start_v,
                             const PirVal& end_v,
                             llvm::Value* total_len,
                             CheckedSubslice& out,
                             std::string& err) {
    if (!start_v.v || !start_v.v->getType()->isIntegerTy() ||
        !end_v.v || !end_v.v->getType()->isIntegerTy()) {
        err = "cbpir: subslice bounds must be integers";
        return false;
    }
    if (!total_len || !total_len->getType()->isIntegerTy()) {
        err = "cbpir: subslice length must be an integer";
        return false;
    }
    const unsigned start_bits = start_v.v->getType()->getIntegerBitWidth();
    const unsigned end_bits = end_v.v->getType()->getIntegerBitWidth();
    const unsigned len_bits = total_len->getType()->getIntegerBitWidth();
    const unsigned word_bits = types.word_type()->getIntegerBitWidth();
    const unsigned cmp_bits = std::max<unsigned>({64u, len_bits, start_bits, end_bits});
    llvm::Type* cmp_ty = llvm::Type::getIntNTy(ctx, cmp_bits);
    const bool start_unsigned = types.is_unsigned(start_v.type_id);
    const bool end_unsigned = types.is_unsigned(end_v.type_id);
    llvm::Value* start_cmp = extend_index_to_width(builder, start_v.v, start_unsigned, cmp_ty);
    llvm::Value* end_cmp = extend_index_to_width(builder, end_v.v, end_unsigned, cmp_ty);
    llvm::Value* len_cmp = (total_len->getType() == cmp_ty) ? total_len : builder.CreateZExt(total_len, cmp_ty);
    llvm::Value* bad = builder.CreateOr(builder.CreateICmpUGT(end_cmp, len_cmp),
                                        builder.CreateICmpUGT(start_cmp, end_cmp));
    if (!start_unsigned) {
        bad = builder.CreateOr(bad, builder.CreateICmpSLT(start_cmp, llvm::ConstantInt::get(cmp_ty, 0)));
    }
    if (!end_unsigned) {
        bad = builder.CreateOr(bad, builder.CreateICmpSLT(end_cmp, llvm::ConstantInt::get(cmp_ty, 0)));
    }
    if (cmp_bits > word_bits) {
        llvm::Value* word_max = llvm::ConstantInt::get(
            ctx, llvm::APInt::getMaxValue(word_bits).zext(cmp_bits));
        bad = builder.CreateOr(bad, builder.CreateICmpUGT(end_cmp, word_max));
    }
    out = {start_cmp, end_cmp, bad};
    return true;
}
llvm::Value* narrow_checked_index_to_word(llvm::IRBuilder<>& builder,
                                          llvm::Value* idx_cmp,
                                          llvm::Type* word_ty) {
    if (idx_cmp->getType() == word_ty) return idx_cmp;
    return builder.CreateIntCast(idx_cmp, word_ty, false);
}
} // namespace
llvm::Function* PirLowerer::emit_vtable_thunk(std::string_view vtable_name, uint32_t fn_id,
                                              std::string& err) {
    if (fn_id >= view_.func_count || !funcs_[fn_id]) {
        err = "cbpir: vtable method fn_id invalid";
        return nullptr;
    }
    const auto& f = view_.funcs[fn_id];
    llvm::Function* target = funcs_[fn_id];
    std::string thunk_name = "keel_vthunk_";
    thunk_name.append(vtable_name.data(), vtable_name.size());
    thunk_name.push_back('_');
    thunk_name.append(target->getName().data(), target->getName().size());
    if (auto* existing = mod_.getFunction(thunk_name)) return existing;
    llvm::SmallVector<llvm::Type*, 8> thunk_params;
    thunk_params.push_back(types_.ptr_type()); // ptr %self
    const bool borrowed =
        (f.flags & CBPIR_FN_BORROW_MUT_SELF) != 0u ||
        (f.params_len > 0u && (view_.fields[f.params_start].flags & CBPIR_FIELDF_SCOPED_MUT) != 0u);
    llvm::Type* receiver_ty = nullptr;
    if (f.params_len > 0u) {
        const auto& p0 = view_.fields[f.params_start];
        receiver_ty = types_.get_type(p0.type_id, err);
        if (!receiver_ty) return nullptr;
    }
    for (uint32_t pi = 1u; pi < f.params_len; ++pi) {
        const auto& pf = view_.fields[f.params_start + pi];
        if ((pf.flags & CBPIR_FIELDF_SCOPED_MUT) != 0u) {
            thunk_params.push_back(types_.ptr_type());
            continue;
        }
        llvm::Type* pty = types_.get_type(pf.type_id, err);
        if (!pty) return nullptr;
        if (pty->isVoidTy()) pty = llvm::Type::getInt8Ty(ctx_);
        thunk_params.push_back(pty);
    }
    const bool dps_sret = fn_is_dps_sret_[fn_id];
    llvm::Type* ret_ty = dps_sret ? types_.get_type(f.ret_type, err) : target->getReturnType();
    if (!ret_ty) return nullptr;
    auto* thunk_ft = llvm::FunctionType::get(ret_ty, thunk_params, false);
    auto* thunk = llvm::Function::Create(thunk_ft, llvm::GlobalValue::InternalLinkage,
                                         thunk_name, mod_);
    large_abi_candidates_.insert(thunk);
    thunk->addFnAttr(llvm::Attribute::NoUnwind);
    if ((f.flags & CBPIR_FN_NO_SUSPEND) != 0u) {
        thunk->addFnAttr("keel.no_suspend");
    }

    auto* bb = llvm::BasicBlock::Create(ctx_, "entry", thunk);
    llvm::IRBuilder<> tb(bb);
    llvm::SmallVector<llvm::Value*, 8> call_args;
    llvm::AllocaInst* dps_slot = nullptr;
    uint64_t dps_align = 8u;
    if (dps_sret) {
        PirTypeLayout rl{};
        if (!types_.get_layout(f.ret_type, rl, err)) return nullptr;
        dps_align = std::max<uint64_t>(1u, rl.align);
        dps_slot = tb.CreateAlloca(ret_ty, nullptr, "vthunk.sret");
        dps_slot->setAlignment(llvm::Align(dps_align));
        call_args.push_back(dps_slot);
    }
    llvm::Value* self_arg = thunk->getArg(0);
    self_arg->setName("self");
    if (f.params_len > 0u) {
        if (!borrowed && receiver_ty && !receiver_ty->isPointerTy()) {
            auto* loaded = tb.CreateAlignedLoad(receiver_ty, self_arg, llvm::Align(1), "receiver");
            call_args.push_back(loaded);
        } else {
            call_args.push_back(self_arg);
        }
    }
    for (unsigned ai = 1u; ai < thunk->arg_size(); ++ai) {
        auto* a = thunk->getArg(ai);
        a->setName("arg" + std::to_string(ai));
        call_args.push_back(a);
    }
    auto* call = tb.CreateCall(target, call_args);
    if (dps_sret) {
        call->addParamAttr(0, llvm::Attribute::NoAlias);
        call->addParamAttr(0, llvm::Attribute::WriteOnly);
        call->addParamAttr(0, llvm::Attribute::NonNull);
        call->addParamAttr(0, llvm::Attribute::NoUndef);
        call->addParamAttr(0, llvm::Attribute::getWithStructRetType(ctx_, ret_ty));
        if (dps_align > 1u) {
            call->addParamAttr(0, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(dps_align)));
        }
        auto* loaded = tb.CreateAlignedLoad(ret_ty, dps_slot, llvm::Align(dps_align));
        tb.CreateRet(loaded);
    } else if (ret_ty->isVoidTy()) {
        tb.CreateRetVoid();
    } else {
        tb.CreateRet(call);
    }
    return thunk;
}
bool PirLowerer::emit_slice_len(FnCtx& fctx, const PirVal& val, PirVal& out, std::string& err) {
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
    if (types_.is_text(val.type_id)) {
        const unsigned meta_idx = config_.is_wasm32 ? 5u : 3u;
        const unsigned len_idx = config_.is_wasm32 ? 4u : 2u;
        auto* tag = builder_.CreateExtractValue(val.v, {meta_idx, 3u});
        auto* short_len = builder_.CreateZExt(tag, llvm::Type::getInt32Ty(ctx_));
        auto* long_len = builder_.CreateExtractValue(val.v, {len_idx});
        auto* is_inline = builder_.CreateICmpULT(tag, llvm::ConstantInt::get(llvm::Type::getInt8Ty(ctx_), 64u));
        auto* sel = builder_.CreateSelect(is_inline, short_len, long_len);
        auto* len64 = builder_.CreateZExt(sel, i64_ty);
        if (len64->getType()->isIntegerTy(64) && !llvm::isa<llvm::ConstantInt>(len64)) {
            auto* nonneg = builder_.CreateICmpSGE(len64, llvm::ConstantInt::get(i64_ty, 0));
            builder_.CreateAssumption(nonneg);
        }
        out = {len64, CBPIR_NONE, 0};
        return true;
    }
    (void)fctx;
    (void)err;
    if (val.v->getType()->isStructTy() && val.v->getType()->getStructNumElements() >= 2u) {
        auto* len = builder_.CreateExtractValue(val.v, {1u});
        if (len->getType() != i64_ty) len = builder_.CreateZExt(len, i64_ty);
        if (len->getType()->isIntegerTy(64) && !llvm::isa<llvm::ConstantInt>(len)) {
            auto* nonneg = builder_.CreateICmpSGE(len, llvm::ConstantInt::get(i64_ty, 0));
            builder_.CreateAssumption(nonneg);
        }
        out = {len, CBPIR_NONE, 0};
        return true;
    }
    out = {llvm::ConstantInt::get(i64_ty, 0), CBPIR_NONE, 0};
    return true;
}
bool PirLowerer::emit_dyn_call(FnCtx& fctx, const CbpirInst& ins, PirVal& out, std::string& err) {
    std::vector<TaggedArg> targs;
    if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
    if (targs.size() < 4u) {
        err = "cbpir: dyn_call requires at least 4 tagged operands";
        return false;
    }
    std::string trait_name;
    if (targs[0].tag == CBPIR_XTAG_SYM) {
        trait_name = std::string(view_.sym_str(targs[0].payload));
    }
    uint64_t method_idx = 0u;
    if (targs[1].tag == CBPIR_XTAG_CONST && targs[1].payload < view_.const_count) {
        method_idx = view_.consts[targs[1].payload].bits_or_off;
    } else if (targs[1].tag == CBPIR_XTAG_SYM) {
        std::string_view s = view_.sym_str(targs[1].payload);
        for (char c : s) {
            if (c >= '0' && c <= '9') method_idx = method_idx * 10u + static_cast<uint64_t>(c - '0');
        }
    }
    uint32_t ret_tid = (targs[2].tag == CBPIR_XTAG_TYPE) ? targs[2].payload : ins.type_id;
    PirVal receiver{};
    if (!eval_val(fctx, targs[3].payload, receiver, err)) return false;
    auto* data_ptr = builder_.CreateExtractValue(receiver.v, {0u});
    llvm::SmallVector<llvm::Value*, 8> call_args;
    llvm::SmallVector<llvm::Type*, 8> call_tys;
    call_args.push_back(data_ptr);
    call_tys.push_back(types_.ptr_type());
    for (size_t i = 4u; i < targs.size(); ++i) {
        PirVal av{};
        if (!eval_val(fctx, targs[i].payload, av, err)) return false;
        call_args.push_back(av.v);
        call_tys.push_back(av.v->getType());
    }
    llvm::Type* ret_ty = types_.get_type(ret_tid, err);
    if (!ret_ty) return false;
    auto* ft = llvm::FunctionType::get(ret_ty, call_tys, false);
    // Private trait single-vtable devirtualization when optimized & defines_vtables
    llvm::Function* direct_thunk = nullptr;
    if (config_.optimized && config_.defines_vtables()) {
        auto pit = private_trait_vtable_.find(trait_name);
        if (pit != private_trait_vtable_.end()) {
            auto tit = vtable_thunks_.find(pit->second);
            if (tit != vtable_thunks_.end() && method_idx < tit->second.size()) {
                direct_thunk = tit->second[static_cast<size_t>(method_idx)];
            }
        }
    }
    llvm::CallInst* call = nullptr;
    if (direct_thunk) {
        call = builder_.CreateCall(direct_thunk, call_args);
    } else {
        auto* vt_ptr = builder_.CreateExtractValue(receiver.v, {1u});
        auto* slot_ptr = builder_.CreateInBoundsGEP(
            types_.ptr_type(), vt_ptr,
            {llvm::ConstantInt::get(types_.word_type(), method_idx)});
        auto* fn_ptr = builder_.CreateAlignedLoad(
            types_.ptr_type(), slot_ptr, llvm::Align(config_.pointer_bits / 8u));
        attach_vtable_load_md(fn_ptr);
        call = builder_.CreateCall(ft, fn_ptr, call_args);
        if ((ins.flags & CBPIR_IF_DYN_SYNC) != 0u) {
            call->addFnAttr(llvm::Attribute::get(ctx_, "keel.dyn_sync"));
        }
    }
    out = {ret_ty->isVoidTy() ? nullptr : static_cast<llvm::Value*>(call), ret_tid, 0};
    return true;
}
bool PirLowerer::emit_wrap(FnCtx& fctx, uint32_t wrap_kind, uint32_t res_tid,
                           const PirVal& payload, PirVal& out, std::string& err) {
    llvm::Type* res_ty = types_.get_type(res_tid, err);
    if (!res_ty) return false;
    llvm::Value* zero = llvm::Constant::getNullValue(res_ty);
    if (wrap_kind == CBPIR_WRAP_NONE) {
        if (types_.is_niche_opt(res_tid)) {
            const auto* rt = types_.raw_type(res_tid);
            llvm::Value* none = make_niche_none(builder_, types_, rt->first, err);
            if (!none) {
                return fail_null(err, "make_niche_none", rt->first);
            }
            out = {none, res_tid, 0};
        } else {
            out = {zero, res_tid, 0};
        }
        return true;
    }
    const bool large_res = is_large_agg_type(res_ty);
    if (wrap_kind == CBPIR_WRAP_SOME) {
        const auto* rt = types_.raw_type(res_tid);
        PirVal coerced = payload;
        if (rt && rt->kind == CBPIR_TY_OPT && payload.v) {
            if (!coerce_val(fctx, payload, rt->first, coerced, err)) return false;
        }
        if (types_.is_niche_opt(res_tid)) {
            const auto* inner = types_.raw_type(rt->first);
            llvm::Value* niche = coerced.v;
            if (inner && inner->kind == CBPIR_TY_BOOL && niche->getType()->isIntegerTy(1)) {
                niche = builder_.CreateZExt(niche, llvm::Type::getInt8Ty(ctx_));
            } else if (inner && inner->kind == CBPIR_TY_ENUM && niche->getType()->isStructTy()) {
                niche = builder_.CreateExtractValue(niche, {0u});
            }
            out = {niche, res_tid, 0};
            return true;
        }
        if (types_.is_nullable_opt(res_tid)) {
            out = {coerced.v ? coerced.v : zero, res_tid, 0};
            return true;
        }
        if (large_res) {
            PirPlace slot = alloc_local(fctx, res_tid, err, "wrap.some");
            if (!slot.ptr) return false;
            const uint64_t total_sz = mod_.getDataLayout().getTypeAllocSize(res_ty).getFixedValue();
            builder_.CreateMemSet(slot.ptr, builder_.getInt8(0), total_sz, llvm::Align(slot.align));
            auto* tag_ptr = builder_.CreateStructGEP(res_ty, slot.ptr, 0u);
            builder_.CreateAlignedStore(llvm::ConstantInt::getTrue(ctx_), tag_ptr, llvm::Align(1));
            if (coerced.v) {
                auto* pay_ptr = builder_.CreateStructGEP(res_ty, slot.ptr, 1u);
                const uint64_t pay_align = std::max<uint64_t>(
                    1u, mod_.getDataLayout().getABITypeAlign(coerced.v->getType()).value());
                emit_store_val(fctx, coerced.v, pay_ptr, pay_align);
            }
            out = {builder_.CreateAlignedLoad(res_ty, slot.ptr, llvm::Align(slot.align)), res_tid, 0};
            return true;
        }
        llvm::Value* v = builder_.CreateInsertValue(zero, llvm::ConstantInt::getTrue(ctx_), {0u});
        if (coerced.v) {
            v = builder_.CreateInsertValue(v, coerced.v, {1u});
        }
        out = {v, res_tid, 0};
        return true;
    }
    if (wrap_kind == CBPIR_WRAP_OK) {
        const auto* rt = types_.raw_type(res_tid);
        PirVal coerced = payload;
        if (rt && rt->kind == CBPIR_TY_RES && payload.v) {
            if (!coerce_val(fctx, payload, rt->first, coerced, err)) return false;
        }
        if (large_res) {
            PirPlace slot = alloc_local(fctx, res_tid, err, "wrap.ok");
            if (!slot.ptr) return false;
            const uint64_t total_sz = mod_.getDataLayout().getTypeAllocSize(res_ty).getFixedValue();
            builder_.CreateMemSet(slot.ptr, builder_.getInt8(0), total_sz, llvm::Align(slot.align));
            auto* tag_ptr = builder_.CreateStructGEP(res_ty, slot.ptr, 0u);
            builder_.CreateAlignedStore(llvm::ConstantInt::getTrue(ctx_), tag_ptr, llvm::Align(1));
            if (coerced.v) {
                auto* pay_ptr = builder_.CreateStructGEP(res_ty, slot.ptr, 1u);
                const uint64_t pay_align = std::max<uint64_t>(
                    1u, mod_.getDataLayout().getABITypeAlign(coerced.v->getType()).value());
                emit_store_val(fctx, coerced.v, pay_ptr, pay_align);
            }
            out = {builder_.CreateAlignedLoad(res_ty, slot.ptr, llvm::Align(slot.align)), res_tid, 0};
            return true;
        }
        llvm::Value* v = builder_.CreateInsertValue(zero, llvm::ConstantInt::getTrue(ctx_), {0u});
        if (coerced.v) {
            v = builder_.CreateInsertValue(v, coerced.v, {1u});
        }
        out = {v, res_tid, 0};
        return true;
    }
    if (wrap_kind == CBPIR_WRAP_ERR) {
        const auto* rt = types_.raw_type(res_tid);
        PirVal coerced = payload;
        if (rt && rt->kind == CBPIR_TY_RES && payload.v) {
            if (!coerce_val(fctx, payload, rt->second, coerced, err)) return false;
        }
        if (large_res) {
            PirPlace slot = alloc_local(fctx, res_tid, err, "wrap.err");
            if (!slot.ptr) return false;
            const uint64_t total_sz = mod_.getDataLayout().getTypeAllocSize(res_ty).getFixedValue();
            builder_.CreateMemSet(slot.ptr, builder_.getInt8(0), total_sz, llvm::Align(slot.align));
            if (coerced.v) {
                auto* err_ptr = builder_.CreateStructGEP(res_ty, slot.ptr, 2u);
                const uint64_t err_align = std::max<uint64_t>(
                    1u, mod_.getDataLayout().getABITypeAlign(coerced.v->getType()).value());
                emit_store_val(fctx, coerced.v, err_ptr, err_align);
            }
            out = {builder_.CreateAlignedLoad(res_ty, slot.ptr, llvm::Align(slot.align)), res_tid, 0};
            return true;
        }
        llvm::Value* v = zero;
        if (coerced.v) {
            v = builder_.CreateInsertValue(v, coerced.v, {2u});
        }
        out = {v, res_tid, 0};
        return true;
    }
    err = "cbpir: unknown wrap kind " + std::to_string(wrap_kind);
    return false;
}
bool PirLowerer::eval_place(FnCtx& fctx, uint32_t inst_local, PirPlace& out, std::string& err) {
    if (inst_local < fctx.result_to_inst.size() && fctx.result_to_inst[inst_local] != CBPIR_NONE) {
        inst_local = fctx.result_to_inst[inst_local];
    }
    if (inst_local >= fctx.pod->insts_len) {
        err = "cbpir: place inst index " + std::to_string(inst_local) + " out of bounds (insts_len=" +
              std::to_string(fctx.pod->insts_len) + ", cur_op=" + std::to_string(fctx.cur_opcode) +
              ") in fn " + std::string(fctx.fn ? fctx.fn->getName() : "<null>");
        return false;
    }
    const auto& ins = view_.insts[fctx.pod->insts_start + inst_local];
    if (ins.opcode == CBPIR_OP_VAR) {
        if (find_local(fctx, ins.op0, out)) return true;
        if (auto it = rodata_by_sym_.find(ins.op0); it != rodata_by_sym_.end()) {
            out = it->second;
            return true;
        }
        if (find_tls_place(ins.op0, out)) return true;
        err = "cbpir: unknown local variable";
        return false;
    }
    if (ins.opcode == CBPIR_OP_DEREF) {
        PirVal addr{};
        if (!eval_val(fctx, ins.op0, addr, err)) return false;
        uint32_t elem_tid = ins.type_id;
        if (const auto* pt = types_.raw_type(addr.type_id);
            pt && (pt->kind == CBPIR_TY_PTR || pt->kind == CBPIR_TY_PTR_MUT || pt->kind == CBPIR_TY_REF) &&
            pt->first != CBPIR_NONE) {
            elem_tid = pt->first;
        }
        out = {addr.v, elem_tid, 1u};
        return true;
    }
    if (ins.opcode == CBPIR_OP_FIELD) {
        PirPlace base{};
        if (!eval_place(fctx, ins.op0, base, err)) {
            err.clear();
            PirVal bv{};
            if (!eval_val(fctx, ins.op0, bv, err)) return false; if (is_block_terminated()) { out = {nullptr, CBPIR_NONE, 0}; return true; }
            const auto* bt = types_.raw_type(bv.type_id);
            if (bt && (bt->kind == CBPIR_TY_REF || bt->kind == CBPIR_TY_PTR || bt->kind == CBPIR_TY_PTR_MUT)) {
                // `Field.borrow` on `@repr(.packed)` can yield an unaligned `ref T`.
                base = {bv.v, bt->first, 1u};
            } else {
                base = alloc_local(fctx, bv.type_id, err, "fld.tmp");
                if (!base.ptr) return false;
                builder_.CreateAlignedStore(bv.v, base.ptr, llvm::Align(base.align));
            }
        } else if (is_block_terminated()) {
            out = {nullptr, CBPIR_NONE, 0}; return true;
        } else if (const auto* bt = types_.raw_type(base.type_id);
                   bt && (bt->kind == CBPIR_TY_REF || bt->kind == CBPIR_TY_PTR || bt->kind == CBPIR_TY_PTR_MUT)) {
            auto* ptr_val = builder_.CreateAlignedLoad(types_.ptr_type(), base.ptr,
                                                       llvm::Align(std::max<uint64_t>(1u, base.align)));
            // `Field.borrow` on `@repr(.packed)` can yield an unaligned `ref T`.
            base = {ptr_val, bt->first, 1u};
        }
        const auto* base_type = types_.raw_type(base.type_id);
        if (!base_type || base_type->kind != CBPIR_TY_STRUCT) { err = "cbpir: FIELD base is not a struct"; return false; }
        const auto* sinfo = types_.get_struct_fields(base.type_id, err);
        if (!sinfo) return false;
        const PirStructFieldInfo* fld = nullptr;
        if (ins.op1 != CBPIR_NONE && ins.op1 < sinfo->fields.size()) {
            fld = &sinfo->fields[ins.op1];
        } else {
            std::string_view fname = view_.sym_str(ins.op2);
            for (const auto& f : sinfo->fields) {
                if (f.name == fname) { fld = &f; break; }
            }
        }
        if (!fld) {
            err = "cbpir: unknown struct field";
            return false;
        }
        if (fld->omitted_zst) {
            // Transparent markers have offset zero and no storage of their own.
            out = {base.ptr, fld->type_id, 1u};
            return true;
        }
        llvm::Type* struct_ty = types_.get_type(base.type_id, err);
        if (!struct_ty) return false;
        llvm::Type* field_ty = types_.get_type(fld->type_id, err);
        if (!field_ty) return false;
        field_ty = resolve_struct_field_type(struct_ty, *fld, field_ty);
        llvm::SmallVector<llvm::Value*, 3> gep_idx;
        auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
        gep_idx.push_back(llvm::ConstantInt::get(i32_ty, 0));
        if (fld->custom_layout) gep_idx.push_back(llvm::ConstantInt::get(i32_ty, 0));
        gep_idx.push_back(llvm::ConstantInt::get(i32_ty, fld->phys_index));
        auto* fptr = builder_.CreateInBoundsGEP(struct_ty, base.ptr, gep_idx);
        const auto align = field_access_align(mod_.getDataLayout(), fptr, field_ty);
        out = {fptr, fld->type_id, align.value()};
        return true;
    }
    if (ins.opcode == CBPIR_OP_SLICE_INDEX) {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 2u) { err = "cbpir: SLICE_INDEX place requires slice and index"; return false; }
        PirVal sv{}, idx{};
        if (!eval_val(fctx, targs[0].payload, sv, err)) return false;
        if (!eval_val(fctx, targs[1].payload, idx, err)) return false; if (is_block_terminated()) { out = {llvm::UndefValue::get(types_.ptr_type()), ins.type_id, 1u}; return true; }
        PirVal len{};
        if (!emit_slice_len(fctx, sv, len, err)) return false;
        CheckedIndex checked{};
        if (!prepare_index_bounds(ctx_, builder_, types_, idx, len.v, checked, err)) return false;
        if ((ins.flags & CBPIR_FLAG_INBOUNDS) == 0u) {
            emit_trap_if(fctx, checked.oob, 2, "slice index out of bounds");
        }
        llvm::Value* widx = narrow_checked_index_to_word(builder_, checked.idx_cmp, types_.word_type());
        llvm::Value* base_ptr = nullptr;
        uint32_t elem_tid = ins.type_id;
        if (const auto* st = types_.raw_type(sv.type_id);
            st && (st->kind == CBPIR_TY_SLICE || st->kind == CBPIR_TY_SLICE_MUT) && st->first != CBPIR_NONE) {
            elem_tid = st->first;
        }
        llvm::Type* elem_ty = types_.get_type(elem_tid, err);
        if (types_.is_text(sv.type_id)) {
            if (!emit_string_view(fctx, sv, base_ptr, err)) return false;
            elem_ty = llvm::Type::getInt8Ty(ctx_);
        } else {
            if (!elem_ty) return false;
            base_ptr = builder_.CreateExtractValue(sv.v, {0u});
            // Vector-backed places carry a word address, just like value indexing.
            if (base_ptr->getType()->isIntegerTy()) {
                base_ptr = builder_.CreateIntToPtr(base_ptr, types_.ptr_type());
            }
        }
        auto* gep = builder_.CreateInBoundsGEP(elem_ty, base_ptr, {widx});
        PirTypeLayout el{};
        uint64_t ealign = 1u;
        if (types_.get_layout(elem_tid, el, err)) ealign = std::max<uint64_t>(1u, el.align);
        else err.clear();
        out = {gep, elem_tid, ealign};
        return true;
    }
    if (ins.opcode == CBPIR_OP_ARRAY_GET) {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 2u) { err = "cbpir: ARRAY_GET place requires base and index"; return false; }
        PirPlace base{};
        if (!eval_place(fctx, targs[0].payload, base, err)) return false; if (is_block_terminated()) { out = {nullptr, CBPIR_NONE, 0}; return true; }
        PirVal idx{};
        if (!eval_val(fctx, targs[1].payload, idx, err)) return false; if (is_block_terminated()) { out = {llvm::UndefValue::get(types_.ptr_type()), ins.type_id, 1u}; return true; }
        llvm::Type* arr_ty = types_.get_type(base.type_id, err);
        if (!arr_ty) return false;
        uint32_t elem_tid = ins.type_id;
        uint64_t arr_len = 0u;
        if (const auto* at = types_.raw_type(base.type_id)) {
            if (at->first != CBPIR_NONE) elem_tid = at->first;
            if (at->second < view_.const_count) arr_len = view_.consts[at->second].bits_or_off;
        }
        if (auto* aty = llvm::dyn_cast<llvm::ArrayType>(arr_ty)) arr_len = aty->getNumElements();
        auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
        CheckedIndex checked{};
        if (!prepare_index_bounds(ctx_, builder_, types_, idx,
                                  llvm::ConstantInt::get(i64_ty, arr_len), checked, err)) {
            return false;
        }
        if ((ins.flags & CBPIR_FLAG_INBOUNDS) == 0u) {
            emit_trap_if(fctx, checked.oob, 2, "fixed array index is out of bounds");
        }
        llvm::Value* widx = narrow_checked_index_to_word(builder_, checked.idx_cmp, types_.word_type());
        auto* gep = builder_.CreateInBoundsGEP(
            arr_ty, base.ptr, {llvm::ConstantInt::get(llvm::Type::getInt32Ty(ctx_), 0), widx});
        PirTypeLayout el{};
        uint64_t ealign = 1u;
        if (types_.get_layout(elem_tid, el, err)) {
            ealign = std::max<uint64_t>(1u, std::min<uint64_t>(base.align, el.align));
        } else {
            err.clear();
        }
        out = {gep, elem_tid, ealign};
        return true;
    }
    if (ins.opcode == CBPIR_OP_ALLOCA) {
        if (inst_local < fctx.ssa_vals.size() && fctx.ssa_vals[inst_local]) {
            out = {fctx.ssa_vals[inst_local], ins.type_id, 1u};
            return true;
        }
    }
    err = "cbpir: expression (opcode " + std::to_string(ins.opcode) + ") is not an addressable place in fn " +
          std::string(fctx.fn ? fctx.fn->getName() : "<null>");
    return false;
}
bool PirLowerer::lower_agg_op(FnCtx& fctx, const CbpirInst& ins, uint32_t inst_local,
                               bool as_stmt, PirVal& out, bool& handled, std::string& err) {
    handled = true;
    auto record_ssa = [&](const PirVal& v) {
        record_ssa_val(fctx, inst_local, as_stmt, v, out);
    };
    auto record_omitted_field = [&](uint32_t type_id) {
        err = "cbpir: AGGREGATE field has no semantic value (type_id=" + std::to_string(type_id) + ")";
        return false;
    };
    switch (ins.opcode) {
    case CBPIR_OP_AGGREGATE: {
        if (static_cast<size_t>(ins.op0) + static_cast<size_t>(ins.op1) > view_.extra_u32_count) {
            err = "cbpir: AGGREGATE extra args out of bounds";
            return false;
        }
        if (types_.is_void(ins.type_id)) {
            // Unit has no LLVM value, but its operands can have side effects.
            auto eval_operand = [&](uint32_t id) {
                PirVal ignored{};
                return id == CBPIR_NONE || eval_val(fctx, id, ignored, err);
            };
            if (ins.flags & CBPIR_IF_AUX_A) {
                std::vector<TaggedArg> args;
                if (!parse_tagged_args(ins.op0, ins.op1, args, err)) return false;
                for (const auto& arg : args)
                    if (arg.tag == CBPIR_XTAG_VALUE && !eval_operand(arg.payload)) return false;
            } else {
                for (uint32_t i = 0; i < ins.op1; ++i)
                    if (!eval_operand(view_.extra_u32[ins.op0 + i])) return false;
            }
            record_ssa({nullptr, ins.type_id, 0});
            return true;
        }
        llvm::Type* agg_ty = types_.get_type(ins.type_id, err);
        if (!agg_ty) return false;
        const bool large_agg = is_large_agg_type(agg_ty);
        const auto* aggregate_type = types_.raw_type(ins.type_id);
        const auto* sinfo = (aggregate_type && aggregate_type->kind == CBPIR_TY_STRUCT) ? types_.get_struct_fields(ins.type_id, err) : nullptr;
        if (!sinfo) {
            err.clear();
            if (large_agg) {
                PirPlace slot = alloc_local(fctx, ins.type_id, err, "agg.tmp");
                if (!slot.ptr) return false;
                auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
                for (uint32_t i = 0; i < ins.op1; ++i) {
                    PirVal fv{};
                    if (!eval_val(fctx, view_.extra_u32[ins.op0 + i], fv, err)) return false;
                    if (!fv.v) { err = "cbpir: AGGREGATE operand has no semantic value"; return false; }
                    auto* ep = builder_.CreateInBoundsGEP(
                        agg_ty, slot.ptr, {llvm::ConstantInt::get(i32_ty, 0), llvm::ConstantInt::get(i32_ty, i)});
                    const uint64_t falign = std::max<uint64_t>(
                        1u, mod_.getDataLayout().getABITypeAlign(fv.v->getType()).value());
                    emit_store_val(fctx, fv.v, ep, falign);
                }
                record_ssa({builder_.CreateAlignedLoad(agg_ty, slot.ptr, llvm::Align(slot.align)), ins.type_id, 0});
                return true;
            }
            // Generic non-struct aggregate
            llvm::Value* acc = nullptr;
            for (uint32_t i = 0; i < ins.op1; ++i) {
                PirVal fv{};
                if (!eval_val(fctx, view_.extra_u32[ins.op0 + i], fv, err)) return false;
                if (!fv.v) { err = "cbpir: AGGREGATE operand has no semantic value"; return false; }
                acc = builder_.CreateInsertValue(acc, fv.v, {i});
            }
            record_ssa({acc, ins.type_id, 0});
            return true;
        }
        // Explicit tagged flag (set by cbpir_encode for `struct` intrinsic) with
        // fallback check for hand-constructed tagged blobs.
        const auto* st = types_.raw_type(ins.type_id);
        const bool is_tagged = ((ins.flags & CBPIR_IF_AUX_A) != 0u) ||
                               (ins.op1 >= 2u && st &&
                                view_.extra_u32[ins.op0] == CBPIR_XTAG_SYM &&
                                view_.extra_u32[ins.op0 + 1u] == st->name_sym &&
                                ins.op1 != sinfo->fields.size());
        PirPlace slot{};
        llvm::Value* acc = nullptr;
        const std::string_view type_name = aggregate_type ? view_.sym_str(aggregate_type->name_sym) : std::string_view{};
        const bool repr_holes = type_name.starts_with("$closure_env_") || type_name.ends_with("$Frame");
        std::vector<uint8_t> written(sinfo->fields.size(), 0u);
        if (large_agg) {
            slot = alloc_local(fctx, ins.type_id, err, "agg.tmp");
            if (!slot.ptr) return false;
        } else {
            acc = repr_holes ? llvm::Constant::getNullValue(agg_ty) : llvm::PoisonValue::get(agg_ty);
        }
        auto store_field = [&](size_t fi, llvm::Value* val) {
            const auto& f = sinfo->fields[fi];
            written[fi] = 1u;
            if (large_agg) {
                auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
                llvm::SmallVector<llvm::Value*, 3> idx{llvm::ConstantInt::get(i32_ty, 0)};
                if (f.custom_layout) idx.push_back(llvm::ConstantInt::get(i32_ty, 0));
                idx.push_back(llvm::ConstantInt::get(i32_ty, f.phys_index));
                auto* fptr = builder_.CreateInBoundsGEP(agg_ty, slot.ptr, idx);
                const auto align = field_access_align(mod_.getDataLayout(), fptr, val->getType());
                emit_store_val(fctx, val, fptr, align.value());
            } else {
                llvm::SmallVector<unsigned, 2> path;
                if (f.custom_layout) path.push_back(0u);
                path.push_back(f.phys_index);
                acc = builder_.CreateInsertValue(acc, val, path);
            }
        };
        auto set_field = [&](size_t fi, const PirVal& fv) {
            const auto& f = sinfo->fields[fi];
            if (f.omitted_zst || types_.is_void(f.type_id)) return true;
            PirVal coerced{};
            if (!coerce_val(fctx, fv, f.type_id, coerced, err)) return false;
            if (!coerced.v) {
                err = "cbpir: AGGREGATE field has no semantic value (type_id=" + std::to_string(f.type_id) +
                      ", field=" + std::string(f.name) + ")";
                return false;
            }
            store_field(fi, coerced.v);
            return true;
        };
        auto field_index = [&](std::string_view key) -> size_t {
            for (size_t fi = 0; fi < sinfo->fields.size(); ++fi)
                if (sinfo->fields[fi].name == key) return fi;
            return sinfo->fields.size();
        };
        if (is_tagged) {
            std::vector<TaggedArg> targs;
            if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
            for (size_t i = 1u; i + 1u < targs.size(); i += 2u) {
                std::string_view key = view_.sym_str(targs[i].payload);
                if (!key.empty() && key.back() == '=') key.remove_suffix(1);
                PirVal fv{};
                if (!eval_val(fctx, targs[i + 1u].payload, fv, err)) return false;
                const size_t fi = field_index(key);
                if (fi == sinfo->fields.size()) { err = "cbpir: AGGREGATE field name not found"; return false; }
                if (!set_field(fi, fv)) return false;
            }
        } else {
            for (uint32_t i = 0; i < ins.op1 && i < sinfo->fields.size(); ++i) {
                const uint32_t vid = view_.extra_u32[ins.op0 + i];
                if (vid == CBPIR_NONE && !sinfo->fields[i].omitted_zst && !types_.is_void(sinfo->fields[i].type_id))
                    if (!repr_holes) {
                        const auto* ft = types_.raw_type(sinfo->fields[i].type_id);
                        std::string fkind = ft ? std::to_string(ft->kind) : "null";
                        std::string packet;
                        for (uint32_t pi = 0; pi < ins.op1; ++pi) {
                            if (pi) packet += ",";
                            packet += std::to_string(view_.extra_u32[ins.op0 + pi]);
                        }
                        err = "cbpir: AGGREGATE field has no semantic value (type=" +
                              std::string(view_.sym_str(aggregate_type->name_sym)) + ", index=" +
                              std::to_string(i) + ", count=" + std::to_string(ins.op1) + ", fields=" +
                              std::to_string(sinfo->fields.size()) + ", type_id=" +
                              std::to_string(sinfo->fields[i].type_id) + ", field=" +
                              std::string(sinfo->fields[i].name) + ", fkind=" + fkind +
                              ", omitted_zst=" + std::to_string(sinfo->fields[i].omitted_zst) +
                              ", flags=0x" + std::to_string(ins.flags) + ", op0=" + std::to_string(ins.op0) +
                              ", packet=" + packet + ")";
                        return false;
                    }
                if (vid == CBPIR_NONE) continue;
                PirVal fv{};
                if (!eval_val(fctx, vid, fv, err)) return false;
                if (!set_field(i, fv)) return false;
            }
            if (ins.op1 != sinfo->fields.size()) {
                err = "cbpir: AGGREGATE field count mismatch";
                return false;
            }
        }
        if (large_agg) {
            for (size_t fi = 0; fi < written.size(); ++fi) {
                const auto type_id = sinfo->fields[fi].type_id;
                if (!written[fi] && !sinfo->fields[fi].omitted_zst && !types_.is_void(type_id)) {
                    if (!repr_holes) return record_omitted_field(type_id);
                    auto* def = make_default_value(builder_, types_, type_id, err);
                    if (!def) return fail_null(err, "make_default_value", type_id);
                    store_field(fi, def);
                }
            }
            acc = builder_.CreateAlignedLoad(agg_ty, slot.ptr, llvm::Align(slot.align));
        }
        record_ssa({acc, ins.type_id, 0});
        return true;
    }
    case CBPIR_OP_STRUCT_SPREAD: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (const auto* spread_type = types_.raw_type(ins.type_id); !spread_type || spread_type->kind != CBPIR_TY_STRUCT) { err = "cbpir: STRUCT_SPREAD type is not a struct"; return false; }
        const auto* sinfo = types_.get_struct_fields(ins.type_id, err);
        if (!sinfo) return false;
        llvm::Type* sty = types_.get_type(ins.type_id, err);
        auto spread_field_index = [&](std::string_view key) -> size_t {
            for (size_t fi = 0; fi < sinfo->fields.size(); ++fi)
                if (sinfo->fields[fi].name == key) return fi;
            return sinfo->fields.size();
        };
        if (is_large_agg_type(sty)) {
            PirPlace slot = alloc_local(fctx, ins.type_id, err, "spread.tmp");
            if (!slot.ptr) return false;
            size_t i = 1u;
            if ((ins.flags & CBPIR_IF_AUX_A) == 0u && i < targs.size() && targs[i].tag == CBPIR_XTAG_VALUE) {
                PirVal base{};
                if (!eval_val(fctx, targs[i].payload, base, err)) return false;
                emit_store_val(fctx, base.v, slot.ptr, slot.align);
                ++i;
            } else { err = "cbpir: STRUCT_SPREAD requires an explicit base"; return false; }
            auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
            while (i + 1u < targs.size()) {
                std::string_view key = view_.sym_str(targs[i].payload);
                if (!key.empty() && key.back() == '=') key.remove_suffix(1);
                PirVal fv{};
                if (!eval_val(fctx, targs[i + 1u].payload, fv, err)) return false;
                const size_t fi = spread_field_index(key);
                if (fi == sinfo->fields.size()) { err = "cbpir: STRUCT_SPREAD field name not found"; return false; }
                const auto& f = sinfo->fields[fi];
                if (!f.omitted_zst) {
                        PirVal coerced{};
                        if (!coerce_val(fctx, fv, f.type_id, coerced, err)) return false;
                        if (!coerced.v) { err = "cbpir: STRUCT_SPREAD field has no semantic value"; return false; }
                        llvm::SmallVector<llvm::Value*, 3> idx{llvm::ConstantInt::get(i32_ty, 0)};
                        if (f.custom_layout) idx.push_back(llvm::ConstantInt::get(i32_ty, 0));
                        idx.push_back(llvm::ConstantInt::get(i32_ty, f.phys_index));
                        auto* fptr = builder_.CreateInBoundsGEP(sty, slot.ptr, idx);
                        const auto align = field_access_align(mod_.getDataLayout(), fptr, coerced.v->getType());
                        emit_store_val(fctx, coerced.v, fptr, align.value());
                }
                i += 2u;
            }
            record_ssa({builder_.CreateAlignedLoad(sty, slot.ptr, llvm::Align(slot.align)), ins.type_id, 0});
            return true;
        }
        llvm::Value* acc = nullptr;
        size_t i = 1u;
        if ((ins.flags & CBPIR_IF_AUX_A) == 0u && i < targs.size() && targs[i].tag == CBPIR_XTAG_VALUE) {
            PirVal base{};
            if (!eval_val(fctx, targs[i].payload, base, err)) return false;
            acc = base.v;
            ++i;
        } else { err = "cbpir: STRUCT_SPREAD requires an explicit base"; return false; }
        while (i + 1u < targs.size()) {
            std::string_view key = view_.sym_str(targs[i].payload);
            if (!key.empty() && key.back() == '=') key.remove_suffix(1);
            PirVal fv{};
            if (!eval_val(fctx, targs[i + 1u].payload, fv, err)) return false;
            const size_t fi = spread_field_index(key);
            if (fi == sinfo->fields.size()) { err = "cbpir: STRUCT_SPREAD field name not found"; return false; }
            const auto& f = sinfo->fields[fi];
            if (!f.omitted_zst) {
                    PirVal coerced{};
                    if (!coerce_val(fctx, fv, f.type_id, coerced, err)) return false;
                    llvm::SmallVector<unsigned, 2> path;
                    if (f.custom_layout) path.push_back(0u);
                    path.push_back(f.phys_index);
                    if (!coerced.v) { err = "cbpir: STRUCT_SPREAD field has no semantic value"; return false; }
                    acc = builder_.CreateInsertValue(acc, coerced.v, path);
            }
            i += 2u;
        }
        record_ssa({acc, ins.type_id, 0});
        return true;
    }
    case CBPIR_OP_EXTRACT: {
        PirVal agg{};
        if (!eval_val(fctx, ins.op0, agg, err)) return false;
        const auto* agg_type = types_.raw_type(agg.type_id);
        if (agg_type && agg_type->kind == CBPIR_TY_OPT && types_.is_niche_opt(agg.type_id)) {
            if (ins.op1 > 1u) { err = "cbpir: invalid niche Option extract index " + std::to_string(ins.op1); return false; }
            auto* extracted = ins.op1 ? niche_payload(builder_, types_, agg_type->first, agg.v, err) : nullptr;
            if (!ins.op1) {
                auto* none = niche_is_none(builder_, types_, agg_type->first, agg.v, err);
                if (!none) {
                    return fail_null(err, "niche_is_none", agg_type->first);
                }
                extracted = builder_.CreateNot(none);
            }
            if (!extracted) return fail_null(err, "niche_payload", agg_type->first);
            PirVal coerced{}; const uint32_t source_type = ins.op1 ? agg_type->first : ins.type_id;
            if (!coerce_val(fctx, {extracted, source_type, 0}, ins.type_id, coerced, err)) return false;
            record_ssa(coerced); return true;
        }
        if (!agg.v || !agg.v->getType()->isAggregateType()) {
            std::string ts;
            if (agg.v) { llvm::raw_string_ostream os(ts); agg.v->getType()->print(os); } else { ts = "<null>"; }
            err = "cbpir: EXTRACT on non-aggregate (" + ts + ", idx=" + std::to_string(ins.op1) + ") in " +
                  (fctx.fn ? fctx.fn->getName().str() : "<unknown>");
            return false;
        }
        unsigned index = ins.op1;
        if (agg_type && (agg_type->flags & CBPIR_TYF_TRANSPARENT) && agg_type->kind == CBPIR_TY_STRUCT) {
            const auto* info = types_.get_struct_fields(agg.type_id, err);
            if (!info) return false;
            if (index >= info->fields.size()) { err = "cbpir: invalid transparent field index"; return false; }
            const auto& field = info->fields[index];
            if (field.omitted_zst) return record_omitted_field(field.type_id);
            index = field.phys_index;
        }
        llvm::Value* extracted = builder_.CreateExtractValue(agg.v, {index});
        const auto* result_type = types_.raw_type(ins.type_id);
        if (result_type && result_type->kind == CBPIR_TY_BOOL &&
            extracted->getType()->isIntegerTy() && !extracted->getType()->isIntegerTy(1)) {
            PirVal coerced{};
            if (!coerce_val(fctx, {extracted, ins.type_id, 0}, ins.type_id, coerced, err)) return false;
            extracted = coerced.v;
        }
        record_ssa({extracted, ins.type_id, 0});
        return true;
    }
    case CBPIR_OP_INSERT: {
        PirVal agg{}, val{};
        if (!eval_val(fctx, ins.op0, agg, err)) return false;
        if (!eval_val(fctx, ins.op2, val, err)) return false;
        record_ssa({builder_.CreateInsertValue(agg.v, val.v, {ins.op1}), ins.type_id, 0});
        return true;
    }
    case CBPIR_OP_FIELD: {
        llvm::Value* base_ptr = nullptr;
        PirVal base{};
        uint32_t struct_tid = CBPIR_NONE;
        // Prefer in-place GEP+load when base is an addressable place so large structs
        // (e.g., 8 KiB entities behind $scoped_mut.*) are never loaded by value.
        bool base_is_indirect = false;
        PirPlace base_pl{};
        if (eval_place(fctx, ins.op0, base_pl, err)) { if (is_block_terminated()) { record_ssa({nullptr, CBPIR_NONE, 0}); return true; }
            const auto* bt = types_.raw_type(base_pl.type_id);
            if (bt && (bt->kind == CBPIR_TY_REF || bt->kind == CBPIR_TY_PTR || bt->kind == CBPIR_TY_PTR_MUT)) {
                base_ptr = builder_.CreateAlignedLoad(types_.ptr_type(), base_pl.ptr,
                                                      llvm::Align(std::max<uint64_t>(1u, base_pl.align)));
                struct_tid = bt->first;
                base_is_indirect = true;
            } else {
                base_ptr = base_pl.ptr;
                struct_tid = base_pl.type_id;
            }
        } else {
            err.clear(); if (!eval_val(fctx, ins.op0, base, err)) return false;
            if (is_block_terminated()) { record_ssa({nullptr, CBPIR_NONE, 0}); return true; }
            const auto* bt = types_.raw_type(base.type_id);
            const bool is_ref = bt && (bt->kind == CBPIR_TY_REF || bt->kind == CBPIR_TY_PTR || bt->kind == CBPIR_TY_PTR_MUT);
            if (is_ref) {
                base_ptr = base.v;
                struct_tid = bt->first;
                base_is_indirect = true;
            } else {
                struct_tid = base.type_id;
            }
        }
        if (const auto* struct_type = types_.raw_type(struct_tid); !struct_type || struct_type->kind != CBPIR_TY_STRUCT) { err = "cbpir: FIELD base is not a struct"; return false; }
        const auto* sinfo = types_.get_struct_fields(struct_tid, err);
        if (!sinfo) return false;
        const PirStructFieldInfo* fld = nullptr;
        if (ins.op1 != CBPIR_NONE && ins.op1 < sinfo->fields.size()) {
            fld = &sinfo->fields[ins.op1];
        } else {
            std::string_view fname = view_.sym_str(ins.op2);
            for (const auto& f : sinfo->fields) {
                if (f.name == fname) { fld = &f; break; }
            }
        }
        if (!fld) {
            err = "cbpir: FIELD not found on struct";
            return false;
        }
        if (fld->omitted_zst) return record_omitted_field(fld->type_id);
        llvm::Value* res = nullptr;
        if (base_ptr) {
            llvm::Type* struct_ty = types_.get_type(struct_tid, err);
            llvm::Type* field_ty = types_.get_type(fld->type_id, err);
            field_ty = resolve_struct_field_type(struct_ty, *fld, field_ty);
            auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
            llvm::SmallVector<llvm::Value*, 3> idx{llvm::ConstantInt::get(i32_ty, 0)};
            if (fld->custom_layout) idx.push_back(llvm::ConstantInt::get(i32_ty, 0));
            idx.push_back(llvm::ConstantInt::get(i32_ty, fld->phys_index));
            auto* gep = builder_.CreateInBoundsGEP(struct_ty, base_ptr, idx);
            const auto align = base_is_indirect
                ? llvm::Align(1)
                : field_access_align(mod_.getDataLayout(), gep, field_ty);
            res = builder_.CreateAlignedLoad(field_ty, gep, align);
        } else {
            llvm::SmallVector<unsigned, 2> idx;
            if (fld->custom_layout) idx.push_back(0u);
            idx.push_back(fld->phys_index);
            res = builder_.CreateExtractValue(base.v, idx);
        }
        uint32_t out_tid = ins.type_id != CBPIR_NONE ? ins.type_id : fld->type_id;
        if (res && res->getType()->isPointerTy() && types_.is_text(out_tid)) {
            PirPlace slot = alloc_local(fctx, out_tid, err, "cstr.field");
            if (!slot.ptr) return false;
            auto* borrow_fn = get_runtime_fn("keel_str_value_borrow_cstr", llvm::Type::getVoidTy(ctx_),
                                             {types_.ptr_type(), types_.ptr_type()});
            create_coerced_call(borrow_fn, {slot.ptr, res});
            res = builder_.CreateAlignedLoad(types_.text_type(), slot.ptr, llvm::Align(slot.align));
        }
        record_ssa({res, out_tid, 0});
        return true;
    }
    case CBPIR_OP_WRAP: {
        PirVal payload{};
        if (ins.op0 != CBPIR_NONE) {
            if (!eval_val(fctx, ins.op0, payload, err)) return false;
            if (is_block_terminated()) { out = {}; return true; }
        }
        if (ins.op2 != CBPIR_NONE) {
            PirVal hook{};
            if (!eval_val(fctx, ins.op2, hook, err)) return false;
            if (is_block_terminated()) { out = {}; return true; }
        }
        PirVal res{};
        if (!emit_wrap(fctx, ins.op1, ins.type_id, payload, res, err)) return false;
        record_ssa(res);
        return true;
    }
    case CBPIR_OP_ENUM_CTOR: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        const auto* et = types_.raw_type(ins.type_id);
        llvm::Type* enum_ty = types_.get_type(ins.type_id, err);
        if (!et || !enum_ty) return false;
        uint64_t ordinal = 0u;
        if (targs.size() >= 3u) {
            if (targs[2].tag == CBPIR_XTAG_CONST && targs[2].payload < view_.const_count) {
                ordinal = view_.consts[targs[2].payload].bits_or_off;
            } else if (targs[2].tag == CBPIR_XTAG_SYM) {
                std::string_view s = view_.sym_str(targs[2].payload);
                for (char c : s) if (c >= '0' && c <= '9') ordinal = ordinal * 10u + static_cast<uint64_t>(c - '0');
            }
        }
        llvm::Type* tag_ty = types_.get_enum_tag_type(*et);
        if (!enum_ty->isAggregateType()) {
            llvm::Value* init = enum_ty->isIntegerTy()
                ? static_cast<llvm::Value*>(llvm::ConstantInt::get(enum_ty, ordinal))
                : static_cast<llvm::Value*>(llvm::Constant::getNullValue(enum_ty));
            record_ssa({init, ins.type_id, 0});
            return true;
        }
        if (is_large_agg_type(enum_ty)) {
            if (targs.size() <= 3u && ordinal == 0u) {
                record_ssa({llvm::Constant::getNullValue(enum_ty), ins.type_id, 0});
                return true;
            }
            PirPlace slot = alloc_local(fctx, ins.type_id, err, "enum.tmp");
            if (!slot.ptr) return false;
            const uint64_t total_sz = mod_.getDataLayout().getTypeAllocSize(enum_ty).getFixedValue();
            builder_.CreateMemSet(slot.ptr, builder_.getInt8(0), total_sz, llvm::Align(slot.align));
            if (ordinal != 0u) {
                auto* tag_ptr = builder_.CreateStructGEP(enum_ty, slot.ptr, 0u);
                builder_.CreateAlignedStore(llvm::ConstantInt::get(tag_ty, ordinal), tag_ptr,
                                            llvm::Align(std::max<uint64_t>(1u, mod_.getDataLayout().getABITypeAlign(tag_ty).value())));
            }
            if (targs.size() > 3u) {
                auto* payload_base = builder_.CreateStructGEP(enum_ty, slot.ptr, 1u);
                uint64_t offset = 0u;
                for (size_t i = 3u; i < targs.size(); ++i) {
                    PirVal pv{};
                    if (!eval_val(fctx, targs[i].payload, pv, err)) return false;
                    auto* dst = builder_.CreateGEP(llvm::Type::getInt8Ty(ctx_), payload_base,
                                                   {llvm::ConstantInt::get(types_.word_type(), offset)});
                    emit_store_val(fctx, pv.v, dst, 1u);
                    PirTypeLayout pl{};
                    if (!types_.get_layout(pv.type_id, pl, err)) return false;
                    uint64_t step = std::max<uint64_t>(8u, pl.size);
                    offset += ((step + 7u) / 8u) * 8u;
                }
            }
            auto* loaded = builder_.CreateAlignedLoad(enum_ty, slot.ptr, llvm::Align(slot.align));
            record_ssa({loaded, ins.type_id, 0});
            return true;
        }
        llvm::Value* init = builder_.CreateInsertValue(
            llvm::Constant::getNullValue(enum_ty), llvm::ConstantInt::get(tag_ty, ordinal), {0u});
        if (targs.size() <= 3u) {
            record_ssa({init, ins.type_id, 0});
            return true;
        }
        PirPlace slot = alloc_local(fctx, ins.type_id, err, "enum.tmp");
        if (!slot.ptr) return false;
        builder_.CreateAlignedStore(init, slot.ptr, llvm::Align(slot.align));
        auto* payload_base = builder_.CreateStructGEP(enum_ty, slot.ptr, 1u);
        uint64_t offset = 0u;
        for (size_t i = 3u; i < targs.size(); ++i) {
            PirVal pv{};
            if (!eval_val(fctx, targs[i].payload, pv, err)) return false;
            auto* dst = builder_.CreateGEP(llvm::Type::getInt8Ty(ctx_), payload_base,
                                           {llvm::ConstantInt::get(types_.word_type(), offset)});
            emit_store_val(fctx, pv.v, dst, 1u);
            PirTypeLayout pl{};
            if (!types_.get_layout(pv.type_id, pl, err)) return false;
            uint64_t step = std::max<uint64_t>(8u, pl.size);
            offset += ((step + 7u) / 8u) * 8u;
        }
        auto* loaded = builder_.CreateAlignedLoad(enum_ty, slot.ptr, llvm::Align(slot.align));
        record_ssa({loaded, ins.type_id, 0});
        return true;
    }
    case CBPIR_OP_CLOSURE: {
        llvm::Type* cl_ty = types_.get_type(ins.type_id, err);
        if (!cl_ty) return false;
        llvm::Value* fn_ptr = nullptr;
        if (ins.op0 != CBPIR_NONE && ins.op0 < funcs_.size() && funcs_[ins.op0]) {
            fn_ptr = funcs_[ins.op0];
        } else {
            std::string_view ename = view_.sym_str(ins.op2);
            fn_ptr = mod_.getFunction(llvm::StringRef(ename.data(), ename.size()));
            if (!fn_ptr) fn_ptr = mod_.getFunction("kova_fn_" + std::string(ename));
            if (!fn_ptr) fn_ptr = mod_.getFunction("keel_fn_" + std::string(ename));
            if (!fn_ptr) {
                fn_ptr = llvm::ConstantPointerNull::get(types_.ptr_type());
            }
        }
        llvm::Value* cl = llvm::Constant::getNullValue(cl_ty);
        cl = builder_.CreateInsertValue(cl, fn_ptr, {0u});
        if (ins.op1 != CBPIR_NONE) {
            PirVal env{};
            if (!eval_val(fctx, ins.op1, env, err)) return false;
            llvm::Value* ep = env.v->getType()->isPointerTy()
                ? env.v
                : builder_.CreateIntToPtr(env.v, types_.ptr_type());
            cl = builder_.CreateInsertValue(cl, ep, {1u});
        }
        record_ssa({cl, ins.type_id, 0});
        return true;
    }
    case CBPIR_OP_MAKE_DYN: {
        PirVal val{};
        if (!eval_val(fctx, ins.op0, val, err)) return false;
        llvm::Value* data_ptr = nullptr;
        const auto* vt = types_.raw_type(val.type_id);
        if (vt && vt->kind == CBPIR_TY_REF) {
            data_ptr = val.v;
        } else {
            PirTypeLayout vl{};
            if (!types_.get_layout(val.type_id, vl, err)) return false;
            auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
            if (!emit_arena_alloc(fctx, llvm::ConstantPointerNull::get(types_.ptr_type()),
                                  llvm::ConstantInt::get(i64_ty, std::max<uint64_t>(1u, vl.size)),
                                  vl.align, data_ptr)) {
                return false;
            }
            emit_store_val(fctx, val.v, data_ptr, std::max<uint64_t>(1u, vl.align));
        }
        auto vtit = vtable_globals_.find(ins.op1);
        if (vtit == vtable_globals_.end()) {
            err = "cbpir: MAKE_DYN references unknown vtable global";
            return false;
        }
        llvm::Value* dyn = llvm::Constant::getNullValue(types_.dyn_trait_type());
        dyn = builder_.CreateInsertValue(dyn, data_ptr, {0u});
        dyn = builder_.CreateInsertValue(dyn, vtit->second, {1u});
        record_ssa({dyn, ins.type_id, 0});
        return true;
    }
    case CBPIR_OP_DYN_CALL: {
        PirVal res{};
        if (!emit_dyn_call(fctx, ins, res, err)) return false;
        record_ssa(res);
        return true;
    }
    case CBPIR_OP_ARRAY_LIT:
    case CBPIR_OP_ARRAY_REPEAT: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        llvm::Type* arr_ty = types_.get_type(ins.type_id, err);
        if (!arr_ty || !arr_ty->isArrayTy()) { err = "cbpir: expected array type"; return false; }
        auto* aty = llvm::cast<llvm::ArrayType>(arr_ty);
        if (ins.opcode == CBPIR_OP_ARRAY_REPEAT) {
            PirVal val{};
            if (targs.size() >= 2u && !eval_val(fctx, targs[1].payload, val, err)) return false;
            if (!val.v) { err = "cbpir: ARRAY_REPEAT missing element value"; return false; }
            const auto* at_raw = types_.raw_type(ins.type_id);
            if (at_raw && at_raw->first != CBPIR_NONE) {
                PirVal coerced{};
                if (!coerce_val(fctx, val, at_raw->first, coerced, err)) return false;
                val = coerced;
            }
            if (llvm::isa<llvm::UndefValue>(val.v)) {
                record_ssa({llvm::PoisonValue::get(aty), ins.type_id, 0});
                return true;
            }
            PirPlace slot = alloc_local(fctx, ins.type_id, err, "arr.rep");
            if (!slot.ptr) return false;
            const auto& dl = mod_.getDataLayout();
            llvm::Type* elem_ty = aty->getElementType();
            const uint64_t total_sz = dl.getTypeAllocSize(aty).getFixedValue();
            const uint64_t elem_sz = dl.getTypeAllocSize(elem_ty).getFixedValue();
            const uint64_t elem_align = std::max<uint64_t>(1u, dl.getABITypeAlign(elem_ty).value());
            if (auto* c = llvm::dyn_cast<llvm::Constant>(val.v); c && c->isNullValue()) {
                builder_.CreateMemSet(slot.ptr, builder_.getInt8(0), total_sz, llvm::Align(slot.align));
            } else if (elem_ty->isIntegerTy(8)) {
                builder_.CreateMemSet(slot.ptr, val.v, aty->getNumElements(), llvm::Align(slot.align));
            } else {
                llvm::Value* elem_spill = nullptr;
                if (is_large_agg_type(elem_ty)) {
                    elem_spill = create_entry_alloca(fctx, elem_ty, elem_align, "arr.elem");
                    emit_store_val(fctx, val.v, elem_spill, elem_align);
                }
                auto* wty = types_.word_type();
                auto* idx_slot = create_entry_alloca(fctx, wty, config_.pointer_bits / 8u, "arr.i");
                builder_.CreateAlignedStore(llvm::ConstantInt::get(wty, 0), idx_slot, llvm::Align(config_.pointer_bits / 8u));
                auto* hbb = llvm::BasicBlock::Create(ctx_, "arrep.h." + std::to_string(fctx.tmp_counter++), fctx.fn);
                auto* bbb = llvm::BasicBlock::Create(ctx_, "arrep.b." + std::to_string(fctx.tmp_counter++), fctx.fn);
                auto* ebb = llvm::BasicBlock::Create(ctx_, "arrep.e." + std::to_string(fctx.tmp_counter++), fctx.fn);
                builder_.CreateBr(hbb);
                builder_.SetInsertPoint(hbb);
                auto* ci = builder_.CreateAlignedLoad(wty, idx_slot, llvm::Align(config_.pointer_bits / 8u));
                builder_.CreateCondBr(builder_.CreateICmpULT(ci, llvm::ConstantInt::get(wty, aty->getNumElements())), bbb, ebb);
                builder_.SetInsertPoint(bbb);
                auto* ep = builder_.CreateInBoundsGEP(aty, slot.ptr, {llvm::ConstantInt::get(llvm::Type::getInt32Ty(ctx_), 0), ci});
                if (elem_spill) {
                    builder_.CreateMemCpy(ep, llvm::Align(elem_align), elem_spill, llvm::Align(elem_align), elem_sz);
                } else {
                    builder_.CreateAlignedStore(val.v, ep, llvm::Align(elem_align));
                }
                builder_.CreateAlignedStore(builder_.CreateAdd(ci, llvm::ConstantInt::get(wty, 1), "", true, false),
                                            idx_slot, llvm::Align(config_.pointer_bits / 8u));
                builder_.CreateBr(hbb);
                builder_.SetInsertPoint(ebb);
            }
            record_ssa({builder_.CreateAlignedLoad(aty, slot.ptr, llvm::Align(slot.align)), ins.type_id, 0});
            return true;
        }
        std::vector<PirVal> evals;
        evals.reserve(targs.size() > 1u ? targs.size() - 1u : 0u);
        bool all_const = true;
        for (size_t i = 1u; i < targs.size() && evals.size() < aty->getNumElements(); ++i) {
            PirVal ev{};
            if (!eval_val(fctx, targs[i].payload, ev, err)) return false;
            if (!ev.v || !llvm::isa<llvm::Constant>(ev.v)) all_const = false;
            evals.push_back(ev);
        }
        if (all_const && !evals.empty()) {
            std::vector<llvm::Constant*> celems;
            celems.reserve(aty->getNumElements());
            for (const auto& ev : evals) celems.push_back(llvm::cast<llvm::Constant>(ev.v));
            while (celems.size() < aty->getNumElements()) {
                celems.push_back(llvm::Constant::getNullValue(aty->getElementType()));
            }
            record_ssa({llvm::ConstantArray::get(aty, celems), ins.type_id, 0});
            return true;
        }
        if (is_large_agg_type(aty)) {
            PirPlace slot = alloc_local(fctx, ins.type_id, err, "arr.lit");
            if (!slot.ptr) return false;
            const auto& dl = mod_.getDataLayout();
            const uint64_t total_sz = dl.getTypeAllocSize(aty).getFixedValue();
            const uint64_t elem_align = std::max<uint64_t>(1u, dl.getABITypeAlign(aty->getElementType()).value());
            builder_.CreateMemSet(slot.ptr, builder_.getInt8(0), total_sz, llvm::Align(slot.align));
            auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
            for (unsigned idx = 0u; idx < evals.size(); ++idx) {
                const PirVal& ev = evals[idx];
                if (!ev.v) continue;
                if (auto* c = llvm::dyn_cast<llvm::Constant>(ev.v); c && c->isNullValue()) continue;
                auto* ep = builder_.CreateInBoundsGEP(
                    aty, slot.ptr, {llvm::ConstantInt::get(i32_ty, 0), llvm::ConstantInt::get(i32_ty, idx)});
                emit_store_val(fctx, ev.v, ep, elem_align);
            }
            record_ssa({builder_.CreateAlignedLoad(aty, slot.ptr, llvm::Align(slot.align)), ins.type_id, 0});
            return true;
        }
        llvm::Value* acc = llvm::Constant::getNullValue(aty);
        for (unsigned idx = 0u; idx < evals.size(); ++idx) {
            acc = builder_.CreateInsertValue(acc, evals[idx].v, {idx});
        }
        record_ssa({acc, ins.type_id, 0});
        return true;
    }
    case CBPIR_OP_ARRAY_GET:
    case CBPIR_OP_ARRAY_SET:
    case CBPIR_OP_ARRAY_WITH: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 2u) { err = "cbpir: ARRAY op requires base and index"; return false; }
        PirPlace slot{};
        const bool place_ok = ins.opcode != CBPIR_OP_ARRAY_WITH && eval_place(fctx, targs[0].payload, slot, err); if (place_ok && is_block_terminated()) { out = {}; return true; }
        if (!place_ok) {
            err.clear();
            PirVal bv{};
            if (!eval_val(fctx, targs[0].payload, bv, err)) return false;
            if (ins.opcode == CBPIR_OP_ARRAY_GET) {
                if (auto* cv = llvm::dyn_cast_or_null<llvm::Constant>(bv.v)) {
                    const auto& dl = mod_.getDataLayout();
                    const uint64_t align = std::max<uint64_t>(1u, dl.getABITypeAlign(cv->getType()).value());
                    auto* gv = new llvm::GlobalVariable(
                        mod_, cv->getType(), /*isConstant=*/true,
                        llvm::GlobalValue::PrivateLinkage, cv, ".pir.const.arr");
                    gv->setUnnamedAddr(llvm::GlobalValue::UnnamedAddr::Global);
                    gv->setAlignment(llvm::Align(align));
                    slot = {gv, bv.type_id, align};
                }
            }
            if (!slot.ptr) {
                slot = alloc_local(fctx, bv.type_id, err, "arr.tmp");
                if (!slot.ptr) return false;
                emit_store_val(fctx, bv.v, slot.ptr, slot.align);
            }
        }
        PirVal idx{};
        if (!eval_val(fctx, targs[1].payload, idx, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        llvm::Type* aty = types_.get_type(slot.type_id, err);
        if (!aty) return false;
        auto* arr_ty = llvm::cast<llvm::ArrayType>(aty);
        CheckedIndex checked{};
        if (!prepare_index_bounds(ctx_, builder_, types_, idx,
                                  llvm::ConstantInt::get(llvm::Type::getInt64Ty(ctx_), arr_ty->getNumElements()),
                                  checked, err)) {
            return false;
        }
        if ((ins.flags & CBPIR_FLAG_INBOUNDS) == 0u) {
            emit_trap_if(fctx, checked.oob, 2, "fixed array index is out of bounds");
        }
        llvm::Value* widx = narrow_checked_index_to_word(builder_, checked.idx_cmp, types_.word_type());
        auto* ep = builder_.CreateInBoundsGEP(arr_ty, slot.ptr,
                                              {llvm::ConstantInt::get(llvm::Type::getInt32Ty(ctx_), 0), widx});
        if (ins.opcode == CBPIR_OP_ARRAY_GET) {
            record_ssa({builder_.CreateAlignedLoad(arr_ty->getElementType(), ep, llvm::Align(1)),
                        ins.type_id, 0});
            return true;
        }
        PirVal nv{};
        if (targs.size() >= 3u && !eval_val(fctx, targs[2].payload, nv, err)) return false;
        if (nv.v) emit_store_val(fctx, nv.v, ep, 1u);
        if (ins.opcode == CBPIR_OP_ARRAY_WITH) {
            record_ssa({builder_.CreateAlignedLoad(arr_ty, slot.ptr, llvm::Align(slot.align)), ins.type_id, 0});
        } else {
            out = {};
        }
        return true;
    }
    case CBPIR_OP_SLICE_LIT: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        llvm::Type* sl_ty = types_.get_type(ins.type_id, err);
        const auto* st = types_.raw_type(ins.type_id);
        const uint32_t elem_tid = st ? st->first : CBPIR_NONE;
        const size_t count = targs.size() > 1u ? targs.size() - 1u : 0u;
        if (count == 0u) {
            record_ssa({llvm::Constant::getNullValue(sl_ty), ins.type_id, 0});
            return true;
        }
        PirTypeLayout el{};
        if (!types_.get_layout(elem_tid, el, err)) return false;
        llvm::Type* elem_ty = types_.get_type(elem_tid, err);
        llvm::Value* storage = nullptr;
        if (!emit_arena_alloc(fctx, llvm::ConstantPointerNull::get(types_.ptr_type()),
                              llvm::ConstantInt::get(llvm::Type::getInt64Ty(ctx_), std::max<uint64_t>(1u, count * el.size)),
                              el.align, storage)) return false;
        for (size_t i = 0; i < count; ++i) {
            PirVal ev{};
            if (!eval_val(fctx, targs[i + 1u].payload, ev, err)) return false;
            auto* gep = builder_.CreateInBoundsGEP(elem_ty, storage,
                                                   {llvm::ConstantInt::get(types_.word_type(), i)});
            builder_.CreateAlignedStore(ev.v, gep, llvm::Align(std::max<uint64_t>(1u, el.align)));
        }
        llvm::Value* res = llvm::Constant::getNullValue(sl_ty);
        res = builder_.CreateInsertValue(res, storage, {0u});
        res = builder_.CreateInsertValue(res, llvm::ConstantInt::get(types_.word_type(), count), {1u});
        record_ssa({res, ins.type_id, 0});
        return true;
    }
    case CBPIR_OP_SLICE_LEN: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        PirVal sv{};
        if (!targs.empty() && !eval_val(fctx, targs[0].payload, sv, err)) return false;
        PirVal res{};
        if (!emit_slice_len(fctx, sv, res, err)) return false;
        res.type_id = ins.type_id;
        record_ssa(res);
        return true;
    }
    case CBPIR_OP_SLICE_INDEX: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 2u) { err = "cbpir: SLICE_INDEX requires slice and index"; return false; }
        PirVal sv{}, idx{};
        if (!eval_val(fctx, targs[0].payload, sv, err)) return false;
        if (!eval_val(fctx, targs[1].payload, idx, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        PirVal len{};
        if (!emit_slice_len(fctx, sv, len, err)) return false;
        CheckedIndex checked{};
        if (!prepare_index_bounds(ctx_, builder_, types_, idx, len.v, checked, err)) return false;
        if ((ins.flags & CBPIR_FLAG_INBOUNDS) == 0u) {
            emit_trap_if(fctx, checked.oob, 2, "slice index out of bounds");
        }
        llvm::Value* widx = narrow_checked_index_to_word(builder_, checked.idx_cmp, types_.word_type());
        llvm::Value* base_ptr = nullptr;
        llvm::Type* elem_ty = types_.get_type(ins.type_id, err);
        if (types_.is_text(sv.type_id)) {
            elem_ty = llvm::Type::getInt8Ty(ctx_);
            const unsigned meta_idx = config_.is_wasm32 ? 5u : 3u;
            auto* tag = builder_.CreateExtractValue(sv.v, {meta_idx, 3u});
            auto* is_inline = builder_.CreateICmpULT(
                tag, llvm::ConstantInt::get(llvm::Type::getInt8Ty(ctx_), 64u));
            // Read SSO bytes from the already materialized value. The heap
            // load is kept on a separate path because the overlaid SSO pointer
            // fields are arbitrary byte data and must never be dereferenced.
            auto* sso_bb = llvm::BasicBlock::Create(ctx_, "str.idx.sso", fctx.fn);
            auto* heap_bb = llvm::BasicBlock::Create(ctx_, "str.idx.heap", fctx.fn);
            auto* join_bb = llvm::BasicBlock::Create(ctx_, "str.idx.join", fctx.fn);
            builder_.CreateCondBr(is_inline, sso_bb, heap_bb);
            builder_.SetInsertPoint(sso_bb);
            auto emit_sso_byte = [&](unsigned offset) -> llvm::Value* {
                llvm::Value* word = nullptr;
                unsigned shift = 0u;
                if (config_.is_wasm32) {
                    if (offset < 4u) {
                        word = builder_.CreatePtrToInt(builder_.CreateExtractValue(sv.v, {0u}),
                                                       llvm::Type::getInt32Ty(ctx_));
                        shift = offset;
                    } else if (offset < 8u) {
                        word = builder_.CreateExtractValue(sv.v, {1u});
                        shift = offset - 4u;
                    } else if (offset < 12u) {
                        word = builder_.CreatePtrToInt(builder_.CreateExtractValue(sv.v, {2u}),
                                                       llvm::Type::getInt32Ty(ctx_));
                        shift = offset - 8u;
                    } else if (offset < 16u) {
                        word = builder_.CreateExtractValue(sv.v, {3u});
                        shift = offset - 12u;
                    } else if (offset < 20u) {
                        word = builder_.CreateExtractValue(sv.v, {4u});
                        shift = offset - 16u;
                    } else {
                        return builder_.CreateExtractValue(sv.v, {5u, offset - 20u});
                    }
                } else if (offset < 8u) {
                    word = builder_.CreatePtrToInt(builder_.CreateExtractValue(sv.v, {0u}),
                                                   llvm::Type::getInt64Ty(ctx_));
                    shift = offset;
                } else if (offset < 16u) {
                    word = builder_.CreatePtrToInt(builder_.CreateExtractValue(sv.v, {1u}),
                                                   llvm::Type::getInt64Ty(ctx_));
                    shift = offset - 8u;
                } else if (offset < 20u) {
                    word = builder_.CreateExtractValue(sv.v, {2u});
                    shift = offset - 16u;
                } else {
                    return builder_.CreateExtractValue(sv.v, {3u, offset - 20u});
                }
                if (shift != 0u) {
                    word = builder_.CreateLShr(word, llvm::ConstantInt::get(word->getType(), shift * 8u));
                }
                return builder_.CreateTrunc(word, llvm::Type::getInt8Ty(ctx_));
            };
            llvm::Value* sso_byte = emit_sso_byte(0u);
            for (unsigned byte = 1u; byte < 23u; ++byte) {
                auto* matches = builder_.CreateICmpEQ(
                    widx, llvm::ConstantInt::get(widx->getType(), byte));
                sso_byte = builder_.CreateSelect(matches, emit_sso_byte(byte), sso_byte);
            }
            auto* sso_done = builder_.GetInsertBlock();
            builder_.CreateBr(join_bb);
            builder_.SetInsertPoint(heap_bb);
            auto* heap_ptr = builder_.CreateExtractValue(sv.v, {0u});
            auto* heap_byte = builder_.CreateAlignedLoad(
                elem_ty, builder_.CreateInBoundsGEP(elem_ty, heap_ptr, {widx}), llvm::Align(1));
            auto* heap_done = builder_.GetInsertBlock();
            builder_.CreateBr(join_bb);
            builder_.SetInsertPoint(join_bb);
            auto* byte_phi = builder_.CreatePHI(elem_ty, 2u);
            byte_phi->addIncoming(sso_byte, sso_done);
            byte_phi->addIncoming(heap_byte, heap_done);
            record_ssa({byte_phi, ins.type_id, 0});
            return true;
        } else {
            base_ptr = builder_.CreateExtractValue(sv.v, {0u});
            if (base_ptr->getType()->isIntegerTy()) {
                base_ptr = builder_.CreateIntToPtr(base_ptr, types_.ptr_type());
            }
        }
        auto* gep = builder_.CreateInBoundsGEP(elem_ty, base_ptr, {widx});
        record_ssa({builder_.CreateAlignedLoad(elem_ty, gep, llvm::Align(1)), ins.type_id, 0});
        return true;
    }
    case CBPIR_OP_SLICE_SUB:
    case CBPIR_OP_ARRAY_SUB:
    case CBPIR_OP_STRING_SUB: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 3u) { err = "cbpir: subrange op requires base, start, end"; return false; }
        llvm::Value* base_ptr = nullptr;
        llvm::Value* total_len = nullptr;
        llvm::Type* elem_ty = llvm::Type::getInt8Ty(ctx_);
        if (ins.opcode == CBPIR_OP_ARRAY_SUB) {
            PirPlace pl{};
            if (eval_place(fctx, targs[0].payload, pl, err)) { if (is_block_terminated()) { out = {}; return true; }
                llvm::Type* pty = types_.get_type(pl.type_id, err);
                if (!pty) return false;
                auto* aty = llvm::cast<llvm::ArrayType>(pty);
                base_ptr = pl.ptr;
                total_len = llvm::ConstantInt::get(llvm::Type::getInt64Ty(ctx_), aty->getNumElements());
                elem_ty = aty->getElementType();
            } else {
                err.clear();
                PirVal sv{};
                if (!eval_val(fctx, targs[0].payload, sv, err)) return false;
                PirPlace tmp = alloc_local(fctx, sv.type_id, err, "arr.sub");
                builder_.CreateAlignedStore(sv.v, tmp.ptr, llvm::Align(tmp.align));
                auto* aty = llvm::cast<llvm::ArrayType>(sv.v->getType());
                base_ptr = tmp.ptr;
                total_len = llvm::ConstantInt::get(llvm::Type::getInt64Ty(ctx_), aty->getNumElements());
                elem_ty = aty->getElementType();
            }
        } else {
            PirVal sv{};
            if (!eval_val(fctx, targs[0].payload, sv, err)) return false;
            if (types_.is_text(sv.type_id)) {
                PirPlace tmp = alloc_local(fctx, sv.type_id, err, "str.sub");
                builder_.CreateAlignedStore(sv.v, tmp.ptr, llvm::Align(tmp.align));
                auto* fn = get_runtime_fn("keel_str_value_address", types_.ptr_type(), {types_.ptr_type()});
                base_ptr = builder_.CreateCall(fn, {tmp.ptr});
                PirVal l{};
                if (!emit_slice_len(fctx, sv, l, err)) return false;
                total_len = l.v;
                elem_ty = llvm::Type::getInt8Ty(ctx_);
            } else {
                base_ptr = builder_.CreateExtractValue(sv.v, {0u});
                PirVal l{};
                if (!emit_slice_len(fctx, sv, l, err)) return false;
                total_len = l.v;
                const auto* st = types_.raw_type(sv.type_id);
                if (st && st->first != CBPIR_NONE) elem_ty = types_.get_type(st->first, err);
            }
        }
        PirVal start_v{}, end_v{};
        if (!eval_val(fctx, targs[1].payload, start_v, err)) return false;
        if (!eval_val(fctx, targs[2].payload, end_v, err)) return false;
        CheckedSubslice checked{};
        if (!prepare_subslice_bounds(ctx_, builder_, types_, start_v, end_v, total_len, checked, err)) {
            return false;
        }
        emit_trap_if(fctx, checked.oob, 2, "slice range out of bounds");
        llvm::Value* start_w = narrow_checked_index_to_word(builder_, checked.start_cmp, types_.word_type());
        llvm::Value* end_w = narrow_checked_index_to_word(builder_, checked.end_cmp, types_.word_type());
        llvm::Value* count = builder_.CreateSub(end_w, start_w, "", true, false);
        auto* ptr = builder_.CreateGEP(elem_ty, base_ptr, {start_w});
        if (ins.opcode == CBPIR_OP_STRING_SUB) {
            PirPlace out_slot = alloc_local(fctx, ins.type_id, err, "str.sub.out");
            auto* fn = get_runtime_fn("keel_str_value_copy", llvm::Type::getVoidTy(ctx_),
                                      {types_.ptr_type(), types_.ptr_type(), types_.word_type(), llvm::Type::getInt32Ty(ctx_)});
            builder_.CreateCall(fn, {out_slot.ptr, ptr, count,
                                     llvm::ConstantInt::get(llvm::Type::getInt32Ty(ctx_), 0)});
            record_ssa({builder_.CreateAlignedLoad(types_.text_type(), out_slot.ptr, llvm::Align(out_slot.align)),
                        ins.type_id, 0});
            return true;
        }
        llvm::Type* out_ty = types_.get_type(ins.type_id, err);
        llvm::Value* res = llvm::Constant::getNullValue(out_ty);
        res = builder_.CreateInsertValue(res, ptr, {0u});
        res = builder_.CreateInsertValue(res, count, {1u});
        record_ssa({res, ins.type_id, 0});
        return true;
    }
    case CBPIR_OP_NEW: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        const bool has_mgr = (ins.flags & CBPIR_IF_AUX_A) != 0u;
        llvm::Value* mgr_ptr = llvm::ConstantPointerNull::get(types_.ptr_type());
        size_t val_idx = 0u;
        if (has_mgr && targs.size() >= 2u) {
            PirVal mv{};
            if (!eval_val(fctx, targs[0].payload, mv, err)) return false;
            mgr_ptr = mv.v->getType()->isPointerTy()
                ? mv.v : builder_.CreateIntToPtr(mv.v, types_.ptr_type());
            val_idx = 1u;
        }
        PirVal val{};
        if (val_idx < targs.size() && !eval_val(fctx, targs[val_idx].payload, val, err)) return false;
        PirTypeLayout vl{};
        if (!types_.get_layout(val.type_id, vl, err)) return false;
        llvm::Value* ptr = nullptr;
        if (!emit_arena_alloc(fctx, mgr_ptr,
                              llvm::ConstantInt::get(llvm::Type::getInt64Ty(ctx_), std::max<uint64_t>(1u, vl.size)),
                              vl.align, ptr)) return false;
        if (val.v) emit_store_val(fctx, val.v, ptr, std::max<uint64_t>(1u, vl.align));
        record_ssa({ptr, ins.type_id, 0});
        return true;
    }
    case CBPIR_OP_TYPED_ALLOC: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 2u) { err = "cbpir: TYPED_ALLOC requires type and count"; return false; }
        uint32_t elem_tid = (targs[0].tag == CBPIR_XTAG_TYPE) ? targs[0].payload : CBPIR_NONE;
        PirTypeLayout el{};
        if (!types_.get_layout(elem_tid, el, err)) return false;
        PirVal count{};
        if (!eval_val(fctx, targs[1].payload, count, err)) return false;
        uint64_t width = std::max<uint64_t>(1u, el.size);
        auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
        if (!count.v || !count.v->getType()->isIntegerTy()) {
            err = "cbpir: TYPED_ALLOC requires an integer count";
            return false;
        }
        const unsigned count_bits = count.v->getType()->getIntegerBitWidth();
        const unsigned cmp_bits = std::max<unsigned>(64u, count_bits);
        llvm::Type* cmp_ty = llvm::Type::getIntNTy(ctx_, cmp_bits);
        const bool is_unsigned = types_.is_unsigned(count.type_id);
        llvm::Value* count_cmp = extend_index_to_width(builder_, count.v, is_unsigned, cmp_ty);
        const uint64_t max_count = static_cast<uint64_t>(INT64_MAX) / width;
        llvm::Value* max_count_val = llvm::ConstantInt::get(
            ctx_, llvm::APInt(cmp_bits, max_count, false));
        llvm::Value* out_of_range = builder_.CreateICmpUGT(count_cmp, max_count_val);
        if (!is_unsigned) {
            llvm::Value* is_neg = builder_.CreateICmpSLT(count_cmp, llvm::ConstantInt::get(cmp_ty, 0));
            out_of_range = builder_.CreateOr(is_neg, out_of_range);
        }
        emit_trap_if(fctx, out_of_range, 2, "typed allocation size out of range");
        llvm::Value* n = (cmp_bits > 64u) ? builder_.CreateTrunc(count_cmp, i64_ty) : count_cmp;
        auto* size = builder_.CreateMul(n, llvm::ConstantInt::get(i64_ty, width), "", true, true);
        llvm::Value* ptr = nullptr;
        if (!emit_arena_alloc(fctx, llvm::ConstantPointerNull::get(types_.ptr_type()), size, el.align, ptr)) {
            return false;
        }
        record_ssa({builder_.CreatePtrToInt(ptr, i64_ty), ins.type_id, 0});
        return true;
    }
    default:
        handled = false;
        return true;
    }
}
} // namespace kova::pir
