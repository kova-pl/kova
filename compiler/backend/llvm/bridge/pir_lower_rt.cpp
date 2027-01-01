#include "pir_lower_internal.h"

#include <llvm/IR/Attributes.h>
#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/GlobalVariable.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/InlineAsm.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/Intrinsics.h>
#include <llvm/IR/MDBuilder.h>
#include <llvm/IR/Metadata.h>
#include <llvm/Support/ModRef.h>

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

constexpr uint32_t kMaxFpFmtPrecision = 18u;

bool parse_fp_format_precision(std::string_view spec, uint32_t& out_precision) noexcept {
    // Follows compiler/fmt.kova:fmt_valid_format_spec: '.' + ASCII digits in 0..18 + 'f'.
    if (spec.size() < 3u || spec.front() != '.' || spec.back() != 'f') return false;
    uint32_t precision = 0u;
    for (size_t i = 1u; i + 1u < spec.size(); ++i) {
        const unsigned char c = static_cast<unsigned char>(spec[i]);
        if (c < '0' || c > '9') return false;
        const uint32_t digit = static_cast<uint32_t>(c - '0');
        if (precision > (kMaxFpFmtPrecision - digit) / 10u) return false;
        precision = precision * 10u + digit;
    }
    out_precision = precision;
    return true;
}

inline uint64_t c_abi_byval_align(bool is_sysv, uint64_t layout_align) noexcept {
    return is_sysv ? std::max<uint64_t>(8u, layout_align) : std::max<uint64_t>(1u, layout_align);
}

static llvm::Attribute::AttrKind cabi_ext_attr(uint8_t ext) noexcept {
    if (ext == KOVA_CABI_EXT_ZEXT) return llvm::Attribute::ZExt;
    if (ext == KOVA_CABI_EXT_SEXT) return llvm::Attribute::SExt;
    return llvm::Attribute::None;
}

template <typename Target>
bool apply_c_abi_target_attrs(Target* target, bool is_call_site, bool is_sysv,
                              llvm::LLVMContext& ctx, PirTypeCache& types,
                              bool ret_is_void, uint64_t sret_align,
                              const CAbiArgV1& ret_abi, const CAbiArgV1* param_abis,
                              uint32_t param_count, std::string& err) {
    if (const auto rext = cabi_ext_attr(ret_abi.extend); rext != llvm::Attribute::None && !ret_is_void)
        target->addRetAttr(rext);
    unsigned idx = 0u;
    if (ret_abi.mode == KOVA_CABI_PASS_SRET) {
        llvm::Type* sty = types.get_type(ret_abi.orig_type_id, err);
        if (!sty) return false;
        if (0u < target->arg_size()) {
            target->addParamAttr(0, llvm::Attribute::NoAlias);
            if (is_call_site) {
                target->addParamAttr(0, llvm::Attribute::NonNull);
                target->addParamAttr(0, llvm::Attribute::NoUndef);
            }
            target->addParamAttr(0, llvm::Attribute::getWithStructRetType(ctx, sty));
            if (sret_align > 1u)
                target->addParamAttr(0, llvm::Attribute::getWithAlignment(ctx, llvm::Align(sret_align)));
        }
        idx = 1u;
    }
    for (uint32_t i = 0; i < param_count; ++i) {
        const auto& pa = param_abis[i];
        if (pa.mode == KOVA_CABI_PASS_BYVAL) {
            llvm::Type* bty = types.get_type(pa.orig_type_id, err);
            if (!bty) return false;
            if (idx < target->arg_size()) {
                const uint64_t al = c_abi_byval_align(is_sysv, pa.layout_align);
                target->addParamAttr(idx, llvm::Attribute::getWithByValType(ctx, bty));
                target->addParamAttr(idx, llvm::Attribute::getWithAlignment(ctx, llvm::Align(al)));
            }
            idx += 1u;
        } else if (pa.mode == KOVA_CABI_PASS_CALLER_COPY) {
            idx += 1u;
        } else {
            const auto pext = cabi_ext_attr(pa.extend);
            if (pa.piece_count == 1u && pext != llvm::Attribute::None && idx < target->arg_size())
                target->addParamAttr(idx, pext);
            idx += pa.piece_count;
        }
    }
    return true;
}

} // namespace

void PirLowerer::apply_runtime_fn_attrs(llvm::Function* fn, llvm::StringRef name) {
    if (!fn) return;
    const bool has_sret =
        fn->arg_size() > 0 && fn->hasParamAttribute(0, llvm::Attribute::StructRet);
    bool known_runtime = false;

    if (cbpir_is_canonical_trap_name(std::string_view(name.data(), name.size()))) {
        known_runtime = true;
        fn->addFnAttr(llvm::Attribute::Cold); fn->addFnAttr(llvm::Attribute::NoReturn); fn->addFnAttr(llvm::Attribute::NoUnwind);
    } else if (name == "keel_obs_record_err_origin" || name == "keel_obs_record_err_propagation") {
        known_runtime = true;
        fn->addFnAttr(llvm::Attribute::Cold); fn->addFnAttr(llvm::Attribute::NoUnwind); fn->addFnAttr(llvm::Attribute::WillReturn);
    } else if (!has_sret &&
               (name == "keel_evidence_compiler_get" || name == "keel_evidence_manager_get" || name == "keel_scope_get" ||
                name == "keel_str_len" || name == "keel_str_byte_len" || name == "keel_str_value_byte_len" ||
                name == "keel_str_value_eq" || name == "keel_str_eq" || name == "keel_str_eq_cstr" ||
                name == "keel_str_value_cmp" || name == "keel_str_cmp" || name == "keel_str_value_hash" ||
                name == "keel_str_hash" || name == "keel_str_value_has_nul" || name == "keel_str_value_is_terminated" ||
                name == "keel_str_byte_at" || name == "keel_str_byte_at_known" || name == "keel_str_data" ||
                name == "keel_str_is_island" || name == "keel_gbytes_len" || name == "keel_gbytes_data" ||
                name == "keel_buf_byte_len" || name == "keel_buf_as_str" || name == "keel_buf_data_address" ||
                name == "keel_buf_capacity" || name == "strlen")) {
        known_runtime = true;
        fn->addFnAttr(llvm::Attribute::NoUnwind); fn->addFnAttr(llvm::Attribute::WillReturn);
        fn->addFnAttr(llvm::Attribute::NoFree);
        fn->setMemoryEffects(llvm::MemoryEffects::readOnly());
    } else if (name == "keel_arena_alloc" || name == "malloc" || name.starts_with("keel_alloc_")) {
        known_runtime = true;
        fn->addFnAttr(llvm::Attribute::NoUnwind);
        if (name == "malloc") fn->addFnAttr(llvm::Attribute::WillReturn);
        if (fn->getReturnType()->isPointerTy()) fn->addRetAttr(llvm::Attribute::NoAlias);
    } else if (name == "free" || name == "keel_mem_push" || name == "keel_mem_pop" ||
               name == "keel_evidence_ctx_push" || name == "keel_evidence_ctx_pop" || name == "keel_buf_free" ||
               name == "keel_buf_reset" || name == "keel_cancel_shield_enter" || name == "keel_cancel_shield_leave" ||
               name == "keel_bench_profile_enter" || name == "keel_bench_profile_leave" || name == "keel_rt_set_args" ||
               name == "keel_tls_register" || name == "keel_str_value_cstr" ||
               name == "kova_rt_ffi_trap_enter" || name == "kova_rt_ffi_trap_exit") {
        known_runtime = true;
        fn->addFnAttr(llvm::Attribute::NoUnwind); fn->addFnAttr(llvm::Attribute::WillReturn);
    } else if (name.starts_with("keel_") || name == "snprintf" || name == "_snprintf") {
        known_runtime = true; fn->addFnAttr(llvm::Attribute::NoUnwind);
    }

    if (known_runtime && !fn->isVarArg()) {
        for (unsigned i = 0; i < fn->arg_size(); ++i) {
            llvm::Type* pty = fn->getArg(i)->getType();
            if (pty->isIntegerTy() || pty->isFloatingPointTy()) fn->addParamAttr(i, llvm::Attribute::NoUndef);
        }
        llvm::Type* rty = fn->getReturnType();
        if (!fn->doesNotReturn() && (rty->isIntegerTy() || rty->isFloatingPointTy())) fn->addRetAttr(llvm::Attribute::NoUndef);
    }
}

llvm::Function* PirLowerer::get_runtime_fn(llvm::StringRef name, llvm::Type* ret_ty,
                                           llvm::ArrayRef<llvm::Type*> param_tys,
                                           bool is_vararg) {
    if (auto* existing = mod_.getFunction(name)) return existing;
    auto* ft = llvm::FunctionType::get(ret_ty, param_tys, is_vararg);
    auto* fn = llvm::Function::Create(ft, llvm::GlobalValue::ExternalLinkage, name, mod_);
    apply_runtime_fn_attrs(fn, name);
    return fn;
}

llvm::CallInst* PirLowerer::create_coerced_call(llvm::Function* fn, llvm::ArrayRef<llvm::Value*> args) {
    llvm::FunctionType* ft = fn->getFunctionType();
    llvm::SmallVector<llvm::Value*, 8> coerced;
    coerced.reserve(args.size());
    for (size_t i = 0; i < args.size(); ++i) {
        llvm::Value* a = args[i];
        if (i < ft->getNumParams()) {
            llvm::Type* dst = ft->getParamType(static_cast<unsigned>(i));
            if (a->getType() != dst) {
                if (a->getType()->isPointerTy() && dst->isIntegerTy()) {
                    a = builder_.CreatePtrToInt(a, dst);
                } else if (a->getType()->isIntegerTy() && dst->isPointerTy()) {
                    a = builder_.CreateIntToPtr(a, dst);
                } else if (a->getType()->isIntegerTy() && dst->isIntegerTy()) {
                    a = builder_.CreateZExtOrTrunc(a, dst);
                }
            }
        }
        coerced.push_back(a);
    }
    return builder_.CreateCall(ft, fn, coerced);
}

llvm::GlobalVariable* PirLowerer::get_c_string_global(std::string_view bytes) {
    std::string key(bytes);
    auto it = cstr_literals_.find(key);
    if (it != cstr_literals_.end()) return it->second;
    auto* data = llvm::ConstantDataArray::getString(ctx_, key, /*AddNull=*/true);
    std::string name = ".pir.str." + std::to_string(cstr_literals_.size());
    auto* gv = new llvm::GlobalVariable(mod_, data->getType(), /*isConstant=*/true,
                                        llvm::GlobalValue::PrivateLinkage, data, name);
    gv->setUnnamedAddr(llvm::GlobalValue::UnnamedAddr::Global);
    gv->setAlignment(llvm::Align(1));
    cstr_literals_[std::move(key)] = gv;
    return gv;
}

llvm::Constant* PirLowerer::make_kova_text_constant(std::string_view raw_bytes) {
    if (raw_bytes.empty()) return llvm::ConstantAggregateZero::get(types_.text_type());
    auto* gv = get_c_string_global(raw_bytes);
    auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
    auto* null_ptr = llvm::ConstantPointerNull::get(types_.ptr_type());
    auto* tag_arr = llvm::ConstantDataArray::get(ctx_, llvm::ArrayRef<uint8_t>{0u, 0u, 0u, 0x40u});
    auto* zero_align = llvm::ConstantAggregateZero::get(llvm::ArrayType::get(i64_ty, 0));
    auto* len_c = llvm::ConstantInt::get(i32_ty, static_cast<uint32_t>(raw_bytes.size()));
    if (config_.is_wasm32) {
        auto* zero32 = llvm::ConstantInt::get(i32_ty, 0);
        return llvm::ConstantStruct::get(types_.text_type(), {gv, zero32, null_ptr, zero32, len_c, tag_arr, zero_align});
    }
    return llvm::ConstantStruct::get(types_.text_type(), {gv, null_ptr, len_c, tag_arr, zero_align});
}

