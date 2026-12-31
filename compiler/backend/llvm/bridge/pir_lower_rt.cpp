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

const char* c_abi_unsupported_internal_type_name(uint8_t kind) noexcept {
    switch (kind) {
    case CBPIR_TY_INVALID:        return "invalid";
    case CBPIR_TY_MEM:            return "mem";
    case CBPIR_TY_INTERNAL_ERROR: return "internal_error";
    case CBPIR_TY_UNKNOWN:        return "unknown";
    case CBPIR_TY_TRAIT:          return "trait";
    case CBPIR_TY_ERRUNION:       return "errunion";
    default:                      return (kind >= CBPIR_TY_COUNT) ? "out_of_range" : nullptr;
    }
}

bool is_c_abi_scalar_kind(uint8_t kind) noexcept {
    switch (kind) {
    case CBPIR_TY_BOOL: case CBPIR_TY_I8: case CBPIR_TY_I16: case CBPIR_TY_I32: case CBPIR_TY_I64:
    case CBPIR_TY_U8: case CBPIR_TY_U16: case CBPIR_TY_U32: case CBPIR_TY_U64:
    case CBPIR_TY_ISIZE: case CBPIR_TY_USIZE: case CBPIR_TY_F32: case CBPIR_TY_F64:
    case CBPIR_TY_CHAR: case CBPIR_TY_PTR: case CBPIR_TY_PTR_MUT: case CBPIR_TY_REF:
    case CBPIR_TY_FNPTR: return true;
    default: return false;
    }
}

inline uint64_t c_abi_byval_align(bool is_sysv, uint64_t layout_align) noexcept {
    return is_sysv ? std::max<uint64_t>(8u, layout_align) : std::max<uint64_t>(1u, layout_align);
}

bool validate_c_abi_type(const PirTypeCache& types, const CbpirView& view,
                         uint32_t type_id, std::string& err) {
    struct Validator {
        const PirTypeCache& types;
        const CbpirView& view;
        std::string& err;
        std::vector<uint8_t> color;
        std::vector<uint32_t> pending;

        bool visit(uint32_t tid, unsigned depth) {
            if (depth > 96u) { err = "cbpir: recursive C ABI type"; return false; }
            if (tid == CBPIR_NONE) return true;
            const auto* t = types.raw_type(tid);
            if (!t) { err = "cbpir: invalid C ABI type id"; return false; }
            if (color[tid] == 2u) return true;
            if (color[tid] == 1u) { err = "cbpir: recursive C ABI type"; return false; }
            if (t->kind == CBPIR_TY_VOID || t->kind == CBPIR_TY_STRING || t->kind == CBPIR_TY_BYTES) {
                color[tid] = 2u;
                return true;
            }
            if (const char* bad = c_abi_unsupported_internal_type_name(t->kind)) {
                err = std::string("cbpir: unsupported internal type in C ABI: ") + bad;
                return false;
            }
            color[tid] = 1u;
            bool ok = true;
            switch (t->kind) {
            case CBPIR_TY_PTR: case CBPIR_TY_PTR_MUT: case CBPIR_TY_REF:
            case CBPIR_TY_SLICE: case CBPIR_TY_SLICE_MUT:
                pending.push_back(t->first);
                break;
            case CBPIR_TY_ARRAY: case CBPIR_TY_OPT:
                ok = visit(t->first, depth + 1u);
                break;
            case CBPIR_TY_RES:
                ok = visit(t->first, depth + 1u) && visit(t->second, depth + 1u);
                break;
            case CBPIR_TY_STRUCT:
                if ((t->flags & CBPIR_TYF_C_ARRAY) != 0u) {
                    ok = visit(t->first, depth + 1u);
                } else if (static_cast<size_t>(t->extra_start) + t->extra_len > view.field_count) {
                    err = "cbpir: struct field range out of bounds";
                    ok = false;
                } else {
                    for (uint32_t fi = 0; ok && fi < t->extra_len; ++fi)
                        ok = visit(view.fields[t->extra_start + fi].type_id, depth + 1u);
                }
                break;
            case CBPIR_TY_ENUM:
                if (static_cast<size_t>(t->extra_start) + t->extra_len > view.variant_count) {
                    err = "cbpir: enum variant range out of bounds";
                    ok = false;
                } else {
                    for (uint32_t vi = 0; ok && vi < t->extra_len; ++vi) {
                        const auto& v = view.variants[t->extra_start + vi];
                        if (static_cast<size_t>(v.params_start) + v.params_len > view.field_count) {
                            err = "cbpir: enum variant payload range out of bounds";
                            ok = false;
                            break;
                        }
                        for (uint32_t pi = 0; ok && pi < v.params_len; ++pi)
                            ok = visit(view.fields[v.params_start + pi].type_id, depth + 1u);
                    }
                }
                break;
            default:
                break;
            }
            if (!ok) return false;
            color[tid] = 2u;
            return true;
        }
    };
    Validator v{types, view, err, std::vector<uint8_t>(view.type_count, 0u), {type_id}};
    while (!v.pending.empty()) {
        const uint32_t root = v.pending.back();
        v.pending.pop_back();
        if (!v.visit(root, 0u)) return false;
    }
    return true;
}