bool PirLowerer::emit_string_as_cstr(FnCtx& fctx, const PirVal& str_val, llvm::Value*& out_ptr, std::string& err) {
    PirPlace slot = alloc_local(fctx, str_val.type_id, err, "str.tmp");
    if (!slot.ptr) return false;
    builder_.CreateAlignedStore(str_val.v, slot.ptr, llvm::Align(slot.align));
    auto* scratch = create_entry_alloca(fctx, llvm::ArrayType::get(llvm::Type::getInt8Ty(ctx_), 24), 8, "cstr.buf");
    auto* fn = get_runtime_fn("keel_str_value_cstr", types_.ptr_type(), {types_.ptr_type(), types_.ptr_type()});
    out_ptr = builder_.CreateCall(fn, {slot.ptr, scratch});
    return true;
}

bool PirLowerer::emit_string_address(FnCtx& fctx, const PirVal& str_val, llvm::Value*& out_ptr, std::string& err) {
    PirPlace slot = alloc_local(fctx, str_val.type_id, err, "str.addr.tmp");
    if (!slot.ptr) return false;
    builder_.CreateAlignedStore(str_val.v, slot.ptr, llvm::Align(slot.align));
    auto* fn = get_runtime_fn("keel_str_value_address", types_.ptr_type(), {types_.ptr_type()});
    out_ptr = builder_.CreateCall(fn, {slot.ptr});
    return true;
}

bool PirLowerer::emit_string_view(FnCtx& fctx, const PirVal& str_val, llvm::Value*& out_ptr, std::string& err, llvm::Value* place_ptr) {
    llvm::Value* inline_ptr = place_ptr;
    if (!inline_ptr) {
        PirPlace slot = alloc_local(fctx, str_val.type_id, err, "str.view.tmp");
        if (!slot.ptr) return false;
        builder_.CreateAlignedStore(str_val.v, slot.ptr, llvm::Align(slot.align));
        inline_ptr = slot.ptr;
    }
    const unsigned meta_idx = config_.is_wasm32 ? 5u : 3u;
    auto* tag = builder_.CreateExtractValue(str_val.v, {meta_idx, 3u});
    auto* is_inline = builder_.CreateICmpULT(tag, llvm::ConstantInt::get(llvm::Type::getInt8Ty(ctx_), 64u));
    out_ptr = builder_.CreateSelect(is_inline, inline_ptr, builder_.CreateExtractValue(str_val.v, {0u}));
    return true;
}

bool PirLowerer::emit_from_cstr(FnCtx& fctx, llvm::Value* cstr_ptr, uint32_t str_tid, PirVal& out, std::string& err) {
    PirPlace slot = alloc_local(fctx, str_tid, err, "cstr.out");
    if (!slot.ptr) return false;
    auto* fn = get_runtime_fn("keel_str_value_borrow_cstr", llvm::Type::getVoidTy(ctx_), {types_.ptr_type(), types_.ptr_type()});
    builder_.CreateCall(fn, {slot.ptr, cstr_ptr});
    out = {builder_.CreateAlignedLoad(types_.text_type(), slot.ptr, llvm::Align(slot.align)), str_tid, 0};
    return true;
}

static bool is_pow2_u32(uint32_t v) noexcept { return v > 0u && (v & (v - 1u)) == 0u; }

static bool validate_c_abi_piece_shape(uint32_t family, const CAbiPieceV1& pc, const CAbiArgV1& arg,
                                       const CbpirView* view, std::string& err) {
    if (pc.kind > KOVA_CABI_PIECE_ORIG_TY) {
        err = "c_abi_plan: invalid piece kind";
        return false;
    }
    const bool is_hfa = (pc.kind == KOVA_CABI_PIECE_HFA_F32 || pc.kind == KOVA_CABI_PIECE_HFA_F64);
    if (!is_hfa && pc.count != 1u) {
        err = "c_abi_plan: invalid piece width/count/type";
        return false;
    }
    bool ok_w = true;
    switch (pc.kind) {
    case KOVA_CABI_PIECE_INT:     ok_w = (pc.width >= 1u && pc.width <= 16u); break;
    case KOVA_CABI_PIECE_F32:     ok_w = (pc.width == 4u); break;
    case KOVA_CABI_PIECE_F64:
    case KOVA_CABI_PIECE_V2F32:   ok_w = (pc.width == 8u); break;
    case KOVA_CABI_PIECE_PTR:     ok_w = (pc.width == 4u || pc.width == 8u); break;
    case KOVA_CABI_PIECE_HFA_F32: ok_w = (pc.count >= 1u && pc.count <= 4u && pc.width == uint16_t(pc.count) * 4u); break;
    case KOVA_CABI_PIECE_HFA_F64: ok_w = (pc.count >= 1u && pc.count <= 4u && pc.width == uint16_t(pc.count) * 8u); break;
    case KOVA_CABI_PIECE_I64X2:   ok_w = (pc.width == 16u); break;
    case KOVA_CABI_PIECE_ORIG_TY:
        ok_w = (pc.width >= 1u) && (!view || pc.type_id < view->type_count);
        break;
    default: ok_w = false; break;
    }
    if (!ok_w) {
        err = "c_abi_plan: invalid piece width/count/type";
        return false;
    }
    // AAPCS64 widens non-HFA aggregate parameter slots to 8 bytes (<=8) or 16 bytes (9..16);
    // the bridge always allocates and zero-initializes max(layout_size, alloc_size, piece_end).
    const bool aapcs64_padded =
        family == KOVA_CABI_FAM_AAPCS64 && arg.piece_count == 1u && pc.offset == 0u &&
        ((pc.kind == KOVA_CABI_PIECE_INT && arg.layout_size >= 1u &&
          ((pc.width == 8u && arg.layout_size <= 8u) ||
           (pc.width == 16u && arg.layout_size > 8u && arg.layout_size <= 16u))) ||
         (pc.kind == KOVA_CABI_PIECE_I64X2 && arg.layout_size > 8u && arg.layout_size <= 16u));
    if (!aapcs64_padded && uint64_t(pc.offset) + pc.width > arg.layout_size) {
        err = "c_abi_plan: piece exceeds arg layout_size";
        return false;
    }
    return true;
}

bool validate_c_abi_plan(const CAbiPlanV1* plan, const CbpirView* view, std::string& err) {
    if (!plan || plan->version != 1u || plan->family > KOVA_CABI_FAM_WASM) {
        err = "c_abi_plan: bad version or family";
        return false;
    }
    if ((plan->sig_count && !plan->sigs) || (plan->arg_count && !plan->args) ||
        (plan->piece_count && !plan->pieces)) {
        err = "c_abi_plan: null table pointer";
        return false;
    }
    for (uint32_t i = 0; i < plan->arg_count; ++i) {
        const auto& a = plan->args[i];
        if (a.mode > KOVA_CABI_PASS_BYVAL || a.extend > KOVA_CABI_EXT_SEXT ||
            !is_pow2_u32(a.layout_align) ||
            uint64_t(a.piece_start) + a.piece_count > plan->piece_count) {
            err = "c_abi_plan: arg entry out of bounds";
            return false;
        }
        for (uint32_t k = 0; k < a.piece_count; ++k) {
            if (!validate_c_abi_piece_shape(plan->family, plan->pieces[a.piece_start + k], a, view, err))
                return false;
        }
    }
    for (uint32_t i = 0; i < plan->sig_count; ++i) {
        const auto& s = plan->sigs[i];
        if (uint64_t(s.arg_start) + 1u + s.param_count > plan->arg_count) {
            err = "c_abi_plan: arg range out of bounds";
            return false;
        }
        if (!view) continue;
        if (s.is_fnptr == 0u) {
            if (s.key_id >= view->func_count) {
                err = "c_abi_plan: func key_id out of bounds";
                return false;
            }
            const auto& fd = view->funcs[s.key_id];
            if (s.param_count != fd.params_len ||
                uint64_t(fd.params_start) + fd.params_len > view->field_count ||
                plan->args[s.arg_start].orig_type_id != fd.ret_type) {
                err = "c_abi_plan: function signature mismatch";
                return false;
            }
            for (uint32_t pi = 0; pi < s.param_count; ++pi) {
                if (plan->args[s.arg_start + 1u + pi].orig_type_id != view->fields[fd.params_start + pi].type_id) {
                    err = "c_abi_plan: function param type mismatch";
                    return false;
                }
            }
        } else {
            if (s.key_id >= view->type_count || view->types[s.key_id].kind != CBPIR_TY_FNPTR) {
                err = "c_abi_plan: fnptr key_id out of bounds";
                return false;
            }
            const auto& ft = view->types[s.key_id];
            if (s.param_count != ft.extra_len ||
                uint64_t(ft.extra_start) + ft.extra_len > view->extra_u32_count ||
                (ft.first != CBPIR_NONE && plan->args[s.arg_start].orig_type_id != ft.first)) {
                err = "c_abi_plan: fnptr signature mismatch";
                return false;
            }
            for (uint32_t pi = 0; pi < s.param_count; ++pi) {
                if (plan->args[s.arg_start + 1u + pi].orig_type_id != view->extra_u32[ft.extra_start + pi]) {
                    err = "c_abi_plan: fnptr param type mismatch";
                    return false;
                }
            }
        }
    }
    return true;
}

static bool transparent_field(PirTypeCache& types, uint32_t tid, uint32_t& inner,
                              llvm::SmallVectorImpl<unsigned>* path, std::string& err) {
    const auto* info = types.get_struct_fields(tid, err);
    if (!info) return false;
    for (const auto& field : info->fields) {
        if (field.omitted_zst) continue;
        inner = field.type_id;
        if (path) path->push_back(field.phys_index);
        return true;
    }
    err = "cbpir: transparent struct has no non-zero-sized field";
    return false;
}

bool PirLowerer::unwrap_transparent_type(uint32_t& tid, llvm::SmallVectorImpl<unsigned>& path, std::string& err) {
    while (const auto* t = types_.raw_type(tid)) {
        if (t->kind != CBPIR_TY_STRUCT || !(t->flags & CBPIR_TYF_TRANSPARENT)) break;
        if (!transparent_field(types_, tid, tid, &path, err)) return false;
    }
    return true;
}

llvm::Type* PirLowerer::c_abi_piece_llvm_type(const CAbiArgV1& arg, const CAbiPieceV1& pc,
                                              bool is_ret, std::string& err) {
    const uint32_t p_tid = pc.type_id != CBPIR_NONE ? pc.type_id : arg.orig_type_id;
    switch (pc.kind) {
    case KOVA_CABI_PIECE_INT:     return llvm::Type::getIntNTy(ctx_, static_cast<unsigned>(pc.width) * 8u);
    case KOVA_CABI_PIECE_F32:     return llvm::Type::getFloatTy(ctx_);
    case KOVA_CABI_PIECE_F64:     return llvm::Type::getDoubleTy(ctx_);
    case KOVA_CABI_PIECE_V2F32:   return llvm::FixedVectorType::get(llvm::Type::getFloatTy(ctx_), 2);
    case KOVA_CABI_PIECE_PTR:     return types_.ptr_type();
    case KOVA_CABI_PIECE_HFA_F32:
        return is_ret ? types_.get_type(p_tid, err)
                      : static_cast<llvm::Type*>(llvm::ArrayType::get(llvm::Type::getFloatTy(ctx_), pc.count));
    case KOVA_CABI_PIECE_HFA_F64:
        return is_ret ? types_.get_type(p_tid, err)
                      : static_cast<llvm::Type*>(llvm::ArrayType::get(llvm::Type::getDoubleTy(ctx_), pc.count));
    case KOVA_CABI_PIECE_I64X2:   return llvm::ArrayType::get(llvm::Type::getInt64Ty(ctx_), 2);
    case KOVA_CABI_PIECE_ORIG_TY: return types_.get_type(p_tid, err);
    default:
        err = "c_abi_plan: unknown piece kind";
        return nullptr;
    }
}

bool PirLowerer::c_abi_buf_size(const CAbiArgV1& arg, llvm::Type* orig_ty,
                                uint64_t& out_sz, std::string& err) {
    uint64_t sz = std::max<uint64_t>(
        arg.layout_size, mod_.getDataLayout().getTypeAllocSize(orig_ty).getFixedValue());
    for (uint32_t k = 0; k < arg.piece_count; ++k) {
        const auto* pc = cabi_piece(arg, k);
        uint64_t pbytes = pc->width;
        if (pc->kind == KOVA_CABI_PIECE_ORIG_TY) {
            llvm::Type* pty = c_abi_piece_llvm_type(arg, *pc, false, err);
            if (!pty || !pty->isSized()) return false;
            const auto ts = mod_.getDataLayout().getTypeAllocSize(pty);
            if (ts.isScalable()) return false;
            pbytes = std::max<uint64_t>(pbytes, ts.getFixedValue());
        }
        sz = std::max<uint64_t>(sz, uint64_t(pc->offset) + pbytes);
    }
    out_sz = sz;
    return true;
}

bool PirLowerer::c_abi_pack_arg(FnCtx& fctx, const CAbiArgV1& pa, llvm::Value* val,
                                llvm::SmallVectorImpl<llvm::Value*>& call_args, std::string& err, bool is_ret) {
    uint64_t buf_sz = 0;
    if (!c_abi_buf_size(pa, val->getType(), buf_sz, err)) return false;
    auto* i8_ty = llvm::Type::getInt8Ty(ctx_);
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
    auto* buf_ty = llvm::ArrayType::get(i8_ty, buf_sz);
    uint64_t al = std::max<uint64_t>(8u, pa.layout_align);
    llvm::Value* slot = create_entry_alloca(fctx, buf_ty, al, "cabi.pack");
    builder_.CreateAlignedStore(llvm::ConstantAggregateZero::get(buf_ty), slot, llvm::Align(al));
    builder_.CreateAlignedStore(val, slot, llvm::Align(std::max<uint32_t>(1u, pa.layout_align)));
    for (uint32_t k = 0; k < pa.piece_count; ++k) {
        const auto* pc = cabi_piece(pa, k);
        llvm::Type* pty = c_abi_piece_llvm_type(pa, *pc, is_ret, err);
        if (!pty) return false;
        llvm::Value* p = pc->offset == 0u ? slot
            : builder_.CreateInBoundsGEP(i8_ty, slot, llvm::ConstantInt::get(i64_ty, pc->offset));
        call_args.push_back(builder_.CreateAlignedLoad(pty, p, llvm::Align(1)));
    }
    return true;
}

bool PirLowerer::c_abi_unpack_ret(FnCtx& fctx, const CAbiArgV1& ret_abi, llvm::CallInst* call,
                                  llvm::Type* orig_ret_ty, llvm::Value*& out_val, std::string& err) {
    uint64_t buf_sz = 0;
    if (!c_abi_buf_size(ret_abi, orig_ret_ty, buf_sz, err)) return false;
    auto* i8_ty = llvm::Type::getInt8Ty(ctx_);
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
    uint64_t al = std::max<uint64_t>(8u, ret_abi.layout_align);
    llvm::Value* slot = create_entry_alloca(fctx, llvm::ArrayType::get(i8_ty, buf_sz), al, "cabi.ret");
    for (uint32_t k = 0; k < ret_abi.piece_count; ++k) {
        const auto* pc = cabi_piece(ret_abi, k);
        llvm::Value* pv = ret_abi.piece_count == 1u
            ? static_cast<llvm::Value*>(call) : builder_.CreateExtractValue(call, {k});
        llvm::Value* p = pc->offset == 0u ? slot
            : builder_.CreateInBoundsGEP(i8_ty, slot, llvm::ConstantInt::get(i64_ty, pc->offset));
        builder_.CreateAlignedStore(pv, p, llvm::Align(1));
    }
    out_val = builder_.CreateAlignedLoad(orig_ret_ty, slot, llvm::Align(std::max<uint32_t>(1u, ret_abi.layout_align)));
    return true;
}

bool PirLowerer::validate_c_abi_plan_types(std::string& err) {
    if (!config_.c_abi_plan) return true;
    const auto& dl = mod_.getDataLayout();
    for (uint32_t i = 0; i < config_.c_abi_plan->arg_count; ++i) {
        const auto& a = config_.c_abi_plan->args[i];
        for (uint32_t k = 0; k < a.piece_count; ++k) {
            const auto& pc = config_.c_abi_plan->pieces[a.piece_start + k];
            if (pc.kind != KOVA_CABI_PIECE_ORIG_TY) continue;
            llvm::Type* pty = c_abi_piece_llvm_type(a, pc, false, err);
            if (!pty || !pty->isSized()) {
                err = "c_abi_plan: invalid ORIG_TY piece type";
                return false;
            }
            const auto ts = dl.getTypeAllocSize(pty);
            if (ts.isScalable() || ts.getFixedValue() == 0u ||
                uint64_t(pc.offset) + ts.getFixedValue() > a.layout_size) {
                err = "c_abi_plan: ORIG_TY piece alloc size exceeds arg layout_size";
                return false;
            }
        }
    }
    return true;
}

bool PirLowerer::build_c_abi_fn_type(uint32_t key_id, bool is_fnptr, llvm::FunctionType*& out_ft,
                                     CAbiArgRange& out_sig, std::string& err) {
    const CAbiPlanV1* plan = config_.c_abi_plan;
    if (!plan) {
        err = "c_abi_plan: missing required Kova CAbiPlanV1";
        return false;
    }
    const CAbiSigV1* found = nullptr;
    const uint8_t want_fp = is_fnptr ? 1u : 0u;
    for (uint32_t i = 0; i < plan->sig_count; ++i) {
        if (plan->sigs[i].is_fnptr == want_fp && plan->sigs[i].key_id == key_id) {
            found = &plan->sigs[i];
            break;
        }
    }
    if (!found) {
        err = "c_abi_plan: signature missing for key_id=" + std::to_string(key_id);
        return false;
    }
    out_sig = {&plan->args[found->arg_start], &plan->args[found->arg_start + 1u], found->param_count};
    llvm::Type* ret_ty = llvm::Type::getVoidTy(ctx_);
    if (out_sig.ret->mode != KOVA_CABI_PASS_SRET && out_sig.ret->piece_count > 0u) {
        if (out_sig.ret->piece_count == 1u) {
            ret_ty = c_abi_piece_llvm_type(*out_sig.ret, *cabi_piece(*out_sig.ret, 0), true, err);
            if (!ret_ty) return false;
        } else {
            llvm::SmallVector<llvm::Type*, 4> elems;
            for (uint32_t k = 0; k < out_sig.ret->piece_count; ++k) {
                llvm::Type* pt = c_abi_piece_llvm_type(*out_sig.ret, *cabi_piece(*out_sig.ret, k), true, err);
                if (!pt) return false;
                elems.push_back(pt);
            }
            ret_ty = llvm::StructType::get(ctx_, elems, false);
        }
    }
    llvm::SmallVector<llvm::Type*, 12> param_tys;
    if (out_sig.ret->mode == KOVA_CABI_PASS_SRET) param_tys.push_back(types_.ptr_type());
    for (uint32_t pi = 0; pi < out_sig.param_count; ++pi) {
        const auto& pa = out_sig.params[pi];
        if (pa.mode != KOVA_CABI_PASS_DIRECT) {
            param_tys.push_back(types_.ptr_type());
        } else {
            for (uint32_t k = 0; k < pa.piece_count; ++k) {
                llvm::Type* pt = c_abi_piece_llvm_type(pa, *cabi_piece(pa, k), false, err);
                if (!pt) return false;
                param_tys.push_back(pt);
            }
        }
    }
    out_ft = llvm::FunctionType::get(ret_ty, param_tys, false);
    return true;
}

void PirLowerer::apply_c_abi_fn_attrs(llvm::Function* fn, const CAbiArgRange& sig) {
    std::string tmp_err;
    (void)apply_c_abi_target_attrs(fn, false, cabi_is_sysv(), ctx_, types_,
                                   fn->getReturnType()->isVoidTy(), sig.ret->layout_align,
                                   *sig.ret, sig.params, sig.param_count, tmp_err);
}

bool PirLowerer::apply_c_abi_call_attrs(llvm::CallInst* call, uint64_t sret_align,
                                        const CAbiArgRange& sig, std::string& err) {
    return apply_c_abi_target_attrs(call, true, cabi_is_sysv(), ctx_, types_,
                                    call->getType()->isVoidTy(), sret_align,
                                    *sig.ret, sig.params, sig.param_count, err);
}