template <typename Target, typename ArgT>
bool apply_c_abi_target_attrs(Target* target, bool is_call_site, bool is_sysv,
                              llvm::LLVMContext& ctx, PirTypeCache& types,
                              bool ret_is_void, uint64_t sret_align,
                              const ArgT& ret_abi, const std::vector<ArgT>& param_abis,
                              std::string& err) {
    if (ret_abi.extend != llvm::Attribute::None && !ret_is_void) target->addRetAttr(ret_abi.extend);
    unsigned idx = 0u;
    if (ret_abi.mode == decltype(ret_abi.mode)::Sret) {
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
    for (const auto& pa : param_abis) {
        if (pa.mode == decltype(pa.mode)::Byval) {
            llvm::Type* bty = types.get_type(pa.orig_type_id, err);
            if (!bty) return false;
            if (idx < target->arg_size()) {
                const uint64_t al = c_abi_byval_align(is_sysv, pa.layout.align);
                target->addParamAttr(idx, llvm::Attribute::getWithByValType(ctx, bty));
                target->addParamAttr(idx, llvm::Attribute::getWithAlignment(ctx, llvm::Align(al)));
            }
            idx += 1u;
        } else if (pa.mode == decltype(pa.mode)::CallerCopy) {
            idx += 1u;
        } else {
            if (pa.pieces.size() == 1u && pa.extend != llvm::Attribute::None && idx < target->arg_size())
                target->addParamAttr(idx, pa.extend);
            idx += static_cast<unsigned>(pa.pieces.size());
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

PirLowerer::CAbiFamily PirLowerer::c_abi_family() const noexcept {
    if (config_.is_wasm) return CAbiFamily::Wasm;
    if (starts_with(config_.triple, "aarch64") || starts_with(config_.triple, "arm64")) return CAbiFamily::Aapcs64;
    return config_.is_windows ? CAbiFamily::Win64 : CAbiFamily::SysV;
}

bool PirLowerer::collect_c_abi_leaves(uint32_t type_id, uint64_t offset,
                                      std::vector<CAbiLeaf>& leaves, size_t limit,
                                      std::string& err) {
    PirTypeLayout layout{};
    if (!types_.get_layout(type_id, layout, err)) return false;
    if (layout.size == 0u) return true;
    const auto* t = types_.raw_type(type_id);
    if (!t) { err = "cbpir: invalid C ABI type id"; return false; }
    if (const char* bad = c_abi_unsupported_internal_type_name(t->kind)) {
        err = std::string("cbpir: unsupported internal type in C ABI: ") + bad;
        return false;
    }
    const uint64_t ws = config_.pointer_bits / 8u;
    llvm::Type* i8_ty = llvm::Type::getInt8Ty(ctx_);
    if (t->kind == CBPIR_TY_ARRAY ||
        (t->kind == CBPIR_TY_STRUCT && (t->flags & CBPIR_TYF_C_ARRAY) != 0u)) {
        uint64_t count = (t->second < view_.const_count) ? view_.consts[t->second].bits_or_off : 0u;
        PirTypeLayout el{1u, 1u};
        const bool evoid = types_.is_void(t->first);
        if (!evoid && !types_.get_layout(t->first, el, err)) return false;
        if (el.size == 0u) return true;
        for (uint64_t i = 0; i < count && leaves.size() < limit; ++i) {
            if (evoid) leaves.push_back({i8_ty, offset + el.size * i, 1u, 1u});
            else if (!collect_c_abi_leaves(t->first, offset + el.size * i, leaves, limit, err)) return false;
        }
        return true;
    }
    if (t->kind == CBPIR_TY_SLICE || t->kind == CBPIR_TY_SLICE_MUT ||
        t->kind == CBPIR_TY_CLOSURE || t->kind == CBPIR_TY_DYN) {
        llvm::Type* second_ty = (t->kind == CBPIR_TY_SLICE || t->kind == CBPIR_TY_SLICE_MUT)
                                    ? types_.word_type()
                                    : static_cast<llvm::Type*>(types_.ptr_type());
        leaves.push_back({types_.ptr_type(), offset, ws, ws});
        if (leaves.size() < limit) leaves.push_back({second_ty, offset + ws, ws, ws});
        return true;
    }
    if (t->kind == CBPIR_TY_OPT) {
        if (types_.is_nullable_opt(type_id)) return collect_c_abi_leaves(t->first, offset, leaves, limit, err);
        if (types_.is_niche_opt(type_id)) {
            const auto* inner = types_.raw_type(t->first);
            if (inner && inner->kind == CBPIR_TY_BOOL) {
                leaves.push_back({i8_ty, offset, 1u, 1u});
                return true;
            }
            if (inner && inner->kind == CBPIR_TY_ENUM) {
                llvm::Type* tag_ty = types_.get_enum_tag_type(*inner);
                uint64_t tag_sz = std::max<uint64_t>(1u, tag_ty->getIntegerBitWidth() / 8u);
                leaves.push_back({tag_ty, offset, tag_sz, tag_sz});
                return true;
            }
            return collect_c_abi_leaves(t->first, offset, leaves, limit, err);
        }
        leaves.push_back({llvm::Type::getInt1Ty(ctx_), offset, 1u, 1u});
        if (leaves.size() >= limit) return true;
        PirTypeLayout pl{1u, 1u};
        const bool pvoid = types_.is_void(t->first);
        if (!pvoid && !types_.get_layout(t->first, pl, err)) return false;
        uint64_t pa = std::max<uint64_t>(1u, pl.align);
        uint64_t poff = (1u + pa - 1u) & ~(pa - 1u);
        if (pvoid) { leaves.push_back({i8_ty, offset + poff, 1u, 1u}); return true; }
        return collect_c_abi_leaves(t->first, offset + poff, leaves, limit, err);
    }
    if (t->kind == CBPIR_TY_RES) {
        leaves.push_back({llvm::Type::getInt1Ty(ctx_), offset, 1u, 1u});
        if (leaves.size() >= limit) return true;
        PirTypeLayout ok{1u, 1u}, er{1u, 1u};
        const bool ok_void = types_.is_void(t->first), er_void = types_.is_void(t->second);
        if (!ok_void && !types_.get_layout(t->first, ok, err)) return false;
        if (!er_void && !types_.get_layout(t->second, er, err)) return false;
        uint64_t ok_al = std::max<uint64_t>(1u, ok.align), ok_off = (1u + ok_al - 1u) & ~(ok_al - 1u);
        if (ok_void) leaves.push_back({i8_ty, offset + ok_off, 1u, 1u});
        else if (!collect_c_abi_leaves(t->first, offset + ok_off, leaves, limit, err)) return false;
        if (leaves.size() >= limit) return true;
        uint64_t er_al = std::max<uint64_t>(1u, er.align);
        uint64_t er_off = (ok_off + ok.size + er_al - 1u) & ~(er_al - 1u);
        if (er_void) { leaves.push_back({i8_ty, offset + er_off, 1u, 1u}); return true; }
        return collect_c_abi_leaves(t->second, offset + er_off, leaves, limit, err);
    }
    if (t->kind == CBPIR_TY_ENUM) {
        llvm::Type* tag_ty = types_.get_enum_tag_type(*t);
        uint64_t tag_sz = std::max<uint64_t>(1u, tag_ty->getIntegerBitWidth() / 8u);
        uint64_t psize = types_.get_enum_payload_size(type_id, err);
        if (!err.empty()) return false;
        leaves.push_back({tag_ty, offset, tag_sz, tag_sz});
        for (uint64_t i = 0; i < psize && leaves.size() < limit; ++i)
            leaves.push_back({i8_ty, offset + tag_sz + i, 1u, 1u});
        return true;
    }
    if (types_.is_text(type_id)) {
        llvm::Type* wty = types_.word_type();
        for (uint64_t off = 0; off < layout.size && leaves.size() < limit; off += ws)
            leaves.push_back({wty, offset + off, ws, ws});
        return true;
    }
    if (t->kind != CBPIR_TY_STRUCT) {
        llvm::Type* lty = types_.get_type(type_id, err);
        if (!lty) return false;
        leaves.push_back({lty, offset, layout.size, std::max<uint64_t>(1u, layout.align)});
        return true;
    }
    // Physical indices preserve Stage-0 tuple order and account for custom padding.
    const auto* info = types_.get_struct_fields(type_id, err);
    if (!info) return false;
    llvm::Type* st = types_.get_type(type_id, err);
    if (!st) return false;
    auto* body = llvm::cast<llvm::StructType>(st);
    if (info->custom) body = llvm::cast<llvm::StructType>(body->getElementType(0));
    const auto* layout_info = mod_.getDataLayout().getStructLayout(body);
    llvm::SmallVector<const PirStructFieldInfo*, 16> order(body->getNumElements(), nullptr);
    for (const auto& field : info->fields) {
        if (!field.omitted_zst) order[field.phys_index] = &field;
    }
    const std::string_view sname = view_.sym_str(t->name_sym);
    for (const auto* field : order) {
        if (!field) continue;
        const auto pos = layout_info->getElementOffset(field->phys_index).getFixedValue();
        const bool trap_msg =
            (sname == "$isolate.native_trap" && field->name == "message" &&
             types_.is_text(field->type_id));
        const bool fvoid = !trap_msg && types_.is_void(field->type_id);
        if (trap_msg) leaves.push_back({types_.ptr_type(), offset + pos, ws, ws});
        else if (fvoid) leaves.push_back({i8_ty, offset + pos, 1u, 1u});
        else if (!collect_c_abi_leaves(field->type_id, offset + pos, leaves, limit, err)) return false;
        if (leaves.size() >= limit) break;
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

bool PirLowerer::classify_c_abi(uint32_t type_id, bool is_ret, int& gpr_left, int& fpr_left,
                                CAbiArg& out, std::string& err) {
    out = {};
    out.orig_type_id = type_id;
    const CAbiFamily fam = c_abi_family();
    const uint64_t word_size = config_.pointer_bits / 8u;
    if (type_id == CBPIR_NONE) { out.mode = CAbiPass::Direct; out.layout = {0, 1}; return true; }
    const auto* t = types_.raw_type(type_id);
    if (!t) { err = "cbpir: invalid C ABI type id"; return false; }
    if (t->kind == CBPIR_TY_VOID) { out.mode = CAbiPass::Direct; out.layout = {0, 1}; return true; }
    if (t->kind == CBPIR_TY_STRING || t->kind == CBPIR_TY_BYTES) {
        out.mode = CAbiPass::Direct;
        out.is_text = true;
        out.layout = {word_size, word_size};
        out.pieces.push_back({types_.ptr_type(), 0, word_size});
        if (fam == CAbiFamily::SysV && !is_ret && gpr_left > 0) gpr_left -= 1;
        return true;
    }
    if (!validate_c_abi_type(types_, view_, type_id, err)) return false;
    const bool narrow_ext = (fam == CAbiFamily::SysV || fam == CAbiFamily::Wasm ||
                             (fam == CAbiFamily::Aapcs64 && config_.is_macos));
    if (t->kind == CBPIR_TY_OPT && (types_.is_nullable_opt(type_id) || types_.is_niche_opt(type_id))) {
        if (types_.is_niche_opt(type_id)) {
            const auto* inner = types_.raw_type(t->first);
            if (inner && (inner->kind == CBPIR_TY_BOOL || inner->kind == CBPIR_TY_ENUM)) {
                llvm::Type* sty = (inner->kind == CBPIR_TY_BOOL)
                                      ? llvm::Type::getInt8Ty(ctx_)
                                      : types_.get_enum_tag_type(*inner);
                unsigned bits = sty->getIntegerBitWidth();
                uint64_t sz = std::max<uint64_t>(1u, bits / 8u);
                out.mode = CAbiPass::Direct;
                out.layout = {sz, sz};
                if (narrow_ext && (bits == 8u || bits == 16u)) out.extend = llvm::Attribute::ZExt;
                out.pieces.push_back({sty, 0, sz});
                if (fam == CAbiFamily::SysV && !is_ret && gpr_left > 0) gpr_left -= 1;
                return true;
            }
        }
        if (!classify_c_abi(t->first, is_ret, gpr_left, fpr_left, out, err)) return false;
        out.orig_type_id = type_id;
        return true;
    }
    if (t->kind == CBPIR_TY_ENUM) {
        uint64_t psize = types_.get_enum_payload_size(type_id, err);
        if (!err.empty()) return false;
        if (psize == 0u) {
            llvm::Type* tag_ty = types_.get_enum_tag_type(*t);
            unsigned bits = tag_ty->getIntegerBitWidth();
            uint64_t sz = std::max<uint64_t>(1u, bits / 8u);
            out.mode = CAbiPass::Direct;
            out.enum_tag_ty = tag_ty;
            out.layout = {sz, sz};
            if (narrow_ext && (bits == 8u || bits == 16u)) out.extend = llvm::Attribute::ZExt;
            out.pieces.push_back({tag_ty, 0, sz});
            if (fam == CAbiFamily::SysV && !is_ret && gpr_left > 0) gpr_left -= 1;
            return true;
        }
    }
    PirTypeLayout layout{};
    if (!types_.get_layout(type_id, layout, err)) return false;
    out.layout = layout;
    if (layout.size == 0u) { out.mode = CAbiPass::Direct; return true; }
    if (t->kind == CBPIR_TY_STRUCT && (t->flags & CBPIR_TYF_TRANSPARENT)) {
        uint32_t inner_tid;
        if (!transparent_field(types_, type_id, inner_tid, nullptr, err)) return false;
        if (!classify_c_abi(inner_tid, is_ret, gpr_left, fpr_left, out, err)) return false;
        out.orig_type_id = type_id;
        return true;
    }
    llvm::Type* llvm_ty = types_.get_type(type_id, err);
    if (!llvm_ty) return false;
    if (is_c_abi_scalar_kind(t->kind)) {
        out.mode = CAbiPass::Direct;
        if (t->kind == CBPIR_TY_BOOL) {
            if (narrow_ext || fam == CAbiFamily::Win64) out.extend = llvm::Attribute::ZExt;
        } else if (types_.is_integer(type_id)) {
            unsigned bits = types_.integer_bits(type_id);
            if (narrow_ext && (bits == 8u || bits == 16u))
                out.extend = types_.is_unsigned(type_id) ? llvm::Attribute::ZExt : llvm::Attribute::SExt;
        }
        out.pieces.push_back({llvm_ty, 0, layout.size});
        if (fam == CAbiFamily::SysV && !is_ret) {
            if (types_.is_float(type_id)) { if (fpr_left > 0) fpr_left -= 1; }
            else if (gpr_left > 0) { gpr_left -= 1; }
        }
        return true;
    }
    const bool is_i128 = (t->kind == CBPIR_TY_I128 || t->kind == CBPIR_TY_U128);
    auto indirect_mode = [&]() -> CAbiPass {
        if (is_ret) return CAbiPass::Sret;
        return (fam == CAbiFamily::SysV || fam == CAbiFamily::Wasm) ? CAbiPass::Byval : CAbiPass::CallerCopy;
    };
    if (fam == CAbiFamily::Win64) {
        if (layout.size <= 8u && (layout.size & (layout.size - 1u)) == 0u) {
            out.mode = CAbiPass::Direct;
            out.pieces.push_back({llvm::Type::getIntNTy(ctx_, static_cast<unsigned>(layout.size * 8u)), 0, layout.size});
        } else {
            out.mode = indirect_mode();
        }
        return true;
    }
    if (fam == CAbiFamily::Wasm && is_i128) {
        out.mode = CAbiPass::Direct;
        out.pieces.push_back({llvm_ty, 0, layout.size});
        return true;
    }
    if ((fam == CAbiFamily::SysV && layout.size > 16u) ||
        (fam == CAbiFamily::Aapcs64 && layout.size > 32u)) {
        out.mode = indirect_mode();
        if (out.mode == CAbiPass::Sret && fam == CAbiFamily::SysV && gpr_left > 0) gpr_left -= 1;
        return true;
    }
    std::vector<CAbiLeaf> leaves;
    if (!collect_c_abi_leaves(type_id, 0, leaves, fam == CAbiFamily::Wasm ? 2u : 32u, err)) return false;
    if (fam == CAbiFamily::Wasm) {
        if (leaves.size() == 1u && leaves[0].offset == 0u && leaves[0].size == layout.size &&
            !leaves[0].llvm_ty->isIntegerTy(128)) {
            out.mode = CAbiPass::Direct;
            out.pieces.push_back({leaves[0].llvm_ty, 0, leaves[0].size});
        } else {
            out.mode = indirect_mode();
        }
        return true;
    }
    if (fam == CAbiFamily::Aapcs64) {
        if (!leaves.empty() && leaves.size() <= 4u) {
            llvm::Type* first_ty = leaves[0].llvm_ty;
            bool hfa = (first_ty->isFloatTy() || first_ty->isDoubleTy()) &&
                       leaves[0].size * leaves.size() == layout.size;
            for (size_t i = 0; hfa && i < leaves.size(); ++i)
                hfa = (leaves[i].llvm_ty == first_ty && leaves[i].offset == i * leaves[0].size);
            if (hfa) {
                llvm::Type* phys = is_ret ? llvm_ty : llvm::ArrayType::get(first_ty, leaves.size());
                out.mode = CAbiPass::Direct;
                out.pieces.push_back({phys, 0, layout.size});
                return true;
            }
        }
        if (layout.size > 16u) { out.mode = indirect_mode(); return true; }
        out.mode = CAbiPass::Direct;
        if (layout.size <= 8u) {
            uint64_t sz = is_ret ? layout.size : 8u;
            out.pieces.push_back({llvm::Type::getIntNTy(ctx_, static_cast<unsigned>(sz * 8u)), 0, sz});
        } else {
            llvm::Type* pty = (layout.align >= 16u)
                                  ? static_cast<llvm::Type*>(llvm::Type::getInt128Ty(ctx_))
                                  : static_cast<llvm::Type*>(llvm::ArrayType::get(llvm::Type::getInt64Ty(ctx_), 2));
            out.pieces.push_back({pty, 0, 16u});
        }
        return true;
    }
    // SysV x86_64
    for (const auto& leaf : leaves) {
        if (leaf.align > 1u && (leaf.offset % leaf.align) != 0u) {
            out.mode = indirect_mode();
            if (out.mode == CAbiPass::Sret && gpr_left > 0) gpr_left -= 1;
            return true;
        }
    }
    int need_gpr = 0, need_fpr = 0;
    for (uint64_t byte = 0; byte < layout.size; byte += 8u) {
        bool has_int = false;
        int singles = 0;
        llvm::Type* fp_ty = nullptr;
        uint64_t end = byte;
        for (const auto& leaf : leaves) {
            if (leaf.offset >= byte + 8u || leaf.offset + leaf.size <= byte) continue;
            end = std::max(end, leaf.offset + leaf.size);
            if (leaf.llvm_ty->isFloatTy() || leaf.llvm_ty->isDoubleTy()) {
                fp_ty = leaf.llvm_ty;
                if (leaf.llvm_ty->isFloatTy()) singles += 1;
            } else {
                has_int = true;
            }
        }
        if (has_int) {
            uint64_t sz = std::min<uint64_t>(8u, end - byte);
            out.pieces.push_back({llvm::Type::getIntNTy(ctx_, static_cast<unsigned>(sz * 8u)), byte, sz});
            need_gpr += 1;
        } else if (fp_ty) {
            llvm::Type* phys = (singles == 2)
                                   ? static_cast<llvm::Type*>(llvm::FixedVectorType::get(llvm::Type::getFloatTy(ctx_), 2))
                                   : fp_ty;
            out.pieces.push_back({phys, byte, phys->isFloatTy() ? 4u : 8u});
            need_fpr += 1;
        }
    }
    if (!is_ret && (gpr_left < need_gpr || fpr_left < need_fpr)) {
        out.pieces.clear();
        out.mode = CAbiPass::Byval;
        return true;
    }
    if (!is_ret) { gpr_left -= need_gpr; fpr_left -= need_fpr; }
    if (is_i128) { out.pieces.clear(); out.pieces.push_back({llvm_ty, 0, layout.size}); }
    out.mode = CAbiPass::Direct;
    return true;
}

llvm::Type* PirLowerer::c_abi_ret_llvm_type(const CAbiArg& arg) {
    if (arg.mode == CAbiPass::Sret || arg.pieces.empty()) return llvm::Type::getVoidTy(ctx_);
    if (arg.pieces.size() == 1u) return arg.pieces[0].llvm_ty;
    llvm::SmallVector<llvm::Type*, 4> elem_tys;
    for (const auto& p : arg.pieces) elem_tys.push_back(p.llvm_ty);
    return llvm::StructType::get(ctx_, elem_tys, false);
}

bool PirLowerer::build_c_abi_fn_type(const CbpirFuncDecl& f, bool /*include_attrs*/,
                                     llvm::FunctionType*& out_ft, CAbiArg& out_ret,
                                     std::vector<CAbiArg>& out_params, std::string& err) {
    int gpr_left = 6, fpr_left = 8;
    if (!classify_c_abi(f.ret_type, true, gpr_left, fpr_left, out_ret, err)) return false;
    if (static_cast<size_t>(f.params_start) + f.params_len > view_.field_count) {
        err = "cbpir: function param range out of bounds"; return false;
    }
    llvm::Type* ret_ty = c_abi_ret_llvm_type(out_ret);
    llvm::SmallVector<llvm::Type*, 12> param_tys;
    if (out_ret.mode == CAbiPass::Sret) param_tys.push_back(types_.ptr_type());
    out_params.clear();
    out_params.reserve(f.params_len);
    for (uint32_t pi = 0; pi < f.params_len; ++pi) {
        CAbiArg pa{};
        if (!classify_c_abi(view_.fields[f.params_start + pi].type_id, false, gpr_left, fpr_left, pa, err))
            return false;
        if (pa.mode != CAbiPass::Direct) param_tys.push_back(types_.ptr_type());
        else for (const auto& piece : pa.pieces) param_tys.push_back(piece.llvm_ty);
        out_params.push_back(std::move(pa));
    }
    out_ft = llvm::FunctionType::get(ret_ty, param_tys, false);
    return true;
}

bool PirLowerer::build_c_abi_fn_type(uint32_t ret_tid, const uint32_t* param_tids, uint32_t n,
                                     llvm::FunctionType*& out_ft, CAbiArg& out_ret,
                                     std::vector<CAbiArg>& out_params, std::string& err) {
    int gpr_left = 6, fpr_left = 8;
    if (!classify_c_abi(ret_tid, true, gpr_left, fpr_left, out_ret, err)) return false;
    llvm::Type* ret_ty = c_abi_ret_llvm_type(out_ret);
    llvm::SmallVector<llvm::Type*, 12> param_tys;
    if (out_ret.mode == CAbiPass::Sret) param_tys.push_back(types_.ptr_type());
    out_params.assign(n, CAbiArg{});
    for (uint32_t pi = 0; pi < n; ++pi) {
        if (!classify_c_abi(param_tids[pi], false, gpr_left, fpr_left, out_params[pi], err)) return false;
        if (out_params[pi].mode != CAbiPass::Direct) param_tys.push_back(types_.ptr_type());
        else for (const auto& piece : out_params[pi].pieces) param_tys.push_back(piece.llvm_ty);
    }
    out_ft = llvm::FunctionType::get(ret_ty, param_tys, false);
    return true;
}

void PirLowerer::apply_c_abi_fn_attrs(llvm::Function* fn, const CAbiArg& ret_abi,
                                      const std::vector<CAbiArg>& param_abis) {
    std::string tmp_err;
    (void)apply_c_abi_target_attrs(fn, false, c_abi_family() == CAbiFamily::SysV, ctx_, types_,
                                   fn->getReturnType()->isVoidTy(), ret_abi.layout.align,
                                   ret_abi, param_abis, tmp_err);
}

bool PirLowerer::apply_c_abi_call_attrs(llvm::CallInst* call, uint64_t sret_align,
                                        const CAbiArg& ret_abi, const std::vector<CAbiArg>& param_abis,
                                        std::string& err) {
    return apply_c_abi_target_attrs(call, true, c_abi_family() == CAbiFamily::SysV, ctx_, types_,
                                    call->getType()->isVoidTy(), sret_align,
                                    ret_abi, param_abis, err);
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
    CAbiArg ret_abi{};
    std::vector<CAbiArg> param_abis;
    if (!build_c_abi_fn_type(cf, true, expected_ft, ret_abi, param_abis, err)) return false;

    llvm::SmallVector<llvm::Value*, 12> call_args;
    PirPlace sret_slot{};
    if (ret_abi.mode == CAbiPass::Sret) {
        sret_slot = alloc_local(fctx, cf.ret_type, err, "cabi.sret");
        if (!sret_slot.ptr) return false;
        call_args.push_back(sret_slot.ptr);
    }

    // Text and tag-only enums need value conversions before crossing the ABI.
    const bool ret_is_text = ret_abi.is_text;
    const CAbiFamily fam = c_abi_family();
    auto* i8_ty = llvm::Type::getInt8Ty(ctx_);
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);

    for (uint32_t i = 0; i < ins.op1 && i < param_abis.size(); ++i) {
        PirVal av{};
        if (!eval_val(fctx, view_.extra_u32[ins.op0 + i], av, err)) return false;
        const auto& pa = param_abis[i];
        uint32_t expected_tid = view_.fields[cf.params_start + i].type_id;
        if (!coerce_val(fctx, av, expected_tid, av, err)) {
            err = "extern " + std::string(view_.sym_str(cf.name_sym)) + ": " + err;
            return false;
        }

        if (pa.is_text || pa.enum_tag_ty) {
            llvm::SmallVector<unsigned, 4> path;
            if (!unwrap_transparent_type(av.type_id, path, err)) return false;
            if (!path.empty()) av.v = builder_.CreateExtractValue(av.v, path);
        }
        if (pa.is_text) {
            llvm::Value* p = nullptr;
            if (ret_is_text) {
                if (!emit_string_address(fctx, av, p, err)) return false;
            } else {
                if (!emit_string_as_cstr(fctx, av, p, err)) return false;
            }
            call_args.push_back(p);
        } else if (pa.enum_tag_ty) {
            call_args.push_back(builder_.CreateExtractValue(av.v, {0u}));
        } else if (pa.mode != CAbiPass::Direct) {
            uint64_t al = (pa.mode == CAbiPass::Byval)
                              ? c_abi_byval_align(fam == CAbiFamily::SysV, pa.layout.align)
                              : std::max<uint64_t>(fam == CAbiFamily::Win64 ? 16u : 1u, pa.layout.align);
            llvm::Type* vty = types_.get_type(expected_tid, err);
            if (!vty) return false;
            llvm::Value* slot = create_entry_alloca(fctx, vty, al, "cabi.arg");
            builder_.CreateAlignedStore(av.v, slot, llvm::Align(al));
            call_args.push_back(slot);
        } else if (pa.pieces.size() == 1u && av.v && pa.pieces[0].llvm_ty == av.v->getType()) {
            call_args.push_back(av.v);
        } else if (!pa.pieces.empty()) {
            uint64_t buf_sz = pa.layout.size;
            for (const auto& pc : pa.pieces) buf_sz = std::max(buf_sz, pc.offset + pc.size);
            auto* buf_ty = llvm::ArrayType::get(i8_ty, buf_sz);
            uint64_t al = std::max<uint64_t>(8u, pa.layout.align);
            llvm::Value* slot = create_entry_alloca(fctx, buf_ty, al, "cabi.pack");
            builder_.CreateAlignedStore(llvm::ConstantAggregateZero::get(buf_ty), slot, llvm::Align(al));
            builder_.CreateAlignedStore(av.v, slot, llvm::Align(pa.layout.align));
            for (const auto& pc : pa.pieces) {
                llvm::Value* p = (pc.offset == 0u)
                                     ? slot
                                     : builder_.CreateInBoundsGEP(i8_ty, slot, llvm::ConstantInt::get(i64_ty, pc.offset));
                call_args.push_back(builder_.CreateAlignedLoad(pc.llvm_ty, p, llvm::Align(1)));
            }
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
    if (!apply_c_abi_target_attrs(call, true, fam == CAbiFamily::SysV, ctx_, types_,
                                  call->getType()->isVoidTy(), sret_slot.align,
                                  ret_abi, param_abis, err)) return false;
    if (musttail) call->setTailCallKind(llvm::CallInst::TCK_MustTail);

    uint32_t out_tid = (ins.type_id != CBPIR_NONE) ? ins.type_id : cf.ret_type;
    if (ret_abi.mode == CAbiPass::Sret) {
        llvm::Type* sty = types_.get_type(cf.ret_type, err);
        if (!sty) return false;
        out = {builder_.CreateAlignedLoad(sty, sret_slot.ptr, llvm::Align(sret_slot.align)), out_tid, 0};
        return true;
    }
    if (types_.is_void(cf.ret_type) || ret_abi.pieces.empty() || call->getType()->isVoidTy()) {
        out = {nullptr, out_tid, 0};
        return true;
    }
    if (ret_abi.is_text || ret_abi.enum_tag_ty) {
        llvm::SmallVector<unsigned, 4> path;
        uint32_t inner = cf.ret_type;
        if (!unwrap_transparent_type(inner, path, err)) return false;
        llvm::Value* value = call;
        if (ret_abi.is_text) {
            if (value->getType()->isIntegerTy()) value = builder_.CreateIntToPtr(value, types_.ptr_type());
            if (!emit_from_cstr(fctx, value, inner, out, err)) return false;
            value = out.v;
        } else {
            path.push_back(0u);
            if (value->getType() != ret_abi.enum_tag_ty)
                value = builder_.CreateIntCast(value, ret_abi.enum_tag_ty, false);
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
    uint64_t buf_sz = ret_abi.layout.size;
    for (const auto& pc : ret_abi.pieces) buf_sz = std::max(buf_sz, pc.offset + pc.size);
    uint64_t al = std::max<uint64_t>(8u, ret_abi.layout.align);
    llvm::Value* slot = create_entry_alloca(fctx, llvm::ArrayType::get(i8_ty, buf_sz), al, "cabi.ret");
    for (size_t pi = 0; pi < ret_abi.pieces.size(); ++pi) {
        const auto& pc = ret_abi.pieces[pi];
        llvm::Value* pv = (ret_abi.pieces.size() == 1u)
                              ? static_cast<llvm::Value*>(call)
                              : builder_.CreateExtractValue(call, {static_cast<unsigned>(pi)});
        llvm::Value* p = (pc.offset == 0u)
                             ? slot
                             : builder_.CreateInBoundsGEP(i8_ty, slot, llvm::ConstantInt::get(i64_ty, pc.offset));
        builder_.CreateAlignedStore(pv, p, llvm::Align(1));
    }
    out = {builder_.CreateAlignedLoad(orig_ret_ty, slot, llvm::Align(ret_abi.layout.align)), out_tid, 0};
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