bool PirLowerer::emit_text_ffi(FnCtx& fctx, std::string_view name, const CbpirFuncDecl& cf,
                               const CbpirInst& ins, PirVal& out, std::string& err) {
    auto param_text = [&](uint32_t i) -> bool {
        return i < cf.params_len && static_cast<size_t>(cf.params_start) + i < view_.field_count &&
               types_.is_text(view_.fields[cf.params_start + i].type_id);
    };
    const bool ret_text = types_.is_text(cf.ret_type);
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
    auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
    auto* void_ty = llvm::Type::getVoidTy(ctx_);
    auto* ptr_ty = types_.ptr_type();
    auto* word_ty = types_.word_type();
    auto as_i64 = [&](llvm::Value* v) { return v->getType() == i64_ty ? v : builder_.CreateIntCast(v, i64_ty, true); };
    auto arg = [&](uint32_t i, PirVal& v) { return eval_val(fctx, view_.extra_u32[ins.op0 + i], v, err); };
    if (name == "keel_str_byte_len" && ins.op1 >= 1u && param_text(0)) {
        PirVal t{}; if (!arg(0, t) || !emit_slice_len(fctx, t, out, err)) return false;
        out.type_id = ins.type_id; return true;
    }
    if (name == "keel_str_address" && ins.op1 >= 1u && param_text(0)) {
        PirVal t{}; llvm::Value* p = nullptr;
        if (!arg(0, t) || !emit_string_address(fctx, t, p, err)) return false;
        out = {builder_.CreatePtrToInt(p, i64_ty), ins.type_id, 0}; return true;
    }
    if (name == "keel_str_eq_cstr" && ins.op1 >= 2u && param_text(0) && param_text(1)) {
        PirVal a{}, b{}, eq{};
        if (!arg(0, a) || !arg(1, b) || !emit_equal(fctx, a, b, eq, err)) return false;
        out = {builder_.CreateZExt(eq.v, i64_ty), ins.type_id, 0}; return true;
    }
    if (name == "keel_str_byte_at" && ins.op1 >= 2u && param_text(0)) {
        PirVal t{}, idx{}, len{}; llvm::Value* base = nullptr;
        if (!arg(0, t) || !arg(1, idx) || !emit_string_view(fctx, t, base, err) || !emit_slice_len(fctx, t, len, err)) return false;
        auto* fn = get_runtime_fn("keel_str_byte_at_known", i64_ty, {ptr_ty, i64_ty, i64_ty});
        out = {builder_.CreateCall(fn, {base, len.v, as_i64(idx.v)}), ins.type_id, 0}; return true;
    }
    if ((name == "keel_str_slice_cstr" || name == "keel_str_slice_bytes") && ins.op1 >= 3u && param_text(0) && ret_text) {
        PirVal t{}, f{}, l{};
        if (!arg(0, t) || !arg(1, f) || !arg(2, l)) return false;
        PirPlace in_s = alloc_local(fctx, t.type_id, err, "str.slice.in"), out_s = alloc_local(fctx, ins.type_id, err, "str.slice.out");
        if (!in_s.ptr || !out_s.ptr) return false;
        builder_.CreateAlignedStore(t.v, in_s.ptr, llvm::Align(in_s.align));
        auto* fn = get_runtime_fn("keel_str_value_slice_bytes", void_ty, {ptr_ty, ptr_ty, i64_ty, i64_ty});
        builder_.CreateCall(fn, {out_s.ptr, in_s.ptr, as_i64(f.v), as_i64(l.v)});
        out = {builder_.CreateAlignedLoad(types_.text_type(), out_s.ptr, llvm::Align(out_s.align)), ins.type_id, 0}; return true;
    }
    if (name == "keel_str_concat" && ins.op1 >= 2u && param_text(0) && param_text(1) && ret_text) {
        PirVal a{}, b{}; if (!arg(0, a) || !arg(1, b)) return false;
        CbpirInst syn = ins; syn.opcode = CBPIR_OP_STR_CONCAT; return emit_binary(fctx, syn, a, b, out, err);
    }
    if ((name == "keel_buf_push_str" || name == "keel_buf_push_str_r") && ins.op1 >= 2u && param_text(1)) {
        PirVal h{}, t{}, len{}; llvm::Value* base = nullptr;
        if (!arg(0, h) || !arg(1, t) || !emit_string_view(fctx, t, base, err) || !emit_slice_len(fctx, t, len, err)) return false;
        llvm::Value* hv = as_i64(h.v);
        llvm::Value* lw = len.v->getType() == word_ty ? len.v : builder_.CreateZExtOrTrunc(len.v, word_ty);
        auto* span = get_runtime_fn("keel_buf_push_span", void_ty, {i64_ty, ptr_ty, word_ty});
        if (name == "keel_buf_push_str") { create_coerced_call(span, {hv, base, lw}); out = {nullptr, ins.type_id, 0}; return true; }
        auto* blen = get_runtime_fn("keel_buf_byte_len", word_ty, {i64_ty});
        llvm::Value* before = create_coerced_call(blen, {hv});
        create_coerced_call(span, {hv, base, lw});
        llvm::Value* after = create_coerced_call(blen, {hv});
        llvm::Value* ok = builder_.CreateOr(
            builder_.CreateOr(builder_.CreateICmpEQ(hv, llvm::ConstantInt::get(i64_ty, 0)),
                              builder_.CreateICmpEQ(lw, llvm::ConstantInt::get(word_ty, 0))),
            builder_.CreateICmpNE(after, before));
        out = {builder_.CreateSelect(ok, llvm::ConstantInt::get(i64_ty, 0), llvm::ConstantInt::get(i64_ty, -1)), ins.type_id, 0};
        return true;
    }
    if (name == "keel_buf_push_text_slice" && ins.op1 >= 4u && param_text(1)) {
        PirVal h{}, t{}, s{}, e{}; llvm::Value* base = nullptr;
        if (!arg(0, h) || !arg(1, t) || !arg(2, s) || !arg(3, e) || !emit_string_view(fctx, t, base, err)) return false;
        auto* fn = get_runtime_fn("keel_buf_push_text_slice", void_ty, {i64_ty, ptr_ty, i64_ty, i64_ty});
        create_coerced_call(fn, {as_i64(h.v), base, as_i64(s.v), as_i64(e.v)});
        out = {nullptr, ins.type_id, 0}; return true;
    }
    if ((name == "keel_buf_as_str" || name == "keel_buf_take_str") && ins.op1 >= 1u && ret_text) {
        PirVal h{}; if (!arg(0, h)) return false;
        llvm::Value* hv = as_i64(h.v);
        llvm::Value* p = create_coerced_call(get_runtime_fn("keel_buf_as_str", ptr_ty, {i64_ty}), {hv});
        if (!p->getType()->isPointerTy()) p = builder_.CreateIntToPtr(p, ptr_ty);
        llvm::Value* l = create_coerced_call(get_runtime_fn("keel_buf_byte_len", word_ty, {i64_ty}), {hv});
        if (l->getType() != word_ty) l = builder_.CreateZExtOrTrunc(l, word_ty);
        if (name == "keel_buf_take_str") {
            PirPlace out_s = alloc_local(fctx, ins.type_id, err, "buf.str");
            if (!out_s.ptr) return false;
            create_coerced_call(get_runtime_fn("keel_str_value_copy", void_ty, {ptr_ty, ptr_ty, word_ty, i32_ty}),
                                {out_s.ptr, p, l, llvm::ConstantInt::get(i32_ty, 0)});
            out = {builder_.CreateAlignedLoad(types_.text_type(), out_s.ptr, llvm::Align(out_s.align)), ins.type_id, 0}; return true;
        }
        if (config_.pointer_bits > 32u)
            emit_trap_if(fctx, builder_.CreateICmpUGT(l, llvm::ConstantInt::get(word_ty, 0xffffffffULL)), 1, "buffer string length overflow");
        llvm::Value* l32 = l->getType() == i32_ty ? l : builder_.CreateTrunc(l, i32_ty);
        auto* tag = llvm::ConstantDataArray::get(ctx_, llvm::ArrayRef<uint8_t>{0u, 0u, 0u, 0x80u});
        auto* z0 = llvm::ConstantAggregateZero::get(llvm::ArrayType::get(i64_ty, 0));
        auto* np = llvm::ConstantPointerNull::get(ptr_ty);
        auto* z32 = llvm::ConstantInt::get(i32_ty, 0);
        llvm::Value* tmpl = config_.is_wasm32
            ? llvm::ConstantStruct::get(types_.text_type(), {np, z32, np, z32, z32, tag, z0})
            : llvm::ConstantStruct::get(types_.text_type(), {np, np, z32, tag, z0});
        llvm::Value* v = builder_.CreateInsertValue(builder_.CreateInsertValue(tmpl, p, {0u}), l32, {config_.is_wasm32 ? 4u : 2u});
        out = {v, ins.type_id, 0}; return true;
    }
    return false;
}

bool PirLowerer::emit_foreign_call(FnCtx& fctx, uint32_t callee_id, const CbpirInst& ins,
                                   bool musttail, PirVal& out, std::string& err) {
    const auto& cf = view_.funcs[callee_id];
    llvm::Function* callee = funcs_[callee_id];
    if (!callee) {
        err = "cbpir: unresolved extern callee " + std::string(view_.sym_str(cf.name_sym));
        return false;
    }

    llvm::FunctionType* expected_ft = nullptr;
    CAbiArgRange sig{};
    if (!build_c_abi_fn_type(callee_id, false, expected_ft, sig, err)) return false;
    const auto& ret_abi = *sig.ret;

    llvm::SmallVector<llvm::Value*, 12> call_args;
    PirPlace sret_slot{};
    if (ret_abi.mode == KOVA_CABI_PASS_SRET) {
        sret_slot = alloc_local(fctx, cf.ret_type, err, "cabi.sret");
        if (!sret_slot.ptr) return false;
        call_args.push_back(sret_slot.ptr);
    }

    // Text and tag-only enums need value conversions before crossing the ABI.
    const bool ret_is_text = (ret_abi.flags & KOVA_CABI_FLAG_TEXT) != 0u;
    const bool ret_is_unit_enum = (ret_abi.flags & KOVA_CABI_FLAG_UNIT_ENUM) != 0u;

    for (uint32_t i = 0; i < ins.op1 && i < sig.param_count; ++i) {
        PirVal av{};
        if (!eval_val(fctx, view_.extra_u32[ins.op0 + i], av, err)) return false;
        const auto& pa = sig.params[i];
        uint32_t expected_tid = view_.fields[cf.params_start + i].type_id;
        if (!coerce_val(fctx, av, expected_tid, av, err)) {
            err = "extern " + std::string(view_.sym_str(cf.name_sym)) + ": " + err;
            return false;
        }
        const bool is_text = (pa.flags & KOVA_CABI_FLAG_TEXT) != 0u;
        const bool is_unit_enum = (pa.flags & KOVA_CABI_FLAG_UNIT_ENUM) != 0u;
        if (is_text || is_unit_enum) {
            llvm::SmallVector<unsigned, 4> path;
            if (!unwrap_transparent_type(av.type_id, path, err)) return false;
            if (!path.empty()) av.v = builder_.CreateExtractValue(av.v, path);
        }
        if (is_text) {
            llvm::Value* p = nullptr;
            if (ret_is_text) {
                if (!emit_string_address(fctx, av, p, err)) return false;
            } else {
                if (!emit_string_as_cstr(fctx, av, p, err)) return false;
            }
            call_args.push_back(p);
        } else if (is_unit_enum) {
            call_args.push_back(builder_.CreateExtractValue(av.v, {0u}));
        } else if (pa.mode != KOVA_CABI_PASS_DIRECT) {
            uint64_t al = (pa.mode == KOVA_CABI_PASS_BYVAL)
                              ? c_abi_byval_align(cabi_is_sysv(), pa.layout_align)
                              : std::max<uint64_t>(cabi_is_win64() ? 16u : 1u, pa.layout_align);
            llvm::Type* vty = types_.get_type(expected_tid, err);
            if (!vty) return false;
            llvm::Value* slot = create_entry_alloca(fctx, vty, al, "cabi.arg");
            builder_.CreateAlignedStore(av.v, slot, llvm::Align(al));
            call_args.push_back(slot);
        } else if (pa.piece_count == 1u && av.v &&
                   c_abi_piece_llvm_type(pa, *cabi_piece(pa, 0), false, err) == av.v->getType()) {
            call_args.push_back(av.v);
        } else if (pa.piece_count > 0u) {
            if (!err.empty() || !c_abi_pack_arg(fctx, pa, av.v, call_args, err)) return false;
        }
    }

    auto* ft = callee->getFunctionType();
    while (call_args.size() < ft->getNumParams()) {
        call_args.push_back(llvm::Constant::getNullValue(ft->getParamType(call_args.size())));
    }
    if (call_args.size() > ft->getNumParams() && !ft->isVarArg()) {
        call_args.resize(ft->getNumParams());
    }
    for (unsigned pi = 0; pi < ft->getNumParams(); ++pi) {
        llvm::Type* exp_ty = ft->getParamType(pi);
        if (call_args[pi]->getType() != exp_ty) {
            if (call_args[pi]->getType()->isIntegerTy() && exp_ty->isIntegerTy()) {
                call_args[pi] = builder_.CreateIntCast(call_args[pi], exp_ty, true);
            } else if (call_args[pi]->getType()->isPointerTy() && exp_ty->isIntegerTy()) {
                call_args[pi] = builder_.CreatePtrToInt(call_args[pi], exp_ty);
            } else if (call_args[pi]->getType()->isIntegerTy() && exp_ty->isPointerTy()) {
                call_args[pi] = builder_.CreateIntToPtr(call_args[pi], exp_ty);
            }
        }
    }

    // Elide both v2 recorder entry points in off builds. Other argument
    // expressions have already been evaluated and retain their side effects.
    if (config_.flag(KOVA_OBS_PIR_FLAG_OFF) && callee->isDeclaration()) {
        if (callee->getName() == "kova_obs_manager" && ft->getReturnType()->isVoidTy() &&
            call_args.size() == 6) {
            out = {nullptr, CBPIR_NONE, 0};
            return true;
        }
        if (callee->getName() == "kova_obs_caller_rva" && ft->getReturnType()->isIntegerTy(32) &&
            call_args.empty()) {
            out = {builder_.getInt32(0), ins.type_id != CBPIR_NONE ? ins.type_id : cf.ret_type, 0};
            return true;
        }
    }
    auto* call = builder_.CreateCall(callee, call_args);
    if (!apply_c_abi_target_attrs(call, true, cabi_is_sysv(), ctx_, types_,
                                  call->getType()->isVoidTy(), sret_slot.align,
                                  ret_abi, sig.params, sig.param_count, err)) return false;
    if (musttail) call->setTailCallKind(llvm::CallInst::TCK_MustTail);

    uint32_t out_tid = (ins.type_id != CBPIR_NONE) ? ins.type_id : cf.ret_type;
    if (ret_abi.mode == KOVA_CABI_PASS_SRET) {
        llvm::Type* sty = types_.get_type(cf.ret_type, err);
        if (!sty) return false;
        out = {builder_.CreateAlignedLoad(sty, sret_slot.ptr, llvm::Align(sret_slot.align)), out_tid, 0};
        return true;
    }
    if (types_.is_void(cf.ret_type) || ret_abi.piece_count == 0u || call->getType()->isVoidTy()) {
        out = {nullptr, out_tid, 0};
        return true;
    }
    if (ret_is_text || ret_is_unit_enum) {
        llvm::SmallVector<unsigned, 4> path;
        uint32_t inner = cf.ret_type;
        if (!unwrap_transparent_type(inner, path, err)) return false;
        llvm::Value* value = call;
        if (ret_is_text) {
            if (value->getType()->isIntegerTy()) value = builder_.CreateIntToPtr(value, types_.ptr_type());
            if (!emit_from_cstr(fctx, value, inner, out, err)) return false;
            value = out.v;
        } else {
            llvm::Type* tag_ty = llvm::Type::getIntNTy(ctx_, ret_abi.enum_tag_bytes * 8u);
            path.push_back(0u);
            if (value->getType() != tag_ty) value = builder_.CreateIntCast(value, tag_ty, false);
        }
        if (!path.empty()) {
            auto* ty = types_.get_type(cf.ret_type, err);
            if (!ty) return false;
            value = builder_.CreateInsertValue(llvm::Constant::getNullValue(ty), value, path);
        }
        out = {value, out_tid, 0};
        return true;
    }
    llvm::Type* orig_ret_ty = types_.get_type(cf.ret_type, err);
    if (!orig_ret_ty) return false;
    if (call->getType() == orig_ret_ty) {
        out = {call, out_tid, 0};
        return true;
    }
    // Unpack coerced C ABI return pieces back into original Kova aggregate type.
    llvm::Value* unpacked = nullptr;
    if (!c_abi_unpack_ret(fctx, ret_abi, call, orig_ret_ty, unpacked, err)) return false;
    out = {unpacked, out_tid, 0};
    return true;
}

bool PirLowerer::emit_arena_alloc(FnCtx& fctx, llvm::Value* mgr_ptr, llvm::Value* size_i64,
                                  uint64_t align, llvm::Value*& out_ptr) {
    (void)fctx;
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
    auto* alloc_fn = get_runtime_fn("keel_arena_alloc", types_.ptr_type(), {types_.ptr_type(), i64_ty});
    llvm::Value* req_size = (align > 16u) ? builder_.CreateAdd(size_i64, llvm::ConstantInt::get(i64_ty, align - 1u)) : size_i64;
    llvm::Value* raw_ptr = create_coerced_call(alloc_fn, {mgr_ptr, req_size});
    if (!raw_ptr->getType()->isPointerTy()) raw_ptr = builder_.CreateIntToPtr(raw_ptr, types_.ptr_type());
    if (align <= 16u) { out_ptr = raw_ptr; return true; }
    auto* wty = types_.word_type();
    llvm::Value* rounded = builder_.CreateAdd(builder_.CreatePtrToInt(raw_ptr, wty), llvm::ConstantInt::get(wty, align - 1u));
    out_ptr = builder_.CreateIntToPtr(builder_.CreateAnd(rounded, llvm::ConstantInt::get(wty, ~static_cast<uint64_t>(align - 1u))), types_.ptr_type());
    return true;
}

bool PirLowerer::lower_rt_op(FnCtx& fctx, const CbpirInst& ins, uint32_t inst_local,
                               bool as_stmt, PirVal& out, bool& handled, std::string& err) {
    handled = true;
    auto record_ssa = [&](const PirVal& v) {
        record_ssa_val(fctx, inst_local, as_stmt, v, out);
    };
    (void)record_ssa;
    switch (ins.opcode) {
    case CBPIR_OP_CTX_ID: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        uint64_t cid = 0u;
        if (!targs.empty() && targs[0].tag == CBPIR_XTAG_SYM) {
            std::string_view alias = view_.sym_str(targs[0].payload);
            auto it = ctx_slot_ids_.find(std::string(alias));
            if (it != ctx_slot_ids_.end()) {
                cid = it->second;
            } else if (starts_with(alias, "$ctx.")) {
                for (char c : alias.substr(5)) {
                    if (c >= '0' && c <= '9') cid = cid * 10u + static_cast<uint64_t>(c - '0');
                }
            }
        }
        record_ssa({llvm::ConstantInt::get(llvm::Type::getInt64Ty(ctx_), cid), ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_CTX_GET:
    case CBPIR_OP_EVIDENCE_GET: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 2u) { err = "cbpir: ctx_get requires alias and type"; return false; }
        uint64_t cid = 0u;
        if (targs[0].tag == CBPIR_XTAG_SYM) {
            std::string_view alias = view_.sym_str(targs[0].payload);
            auto it = ctx_slot_ids_.find(std::string(alias));
            if (it != ctx_slot_ids_.end()) cid = it->second;
        }
        uint32_t inner_tid = (targs[1].tag == CBPIR_XTAG_TYPE) ? targs[1].payload : CBPIR_NONE;
        const char* reader = config_.is_wasm
            ? "keel_scope_get"
            : (ins.opcode == CBPIR_OP_EVIDENCE_GET ? "keel_evidence_compiler_get"
                                                   : "keel_evidence_manager_get");
        auto* fn = get_runtime_fn(reader, types_.ptr_type(), {llvm::Type::getInt64Ty(ctx_)});
        llvm::Value* ptr = builder_.CreateCall(fn, {llvm::ConstantInt::get(llvm::Type::getInt64Ty(ctx_), cid)});
        llvm::Value* found = builder_.CreateICmpNE(ptr, llvm::ConstantPointerNull::get(types_.ptr_type()));
        PirPlace slot = alloc_local(fctx, ins.type_id, err, "ctx.opt");
        if (!slot.ptr) return false;
        llvm::Type* opt_ty = types_.get_type(ins.type_id, err);
        builder_.CreateAlignedStore(llvm::Constant::getNullValue(opt_ty), slot.ptr, llvm::Align(slot.align));
        auto* yes_bb = llvm::BasicBlock::Create(ctx_, "ctx.yes." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* join_bb = llvm::BasicBlock::Create(ctx_, "ctx.end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        builder_.CreateCondBr(found, yes_bb, join_bb);
        builder_.SetInsertPoint(yes_bb);
        llvm::Type* inner_ty = types_.get_type(inner_tid, err);
        auto* val = builder_.CreateAlignedLoad(inner_ty, ptr, llvm::Align(1));
        PirVal wrapped{};
        if (!emit_wrap(fctx, CBPIR_WRAP_SOME, ins.type_id, {val, inner_tid, 0}, wrapped, err)) return false;
        builder_.CreateAlignedStore(wrapped.v, slot.ptr, llvm::Align(slot.align));
        builder_.CreateBr(join_bb);
        builder_.SetInsertPoint(join_bb);
        record_ssa({builder_.CreateAlignedLoad(opt_ty, slot.ptr, llvm::Align(slot.align)), ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_BOX_OP:
    case CBPIR_OP_CHANNEL_OP: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        auto* malloc_fn = get_runtime_fn("malloc", types_.ptr_type(), {types_.word_type()});
        auto* free_fn = get_runtime_fn("free", llvm::Type::getVoidTy(ctx_), {types_.ptr_type()});
        auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
        if (ins.opcode == CBPIR_OP_BOX_OP && ins.op2 == CBPIR_BOX_FREE) {
            PirVal v{};
            if (!targs.empty() && !eval_val(fctx, targs[0].payload, v, err)) return false;
            if (is_block_terminated()) { out = {}; return true; }
            llvm::Value* p = v.v->getType()->isPointerTy() ? v.v : builder_.CreateIntToPtr(v.v, types_.ptr_type());
            create_coerced_call(free_fn, {p});
            out = {};
            return true;
        }
        if (ins.opcode == CBPIR_OP_BOX_OP && ins.op2 == CBPIR_BOX_ALLOC) {
            PirVal v{};
            if (!targs.empty() && !eval_val(fctx, targs[0].payload, v, err)) return false;
            if (is_block_terminated()) { out = {}; return true; }
            PirTypeLayout vl{};
            if (!types_.get_layout(v.type_id, vl, err)) return false;
            llvm::Value* p = create_coerced_call(malloc_fn, {llvm::ConstantInt::get(types_.word_type(), std::max<uint64_t>(1u, vl.size))});
            if (!p->getType()->isPointerTy()) p = builder_.CreateIntToPtr(p, types_.ptr_type());
            auto* is_null = builder_.CreateICmpEQ(
                p, llvm::ConstantPointerNull::get(types_.ptr_type()), "box.alloc.null");
            emit_trap_if(fctx, is_null, 0, "box allocation out of memory");
            if (v.v) builder_.CreateAlignedStore(v.v, p, llvm::Align(1));
            record_ssa({builder_.CreatePtrToInt(p, i64_ty), ins.type_id, 0});
            return true;
        }
        // BOX_LOAD, CHANNEL_PACK, CHANNEL_UNPACK, CHANNEL_DISCARD
        if (targs.size() < 2u) { out = {}; return true; }
        uint32_t tid = (targs[0].tag == CBPIR_XTAG_TYPE) ? targs[0].payload : ins.type_id;
        PirVal val{};
        if (!eval_val(fctx, targs[1].payload, val, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        PirTypeLayout tl{};
        if (!types_.get_layout(tid, tl, err)) return false;
        llvm::Type* ty = types_.get_type(tid, err);
        const bool boxed = (ins.opcode == CBPIR_OP_BOX_OP && ins.op2 == CBPIR_BOX_LOAD) || tl.size > 8u;
        if (ins.opcode == CBPIR_OP_CHANNEL_OP && ins.op2 == CBPIR_CHAN_PACK) {
            if (boxed) {
                llvm::Value* p = create_coerced_call(malloc_fn, {llvm::ConstantInt::get(types_.word_type(), std::max<uint64_t>(1u, tl.size))});
                if (!p->getType()->isPointerTy()) p = builder_.CreateIntToPtr(p, types_.ptr_type());
                auto* is_null = builder_.CreateICmpEQ(
                    p, llvm::ConstantPointerNull::get(types_.ptr_type()), "chan.pack.null");
                emit_trap_if(fctx, is_null, 0, "channel pack allocation out of memory");
                builder_.CreateAlignedStore(val.v, p, llvm::Align(1));
                record_ssa({builder_.CreatePtrToInt(p, i64_ty), ins.type_id, 0});
            } else if (val.v->getType()->isPointerTy()) {
                record_ssa({builder_.CreatePtrToInt(val.v, i64_ty), ins.type_id, 0});
            } else if (val.v->getType()->isIntegerTy()) {
                record_ssa({builder_.CreateZExtOrTrunc(val.v, i64_ty), ins.type_id, 0});
            } else {
                auto* s = create_entry_alloca(fctx, i64_ty, 8, "chan.pack");
                builder_.CreateAlignedStore(llvm::ConstantInt::get(i64_ty, 0), s, llvm::Align(8));
                builder_.CreateAlignedStore(val.v, s, llvm::Align(1));
                record_ssa({builder_.CreateAlignedLoad(i64_ty, s, llvm::Align(8)), ins.type_id, 0});
            }
            return true;
        }
        if (boxed) {
            llvm::Value* p = val.v->getType()->isPointerTy() ? val.v : builder_.CreateIntToPtr(val.v, types_.ptr_type());
            if (ins.opcode == CBPIR_OP_CHANNEL_OP && ins.op2 == CBPIR_CHAN_DISCARD) {
                create_coerced_call(free_fn, {p});
                out = {};
                return true;
            }
            auto* loaded = builder_.CreateAlignedLoad(ty, p, llvm::Align(1));
            if (ins.opcode == CBPIR_OP_CHANNEL_OP && ins.op2 == CBPIR_CHAN_UNPACK) {
                create_coerced_call(free_fn, {p});
            }
            record_ssa({loaded, tid, 0});
            return true;
        }
        if (ins.opcode == CBPIR_OP_CHANNEL_OP && ins.op2 == CBPIR_CHAN_DISCARD) {
            out = {};
            return true;
        }
        if (ty->isPointerTy()) {
            record_ssa({builder_.CreateIntToPtr(val.v, types_.ptr_type()), tid, 0});
        } else if (ty->isIntegerTy()) {
            record_ssa({builder_.CreateTruncOrBitCast(val.v, ty), tid, 0});
        } else {
            auto* s = create_entry_alloca(fctx, i64_ty, 8, "chan.unpack");
            builder_.CreateAlignedStore(val.v, s, llvm::Align(8));
            record_ssa({builder_.CreateAlignedLoad(ty, s, llvm::Align(1)), tid, 0});
        }
        return true;
    }

    case CBPIR_OP_SELECT_WAIT: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
        auto* cursor_gv = new llvm::GlobalVariable(
            mod_, i64_ty, false, llvm::GlobalValue::PrivateLinkage,
            llvm::ConstantInt::get(i64_ty, 0),
            ".pir.select." + std::to_string(select_cursor_seq_++));
        cursor_gv->setAlignment(llvm::Align(8));
        PirVal sel{};
        if (!targs.empty() && !eval_val(fctx, targs[0].payload, sel, err)) return false;
        auto* fn = get_runtime_fn("keel_abi_select_wait_fair", i64_ty, {i64_ty, types_.ptr_type()});
        record_ssa({create_coerced_call(fn, {sel.v ? sel.v : llvm::ConstantInt::get(i64_ty, 0), cursor_gv}),
                    ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_SPAWN_CLOSURE: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
        auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
        llvm::SmallVector<llvm::Value*, 4> vals;
        llvm::Function* sl_init_fn = nullptr;
        for (const auto& a : targs) {
            if (a.tag == CBPIR_XTAG_VALUE) {
                PirVal v{};
                if (!eval_val(fctx, a.payload, v, err)) return false;
                vals.push_back(v.v);
            } else if (a.tag == CBPIR_XTAG_SYM) {
                std::string_view s = view_.sym_str(a.payload);
                std::string s_str(s);
                sl_init_fn = mod_.getFunction(s_str + "$sl_init");
                if (!sl_init_fn) sl_init_fn = mod_.getFunction("kova_fn_" + s_str + "$sl_init");
                if (!sl_init_fn) sl_init_fn = mod_.getFunction("keel_fn_" + s_str + "$sl_init");
                llvm::Function* f = sl_init_fn;
                if (!f) f = mod_.getFunction(s_str);
                if (!f) f = mod_.getFunction("kova_fn_" + s_str);
                if (!f) f = mod_.getFunction("keel_fn_" + s_str);
                vals.push_back(f ? static_cast<llvm::Value*>(f)
                                 : llvm::ConstantPointerNull::get(types_.ptr_type()));
            }
        }
        const bool scoped = (ins.flags & CBPIR_IF_SCOPED) != 0u;
        llvm::Value* a0 = vals.size() > 0u ? vals[0] : llvm::ConstantInt::get(i64_ty, 0);
        llvm::Value* a1 = vals.size() > 1u ? vals[1] : llvm::ConstantPointerNull::get(types_.ptr_type());
        llvm::Value* a2 = vals.size() > 2u ? vals[2] : llvm::ConstantPointerNull::get(types_.ptr_type());
        if (!a0->getType()->isIntegerTy(64)) a0 = builder_.CreatePtrToInt(a0, i64_ty);
        if (!a1->getType()->isPointerTy()) a1 = builder_.CreateIntToPtr(a1, types_.ptr_type());
        if (!a2->getType()->isPointerTy()) a2 = builder_.CreateIntToPtr(a2, types_.ptr_type());
        if (sl_init_fn != nullptr) {
            if (scoped) {
                auto* fn = get_runtime_fn("keel_vscope_spawn_stackless_trampoline", i32_ty,
                    {i64_ty, types_.ptr_type(), types_.ptr_type()});
                llvm::Value* rc32 = create_coerced_call(fn, {a0, a1, a2});
                llvm::Value* rc64 = builder_.CreateSExt(rc32, i64_ty);
                record_ssa({rc64, ins.type_id, 0});
                return true;
            }
            auto* fn = get_runtime_fn("keel_vthread_spawn_stackless_frame", i32_ty,
                {i64_ty, types_.ptr_type(), types_.ptr_type(), types_.ptr_type()});
            llvm::Value* null_out = llvm::ConstantPointerNull::get(types_.ptr_type());
            llvm::Value* rc32 = create_coerced_call(fn, {a0, a1, a2, null_out});
            llvm::Value* rc64 = builder_.CreateSExt(rc32, i64_ty);
            record_ssa({rc64, ins.type_id, 0});
            return true;
        }
        const char* sym = scoped ? "keel_vscope_spawn" : "keel_vthread_spawn_native";
        auto* fn = get_runtime_fn(sym, i64_ty, {i64_ty, types_.ptr_type(), types_.ptr_type()});
        record_ssa({create_coerced_call(fn, {a0, a1, a2}), ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_WITH_MEM:
    case CBPIR_OP_WITH_CTX:
    case CBPIR_OP_WITH_EXPR:
    case CBPIR_OP_MEM_OP: {
        const bool prefetch = ins.opcode == CBPIR_OP_MEM_OP &&
            (ins.op2 == CBPIR_MEM_PREFETCH_READ || ins.op2 == CBPIR_MEM_PREFETCH_WRITE);
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (prefetch && config_.is_wasm) {
            for (const auto& arg : targs) {
                PirVal ignored{};
                if (arg.tag == CBPIR_XTAG_VALUE && !eval_val(fctx, arg.payload, ignored, err)) return false;
            }
            out = {};
            return true;
        }

        if (prefetch) {
            if (targs.size() != 2u) { err = "cbpir: prefetch requires pointer and locality"; return false; }
            PirVal ptr{}, loc{};
            if (!eval_val(fctx, targs[0].payload, ptr, err) || !eval_val(fctx, targs[1].payload, loc, err)) return false;
            if (!ptr.v || !loc.v || !loc.v->getType()->isIntegerTy() ||
                !(ptr.v->getType()->isIntegerTy() || ptr.v->getType()->isPointerTy())) {
                err = "cbpir: invalid prefetch operands";
                return false;
            }
            if (ptr.v->getType()->isIntegerTy()) ptr.v = builder_.CreateIntToPtr(ptr.v, types_.ptr_type());
            loc.v = builder_.CreateZExtOrTrunc(loc.v, builder_.getInt32Ty());
            auto* fn = llvm::Intrinsic::getOrInsertDeclaration(&mod_, llvm::Intrinsic::prefetch, {types_.ptr_type()});
            auto emit = [&](unsigned locality) {
                builder_.CreateCall(fn, {ptr.v, builder_.getInt32(ins.op2 == CBPIR_MEM_PREFETCH_WRITE),
                                         builder_.getInt32(locality), builder_.getInt32(1)});
            };
            if (auto* c = llvm::dyn_cast<llvm::ConstantInt>(loc.v)) {
                emit(c->getValue().getLimitedValue(3));
            } else {
                // llvm.prefetch requires an immediate locality even for a runtime hint.
                auto* clamped = builder_.CreateBinaryIntrinsic(llvm::Intrinsic::umin, loc.v, builder_.getInt32(3));
                auto* done = llvm::BasicBlock::Create(ctx_, "prefetch.done", fctx.fn);
                auto* high = llvm::BasicBlock::Create(ctx_, "prefetch.high", fctx.fn, done);
                auto* sw = builder_.CreateSwitch(clamped, high, 3);
                for (unsigned i = 0; i < 4; ++i) {
                    auto* bb = i == 3 ? high : llvm::BasicBlock::Create(ctx_, "prefetch", fctx.fn, high);
                    if (i != 3) sw->addCase(builder_.getInt32(i), bb);
                    builder_.SetInsertPoint(bb);
                    emit(i);
                    builder_.CreateBr(done);
                }
                builder_.SetInsertPoint(done);
            }
            out = {};
            return true;
        }

        auto push_ctx_args = [&](const std::vector<TaggedArg>& args, bool frame_backed) -> bool {
            uint64_t cid = 0u;
            std::vector<uint32_t> val_ids;
            for (const auto& ca : args) {
                if (ca.tag == CBPIR_XTAG_SYM) {
                    std::string_view alias = view_.sym_str(ca.payload);
                    auto it = ctx_slot_ids_.find(std::string(alias));
                    if (it != ctx_slot_ids_.end()) {
                        cid = it->second;
                    } else if (starts_with(alias, "$ctx.")) {
                        for (char c : alias.substr(5)) {
                            if (c >= '0' && c <= '9') cid = cid * 10u + static_cast<uint64_t>(c - '0');
                        }
                    } else if (!alias.empty() && alias[0] >= '0' && alias[0] <= '9') {
                        for (char c : alias) {
                            if (c >= '0' && c <= '9') cid = cid * 10u + static_cast<uint64_t>(c - '0');
                        }
                    }
                } else if (ca.tag == CBPIR_XTAG_CONST && ca.payload < view_.const_count) {
                    cid = view_.consts[ca.payload].bits_or_off;
                } else if (ca.tag == CBPIR_XTAG_VALUE) {
                    val_ids.push_back(ca.payload);
                }
            }
            if (frame_backed && val_ids.size() >= 3u) {
                const uint32_t val_id = val_ids[val_ids.size() - 3u];
                const uint32_t hdr_id = val_ids[val_ids.size() - 2u];
                const uint32_t vptr_id = val_ids[val_ids.size() - 1u];
                PirVal cv{}, hdr_v{}, vptr_v{};
                if (!eval_val(fctx, val_id, cv, err)) return false;
                if (!eval_val(fctx, hdr_id, hdr_v, err)) return false;
                if (!eval_val(fctx, vptr_id, vptr_v, err)) return false;
                auto* pty = types_.ptr_type();
                auto* i8_ty = llvm::Type::getInt8Ty(ctx_);
                auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
                auto* entry_ty = llvm::StructType::get(ctx_, {i64_ty, pty}, false);
                llvm::Value* frame = hdr_v.v->getType()->isPointerTy() ? hdr_v.v : builder_.CreateIntToPtr(hdr_v.v, pty);
                llvm::Value* vslot_ptr = vptr_v.v->getType()->isPointerTy() ? vptr_v.v : builder_.CreateIntToPtr(vptr_v.v, pty);
                builder_.CreateAlignedStore(cv.v, vslot_ptr, llvm::Align(1));
                llvm::Value* cleanup = builder_.CreateInBoundsGEP(i8_ty, frame, {llvm::ConstantInt::get(i64_ty, 16)});
                llvm::Value* entry = builder_.CreateInBoundsGEP(i8_ty, frame, {llvm::ConstantInt::get(i64_ty, 48)});
                llvm::Value* ev = llvm::Constant::getNullValue(entry_ty);
                ev = builder_.CreateInsertValue(ev, llvm::ConstantInt::get(i64_ty, cid), {0u});
                ev = builder_.CreateInsertValue(ev, vslot_ptr, {1u});
                builder_.CreateAlignedStore(ev, entry, llvm::Align(8));
                auto* push_fn = get_runtime_fn("keel_evidence_ctx_push", llvm::Type::getVoidTy(ctx_),
                                               {pty, pty, pty});
                builder_.CreateCall(push_fn, {frame, cleanup, entry});
                return true;
            }
            if (val_ids.empty()) return true;
            const uint32_t val_id = val_ids.back();
            PirVal cv{};
            if (!eval_val(fctx, val_id, cv, err)) return false;
            PirPlace vslot = alloc_local(fctx, cv.type_id, err, "ctx.val");
            if (!vslot.ptr) return false;
            builder_.CreateAlignedStore(cv.v, vslot.ptr, llvm::Align(vslot.align));
            auto* pty = types_.ptr_type();
            auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
            auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
            auto* frame_ty = llvm::StructType::get(ctx_, {pty, pty}, false);
            auto* cleanup_ty = llvm::StructType::get(ctx_, {pty, pty, pty, i32_ty, i32_ty}, false);
            auto* entry_ty = llvm::StructType::get(ctx_, {i64_ty, pty}, false);
            auto* frame = create_entry_alloca(fctx, frame_ty, 8, "ctx.frame");
            auto* cleanup = create_entry_alloca(fctx, cleanup_ty, 8, "ctx.cleanup");
            auto* entry = create_entry_alloca(fctx, entry_ty, 8, "ctx.entry");
            llvm::Value* ev = llvm::Constant::getNullValue(entry_ty);
            ev = builder_.CreateInsertValue(ev, llvm::ConstantInt::get(i64_ty, cid), {0u});
            ev = builder_.CreateInsertValue(ev, vslot.ptr, {1u});
            builder_.CreateAlignedStore(ev, entry, llvm::Align(8));
            auto* push_fn = get_runtime_fn("keel_evidence_ctx_push", llvm::Type::getVoidTy(ctx_),
                                           {pty, pty, pty});
            builder_.CreateCall(push_fn, {frame, cleanup, entry});
            fctx.cleanups.push_back({CBPIR_NONE, 0, PirCleanupEntry::Kind::CtxPop, frame, cleanup});
            return true;
        };

        if (ins.opcode == CBPIR_OP_MEM_OP) {
            if (ins.op2 == CBPIR_MEM_POP) {
                auto* fn = get_runtime_fn("keel_mem_pop", llvm::Type::getVoidTy(ctx_), {});
                builder_.CreateCall(fn, {});
            } else if (ins.op2 == CBPIR_MEM_CTX_PUSH) {
                if (!push_ctx_args(targs, (ins.flags & CBPIR_IF_AUX_A) != 0u)) return false;
            } else if (ins.op2 == CBPIR_MEM_CTX_POP) {
                // Popped via CtxPop cleanup entry.
            } else if (!targs.empty() && targs[0].tag == CBPIR_XTAG_VALUE) {
                PirVal mv{};
                if (!eval_val(fctx, targs[0].payload, mv, err)) return false;
                auto* fn = get_runtime_fn("keel_mem_push", llvm::Type::getVoidTy(ctx_), {types_.ptr_type()});
                llvm::Value* p = mv.v->getType()->isPointerTy() ? mv.v : builder_.CreateIntToPtr(mv.v, types_.ptr_type());
                builder_.CreateCall(fn, {p});
            }
            out = {};
            return true;
        }
        const size_t base_cleanups = fctx.cleanups.size();
        uint32_t body_blk = CBPIR_NONE;
        if (ins.opcode == CBPIR_OP_WITH_CTX) {
            if (!push_ctx_args(targs, false)) return false;
        }
        for (const auto& a : targs) {
            if (a.tag == CBPIR_XTAG_BLOCK) {
                body_blk = a.payload;
            } else if (ins.opcode == CBPIR_OP_WITH_MEM && a.tag == CBPIR_XTAG_VALUE) {
                PirVal mv{};
                if (!eval_val(fctx, a.payload, mv, err)) return false;
                llvm::Value* p = mv.v->getType()->isPointerTy() ? mv.v : builder_.CreateIntToPtr(mv.v, types_.ptr_type());
                auto* push_fn = get_runtime_fn("keel_mem_push", llvm::Type::getVoidTy(ctx_), {types_.ptr_type()});
                builder_.CreateCall(push_fn, {p});
                fctx.cleanups.push_back({CBPIR_NONE, 0, PirCleanupEntry::Kind::MemPop, nullptr, nullptr});
            } else if (ins.opcode == CBPIR_OP_WITH_EXPR && a.tag == CBPIR_XTAG_VALUE &&
                       a.payload < fctx.pod->insts_len) {
                const auto& sub = view_.insts[fctx.pod->insts_start + a.payload];
                if (sub.opcode == CBPIR_OP_MEM_OP) {
                    std::vector<TaggedArg> sub_args;
                    if (!parse_tagged_args(sub.op0, sub.op1, sub_args, err)) return false;
                    if (sub.op2 == CBPIR_MEM_PUSH && !sub_args.empty() && sub_args[0].tag == CBPIR_XTAG_VALUE) {
                        PirVal mv{};
                        if (!eval_val(fctx, sub_args[0].payload, mv, err)) return false;
                        llvm::Value* p = mv.v->getType()->isPointerTy() ? mv.v : builder_.CreateIntToPtr(mv.v, types_.ptr_type());
                        auto* push_fn = get_runtime_fn("keel_mem_push", llvm::Type::getVoidTy(ctx_), {types_.ptr_type()});
                        builder_.CreateCall(push_fn, {p});
                        fctx.cleanups.push_back({CBPIR_NONE, 0, PirCleanupEntry::Kind::MemPop, nullptr, nullptr});
                    } else if (sub.op2 == CBPIR_MEM_CTX_PUSH) {
                        if (!push_ctx_args(sub_args, false)) return false;
                    }
                }
            }
        }
        PirVal res{};
        const bool has_res = (ins.opcode == CBPIR_OP_WITH_EXPR) && !types_.is_void(ins.type_id);
        if (body_blk != CBPIR_NONE) {
            if (!lower_structured_block(fctx, body_blk, has_res ? &res : nullptr, err)) return false;
        }
        if (!emit_cleanups_to(fctx, base_cleanups, err)) return false;
        fctx.cleanups.resize(base_cleanups);
        record_ssa(res);
        return true;
    }

    case CBPIR_OP_FMT_SPEC: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        auto* i8_ty = llvm::Type::getInt8Ty(ctx_);
        auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
        auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
        auto* f64_ty = llvm::Type::getDoubleTy(ctx_);
        auto* void_ty = llvm::Type::getVoidTy(ctx_);
        auto* ptr_ty = types_.ptr_type();
        auto* word_ty = types_.word_type();
        auto* buf_new = get_runtime_fn("keel_buf_new", i64_ty, {});
        auto* buf_as_str = get_runtime_fn("keel_buf_as_str", ptr_ty, {i64_ty});
        auto* buf_len = get_runtime_fn("keel_buf_byte_len", word_ty, {i64_ty});
        auto* buf_span = get_runtime_fn("keel_buf_push_span", void_ty, {i64_ty, ptr_ty, word_ty});
        auto* buf_byte = get_runtime_fn("keel_buf_push_byte", void_ty, {i64_ty, i64_ty});
        auto* str_copy = get_runtime_fn("keel_str_value_copy", void_ty, {ptr_ty, ptr_ty, word_ty, i32_ty});
        auto* strlen_fn = get_runtime_fn("strlen", word_ty, {ptr_ty});
        auto* buf = create_coerced_call(buf_new, {});

        const size_t base_cleanups = fctx.cleanups.size();
        fctx.cleanups.push_back({CBPIR_NONE, 0, PirCleanupEntry::Kind::BufFree, buf, nullptr});

        auto push_number = [&](llvm::Value* arg, std::string_view fmt, bool fp, bool default_fp) {
            constexpr unsigned capacity = 384;
            auto*& temp = fctx.format_scratch;
            if (!temp) temp = create_entry_alloca(fctx, llvm::ArrayType::get(i8_ty, capacity), 1, "fmt.tmp");
            builder_.CreateLifetimeStart(temp);
            auto* snp = get_runtime_fn(config_.is_wasm ? "snprintf" : "keel_format_snprintf",
                                       i32_ty, {ptr_ty, word_ty, ptr_ty}, true);
            auto* n = builder_.CreateCall(snp->getFunctionType(), snp,
                {temp, llvm::ConstantInt::get(word_ty, capacity), get_c_string_global(fmt), arg});
            // snprintf counts bytes that would have been written. Only an error
            // needs the old C-string scan to recover a partially written prefix.
            auto* formatted = builder_.GetInsertBlock();
            auto* error = llvm::BasicBlock::Create(ctx_, "fmt.error", fctx.fn);
            auto* append = llvm::BasicBlock::Create(ctx_, "fmt.append", fctx.fn);
            auto* count = builder_.CreateZExtOrTrunc(builder_.CreateBinaryIntrinsic(
                llvm::Intrinsic::umin, n, builder_.getInt32(capacity - 1)), word_ty);
            builder_.CreateCondBr(builder_.CreateICmpSLT(n, builder_.getInt32(0)), error, append);
            builder_.SetInsertPoint(error);
            auto* prefix = create_coerced_call(strlen_fn, {temp});
            builder_.CreateBr(append);
            builder_.SetInsertPoint(append);
            auto* length = builder_.CreatePHI(word_ty, 2);
            length->addIncoming(count, formatted);
            length->addIncoming(prefix, error);
            llvm::Value *text = temp, *len = length;
            auto substitute = [&](llvm::Value* cond, std::string_view literal) {
                text = builder_.CreateSelect(cond, get_c_string_global(literal), text);
                len = builder_.CreateSelect(cond, llvm::ConstantInt::get(word_ty, literal.size()), len);
            };
            if (default_fp) substitute(builder_.CreateICmpEQ(builder_.CreateBitCast(arg, i64_ty),
                                                             builder_.getInt64(1ULL << 63)), "-0.0");
            if (fp) substitute(builder_.CreateFCmpUNO(arg, arg), "nan");
            create_coerced_call(buf_span, {buf, text, len});
            builder_.CreateLifetimeEnd(temp);
        };

        size_t ti = 0u;
        while (ti < targs.size()) {
            // 1. Static literal piece
            if (targs[ti].tag == CBPIR_XTAG_CONST && targs[ti].payload < view_.const_count) {
                const auto& c = view_.consts[targs[ti].payload];
                if (c.bits_or_off + c.len_or_hi <= view_.strtab_len && c.len_or_hi > 0u) {
                    std::string_view piece(view_.strtab + c.bits_or_off, c.len_or_hi);
                    auto* gv = get_c_string_global(piece);
                    create_coerced_call(buf_span, {buf, gv, llvm::ConstantInt::get(word_ty, piece.size())});
                }
            }
            ti += 1u;
            if (ti + 1u >= targs.size()) break;

            // 2. Spec + Value pair
            std::string spec;
            if (targs[ti].tag == CBPIR_XTAG_SYM) {
                spec = std::string(view_.sym_str(targs[ti].payload));
            } else if (targs[ti].tag == CBPIR_XTAG_CONST && targs[ti].payload < view_.const_count) {
                const auto& sc = view_.consts[targs[ti].payload];
                if (sc.bits_or_off + sc.len_or_hi <= view_.strtab_len) {
                    spec = std::string(view_.strtab + sc.bits_or_off, sc.len_or_hi);
                }
            }
            if (spec == "-") spec.clear();
            PirVal item{};
            if (!eval_val(fctx, targs[ti + 1u].payload, item, err)) return false;
            if (is_block_terminated()) {
                fctx.cleanups.resize(base_cleanups);
                out = {};
                return true;
            }
            ti += 2u;

            if (!item.v) continue;
            const auto* it_raw = types_.raw_type(item.type_id);
            if (types_.is_text(item.type_id)) {
                llvm::Value* data = nullptr;
                if (!emit_string_view(fctx, item, data, err)) return false;
                PirVal ilen{};
                if (!emit_slice_len(fctx, item, ilen, err)) return false;
                if (spec == "?") {
                    create_coerced_call(buf_byte, {buf, llvm::ConstantInt::get(i64_ty, 34)});
                    create_coerced_call(buf_span, {buf, data, ilen.v});
                    create_coerced_call(buf_byte, {buf, llvm::ConstantInt::get(i64_ty, 34)});
                } else {
                    create_coerced_call(buf_span, {buf, data, ilen.v});
                }
            } else if (item.v->getType()->isIntegerTy(1)) {
                auto* yes = get_c_string_global("true");
                auto* no = get_c_string_global("false");
                auto* p = builder_.CreateSelect(item.v, yes, no);
                auto* l = builder_.CreateSelect(item.v, llvm::ConstantInt::get(word_ty, 4),
                                                llvm::ConstantInt::get(word_ty, 5));
                create_coerced_call(buf_span, {buf, p, l});
            } else if (it_raw && it_raw->kind == CBPIR_TY_CHAR) {
                llvm::Value* ch = item.v;
                if (ch->getType() != i32_ty) ch = builder_.CreateZExtOrTrunc(ch, i32_ty);
                if (spec == "?") create_coerced_call(buf_byte, {buf, llvm::ConstantInt::get(i64_ty, 39)});
                auto* done_bb = llvm::BasicBlock::Create(ctx_, "fmt.ch.done." + std::to_string(fctx.tmp_counter++), fctx.fn);
                const uint32_t limits[3] = {127u, 2047u, 65535u};
                const uint32_t prefixes[4] = {0u, 192u, 224u, 240u};
                for (unsigned n = 0; n < 4; ++n) {
                    auto* b_bb = llvm::BasicBlock::Create(ctx_, "fmt.ch.b." + std::to_string(fctx.tmp_counter++), fctx.fn);
                    llvm::BasicBlock* nxt_bb = nullptr;
                    if (n < 3u) {
                        nxt_bb = llvm::BasicBlock::Create(ctx_, "fmt.ch.n." + std::to_string(fctx.tmp_counter++), fctx.fn);
                        builder_.CreateCondBr(builder_.CreateICmpULE(ch, llvm::ConstantInt::get(i32_ty, limits[n])), b_bb, nxt_bb);
                    } else {
                        builder_.CreateBr(b_bb);
                    }
                    builder_.SetInsertPoint(b_bb);
                    llvm::Value* first = builder_.CreateLShr(ch, llvm::ConstantInt::get(i32_ty, n * 6u));
                    first = builder_.CreateOr(first, llvm::ConstantInt::get(i32_ty, prefixes[n]));
                    create_coerced_call(buf_byte, {buf, builder_.CreateZExt(first, i64_ty)});
                    for (unsigned k = n; k > 0u; --k) {
                        llvm::Value* sh = builder_.CreateLShr(ch, llvm::ConstantInt::get(i32_ty, (k - 1u) * 6u));
                        llvm::Value* ck = builder_.CreateOr(builder_.CreateAnd(sh, llvm::ConstantInt::get(i32_ty, 63u)),
                                                            llvm::ConstantInt::get(i32_ty, 128u));
                        create_coerced_call(buf_byte, {buf, builder_.CreateZExt(ck, i64_ty)});
                    }
                    builder_.CreateBr(done_bb);
                    if (nxt_bb) builder_.SetInsertPoint(nxt_bb);
                }
                builder_.SetInsertPoint(done_bb);
                if (spec == "?") create_coerced_call(buf_byte, {buf, llvm::ConstantInt::get(i64_ty, 39)});
            } else if (it_raw && it_raw->kind == CBPIR_TY_ENUM) {
                llvm::Value* tag = item.v->getType()->isStructTy()
                                       ? builder_.CreateExtractValue(item.v, {0u})
                                       : item.v;
                if (!tag || !tag->getType()->isIntegerTy()) {
                    err = "cbpir: enum format operand has non-integer tag";
                    return false;
                }
                const bool has_variants =
                    it_raw->extra_len > 0u &&
                    static_cast<size_t>(it_raw->extra_start) + static_cast<size_t>(it_raw->extra_len) <=
                        view_.variant_count;
                if (has_variants && spec != "x" && spec != "X") {
                    auto* tag_int_ty = llvm::cast<llvm::IntegerType>(tag->getType());
                    auto* done_bb = llvm::BasicBlock::Create(
                        ctx_, "fmt.enum.done." + std::to_string(fctx.tmp_counter++), fctx.fn);
                    auto* def_bb = llvm::BasicBlock::Create(
                        ctx_, "fmt.enum.def." + std::to_string(fctx.tmp_counter++), fctx.fn);
                    auto* sw = builder_.CreateSwitch(tag, def_bb, it_raw->extra_len);
                    auto* ptr_phi = llvm::PHINode::Create(ptr_ty, it_raw->extra_len + 1u, "fmt.enum.ptr", done_bb);
                    auto* len_phi = llvm::PHINode::Create(word_ty, it_raw->extra_len + 1u, "fmt.enum.len", done_bb);
                    std::unordered_set<uint64_t> seen_tags;
                    for (uint32_t vi = 0; vi < it_raw->extra_len; ++vi) {
                        const auto& v = view_.variants[it_raw->extra_start + vi];
                        if (!seen_tags.insert(static_cast<uint64_t>(v.tag)).second) continue;
                        std::string_view vname = view_.sym_str(v.name_sym);
                        if (vname.empty()) vname = "?";
                        auto* case_bb = llvm::BasicBlock::Create(
                            ctx_, "fmt.enum.case." + std::to_string(fctx.tmp_counter++), fctx.fn);
                        sw->addCase(llvm::ConstantInt::get(tag_int_ty, v.tag), case_bb);
                        builder_.SetInsertPoint(case_bb);
                        auto* gv = get_c_string_global(vname);
                        builder_.CreateBr(done_bb);
                        ptr_phi->addIncoming(gv, case_bb);
                        len_phi->addIncoming(llvm::ConstantInt::get(word_ty, vname.size()), case_bb);
                    }
                    builder_.SetInsertPoint(def_bb);
                    auto* unk = get_c_string_global("?");
                    builder_.CreateBr(done_bb);
                    ptr_phi->addIncoming(unk, def_bb);
                    len_phi->addIncoming(llvm::ConstantInt::get(word_ty, 1u), def_bb);
                    builder_.SetInsertPoint(done_bb);
                    create_coerced_call(buf_span, {buf, ptr_phi, len_phi});
                } else {
                    llvm::Value* arg = tag;
                    if (arg->getType() != i64_ty) arg = builder_.CreateZExtOrTrunc(arg, i64_ty);
                    push_number(arg, spec == "x" ? "%llx" : spec == "X" ? "%llX" : "%llu", false, false);
                }
            } else {
                const bool is_fp = types_.is_float(item.type_id) || item.v->getType()->isFloatingPointTy();
                const bool is_signed = !is_fp && !types_.is_unsigned(item.type_id) && spec != "x" && spec != "X";
                llvm::Value* arg = item.v;
                if (is_fp) {
                    if (arg->getType() != f64_ty) arg = builder_.CreateFPExt(arg, f64_ty);
                } else if (arg->getType()->isPointerTy()) {
                    arg = builder_.CreatePtrToInt(arg, i64_ty);
                } else if (arg->getType()->isIntegerTy() && arg->getType() != i64_ty) {
                    arg = is_signed ? builder_.CreateSExtOrTrunc(arg, i64_ty)
                                    : builder_.CreateZExtOrTrunc(arg, i64_ty);
                } else if (!arg->getType()->isIntegerTy()) {
                    err = "cbpir: unsupported non-scalar operand in format specifier";
                    return false;
                }
                if (config_.is_wasm && !is_fp && is_signed) {
                    auto* push_i64 = get_runtime_fn("keel_buf_push_i64", void_ty, {i64_ty, i64_ty});
                    create_coerced_call(push_i64, {buf, arg});
                } else {
                    bool has_prec = false;
                    std::string fmt;
                    if (is_fp) {
                        if (spec.empty() || spec == "?") {
                            fmt = "%.17g";
                        } else {
                            uint32_t precision = 0u;
                            if (!parse_fp_format_precision(spec, precision)) {
                                err = "cbpir: invalid floating-point format specifier '" + spec + "'";
                                return false;
                            }
                            has_prec = true;
                            fmt = "%." + std::to_string(precision) + "f";
                        }
                    } else if (spec == "x") {
                        fmt = "%llx";
                    } else if (spec == "X") {
                        fmt = "%llX";
                    } else if (is_signed) {
                        fmt = "%lld";
                    } else {
                        fmt = "%llu";
                    }
                    push_number(arg, fmt, is_fp, is_fp && !has_prec);
                }
            }
        }

        llvm::Value* txt = create_coerced_call(buf_as_str, {buf});
        if (!txt->getType()->isPointerTy()) txt = builder_.CreateIntToPtr(txt, ptr_ty);
        llvm::Value* len = create_coerced_call(buf_len, {buf});
        if (len->getType() != word_ty) len = builder_.CreateZExtOrTrunc(len, word_ty);
        PirPlace out_slot = alloc_local(fctx, ins.type_id, err, "fmt.out");
        create_coerced_call(str_copy, {out_slot.ptr, txt, len, llvm::ConstantInt::get(i32_ty, 0)});
        if (!emit_cleanups_to(fctx, base_cleanups, err)) return false;
        fctx.cleanups.resize(base_cleanups);
        record_ssa({builder_.CreateAlignedLoad(types_.text_type(), out_slot.ptr, llvm::Align(out_slot.align)),
                    ins.type_id, 0});
        return true;
    }


    default:
        handled = false;
        return true;
    }
}

} // namespace kova::pir
