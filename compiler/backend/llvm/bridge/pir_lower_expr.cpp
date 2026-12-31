// verify_cmd: bash scripts/verify_assert_eq.sh
#include "pir_lower_internal.h"
#include <llvm/ProfileData/InstrProf.h>
#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/GlobalVariable.h>
#include <llvm/IR/InlineAsm.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/Intrinsics.h>
#include <llvm/IR/MDBuilder.h>
#include <llvm/IR/Metadata.h>

#include <algorithm>
#include <bit>
#include <cmath>
#include <functional>
#include <limits>
#include <optional>

namespace kova::pir {

using namespace kova::cbpir;

namespace {

bool resolve_cbpir_strtab_span(const char* strtab, size_t strtab_len,
                               uint64_t off, uint32_t len, bool require_nul,
                               std::string_view& out) noexcept {
    const uint64_t table_len = static_cast<uint64_t>(strtab_len);
    const uint64_t span_len = static_cast<uint64_t>(len);
    if (require_nul) {
        if (off >= table_len || span_len >= table_len - off || !strtab) {
            return false;
        }
        const size_t base = static_cast<size_t>(off);
        const size_t n = static_cast<size_t>(span_len);
        if (strtab[base + n] != '\0') {
            return false;
        }
        out = std::string_view(strtab + base, n);
        return true;
    }
    if (off > table_len || span_len > table_len - off) {
        return false;
    }
    if (span_len == 0u) {
        out = std::string_view{};
        return true;
    }
    if (!strtab) {
        return false;
    }
    out = std::string_view(strtab + static_cast<size_t>(off),
                           static_cast<size_t>(span_len));
    return true;
}

bool needs_char_scalar_check(const CbpirType* src_t, uint32_t src_tid,
                             const CbpirType* dst_t, uint32_t dst_tid,
                             llvm::Type* src_ty) noexcept {
    return dst_t && dst_t->kind == CBPIR_TY_CHAR && src_ty && src_ty->isIntegerTy() &&
           src_tid != dst_tid && !(src_t && src_t->kind == CBPIR_TY_CHAR);
}

} // namespace

llvm::Value* PirLowerer::resolve_c_abi_fn_ptr(llvm::Value* v, std::string& err) {
    auto* fn = llvm::dyn_cast_or_null<llvm::Function>(v ? v->stripPointerCasts() : nullptr);
    if (!fn) return v;
    for (uint32_t fid = 0; fid < funcs_.size(); ++fid) {
        if (funcs_[fid] == fn) {
            const auto& fd = view_.funcs[fid];
            if (uses_c_abi(fd)) return v;
            return (fd.export_sym != CBPIR_NONE && !view_.sym_str(fd.export_sym).empty())
                       ? get_or_declare_export_wrapper(fid, err)
                       : get_or_emit_c_abi_thunk(fid, err);
        }
    }
    return v;
}

bool PirLowerer::coerce_val(FnCtx& fctx, const PirVal& in, uint32_t dst_type_id,
                            PirVal& out, std::string& err) {
    // Convert raw C-string pointers (e.g., $isolate.native_trap.message) to %keel.text when needed.
    if (dst_type_id != CBPIR_NONE && in.v && in.v->getType()->isPointerTy() && types_.is_text(dst_type_id)) {
        PirPlace slot = alloc_local(fctx, dst_type_id, err, "cstr.text");
        if (!slot.ptr) return false;
        auto* borrow_fn = get_runtime_fn("keel_str_value_borrow_cstr", llvm::Type::getVoidTy(ctx_),
                                         {types_.ptr_type(), types_.ptr_type()});
        create_coerced_call(borrow_fn, {slot.ptr, in.v});
        llvm::Value* loaded = builder_.CreateAlignedLoad(types_.text_type(), slot.ptr, llvm::Align(slot.align));
        out = {loaded, dst_type_id, 0};
        return true;
    }
    if (dst_type_id == CBPIR_NONE) {
        out = in;
        return true;
    }
    llvm::Type* dst_ty = types_.get_type(dst_type_id, err);
    if (!dst_ty) return false;
    if (in.type_id == dst_type_id && (!in.v || in.v->getType() == dst_ty)) {
        out = in;
        return true;
    }
    if (dst_ty->isVoidTy()) {
        out = {nullptr, dst_type_id, 0};
        return true;
    }
    if (!in.v) {
        out = {llvm::Constant::getNullValue(dst_ty), dst_type_id, 0};
        return true;
    }
    if (llvm::isa<llvm::UndefValue>(in.v)) {
        out = {llvm::PoisonValue::get(dst_ty), dst_type_id, 0};
        return true;
    }
    const auto* src_t = types_.raw_type(in.type_id);
    const auto* dst_t = types_.raw_type(dst_type_id);
    const bool dst_c_abi = dst_t && dst_t->kind == CBPIR_TY_FNPTR && (dst_t->flags & CBPIR_TYF_C_ABI) != 0u;
    if (in.v->getType() == dst_ty) {
        if (needs_char_scalar_check(src_t, in.type_id, dst_t, dst_type_id, in.v->getType())) {
            return emit_cast(fctx, in, dst_type_id, out, err);
        }
        llvm::Value* v = in.v;
        if (dst_c_abi && !(src_t && src_t->kind == CBPIR_TY_FNPTR && (src_t->flags & CBPIR_TYF_C_ABI) != 0u)) {
            v = resolve_c_abi_fn_ptr(v, err);
            if (!v) return false;
        }
        out = {v, dst_type_id, in.likelihood};
        return true;
    }
    // Implicit ref<T> / raw *T -> T load coercion (conservative align 1 for raw pointers)
    if (src_t && (src_t->kind == CBPIR_TY_REF || src_t->kind == CBPIR_TY_PTR || src_t->kind == CBPIR_TY_PTR_MUT) &&
        src_t->first == dst_type_id && in.v->getType()->isPointerTy()) {
        auto* ld = builder_.CreateAlignedLoad(dst_ty, in.v, llvm::Align(1));
        out = {ld, dst_type_id, 0};
        return true;
    }
    // Implicit enum -> errunion widening
    if (dst_t && dst_t->kind == CBPIR_TY_ERRUNION && src_t && src_t->kind == CBPIR_TY_ENUM) {
        uint32_t member_idx = 0u;
        for (uint32_t i = 0; i < dst_t->extra_len; ++i) {
            if (view_.extra_u32[dst_t->extra_start + i] == in.type_id) {
                member_idx = i;
                break;
            }
        }
        PirPlace slot = alloc_local(fctx, dst_type_id, err, "errunion.tmp");
        if (!slot.ptr) return false;
        auto* init = builder_.CreateInsertValue(
            llvm::Constant::getNullValue(dst_ty),
            llvm::ConstantInt::get(llvm::Type::getInt32Ty(ctx_), member_idx), {0u});
        builder_.CreateAlignedStore(init, slot.ptr, llvm::Align(slot.align));
        auto* payload_ptr = builder_.CreateStructGEP(dst_ty, slot.ptr, 1u);
        builder_.CreateAlignedStore(in.v, payload_ptr, llvm::Align(1));
        auto* loaded = builder_.CreateAlignedLoad(dst_ty, slot.ptr, llvm::Align(slot.align));
        out = {loaded, dst_type_id, 0};
        return true;
    }
    // Non-capturing closure { fn_ptr, env_ptr } -> C function pointer (extern "C" fn)
    if (in.v->getType()->isStructTy() && dst_ty->isPointerTy()) {
        auto* sty = llvm::cast<llvm::StructType>(in.v->getType());
        if (sty->getNumElements() == 2u && sty->getElementType(0)->isPointerTy() && sty->getElementType(1)->isPointerTy()) {
            llvm::Value* fp = builder_.CreateExtractValue(in.v, {0u});
            if (dst_c_abi) {
                fp = resolve_c_abi_fn_ptr(fp, err);
                if (!fp) return false;
            }
            out = {fp, dst_type_id, 0};
            return true;
        }
    }
    // Plain function pointer -> closure { fn_ptr, null }
    if (in.v->getType()->isPointerTy() && dst_t && dst_t->kind == CBPIR_TY_CLOSURE) {
        llvm::Value* cl = llvm::Constant::getNullValue(dst_ty);
        cl = builder_.CreateInsertValue(cl, in.v, {0u});
        out = {cl, dst_type_id, 0};
        return true;
    }
    // Fixed-size array [N x T] -> slice []T ({ ptr, i64 }) coercion
    if (in.v->getType()->isArrayTy() && dst_t &&
        (dst_t->kind == CBPIR_TY_SLICE || dst_t->kind == CBPIR_TY_SLICE_MUT)) {
        auto* arr_ty = llvm::cast<llvm::ArrayType>(in.v->getType());
        uint64_t arr_align = std::max<uint64_t>(
            8u, mod_.getDataLayout().getABITypeAlign(arr_ty).value());
        const uint32_t align_tid =
            (src_t && src_t->kind == CBPIR_TY_ARRAY) ? in.type_id : dst_t->first;
        if (align_tid != CBPIR_NONE) {
            PirTypeLayout arr_layout{};
            if (!types_.get_layout(align_tid, arr_layout, err)) return false;
            arr_align = std::max<uint64_t>(arr_align, arr_layout.align);
        }
        auto* slot = create_entry_alloca(fctx, arr_ty, arr_align, "arr.slice");
        builder_.CreateAlignedStore(in.v, slot, llvm::Align(arr_align));
        llvm::Value* sl = llvm::Constant::getNullValue(dst_ty);
        sl = builder_.CreateInsertValue(sl, slot, {0u});
        sl = builder_.CreateInsertValue(sl, llvm::ConstantInt::get(types_.word_type(), arr_ty->getNumElements()), {1u});
        out = {sl, dst_type_id, 0};
        return true;
    }
    // Polymorphic/erased generic aggregate bitcast (e.g. OpaqueHandle$Tag <-> OpaqueHandle$JsonBuilderState,
    // Result[BufferBuilder[T], E] <-> Result[BufferBuilder[u8], E])
    if (in.v->getType()->isStructTy() && dst_ty->isStructTy()) {
        auto src_sz = mod_.getDataLayout().getTypeStoreSize(in.v->getType()).getFixedValue();
        auto dst_sz = mod_.getDataLayout().getTypeStoreSize(dst_ty).getFixedValue();
        if (src_sz == dst_sz) {
            PirPlace slot = alloc_local(fctx, dst_type_id, err, "struct.coerce");
            if (!slot.ptr) return false;
            builder_.CreateAlignedStore(in.v, slot.ptr, llvm::Align(1));
            auto* loaded = builder_.CreateAlignedLoad(dst_ty, slot.ptr, llvm::Align(slot.align));
            out = {loaded, dst_type_id, 0};
            return true;
        }
    }
    // Numeric/pointer fallback cast
    return emit_cast(fctx, in, dst_type_id, out, err);
}

bool PirLowerer::emit_cast(FnCtx& fctx, const PirVal& src, uint32_t dst_tid,
                           PirVal& out, std::string& err) {
    llvm::Type* dst_ty = types_.get_type(dst_tid, err);
    if (!dst_ty) return false;
    if (dst_ty->isVoidTy() || !src.v) {
        out = {dst_ty->isVoidTy() ? nullptr : llvm::Constant::getNullValue(dst_ty), dst_tid, 0};
        return true;
    }
    llvm::Type* src_ty = src.v->getType();
    const auto* src_t = types_.raw_type(src.type_id); const auto* dst_t = types_.raw_type(dst_tid);
    const bool src_uns = types_.is_unsigned(src.type_id) || (src_t && src_t->kind == CBPIR_TY_OPT && types_.is_niche_opt(src.type_id)); const bool dst_uns = types_.is_unsigned(dst_tid) || (dst_t && dst_t->kind == CBPIR_TY_OPT && types_.is_niche_opt(dst_tid));

    // Unicode scalar check for char casts (must run before the same-LLVM-type
    // shortcut because i32/u32 and char share LLVM i32).
    if (needs_char_scalar_check(src_t, src.type_id, dst_t, dst_tid, src_ty)) {
        unsigned bits = src_ty->getIntegerBitWidth();
        llvm::Value* wide = src.v;
        if (bits < 32u) {
            wide = src_uns ? builder_.CreateZExt(src.v, llvm::Type::getInt32Ty(ctx_))
                           : builder_.CreateSExt(src.v, llvm::Type::getInt32Ty(ctx_));
        }
        auto* wty = wide->getType();
        auto* above = builder_.CreateICmpUGT(wide, llvm::ConstantInt::get(wty, 1114111u));
        auto* lo = builder_.CreateICmpUGE(wide, llvm::ConstantInt::get(wty, 55296u));
        auto* hi = builder_.CreateICmpULE(wide, llvm::ConstantInt::get(wty, 57343u));
        auto* bad = builder_.CreateOr(above, builder_.CreateAnd(lo, hi));
        emit_trap_if(fctx, bad, 0, "invalid unicode scalar value in char cast");
        llvm::Value* ch = (wty->getIntegerBitWidth() == 32u)
                              ? wide
                              : builder_.CreateTrunc(wide, llvm::Type::getInt32Ty(ctx_));
        out = {ch, dst_tid, 0};
        return true;
    }

    if (src_ty == dst_ty) {
        out = {src.v, dst_tid, src.likelihood};
        return true;
    }

    if (src_ty->isIntegerTy() && dst_ty->isIntegerTy()) {
        unsigned sb = src_ty->getIntegerBitWidth();
        unsigned db = dst_ty->getIntegerBitWidth();
        llvm::Value* res = (sb > db) ? builder_.CreateTrunc(src.v, dst_ty)
                         : src_uns   ? builder_.CreateZExt(src.v, dst_ty)
                                     : builder_.CreateSExt(src.v, dst_ty);
        out = {res, dst_tid, 0};
        return true;
    }
    if (src_ty->isPointerTy() && dst_ty->isIntegerTy()) {
        out = {builder_.CreatePtrToInt(src.v, dst_ty), dst_tid, 0};
        return true;
    }
    if (src_ty->isIntegerTy() && dst_ty->isPointerTy()) {
        out = {builder_.CreateIntToPtr(src.v, dst_ty), dst_tid, 0};
        return true;
    }
    if (src_ty->isIntegerTy() && dst_ty->isFloatingPointTy()) {
        out = {src_uns ? builder_.CreateUIToFP(src.v, dst_ty)
                       : builder_.CreateSIToFP(src.v, dst_ty), dst_tid, 0};
        return true;
    }
    if (src_ty->isFloatingPointTy() && dst_ty->isFloatingPointTy()) {
        out = {(dst_ty->isDoubleTy()) ? builder_.CreateFPExt(src.v, dst_ty)
                                      : builder_.CreateFPTrunc(src.v, dst_ty), dst_tid, 0};
        return true;
    }
    if (src_ty->isFloatingPointTy() && dst_ty->isIntegerTy()) {
        out = {dst_uns ? builder_.CreateFPToUI(src.v, dst_ty)
                       : builder_.CreateFPToSI(src.v, dst_ty), dst_tid, 0};
        return true;
    }
    {
        std::string sstr, dstr, vstr;
        llvm::raw_string_ostream ss(sstr), ds(dstr), vs(vstr);
        src_ty->print(ss);
        dst_ty->print(ds);
        if (src.v) src.v->print(vs);
        std::string fname = fctx.fn ? fctx.fn->getName().str() : "<unknown>";
        std::string bbname = builder_.GetInsertBlock() ? builder_.GetInsertBlock()->getName().str() : "<nobb>";
        err = "cbpir: unsupported cast between incompatible LLVM types in " + fname + " @" + bbname + " (" + sstr + " -> " + dstr + ") src_tid=" + std::to_string(src.type_id) + " dst_tid=" + std::to_string(dst_tid) + " val=" + vstr;
    }
    return false;
}

bool PirLowerer::emit_math_intrinsic(FnCtx& fctx, std::string_view name, const CbpirFuncDecl& cf,
                                     const CbpirInst& ins, PirVal& out, std::string& err) {
    if (!starts_with(name, "keel_math_")) return false;
    std::string_view op = name.substr(10);
    llvm::Type* rty = types_.get_type(cf.ret_type, err);
    if (!rty) return false;

    auto eval_args = [&](llvm::SmallVector<llvm::Value*, 4>& vals) -> bool {
        for (uint32_t i = 0; i < ins.op1; ++i) {
            PirVal av{};
            if (!eval_val(fctx, view_.extra_u32[ins.op0 + i], av, err)) return false;
            vals.push_back(av.v);
        }
        return true;
    };

    if (ins.op1 == 1u && rty->isIntegerTy()) {
        unsigned width = rty->getIntegerBitWidth();
        auto suffix = std::to_string(width);
        if ((width == 8 || width == 16 || width == 32 || width == 64) &&
            op.size() > suffix.size() && op.substr(op.size() - suffix.size()) == suffix) {
            auto base = op.substr(0, op.size() - suffix.size());
            llvm::Intrinsic::ID iid = llvm::Intrinsic::not_intrinsic;
            bool has_zero_flag = false;
            if (base == "ctlz") { iid = llvm::Intrinsic::ctlz; has_zero_flag = true; }
            else if (base == "cttz") { iid = llvm::Intrinsic::cttz; has_zero_flag = true; }
            else if (base == "ctpop") { iid = llvm::Intrinsic::ctpop; }
            else if (base == "bitreverse") { iid = llvm::Intrinsic::bitreverse; }
            else if (base == "bswap" && width != 8) { iid = llvm::Intrinsic::bswap; }
            if (iid != llvm::Intrinsic::not_intrinsic) {
                llvm::SmallVector<llvm::Value*, 4> vals;
                if (!eval_args(vals)) return false;
                auto* intr = llvm::Intrinsic::getOrInsertDeclaration(&mod_, iid, {rty});
                if (has_zero_flag) vals.push_back(llvm::ConstantInt::getFalse(ctx_));
                out = {builder_.CreateCall(intr, vals),
                       ins.type_id != CBPIR_NONE ? ins.type_id : cf.ret_type, 0};
                return true;
            }
        }
    }

    if (rty->isFloatTy() || rty->isDoubleTy()) {
        std::string_view base = op;
        if (rty->isFloatTy() && !base.empty() && base.back() == 'f') {
            base = base.substr(0, base.size() - 1u);
        }
        llvm::Intrinsic::ID iid = llvm::Intrinsic::not_intrinsic;
        unsigned arity = 0;
        if (base == "sqrt") { iid = llvm::Intrinsic::sqrt; arity = 1; }
        else if (base == "fabs") { iid = llvm::Intrinsic::fabs; arity = 1; }
        else if (base == "floor") { iid = llvm::Intrinsic::floor; arity = 1; }
        else if (base == "ceil") { iid = llvm::Intrinsic::ceil; arity = 1; }
        else if (base == "trunc") { iid = llvm::Intrinsic::trunc; arity = 1; }
        else if (base == "round") { iid = llvm::Intrinsic::round; arity = 1; }
        else if (base == "roundeven" || base == "rint" || base == "nearbyint") {
            iid = llvm::Intrinsic::roundeven; arity = 1;
        } else if (base == "copysign") { iid = llvm::Intrinsic::copysign; arity = 2; }
        else if (base == "fmin") { iid = llvm::Intrinsic::minnum; arity = 2; }
        else if (base == "fmax") { iid = llvm::Intrinsic::maxnum; arity = 2; }
        else if (base == "fminimum") { iid = llvm::Intrinsic::minimum; arity = 2; }
        else if (base == "fmaximum") { iid = llvm::Intrinsic::maximum; arity = 2; }
        else if (base == "fma") { iid = llvm::Intrinsic::fma; arity = 3; }

        if (iid != llvm::Intrinsic::not_intrinsic && ins.op1 == arity) {
            llvm::SmallVector<llvm::Value*, 4> vals;
            if (!eval_args(vals)) return false;
            auto* intr = llvm::Intrinsic::getOrInsertDeclaration(&mod_, iid, {rty});
            out = {builder_.CreateCall(intr, vals),
                   ins.type_id != CBPIR_NONE ? ins.type_id : cf.ret_type, 0};
            return true;
        }
    }
    return false;
}

bool PirLowerer::emit_equal(FnCtx& fctx, const PirVal& a, const PirVal& b,
                            PirVal& out, std::string& err) {
    if (!a.v || !b.v) {
        out = {llvm::ConstantInt::getTrue(ctx_), CBPIR_NONE, 0};
        return true;
    }
    if (types_.is_text(a.type_id)) {
        PirPlace sa = alloc_local(fctx, a.type_id, err, "eq.lhs");
        PirPlace sb = alloc_local(fctx, b.type_id, err, "eq.rhs");
        if (!sa.ptr || !sb.ptr) return false;
        builder_.CreateAlignedStore(a.v, sa.ptr, llvm::Align(sa.align));
        builder_.CreateAlignedStore(b.v, sb.ptr, llvm::Align(sb.align));
        auto* fn = get_runtime_fn("keel_str_value_eq", llvm::Type::getInt1Ty(ctx_),
                                  {types_.ptr_type(), types_.ptr_type()});
        out = {builder_.CreateCall(fn, {sa.ptr, sb.ptr}), CBPIR_NONE, 0};
        return true;
    }
    llvm::Type* ty = a.v->getType();
    if (ty->isFloatingPointTy()) {
        out = {builder_.CreateFCmpOEQ(a.v, b.v), CBPIR_NONE, 0};
        return true;
    }
    if (ty->isIntegerTy() || ty->isPointerTy()) {
        llvm::Value* lv = a.v;
        llvm::Value* rv = b.v;
        if (lv->getType()->isIntegerTy() && rv->getType()->isIntegerTy() && lv->getType() != rv->getType()) {
            unsigned lw = lv->getType()->getIntegerBitWidth();
            unsigned rw = rv->getType()->getIntegerBitWidth();
            if (lw < rw) lv = builder_.CreateZExt(lv, rv->getType());
            else rv = builder_.CreateZExt(rv, lv->getType());
        }
        out = {builder_.CreateICmpEQ(lv, rv), CBPIR_NONE, 0};
        return true;
    }
    if (ty == types_.dyn_trait_type()) {
        auto* d0 = builder_.CreateICmpEQ(builder_.CreateExtractValue(a.v, {0u}),
                                         builder_.CreateExtractValue(b.v, {0u}));
        auto* d1 = builder_.CreateICmpEQ(builder_.CreateExtractValue(a.v, {1u}),
                                         builder_.CreateExtractValue(b.v, {1u}));
        out = {builder_.CreateAnd(d0, d1), CBPIR_NONE, 0};
        return true;
    }
    if (const auto* t = types_.raw_type(a.type_id); t && t->kind == CBPIR_TY_STRUCT) {
        const auto* sinfo = types_.get_struct_fields(a.type_id, err);
        if (!sinfo) return false;
        llvm::Value* acc = llvm::ConstantInt::getTrue(ctx_);
        for (const auto& f : sinfo->fields) {
            if (f.omitted_zst) continue;
            llvm::SmallVector<unsigned, 2> idx;
            if (f.custom_layout) idx.push_back(0u);
            idx.push_back(f.phys_index);
            PirVal fa{builder_.CreateExtractValue(a.v, idx), f.type_id, 0};
            PirVal fb{builder_.CreateExtractValue(b.v, idx), f.type_id, 0};
            PirVal feq{};
            if (!emit_equal(fctx, fa, fb, feq, err)) return false;
            acc = builder_.CreateAnd(acc, feq.v);
        }
        out = {acc, CBPIR_NONE, 0};
        return true;
    }
    if (const auto* t = types_.raw_type(a.type_id); t && t->kind == CBPIR_TY_OPT) {
        if (types_.is_niche_opt(a.type_id)) {
            const auto* inner = types_.raw_type(t->first);
            if (inner && (inner->kind == CBPIR_TY_BOOL || inner->kind == CBPIR_TY_CHAR ||
                          inner->kind == CBPIR_TY_ENUM)) {
                out = {builder_.CreateICmpEQ(a.v, b.v), CBPIR_NONE, 0};
                return true;
            }
            PirVal pa{a.v, t->first, 0};
            PirVal pb{b.v, t->first, 0};
            return emit_equal(fctx, pa, pb, out, err);
        }
        auto* st_ty = llvm::dyn_cast<llvm::StructType>(a.v->getType());
        if (!st_ty) {
            out = {builder_.CreateICmpEQ(a.v, b.v), CBPIR_NONE, 0};
            return true;
        }
        auto* t0 = builder_.CreateExtractValue(a.v, {0u});
        auto* t1 = builder_.CreateExtractValue(b.v, {0u});
        auto* tag_eq = builder_.CreateICmpEQ(t0, t1);
        if (types_.is_void(t->first) || st_ty->getNumElements() < 2u) {
            out = {tag_eq, CBPIR_NONE, 0};
            return true;
        }
        auto* is_some = builder_.CreateICmpNE(t0, llvm::ConstantInt::get(t0->getType(), 0));
        auto* both_some = builder_.CreateAnd(tag_eq, is_some);
        auto* cur_bb = builder_.GetInsertBlock();
        auto* pay_bb = llvm::BasicBlock::Create(ctx_, "opt.eq.pay." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* join_bb = llvm::BasicBlock::Create(ctx_, "opt.eq.end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        builder_.CreateCondBr(both_some, pay_bb, join_bb);

        builder_.SetInsertPoint(pay_bb);
        PirVal pa{builder_.CreateExtractValue(a.v, {1u}), t->first, 0};
        PirVal pb{builder_.CreateExtractValue(b.v, {1u}), t->first, 0};
        PirVal peq{};
        if (!emit_equal(fctx, pa, pb, peq, err)) return false;
        auto* pay_end_bb = builder_.GetInsertBlock();
        builder_.CreateBr(join_bb);

        builder_.SetInsertPoint(join_bb);
        auto* phi = builder_.CreatePHI(llvm::Type::getInt1Ty(ctx_), 2u, "opt.eq");
        phi->addIncoming(tag_eq, cur_bb);
        phi->addIncoming(peq.v, pay_end_bb);
        out = {phi, CBPIR_NONE, 0};
        return true;
    }
    if (const auto* t = types_.raw_type(a.type_id); t && t->kind == CBPIR_TY_RES) {
        auto* st_ty = llvm::dyn_cast<llvm::StructType>(a.v->getType());
        if (!st_ty) {
            out = {builder_.CreateICmpEQ(a.v, b.v), CBPIR_NONE, 0};
            return true;
        }
        auto* t0 = builder_.CreateExtractValue(a.v, {0u});
        auto* t1 = builder_.CreateExtractValue(b.v, {0u});
        auto* tag_eq = builder_.CreateICmpEQ(t0, t1);
        const bool has_ok = !types_.is_void(t->first) && st_ty->getNumElements() > 1u;
        const bool has_err = !types_.is_void(t->second) && st_ty->getNumElements() > 2u;
        if (!has_ok && !has_err) {
            out = {tag_eq, CBPIR_NONE, 0};
            return true;
        }
        auto* cur_bb = builder_.GetInsertBlock();
        auto* check_bb = llvm::BasicBlock::Create(ctx_, "res.eq.chk." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* ok_bb = llvm::BasicBlock::Create(ctx_, "res.eq.ok." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* err_bb = llvm::BasicBlock::Create(ctx_, "res.eq.err." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* join_bb = llvm::BasicBlock::Create(ctx_, "res.eq.end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        builder_.CreateCondBr(tag_eq, check_bb, join_bb);

        builder_.SetInsertPoint(check_bb);
        auto* is_ok = builder_.CreateICmpNE(t0, llvm::ConstantInt::get(t0->getType(), 0));
        builder_.CreateCondBr(is_ok, ok_bb, err_bb);

        builder_.SetInsertPoint(ok_bb);
        llvm::Value* ok_v = llvm::ConstantInt::getTrue(ctx_);
        if (has_ok) {
            PirVal pa{builder_.CreateExtractValue(a.v, {1u}), t->first, 0};
            PirVal pb{builder_.CreateExtractValue(b.v, {1u}), t->first, 0};
            PirVal peq{};
            if (!emit_equal(fctx, pa, pb, peq, err)) return false;
            ok_v = peq.v;
        }
        auto* ok_end_bb = builder_.GetInsertBlock();
        builder_.CreateBr(join_bb);

        builder_.SetInsertPoint(err_bb);
        llvm::Value* err_v = llvm::ConstantInt::getTrue(ctx_);
        if (has_err) {
            PirVal pa{builder_.CreateExtractValue(a.v, {2u}), t->second, 0};
            PirVal pb{builder_.CreateExtractValue(b.v, {2u}), t->second, 0};
            PirVal peq{};
            if (!emit_equal(fctx, pa, pb, peq, err)) return false;
            err_v = peq.v;
        }
        auto* err_end_bb = builder_.GetInsertBlock();
        builder_.CreateBr(join_bb);

        builder_.SetInsertPoint(join_bb);
        auto* phi = builder_.CreatePHI(llvm::Type::getInt1Ty(ctx_), 3u, "res.eq");
        phi->addIncoming(llvm::ConstantInt::getFalse(ctx_), cur_bb);
        phi->addIncoming(ok_v, ok_end_bb);
        phi->addIncoming(err_v, err_end_bb);
        out = {phi, CBPIR_NONE, 0};
        return true;
    }
    if (const auto* t = types_.raw_type(a.type_id);
        t && (t->kind == CBPIR_TY_ENUM || t->kind == CBPIR_TY_ERRUNION)) {
        auto* t0 = a.v->getType()->isStructTy() ? builder_.CreateExtractValue(a.v, {0u}) : a.v;
        auto* t1 = b.v->getType()->isStructTy() ? builder_.CreateExtractValue(b.v, {0u}) : b.v;
        auto* tag_eq = builder_.CreateICmpEQ(t0, t1);
        const bool is_errunion = (t->kind == CBPIR_TY_ERRUNION);
        bool has_payload = false;
        if (is_errunion) {
            if (static_cast<size_t>(t->extra_start) + static_cast<size_t>(t->extra_len) > view_.extra_u32_count) {
                err = "cbpir: errunion member range out of bounds";
                return false;
            }
            for (uint32_t mi = 0; mi < t->extra_len; ++mi) {
                uint32_t mtid = view_.extra_u32[t->extra_start + mi];
                if (mtid != CBPIR_NONE && !types_.is_void(mtid)) {
                    has_payload = true;
                    break;
                }
            }
        } else {
            if (static_cast<size_t>(t->extra_start) + static_cast<size_t>(t->extra_len) > view_.variant_count) {
                err = "cbpir: enum variant range out of bounds";
                return false;
            }
            for (uint32_t vi = 0; vi < t->extra_len; ++vi) {
                const auto& v = view_.variants[t->extra_start + vi];
                if (static_cast<size_t>(v.params_start) + static_cast<size_t>(v.params_len) > view_.field_count) {
                    err = "cbpir: enum variant payload range out of bounds";
                    return false;
                }
                for (uint32_t pi = 0; pi < v.params_len; ++pi) {
                    uint32_t ptid = view_.fields[v.params_start + pi].type_id;
                    if (ptid != CBPIR_NONE && !types_.is_void(ptid)) {
                        has_payload = true;
                        break;
                    }
                }
                if (has_payload) break;
            }
        }
        if (!has_payload) {
            out = {tag_eq, CBPIR_NONE, 0};
            return true;
        }
        auto* cur_bb = builder_.GetInsertBlock();
        const std::string prefix = is_errunion ? "errunion.eq" : "enum.eq";
        auto* sw_bb = llvm::BasicBlock::Create(ctx_, prefix + ".sw." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* join_bb = llvm::BasicBlock::Create(ctx_, prefix + ".end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        builder_.CreateCondBr(tag_eq, sw_bb, join_bb);

        builder_.SetInsertPoint(sw_bb);
        PirPlace sa = alloc_local(fctx, a.type_id, err, prefix + ".a");
        PirPlace sb = alloc_local(fctx, b.type_id, err, prefix + ".b");
        if (!sa.ptr || !sb.ptr) return false;
        builder_.CreateAlignedStore(a.v, sa.ptr, llvm::Align(sa.align));
        builder_.CreateAlignedStore(b.v, sb.ptr, llvm::Align(sb.align));
        llvm::Type* ety = a.v->getType();
        auto* pay_a_ptr = builder_.CreateStructGEP(ety, sa.ptr, 1u);
        auto* pay_b_ptr = builder_.CreateStructGEP(ety, sb.ptr, 1u);
        auto* def_bb = llvm::BasicBlock::Create(ctx_, prefix + ".unit." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* sw = builder_.CreateSwitch(t0, def_bb, t->extra_len);

        llvm::SmallVector<std::pair<llvm::Value*, llvm::BasicBlock*>, 8> incoming;
        incoming.push_back({llvm::ConstantInt::getFalse(ctx_), cur_bb});

        builder_.SetInsertPoint(def_bb);
        builder_.CreateBr(join_bb);
        incoming.push_back({llvm::ConstantInt::getTrue(ctx_), def_bb});

        if (is_errunion) {
            for (uint32_t mi = 0; mi < t->extra_len; ++mi) {
                uint32_t mtid = view_.extra_u32[t->extra_start + mi];
                if (mtid == CBPIR_NONE || types_.is_void(mtid)) continue;
                llvm::Type* mty = types_.get_type(mtid, err);
                if (!mty) return false;
                auto* mbb = llvm::BasicBlock::Create(ctx_, "errunion.eq.m." + std::to_string(fctx.tmp_counter++), fctx.fn);
                sw->addCase(llvm::cast<llvm::ConstantInt>(llvm::ConstantInt::get(t0->getType(), mi)), mbb);
                builder_.SetInsertPoint(mbb);
                PirVal pa{builder_.CreateAlignedLoad(mty, pay_a_ptr, llvm::Align(1)), mtid, 0};
                PirVal pb{builder_.CreateAlignedLoad(mty, pay_b_ptr, llvm::Align(1)), mtid, 0};
                PirVal peq{};
                if (!emit_equal(fctx, pa, pb, peq, err)) return false;
                auto* mend_bb = builder_.GetInsertBlock();
                if (!is_block_terminated()) {
                    builder_.CreateBr(join_bb);
                    incoming.push_back({peq.v, mend_bb});
                }
            }
        } else {
            for (uint32_t vi = 0; vi < t->extra_len; ++vi) {
                const auto& v = view_.variants[t->extra_start + vi];
                if (v.params_len == 0u) continue;
                bool has_non_void = false;
                for (uint32_t pi = 0; pi < v.params_len; ++pi) {
                    uint32_t ptid = view_.fields[v.params_start + pi].type_id;
                    if (ptid != CBPIR_NONE && !types_.is_void(ptid)) {
                        has_non_void = true;
                        break;
                    }
                }
                if (!has_non_void) continue;
                auto* vbb = llvm::BasicBlock::Create(ctx_, "enum.eq.v." + std::to_string(fctx.tmp_counter++), fctx.fn);
                sw->addCase(llvm::cast<llvm::ConstantInt>(llvm::ConstantInt::get(t0->getType(), v.tag)), vbb);
                builder_.SetInsertPoint(vbb);
                llvm::Value* acc = nullptr;
                uint64_t offset = 0u;
                for (uint32_t pi = 0; pi < v.params_len; ++pi) {
                    uint32_t ptid = view_.fields[v.params_start + pi].type_id;
                    PirTypeLayout layout{};
                    if (!types_.get_layout(ptid, layout, err)) return false;
                    if (ptid != CBPIR_NONE && !types_.is_void(ptid)) {
                        llvm::Type* pty = types_.get_type(ptid, err);
                        if (!pty) return false;
                        auto* fa_ptr = builder_.CreateGEP(llvm::Type::getInt8Ty(ctx_), pay_a_ptr,
                                                          {llvm::ConstantInt::get(types_.word_type(), offset)});
                        auto* fb_ptr = builder_.CreateGEP(llvm::Type::getInt8Ty(ctx_), pay_b_ptr,
                                                          {llvm::ConstantInt::get(types_.word_type(), offset)});
                        PirVal pa{builder_.CreateAlignedLoad(pty, fa_ptr, llvm::Align(1)), ptid, 0};
                        PirVal pb{builder_.CreateAlignedLoad(pty, fb_ptr, llvm::Align(1)), ptid, 0};
                        PirVal peq{};
                        if (!emit_equal(fctx, pa, pb, peq, err)) return false;
                        if (is_block_terminated()) break;
                        acc = acc ? builder_.CreateAnd(acc, peq.v) : peq.v;
                    }
                    offset += ((std::max<uint64_t>(8u, layout.size) + 7u) / 8u) * 8u;
                }
                auto* vend_bb = builder_.GetInsertBlock();
                if (!is_block_terminated()) {
                    llvm::Value* vres = acc ? acc : llvm::ConstantInt::getTrue(ctx_);
                    builder_.CreateBr(join_bb);
                    incoming.push_back({vres, vend_bb});
                }
            }
        }

        builder_.SetInsertPoint(join_bb);
        auto* phi = builder_.CreatePHI(llvm::Type::getInt1Ty(ctx_), static_cast<unsigned>(incoming.size()), prefix);
        for (const auto& inc : incoming) {
            phi->addIncoming(inc.first, inc.second);
        }
        out = {phi, CBPIR_NONE, 0};
        return true;
    }
    out = {llvm::ConstantInt::getFalse(ctx_), CBPIR_NONE, 0};
    return true;
}

// Keep the array ABI at call boundaries. Only SIMD instructions use LLVM vectors.
// Convert between [N x T] and <N x T> through an entry-block alloca instead of
// per-lane extractvalue/insertelement loops so LLVM SROA preserves vector
// registers across Option[<N x T>] wrappers and branch-PHI merges.
llvm::Value* PirLowerer::arr_to_vec(FnCtx& fctx, llvm::Value* a) {
    auto* arr_ty = llvm::cast<llvm::ArrayType>(a->getType());
    auto* vec_ty = llvm::FixedVectorType::get(arr_ty->getElementType(), arr_ty->getNumElements());
    if (llvm::isa<llvm::ConstantAggregateZero>(a)) return llvm::Constant::getNullValue(vec_ty);
    const auto& dl = mod_.getDataLayout();
    const uint64_t align = std::max<uint64_t>(dl.getABITypeAlign(vec_ty).value(),
                                              dl.getABITypeAlign(arr_ty).value());
    auto* slot = create_entry_alloca(fctx, vec_ty, align, "simd.a2v");
    builder_.CreateAlignedStore(a, slot, llvm::Align(align));
    return builder_.CreateAlignedLoad(vec_ty, slot, llvm::Align(align));
}

llvm::Value* PirLowerer::vec_to_arr(FnCtx& fctx, llvm::Value* v) {
    auto* vec_ty = llvm::cast<llvm::FixedVectorType>(v->getType());
    auto* arr_ty = llvm::ArrayType::get(vec_ty->getElementType(), vec_ty->getNumElements());
    if (llvm::isa<llvm::ConstantAggregateZero>(v)) return llvm::Constant::getNullValue(arr_ty);
    const auto& dl = mod_.getDataLayout();
    const uint64_t align = std::max<uint64_t>(dl.getABITypeAlign(vec_ty).value(),
                                              dl.getABITypeAlign(arr_ty).value());
    auto* slot = create_entry_alloca(fctx, vec_ty, align, "simd.v2a");
    builder_.CreateAlignedStore(v, slot, llvm::Align(align));
    return builder_.CreateAlignedLoad(arr_ty, slot, llvm::Align(align));
}

llvm::Value* PirLowerer::emit_simd_op(FnCtx& fctx, unsigned op, llvm::Type* result,
                                 llvm::Value* x, llvm::Value* y, llvm::Value* z, bool uns,
                                 bool inbounds) {
    using namespace llvm;
    auto& b = builder_;
    auto* arr = dyn_cast<ArrayType>(op == CBPIR_SIMD_LOAD || op == CBPIR_SIMD_SPLAT ? result :
                                    op == CBPIR_SIMD_STORE && z ? z->getType() : x->getType());
    if (!arr || !arr->getNumElements() || arr->getNumElements() > 16) return nullptr;
    unsigned n = arr->getNumElements();
    auto* elem = arr->getElementType();
    bool fp = elem->isFloatingPointTy();
    if (!fp && !elem->isIntegerTy()) return nullptr;
    auto* vt = FixedVectorType::get(elem, n);
    if (op == CBPIR_SIMD_SPLAT)
        return x->getType() == elem ? vec_to_arr(fctx, b.CreateVectorSplat(n, x)) : nullptr;
    if (op == CBPIR_SIMD_LOAD || op == CBPIR_SIMD_STORE) {
        auto* slice = dyn_cast<StructType>(x->getType());
        if (!slice || slice->getNumElements() < 2 || !slice->getElementType(0)->isPointerTy() ||
            !y || !y->getType()->isIntegerTy()) return nullptr;
        auto* offset = b.CreateSExtOrTrunc(y, b.getInt64Ty());
        if (!inbounds) {
            auto* len = b.CreateExtractValue(x, 1);
            len = b.CreateZExtOrTrunc(len, b.getInt64Ty());
            // Equivalent to (offset < 0 || offset > len || len - offset < n) for all i64:
            // when len >=s n (so 0 <= len - n < 2^63), unsigned offset > (len - n) catches
            // both negative offsets (>= 2^63 unsigned) and offset + n > len while letting LICM
            // hoist both (len <s n) and (len - n) out of hot SIMD loops.
            auto* short_slice = b.CreateICmpSLT(len, b.getInt64(n));
            auto* max_offset = b.CreateSub(len, b.getInt64(n));
            auto* oob_offset = b.CreateICmpUGT(offset, max_offset);
            emit_trap_if(fctx, b.CreateOr(short_slice, oob_offset), 0, "slice index out of bounds");
        }
        auto* ptr = b.CreateGEP(elem, b.CreateExtractValue(x, 0), offset);
        if (op == CBPIR_SIMD_LOAD) return vec_to_arr(fctx, b.CreateAlignedLoad(vt, ptr, Align(1)));
        return z ? b.CreateAlignedStore(arr_to_vec(fctx, z), ptr, Align(1)) : nullptr;
    }
    auto* a = arr_to_vec(fctx, x);
    auto* bits = FixedVectorType::getInteger(vt);
    auto pack = [&](Value* mask) {
        return b.CreateZExtOrTrunc(b.CreateBitCast(mask, b.getIntNTy(n)), result);
    };
    if (op == CBPIR_SIMD_MOVEMASK)
        return pack(b.CreateICmpSLT(b.CreateBitCast(a, bits), Constant::getNullValue(bits)));
    if (op == CBPIR_SIMD_REDUCE_SUM)
        return fp ? b.CreateFAddReduce(ConstantFP::get(elem, 0.0), a) : b.CreateAddReduce(a);
    if (!y) return nullptr;
    if (op == CBPIR_SIMD_SHUFFLE) {
        auto* indices = dyn_cast<Constant>(y);
        if (!indices || !indices->getType()->isArrayTy() || indices->getType()->getArrayNumElements() != n) return nullptr;
        SmallVector<int, 16> mask;
        for (unsigned i = 0; i < n; ++i) {
            auto* index = dyn_cast_or_null<ConstantInt>(indices->getAggregateElement(i));
            if (!index || index->getValue().uge(n)) return nullptr;
            mask.push_back(index->getZExtValue());
        }
        return vec_to_arr(fctx, b.CreateShuffleVector(a, mask));
    }
    bool shift = op >= CBPIR_SIMD_SHL && op <= CBPIR_SIMD_ROTL;
    if (fp && op >= CBPIR_SIMD_AND && op <= CBPIR_SIMD_ROTL) return nullptr;
    if (y->getType() != arr && !(shift && y->getType()->isIntegerTy())) return nullptr;
    auto* rhs = y->getType() == arr ? arr_to_vec(fctx, y) : y;
    const bool check_arith = !fctx.is_raw_ssa ||
        (fctx.fn_id < view_.func_count && (view_.funcs[fctx.fn_id].flags & CBPIR_FN_SL_ENTRY) != 0u);
    if (check_arith && (op == CBPIR_SIMD_SHL || op == CBPIR_SIMD_LSHR)) {
        auto* limit = ConstantInt::get(rhs->getType(), elem->getIntegerBitWidth());
        auto* oob = b.CreateICmpUGE(rhs, limit);
        if (oob->getType()->isVectorTy()) oob = b.CreateOrReduce(oob);
        emit_trap_if(fctx, oob, 0, "shift count out of bounds");
    }
    if (rhs == y) rhs = b.CreateVectorSplat(n, b.CreateIntCast(y, elem, false));
    Value* v = nullptr;
    switch (op) {
    case CBPIR_SIMD_ADD: v = fp ? b.CreateFAdd(a, rhs) : b.CreateAdd(a, rhs); break;
    case CBPIR_SIMD_SUB: v = fp ? b.CreateFSub(a, rhs) : b.CreateSub(a, rhs); break;
    case CBPIR_SIMD_MUL: v = fp ? b.CreateFMul(a, rhs) : b.CreateMul(a, rhs); break;
    case CBPIR_SIMD_FMA:
        if (!fp || !z || z->getType() != arr) return nullptr;
        v = b.CreateIntrinsic(Intrinsic::fma, {vt}, {a, rhs, arr_to_vec(fctx, z)});
        break;
    case CBPIR_SIMD_AND: v = b.CreateAnd(a, rhs); break;
    case CBPIR_SIMD_OR: v = b.CreateOr(a, rhs); break;
    case CBPIR_SIMD_XOR: v = b.CreateXor(a, rhs); break;
    case CBPIR_SIMD_SHL: v = b.CreateShl(a, rhs); break;
    case CBPIR_SIMD_LSHR: v = uns ? b.CreateLShr(a, rhs) : b.CreateAShr(a, rhs); break;
    case CBPIR_SIMD_ROTR:
    case CBPIR_SIMD_ROTL:
        v = b.CreateIntrinsic(op == CBPIR_SIMD_ROTR ? Intrinsic::fshr : Intrinsic::fshl, {vt}, {a, a, rhs});
        break;
    case CBPIR_SIMD_EQ: case CBPIR_SIMD_EQ_MASK:
        v = fp ? b.CreateFCmpOEQ(a, rhs) : b.CreateICmpEQ(a, rhs); break;
    case CBPIR_SIMD_LT: case CBPIR_SIMD_LT_MASK:
        v = fp ? b.CreateFCmpOLT(a, rhs) : uns ? b.CreateICmpULT(a, rhs) : b.CreateICmpSLT(a, rhs); break;
    case CBPIR_SIMD_GT:
        v = fp ? b.CreateFCmpOGT(a, rhs) : uns ? b.CreateICmpUGT(a, rhs) : b.CreateICmpSGT(a, rhs); break;
    default: return nullptr;
    }
    if (op == CBPIR_SIMD_EQ_MASK || op == CBPIR_SIMD_LT_MASK) return pack(v);
    if (op >= CBPIR_SIMD_EQ && op <= CBPIR_SIMD_GT) v = b.CreateBitCast(b.CreateSExt(v, bits), vt);
    return vec_to_arr(fctx, v);
}

bool PirLowerer::emit_binary(FnCtx& fctx, const CbpirInst& ins, const PirVal& lhs_in,
                             const PirVal& rhs_in, PirVal& out, std::string& err) {
    if (lhs_in.v && lhs_in.v->getType()->isArrayTy()) {
        unsigned simd = 0;
        switch (ins.opcode) {
        case CBPIR_OP_ADD: simd = CBPIR_SIMD_ADD; break;
        case CBPIR_OP_SUB: simd = CBPIR_SIMD_SUB; break;
        case CBPIR_OP_MUL: simd = CBPIR_SIMD_MUL; break;
        case CBPIR_OP_BIT_AND: simd = CBPIR_SIMD_AND; break;
        case CBPIR_OP_BIT_OR: simd = CBPIR_SIMD_OR; break;
        case CBPIR_OP_BIT_XOR: simd = CBPIR_SIMD_XOR; break;
        case CBPIR_OP_SHL: simd = CBPIR_SIMD_SHL; break;
        case CBPIR_OP_SHR: simd = CBPIR_SIMD_LSHR; break;
        default: break;
        }
        if (simd) {
            const auto* array = types_.raw_type(lhs_in.type_id);
            const bool is_uns = array && types_.is_unsigned(array->first);
            auto* v = emit_simd_op(fctx, simd, lhs_in.v->getType(), lhs_in.v, rhs_in.v, nullptr, is_uns);
            if (!v) { err = "cbpir: invalid SIMD binary operands"; return false; }
            out = {v, ins.type_id, 0};
            return true;
        }
    }
    PirVal lhs = lhs_in;
    PirVal rhs = rhs_in;
    if (lhs.v && rhs.v && lhs.v->getType() != rhs.v->getType()) {
        if (!coerce_val(fctx, rhs, lhs.type_id, rhs, err)) {
            std::string lhs_str;
            llvm::raw_string_ostream lhs_stream(lhs_str);
            if (lhs.v) lhs.v->print(lhs_stream);
            err = "binary lhs_tid=" + std::to_string(lhs.type_id) + " rhs_tid=" + std::to_string(rhs.type_id) + " lhs=" + lhs_str + ": " + err;
            return false;
        }
    }
    const uint16_t op = ins.opcode;
    const bool is_fp = ((ins.flags & CBPIR_IF_FP) != 0u) ||
                       (lhs.v && lhs.v->getType()->isFloatingPointTy());
    const bool is_uns = ((ins.flags & CBPIR_IF_UNSIGNED) != 0u) || types_.is_unsigned(lhs.type_id);
    const uint32_t res_tid = ins.type_id;

    if (op == CBPIR_OP_STR_CONCAT) {
        PirPlace sl = alloc_local(fctx, lhs.type_id, err, "cat.lhs");
        PirPlace sr = alloc_local(fctx, rhs.type_id, err, "cat.rhs");
        PirPlace so = alloc_local(fctx, lhs.type_id, err, "cat.out");
        if (!sl.ptr || !sr.ptr || !so.ptr) return false;
        builder_.CreateAlignedStore(lhs.v, sl.ptr, llvm::Align(sl.align));
        builder_.CreateAlignedStore(rhs.v, sr.ptr, llvm::Align(sr.align));
        auto* fn = get_runtime_fn("keel_str_value_concat", llvm::Type::getVoidTy(ctx_),
                                  {types_.ptr_type(), types_.ptr_type(), types_.ptr_type()});
        builder_.CreateCall(fn, {so.ptr, sl.ptr, sr.ptr});
        auto* ld = builder_.CreateAlignedLoad(types_.text_type(), so.ptr, llvm::Align(so.align));
        out = {ld, res_tid, 0};
        return true;
    }
    if (op == CBPIR_OP_EQ || op == CBPIR_OP_NE) {
        PirVal eq{};
        if (!emit_equal(fctx, lhs, rhs, eq, err)) return false;
        llvm::Value* v = (op == CBPIR_OP_EQ) ? eq.v : builder_.CreateNot(eq.v);
        out = {v, res_tid, 0};
        return true;
    }
    if (op == CBPIR_OP_LT || op == CBPIR_OP_LE || op == CBPIR_OP_GT || op == CBPIR_OP_GE) {
        llvm::Value* cmp = nullptr;
        if (is_fp) {
            auto pred = (op == CBPIR_OP_LT) ? llvm::CmpInst::FCMP_OLT
                      : (op == CBPIR_OP_LE) ? llvm::CmpInst::FCMP_OLE
                      : (op == CBPIR_OP_GT) ? llvm::CmpInst::FCMP_OGT
                                            : llvm::CmpInst::FCMP_OGE;
            cmp = builder_.CreateFCmp(pred, lhs.v, rhs.v);
        } else {
            auto pred = is_uns
                ? ((op == CBPIR_OP_LT) ? llvm::CmpInst::ICMP_ULT
                 : (op == CBPIR_OP_LE) ? llvm::CmpInst::ICMP_ULE
                 : (op == CBPIR_OP_GT) ? llvm::CmpInst::ICMP_UGT
                                       : llvm::CmpInst::ICMP_UGE)
                : ((op == CBPIR_OP_LT) ? llvm::CmpInst::ICMP_SLT
                 : (op == CBPIR_OP_LE) ? llvm::CmpInst::ICMP_SLE
                 : (op == CBPIR_OP_GT) ? llvm::CmpInst::ICMP_SGT
                                       : llvm::CmpInst::ICMP_SGE);
            cmp = builder_.CreateICmp(pred, lhs.v, rhs.v);
        }
        out = {cmp, res_tid, 0};
        return true;
    }
    if (op == CBPIR_OP_ADD || op == CBPIR_OP_SUB || op == CBPIR_OP_MUL) {
        if (is_fp) {
            llvm::Value* v = (op == CBPIR_OP_ADD) ? builder_.CreateFAdd(lhs.v, rhs.v)
                           : (op == CBPIR_OP_SUB) ? builder_.CreateFSub(lhs.v, rhs.v)
                                                  : builder_.CreateFMul(lhs.v, rhs.v);
            out = {v, res_tid, 0};
            return true;
        }
        if (lhs.v->getType()->isPointerTy() || rhs.v->getType()->isPointerTy()) {
            std::string fname = fctx.fn ? fctx.fn->getName().str() : "<unknown>";
            std::string bbname = builder_.GetInsertBlock() ? builder_.GetInsertBlock()->getName().str() : "<nobb>";
            err = "cbpir: integer add/sub/mul on pointer operand in " + fname + " @" + bbname;
            return false;
        }
        // Raw SSA (non-coroutine) or explicit nuw/nsw/NO_OVERFLOW skips overflow traps.
        // Split coroutine functions ($sl_*) remain raw SSA because of PARAM/SWITCH/BLOCK,
        // so checked arithmetic must stay active unless an op carries explicit exemption flags.
        const bool is_sl = fctx.fn_id < view_.func_count && (view_.funcs[fctx.fn_id].flags & CBPIR_FN_SL_ENTRY) != 0u;
        const bool no_ov = (ins.flags & CBPIR_FLAG_NO_OVERFLOW) != 0u;
        const bool has_nuw = ((ins.flags & CBPIR_IF_NUW) != 0u) || (no_ov && is_uns);
        const bool has_nsw = ((ins.flags & CBPIR_IF_NSW) != 0u) || (no_ov && !is_uns);
        if ((fctx.is_raw_ssa && !is_sl) || has_nuw || has_nsw) {
            llvm::Value* v = (op == CBPIR_OP_ADD) ? builder_.CreateAdd(lhs.v, rhs.v, "", has_nuw, has_nsw)
                           : (op == CBPIR_OP_SUB) ? builder_.CreateSub(lhs.v, rhs.v, "", has_nuw, has_nsw)
                                                  : builder_.CreateMul(lhs.v, rhs.v, "", has_nuw, has_nsw);
            out = {v, res_tid, 0};
            return true;
        }
        llvm::Intrinsic::ID iid = (op == CBPIR_OP_ADD)
            ? (is_uns ? llvm::Intrinsic::uadd_with_overflow : llvm::Intrinsic::sadd_with_overflow)
            : (op == CBPIR_OP_SUB)
            ? (is_uns ? llvm::Intrinsic::usub_with_overflow : llvm::Intrinsic::ssub_with_overflow)
            : (is_uns ? llvm::Intrinsic::umul_with_overflow : llvm::Intrinsic::smul_with_overflow);
        auto* ov_fn = llvm::Intrinsic::getOrInsertDeclaration(&mod_, iid, {lhs.v->getType()});
        auto* pair = builder_.CreateCall(ov_fn, {lhs.v, rhs.v});
        auto* ov = builder_.CreateExtractValue(pair, {1u});
        emit_trap_if(fctx, ov, 3, "arithmetic overflow");
        out = {builder_.CreateExtractValue(pair, {0u}), res_tid, 0};
        return true;
    }
    if (op == CBPIR_OP_DIV || op == CBPIR_OP_REM) {
        if (is_fp) {
            llvm::Value* v = (op == CBPIR_OP_DIV) ? builder_.CreateFDiv(lhs.v, rhs.v)
                                                  : builder_.CreateFRem(lhs.v, rhs.v);
            out = {v, res_tid, 0};
            return true;
        }
        auto* ity = lhs.v->getType();
        const bool check_arith = !fctx.is_raw_ssa ||
            (fctx.fn_id < view_.func_count && (view_.funcs[fctx.fn_id].flags & CBPIR_FN_SL_ENTRY) != 0u);
        if (check_arith) {
            auto* is_zero = builder_.CreateICmpEQ(rhs.v, llvm::ConstantInt::get(ity, 0));
            emit_trap_if(fctx, is_zero, 4, (op == CBPIR_OP_DIV) ? "division by zero" : "modulo by zero");
            if (!is_uns) {
                unsigned bits = ity->getIntegerBitWidth();
                auto min_val = llvm::APInt::getSignedMinValue(bits);
                auto* is_min = builder_.CreateICmpEQ(lhs.v, llvm::ConstantInt::get(ctx_, min_val));
                auto* is_neg1 = builder_.CreateICmpEQ(rhs.v, llvm::ConstantInt::getSigned(ity, -1));
                auto* ov = builder_.CreateAnd(is_min, is_neg1);
                if (op == CBPIR_OP_DIV) {
                    emit_trap_if(fctx, ov, 3, "signed division overflow");
                } else {
                    auto* safe_div = builder_.CreateSelect(ov, llvm::ConstantInt::get(ity, 1), rhs.v);
                    out = {builder_.CreateSRem(lhs.v, safe_div), res_tid, 0};
                    return true;
                }
            }
        }
        llvm::Value* v = (op == CBPIR_OP_DIV)
            ? (is_uns ? builder_.CreateUDiv(lhs.v, rhs.v) : builder_.CreateSDiv(lhs.v, rhs.v))
            : (is_uns ? builder_.CreateURem(lhs.v, rhs.v) : builder_.CreateSRem(lhs.v, rhs.v));
        out = {v, res_tid, 0};
        return true;
    }
    if (op == CBPIR_OP_BIT_AND) { out = {builder_.CreateAnd(lhs.v, rhs.v), res_tid, 0}; return true; }
    if (op == CBPIR_OP_BIT_OR)  { out = {builder_.CreateOr(lhs.v, rhs.v), res_tid, 0}; return true; }
    if (op == CBPIR_OP_BIT_XOR) { out = {builder_.CreateXor(lhs.v, rhs.v), res_tid, 0}; return true; }
    if (op == CBPIR_OP_SHL || op == CBPIR_OP_SHR) {
        auto* ity = lhs.v->getType();
        const bool check_arith = !fctx.is_raw_ssa ||
            (fctx.fn_id < view_.func_count && (view_.funcs[fctx.fn_id].flags & CBPIR_FN_SL_ENTRY) != 0u);
        if (check_arith) {
            auto* oob = builder_.CreateICmpUGE(rhs.v, llvm::ConstantInt::get(ity, ity->getIntegerBitWidth()));
            emit_trap_if(fctx, oob, 0, "shift count out of bounds");
        }
        llvm::Value* v = (op == CBPIR_OP_SHL) ? builder_.CreateShl(lhs.v, rhs.v)
                       : is_uns               ? builder_.CreateLShr(lhs.v, rhs.v)
                                              : builder_.CreateAShr(lhs.v, rhs.v);
        out = {v, res_tid, 0};
        return true;
    }
    if (op == CBPIR_OP_LOG_AND) { out = {builder_.CreateAnd(lhs.v, rhs.v), res_tid, 0}; return true; }
    if (op == CBPIR_OP_LOG_OR)  { out = {builder_.CreateOr(lhs.v, rhs.v), res_tid, 0}; return true; }

    err = "cbpir: unhandled binary opcode " + std::to_string(op);
    return false;
}

bool PirLowerer::emit_intop(FnCtx& fctx, const CbpirInst& ins, const PirVal& a, const PirVal& b,
                            PirVal& out, std::string& err) {
    (void)fctx;
    if (!a.v || (!b.v && ins.op2 != CBPIR_INTOP_CTZ) || !a.v->getType()->isIntegerTy() || (b.v && !b.v->getType()->isIntegerTy())) {
        err = "cbpir: intop requires integer operands";
        return false;
    }
    const uint32_t kind = ins.op2;
    const bool is_uns = ((ins.flags & CBPIR_IF_UNSIGNED) != 0u) || types_.is_unsigned(a.type_id);
    llvm::Type* ty = a.v->getType();

    if (kind == CBPIR_INTOP_WRAPPING_ADD || kind == CBPIR_INTOP_OVERFLOWING_ADD) {
        out = {builder_.CreateAdd(a.v, b.v), ins.type_id, 0};
        return true;
    }
    if (kind == CBPIR_INTOP_WRAPPING_SUB || kind == CBPIR_INTOP_OVERFLOWING_SUB) {
        out = {builder_.CreateSub(a.v, b.v), ins.type_id, 0};
        return true;
    }
    if (kind == CBPIR_INTOP_WRAPPING_MUL || kind == CBPIR_INTOP_OVERFLOWING_MUL) {
        out = {builder_.CreateMul(a.v, b.v), ins.type_id, 0};
        return true;
    }
    if (kind == CBPIR_INTOP_ROTL || kind == CBPIR_INTOP_ROTR) {
        auto iid = (kind == CBPIR_INTOP_ROTL) ? llvm::Intrinsic::fshl : llvm::Intrinsic::fshr;
        auto* fn = llvm::Intrinsic::getOrInsertDeclaration(&mod_, iid, {ty});
        llvm::Value* shift = (b.v->getType() == ty) ? b.v : builder_.CreateZExtOrTrunc(b.v, ty);
        out = {builder_.CreateCall(fn, {a.v, a.v, shift}), ins.type_id, 0};
        return true;
    }
    if (kind == CBPIR_INTOP_CTZ) { unsigned bits = types_.integer_bits(a.type_id); if (bits == 0u) bits = a.v->getType()->getIntegerBitWidth(); if (bits == 0u) bits = 32u; auto* ctz_ty = llvm::Type::getIntNTy(ctx_, bits); llvm::Value* operand = a.v->getType() == ctz_ty ? a.v : builder_.CreateZExtOrTrunc(a.v, ctz_ty); auto* fn = llvm::Intrinsic::getOrInsertDeclaration(&mod_, llvm::Intrinsic::cttz, {ctz_ty}); llvm::Value* result = builder_.CreateCall(fn, {operand, llvm::ConstantInt::getFalse(ctx_)}); auto* i32_ty = llvm::Type::getInt32Ty(ctx_); if (result->getType() != i32_ty) result = builder_.CreateZExtOrTrunc(result, i32_ty); out = {result, ins.type_id, 0}; return true; }
    if (kind == CBPIR_INTOP_SATURATING_ADD || kind == CBPIR_INTOP_SATURATING_SUB) {
        auto iid = (kind == CBPIR_INTOP_SATURATING_ADD)
            ? (is_uns ? llvm::Intrinsic::uadd_sat : llvm::Intrinsic::sadd_sat)
            : (is_uns ? llvm::Intrinsic::usub_sat : llvm::Intrinsic::ssub_sat);
        auto* fn = llvm::Intrinsic::getOrInsertDeclaration(&mod_, iid, {ty});
        out = {builder_.CreateCall(fn, {a.v, b.v}), ins.type_id, 0};
        return true;
    }

    auto iid = (kind == CBPIR_INTOP_CHECKED_ADD)
        ? (is_uns ? llvm::Intrinsic::uadd_with_overflow : llvm::Intrinsic::sadd_with_overflow)
        : (kind == CBPIR_INTOP_CHECKED_SUB)
        ? (is_uns ? llvm::Intrinsic::usub_with_overflow : llvm::Intrinsic::ssub_with_overflow)
        : (is_uns ? llvm::Intrinsic::umul_with_overflow : llvm::Intrinsic::smul_with_overflow);
    auto* fn = llvm::Intrinsic::getOrInsertDeclaration(&mod_, iid, {ty});
    auto* pair = builder_.CreateCall(fn, {a.v, b.v});
    auto* val = builder_.CreateExtractValue(pair, {0u});
    auto* ov = builder_.CreateExtractValue(pair, {1u});

    if (kind == CBPIR_INTOP_SATURATING_MUL) {
        llvm::Value* limit = llvm::ConstantInt::getSigned(ty, -1);
        if (!is_uns) {
            unsigned bits = ty->getIntegerBitWidth();
            auto* sign_diff = builder_.CreateXor(a.v, b.v);
            auto* neg = builder_.CreateICmpSLT(sign_diff, llvm::ConstantInt::get(ty, 0));
            limit = builder_.CreateSelect(
                neg,
                llvm::ConstantInt::get(ctx_, llvm::APInt::getSignedMinValue(bits)),
                llvm::ConstantInt::get(ctx_, llvm::APInt::getSignedMaxValue(bits)));
        }
        out = {builder_.CreateSelect(ov, limit, val), ins.type_id, 0};
        return true;
    }

    // Checked add/sub/mul -> Option[T] = { i1, T }
    llvm::Type* opt_ty = types_.get_type(ins.type_id, err);
    if (!opt_ty) return false;
    auto* valid = builder_.CreateNot(ov);
    auto* payload = builder_.CreateSelect(ov, llvm::ConstantInt::get(ty, 0), val);
    llvm::Value* opt = llvm::Constant::getNullValue(opt_ty);
    opt = builder_.CreateInsertValue(opt, valid, {0u});
    opt = builder_.CreateInsertValue(opt, payload, {1u});
    out = {opt, ins.type_id, 0};
    return true;
}

static bool is_pointer_param(const CbpirType* t) {
    return t && (t->kind == CBPIR_TY_REF || t->kind == CBPIR_TY_PTR || t->kind == CBPIR_TY_PTR_MUT);
}

bool PirLowerer::eval_mut_arg(FnCtx& fctx, uint32_t id, bool wants_ptr_slot, llvm::Value*& ptr, std::string& err) {
    PirPlace pl{};
    if (eval_place(fctx, id, pl, err)) {
        if (is_block_terminated()) return true;
        ptr = pl.ptr;
        if (!wants_ptr_slot && is_pointer_param(types_.raw_type(pl.type_id)))
            ptr = builder_.CreateAlignedLoad(types_.ptr_type(), ptr, llvm::Align(std::max<uint64_t>(1, pl.align)));
        return true;
    }
    err.clear();
    PirVal v{};
    if (!eval_val(fctx, id, v, err)) return false;
    if (is_block_terminated()) return true;
    ptr = v.v ? v.v : llvm::ConstantPointerNull::get(types_.ptr_type());
    if (ptr->getType()->isPointerTy()) return true;
    auto tmp = alloc_local(fctx, v.type_id, err, "mut.tmp");
    if (!tmp.ptr) return false;
    builder_.CreateAlignedStore(v.v, tmp.ptr, llvm::Align(tmp.align));
    ptr = tmp.ptr;
    return true;
}

llvm::Value* PirLowerer::abi_arg(FnCtx& fctx, llvm::Value* v, llvm::Type* dst, bool is_signed) {
    auto* src = v->getType();
    if (src == dst) return v;
    if (src->isIntegerTy() && dst->isIntegerTy()) return builder_.CreateIntCast(v, dst, is_signed);
    if (src->isPointerTy() && dst->isIntegerTy()) return builder_.CreatePtrToInt(v, dst);
    if (src->isIntegerTy() && dst->isPointerTy()) return builder_.CreateIntToPtr(v, dst);
    const auto& dl = mod_.getDataLayout();
    if (src->isStructTy() && dst->isStructTy() && dl.getTypeStoreSize(src) == dl.getTypeStoreSize(dst)) {
        auto* tmp = create_entry_alloca(fctx, dst, 8, "arg.bitcast");
        builder_.CreateAlignedStore(v, tmp, llvm::Align(1));
        return builder_.CreateAlignedLoad(dst, tmp, llvm::Align(1));
    }
    return v;
}

bool PirLowerer::emit_call(FnCtx& fctx, const CbpirInst& ins, bool musttail,
                           PirVal& out, std::string& err) {
    if (static_cast<size_t>(ins.op0) + static_cast<size_t>(ins.op1) > view_.extra_u32_count) {
        err = "cbpir: call args out of bounds";
        return false;
    }
    const bool is_sym_callee = (ins.flags & CBPIR_IF_AUX_A) != 0u;

    // Suspend primitive opcodes (CBPIR_OP_SUSPEND_*)
    if (ins.opcode >= CBPIR_OP_SUSPEND_YIELD && ins.opcode <= CBPIR_OP_SUSPEND_CHUNK) {
        llvm::SmallVector<llvm::Value*, 4> args;
        for (uint32_t i = 0; i < ins.op1; ++i) {
            PirVal av{};
            if (!eval_val(fctx, view_.extra_u32[ins.op0 + i], av, err)) return false;
            args.push_back(av.v);
        }
        auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
        auto* void_ty = llvm::Type::getVoidTy(ctx_);
        llvm::Function* callee = nullptr;
        if (ins.opcode == CBPIR_OP_SUSPEND_YIELD) {
            callee = get_runtime_fn("keel_coro_yield", void_ty, {});
            builder_.CreateCall(callee, {});
            out = {nullptr, ins.type_id, 0};
            return true;
        }
        if (ins.opcode == CBPIR_OP_SUSPEND_SLEEP) {
            llvm::SmallVector<llvm::Type*, 3> ptys(args.size(), i64_ty);
            for (auto*& a : args) {
                if (a->getType() != i64_ty) a = builder_.CreateIntCast(a, i64_ty, true);
            }
            callee = get_runtime_fn("keel_io_reactor_sleep_ns", i64_ty, ptys);
            out = {builder_.CreateCall(callee, args), ins.type_id, 0};
            return true;
        }
        if (ins.opcode == CBPIR_OP_SUSPEND_RECV || ins.opcode == CBPIR_OP_SUSPEND_SEND) {
            // Normalize to 2 i64 args for stackless channel lowering if 1 arg given.
            while (args.size() < 2u) args.push_back(llvm::ConstantInt::get(i64_ty, 0));
            if (args.size() > 2u) args.resize(2u);
            for (auto*& a : args) {
                if (a->getType() != i64_ty) a = builder_.CreateIntCast(a, i64_ty, true);
            }
            const char* sym = (ins.opcode == CBPIR_OP_SUSPEND_RECV)
                                  ? "keel_sync_chan_recv"
                                  : "keel_sync_chan_send";
            callee = get_runtime_fn(sym, i64_ty, {i64_ty, i64_ty});
            out = {builder_.CreateCall(callee, args), ins.type_id, 0};
            return true;
        }
        if (ins.opcode == CBPIR_OP_SUSPEND_CHUNK) {
            llvm::Value* p = args.empty() ? llvm::ConstantPointerNull::get(types_.ptr_type())
                                          : (args[0]->getType()->isPointerTy()
                                                 ? args[0]
                                                 : builder_.CreateIntToPtr(args[0], types_.ptr_type()));
            callee = get_runtime_fn("keel_wasm_require_chunk", void_ty, {types_.ptr_type()});
            builder_.CreateCall(callee, {p});
            out = {nullptr, ins.type_id, 0};
            return true;
        }
    }

    // Unresolved runtime symbol call (CBPIR_IF_AUX_A)
    if (is_sym_callee) {
        std::string_view name = view_.sym_str(ins.op2);
        if (name == "__keel_likely" || name == "__keel_unlikely") {
            if (ins.op1 >= 1u) {
                if (!eval_val(fctx, view_.extra_u32[ins.op0], out, err)) return false;
                out.likelihood = (name == "__keel_likely") ? 1 : -1;
            }
            return true;
        }
        if (name == "keel_str_concat" && ins.op1 >= 2u) {
            PirVal a{}, b{};
            if (!eval_val(fctx, view_.extra_u32[ins.op0], a, err)) return false;
            if (!eval_val(fctx, view_.extra_u32[ins.op0 + 1u], b, err)) return false;
            CbpirInst synthetic = ins;
            synthetic.opcode = CBPIR_OP_STR_CONCAT;
            return emit_binary(fctx, synthetic, a, b, out, err);
        }
        if (name == "$kir.arena.evacuate" && ins.op1 >= 1u) {
            PirVal a{};
            if (!eval_val(fctx, view_.extra_u32[ins.op0], a, err)) return false;
            auto evac_fn = get_runtime_fn("keel_str_value_evacuate", llvm::Type::getVoidTy(ctx_),
                                          {types_.ptr_type(), types_.ptr_type()});
            std::function<bool(llvm::Value*, uint32_t, llvm::Value*&)> evac_val =
                [&](llvm::Value* v, uint32_t tid, llvm::Value*& res) -> bool {
                    if (types_.is_text(tid)) {
                        PirPlace src = alloc_local(fctx, tid, err, "evac.src");
                        PirPlace dst = alloc_local(fctx, tid, err, "evac.dst");
                        if (!src.ptr || !dst.ptr) return false;
                        builder_.CreateAlignedStore(v, src.ptr, llvm::Align(src.align));
                        builder_.CreateCall(evac_fn, {dst.ptr, src.ptr});
                        res = builder_.CreateAlignedLoad(types_.text_type(), dst.ptr, llvm::Align(dst.align));
                        return true;
                    }
                    const auto* rt = types_.raw_type(tid);
                    if (rt && rt->kind == CBPIR_TY_STRUCT) {
                        const auto* sinfo = types_.get_struct_fields(tid, err);
                        if (!sinfo) return false;
                        llvm::Value* agg = v;
                        for (size_t fi = 0; fi < sinfo->fields.size(); ++fi) {
                            const auto& fd = sinfo->fields[fi];
                            if (fd.omitted_zst) continue;
                            llvm::Value* fv = builder_.CreateExtractValue(agg, {fd.phys_index});
                            llvm::Value* efv = fv;
                            if (!evac_val(fv, fd.type_id, efv)) return false;
                            if (efv != fv) {
                                agg = builder_.CreateInsertValue(agg, efv, {fd.phys_index});
                            }
                        }
                        res = agg;
                        return true;
                    }
                    res = v;
                    return true;
                };
            llvm::Value* ev_res = a.v;
            if (!evac_val(a.v, a.type_id, ev_res)) return false;
            out = {ev_res, ins.type_id, 0};
            return true;
        }
        if (name == "$kir.string.evacuate" && ins.op1 >= 1u) {
            PirVal a{};
            if (!eval_val(fctx, view_.extra_u32[ins.op0], a, err)) return false;
            PirPlace src = alloc_local(fctx, a.type_id, err, "evac.src");
            PirPlace dst = alloc_local(fctx, a.type_id, err, "evac.dst");
            if (!src.ptr || !dst.ptr) return false;
            builder_.CreateAlignedStore(a.v, src.ptr, llvm::Align(src.align));
            auto* fn = get_runtime_fn("keel_str_value_evacuate", llvm::Type::getVoidTy(ctx_),
                                      {types_.ptr_type(), types_.ptr_type()});
            builder_.CreateCall(fn, {dst.ptr, src.ptr});
            out = {builder_.CreateAlignedLoad(types_.text_type(), dst.ptr, llvm::Align(dst.align)),
                   ins.type_id, 0};
            return true;
        }
        llvm::SmallVector<llvm::Value*, 8> args;
        llvm::SmallVector<llvm::Type*, 8> arg_tys;
        for (uint32_t i = 0; i < ins.op1; ++i) {
            PirVal av{};
            if (!eval_val(fctx, view_.extra_u32[ins.op0 + i], av, err)) return false;
            llvm::Value* v = av.v;
            if (types_.is_text(av.type_id) &&
                (name == "println" || name == "keel_println" || name == "eprintln" ||
                 name == "keel_eprintln" || name == "print_str" || name == "keel_print_str" ||
                 name == "trap" || name == "keel_trap" || starts_with(name, "keel_assert_eq"))) {
                if (!emit_string_as_cstr(fctx, av, v, err)) return false;
            }
            args.push_back(v);
            arg_tys.push_back(v->getType());
        }
        std::string sym(name);
        if (name == "$kir.select.fair") {
            sym = "keel_abi_select_wait_fair";
            auto* word = llvm::Type::getInt64Ty(ctx_);
            auto* cursor = new llvm::GlobalVariable(mod_, word, false,
                llvm::GlobalValue::PrivateLinkage, llvm::ConstantInt::get(word, 0),
                ".pir.select." + std::to_string(select_cursor_seq_++));
            cursor->setAlignment(llvm::Align(8));
            args.push_back(cursor);
            arg_tys.push_back(cursor->getType());
        }
        if (!starts_with(sym, "keel_") && !starts_with(sym, "llvm.") &&
            (sym == "println" || sym == "eprintln" || sym == "print_str" || sym == "print_i64" ||
             sym == "print_bool" || sym == "print_f64" || sym == "trap" ||
             sym == "assert_eq" || sym == "arena_create" || sym == "arena_destroy" ||
             sym == "arena_used" || sym == "arena_live")) {
            sym = "keel_" + sym;
        }
        llvm::Type* rty = types_.get_type(ins.type_id, err);
        if (!rty) return false;
        auto* fn = get_runtime_fn(sym, rty, arg_tys);
        auto* call = create_coerced_call(fn, args);
        // C bool arguments require zero extension even for computed i1 values.
        if (starts_with(sym, "keel_assert_eq")) {
            for (auto& arg : fn->args()) {
                if (!arg.getType()->isIntegerTy(1)) continue;
                arg.addAttr(llvm::Attribute::ZExt);
                call->addParamAttr(arg.getArgNo(), llvm::Attribute::ZExt);
            }
        }
        if (sym == "keel_trap") builder_.CreateUnreachable();
        if (sym == "keel_trap" || rty->isVoidTy()) {
            out = {nullptr, ins.type_id, 0};
            return true;
        }
        PirVal raw_res{call, ins.type_id, 0};
        if (call->getType() == rty) { out = raw_res; return true; }
        if (coerce_val(fctx, raw_res, ins.type_id, out, err)) return true;
        err = "runtime " + std::string(name) + ": " + err;
        return false;
    }

    // Resolved FuncId call
    const uint32_t callee_id = ins.op2;
    if (callee_id >= view_.func_count) {
        err = "cbpir: call callee FuncId out of bounds";
        return false;
    }
    const auto& cf = view_.funcs[callee_id];
    std::string_view cname = view_.sym_str(cf.name_sym);

    // Handle $tls.* thread-local address access!
    if ((cf.flags & CBPIR_FN_TLS_CELL) != 0u || starts_with(cname, "$tls.")) {
        auto it = tls_globals_.find(callee_id);
        if (it == tls_globals_.end()) {
            err = "cbpir: missing TLS global for " + std::string(cname);
            return false;
        }
        llvm::GlobalVariable* gv = it->second;
        if (config_.is_wasm) {
            out = {gv, ins.type_id, 0};
            return true;
        }
        auto* tl_intr = llvm::Intrinsic::getOrInsertDeclaration(
            &mod_, llvm::Intrinsic::threadlocal_address, {types_.ptr_type()});
        llvm::Value* addr = builder_.CreateCall(tl_intr, {gv});
        if (cf.tls_dtor_fn != CBPIR_NONE && funcs_[cf.tls_dtor_fn]) {
            auto* reg_fn = get_runtime_fn("keel_tls_register", llvm::Type::getVoidTy(ctx_),
                                          {types_.ptr_type(), types_.ptr_type()});
            builder_.CreateCall(reg_fn, {addr, funcs_[cf.tls_dtor_fn]});
        }
        out = {addr, ins.type_id, 0};
        return true;
    }

    // Handle $ffi.slice_ptr.*
    if (starts_with(cname, "$ffi.slice_ptr.") && ins.op1 >= 1u) {
        PirVal sl{};
        if (!eval_val(fctx, view_.extra_u32[ins.op0], sl, err)) return false;
        out = {builder_.CreateExtractValue(sl.v, {0u}), ins.type_id, 0};
        return true;
    }

    // Handle $scoped_mut.address.*
    if (starts_with(cname, "$scoped_mut.address.") && ins.op1 >= 1u) {
        uint32_t out_tid = (ins.type_id != CBPIR_NONE) ? ins.type_id : cf.ret_type;
        uint32_t arg_id = view_.extra_u32[ins.op0];
        if (starts_with(cname, "$scoped_mut.address.ref.")) {
            if (!eval_val(fctx, arg_id, out, err)) return false;
            out.type_id = out_tid;
            return true;
        }
        PirPlace pl{};
        if (eval_place(fctx, arg_id, pl, err)) {
            out = {pl.ptr, out_tid, 0};
            return true;
        }
        err.clear();
        PirVal v{};
        if (!eval_val(fctx, arg_id, v, err)) return false;
        PirPlace slot = alloc_local(fctx, v.type_id, err, "scoped.mut");
        if (!slot.ptr) return false;
        builder_.CreateAlignedStore(v.v, slot.ptr, llvm::Align(slot.align));
        out = {slot.ptr, out_tid, 0};
        return true;
    }

    // Inside a shielded defer cleanup, return the pre-shield cancellation snapshot.
    if (cname == "keel_task_is_cancelled" && fctx.cleanup_cancelled != nullptr) {
        uint32_t out_tid = (ins.type_id != CBPIR_NONE) ? ins.type_id : cf.ret_type;
        out = {fctx.cleanup_cancelled, out_tid, 0};
        return true;
    }

    // Handle extern "C" calls via C ABI (including text FFI & math intrinsics)
    if (uses_c_abi(cf)) {
        if (emit_text_ffi(fctx, cname, cf, ins, out, err)) return true;
        if (!err.empty()) return false;
        if (starts_with(cname, "keel_math_")) {
            if (emit_math_intrinsic(fctx, cname, cf, ins, out, err)) {
                return true;
            }
            if (!err.empty()) return false;
        }
        return emit_foreign_call(fctx, callee_id, ins, musttail, out, err);
    }

    llvm::Function* callee = funcs_[callee_id];
    if (!callee) {
        err = "cbpir: unresolved callee function " + std::string(cname);
        return false;
    }

    const bool dps_sret = fn_is_dps_sret_[callee_id];
    const bool compact_res = fn_is_compact_res_[callee_id];
    const bool borrowed = (cf.flags & CBPIR_FN_BORROW_MUT_SELF) != 0u;
    const bool expand_mut_slice = expands_mut_slice_params(callee_id);

    llvm::SmallVector<llvm::Value*, 8> call_args;
    PirPlace dps_slot{};
    if (dps_sret) {
        dps_slot = alloc_local(fctx, cf.ret_type, err, "dps.ret");
        if (!dps_slot.ptr) return false;
        call_args.push_back(dps_slot.ptr);
    }

    for (uint32_t i = 0; i < ins.op1; ++i) {
        uint32_t arg_id = view_.extra_u32[ins.op0 + i];
        const bool param_is_mut =
            (i == 0u && borrowed) ||
            (i < cf.params_len && (view_.fields[cf.params_start + i].flags & CBPIR_FIELDF_SCOPED_MUT) != 0u);
        if (param_is_mut) {
            const auto* param = i < cf.params_len ? types_.raw_type(view_.fields[cf.params_start + i].type_id) : nullptr;
            llvm::Value* ptr = nullptr;
            if (!eval_mut_arg(fctx, arg_id, is_pointer_param(param), ptr, err)) return false;
            if (is_block_terminated()) { out = {}; return true; }
            call_args.push_back(ptr);
            continue;
        }
        const bool byref = is_borrow_byref_param(callee_id, i);
        PirVal av{};
        bool have_value = false;
        if (byref) {
            // Even a successful place can be an alloca in this frame.
            musttail = false;
            const auto expected = view_.fields[cf.params_start + i].type_id;
            PirPlace pl{};
            if (eval_place(fctx, arg_id, pl, err)) {
                if (is_block_terminated()) { out = {}; return true; }
                PirTypeLayout layout{};
                if (!types_.get_layout(expected, layout, err)) return false;
                auto is_direct_byref_place = [&](uint32_t inst_local) -> bool {
                    for (unsigned depth = 0; depth < 32u; ++depth) {
                        if (inst_local < fctx.result_to_inst.size() &&
                            fctx.result_to_inst[inst_local] != CBPIR_NONE) {
                            inst_local = fctx.result_to_inst[inst_local];
                        }
                        if (inst_local >= fctx.pod->insts_len) return false;
                        const auto& pl_ins = view_.insts[fctx.pod->insts_start + inst_local];
                        if (pl_ins.opcode == CBPIR_OP_VAR) return true;
                        if (pl_ins.opcode == CBPIR_OP_FIELD) {
                            inst_local = pl_ins.op0;
                            continue;
                        }
                        if (pl_ins.opcode == CBPIR_OP_ARRAY_GET || pl_ins.opcode == CBPIR_OP_SLICE_INDEX) {
                            std::vector<TaggedArg> targs;
                            std::string tmp_err;
                            if (!parse_tagged_args(pl_ins.op0, pl_ins.op1, targs, tmp_err) || targs.empty()) {
                                return false;
                            }
                            inst_local = targs[0].payload;
                            continue;
                        }
                        return false;
                    }
                    return false;
                };
                const auto* pt = types_.raw_type(pl.type_id);
                if (pl.type_id != expected && pt &&
                    (pt->kind == CBPIR_TY_REF || pt->kind == CBPIR_TY_PTR || pt->kind == CBPIR_TY_PTR_MUT) &&
                    pt->first == expected) {
                    auto* raw_ptr = builder_.CreateAlignedLoad(
                        types_.ptr_type(), pl.ptr, llvm::Align(std::max<uint64_t>(1u, pl.align)));
                    if (pt->kind == CBPIR_TY_REF && layout.align <= 1u && is_direct_byref_place(arg_id)) {
                        call_args.push_back(raw_ptr);
                        continue;
                    }
                    auto* ty = types_.get_type(expected, err);
                    if (!ty) return false;
                    av = {builder_.CreateAlignedLoad(ty, raw_ptr, llvm::Align(1)), expected, 0};
                    have_value = true;
                }
                if (!have_value) {
                    if (pl.type_id == expected && pl.align >= layout.align && is_direct_byref_place(arg_id)) {
                        call_args.push_back(pl.ptr);
                        continue;
                    }
                    // Packed, computed-base, or coercible place. Do not evaluate its index twice.
                    auto* ty = types_.get_type(pl.type_id, err);
                    if (!ty) return false;
                    av = {builder_.CreateAlignedLoad(ty, pl.ptr, llvm::Align(std::max<uint64_t>(1u, pl.align))),
                          pl.type_id, 0};
                    have_value = true;
                }
            } else {
                err.clear();
            }
        }
        if (!have_value && !eval_val(fctx, arg_id, av, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        if (i < cf.params_len) {
            uint32_t expected_tid = view_.fields[cf.params_start + i].type_id;
            if (!coerce_val(fctx, av, expected_tid, av, err)) {
                err = "call " + std::string(cname) + ": " + err;
                return false;
            }
            if (byref) {
                auto tmp = alloc_local(fctx, expected_tid, err, "borrow.tmp");
                if (!tmp.ptr) return false;
                builder_.CreateAlignedStore(av.v, tmp.ptr, llvm::Align(tmp.align));
                call_args.push_back(tmp.ptr);
                continue;
            }
            if (expand_mut_slice && is_mut_slice_type(expected_tid)) {
                call_args.push_back(builder_.CreateExtractValue(av.v, {0u}));
                call_args.push_back(builder_.CreateExtractValue(av.v, {1u}));
                continue;
            }
        }
        call_args.push_back(av.v);
    }

    // Ensure argument count/types match callee prototype
    auto* ft = callee->getFunctionType();
    while (call_args.size() < ft->getNumParams()) {
        call_args.push_back(llvm::Constant::getNullValue(ft->getParamType(call_args.size())));
    }
    if (call_args.size() > ft->getNumParams() && !ft->isVarArg()) {
        call_args.resize(ft->getNumParams());
    }
    for (unsigned pi = 0; pi < ft->getNumParams(); ++pi)
        call_args[pi] = abi_arg(fctx, call_args[pi], ft->getParamType(pi), true);

    auto* call = builder_.CreateCall(callee, call_args);
    if (dps_sret) {
        llvm::Type* sret_ty = types_.get_type(cf.ret_type, err);
        call->addParamAttr(0, llvm::Attribute::NoAlias);
        call->addParamAttr(0, llvm::Attribute::WriteOnly);
        call->addParamAttr(0, llvm::Attribute::NonNull);
        call->addParamAttr(0, llvm::Attribute::NoUndef);
        call->addParamAttr(0, llvm::Attribute::getWithStructRetType(ctx_, sret_ty));
        if (dps_slot.align > 1u) {
            call->addParamAttr(0, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(dps_slot.align)));
        }
        auto* loaded = builder_.CreateAlignedLoad(sret_ty, dps_slot.ptr, llvm::Align(dps_slot.align));
        PirVal raw_ret{loaded, cf.ret_type, 0};
        if (ins.type_id != CBPIR_NONE && ins.type_id != cf.ret_type) {
            return coerce_val(fctx, raw_ret, ins.type_id, out, err);
        }
        out = raw_ret;
        return true;
    }
    if (musttail) {
        call->setTailCallKind(llvm::CallInst::TCK_MustTail);
    }
    if (callee->getReturnType()->isVoidTy()) {
        out = {nullptr, CBPIR_NONE, 0};
        return true;
    }
    if (compact_res) {
        // Expand compact { T, i64 } -> { i1, T, Enum }
        const auto* rt = types_.raw_type(cf.ret_type);
        llvm::Type* full_res_ty = types_.get_type(cf.ret_type, err);
        if (!rt || !full_res_ty) return false;
        auto* payload = builder_.CreateExtractValue(call, {0u});
        auto* tags = builder_.CreateExtractValue(call, {1u});
        auto* status = builder_.CreateTrunc(tags, llvm::Type::getInt1Ty(ctx_));
        auto* code64 = builder_.CreateLShr(tags, llvm::ConstantInt::get(llvm::Type::getInt64Ty(ctx_), 1u));
        const auto* et = types_.raw_type(rt->second);
        llvm::Type* tag_ty = et ? types_.get_enum_tag_type(*et) : llvm::Type::getInt32Ty(ctx_);
        auto* code = builder_.CreateTrunc(code64, tag_ty);
        llvm::Value* res = llvm::Constant::getNullValue(full_res_ty);
        res = builder_.CreateInsertValue(res, status, {0u});
        res = builder_.CreateInsertValue(res, payload, {1u});
        res = builder_.CreateInsertValue(res, code, {2u, 0u});
        out = {res, cf.ret_type, 0};
        return true;
    }
    PirVal raw_ret{call, cf.ret_type, 0};
    if (ins.type_id != CBPIR_NONE && ins.type_id != cf.ret_type) {
        return coerce_val(fctx, raw_ret, ins.type_id, out, err);
    }
    out = raw_ret;
    return true;
}

bool PirLowerer::emit_invoke(FnCtx& fctx, const CbpirInst& ins, PirVal& out, std::string& err) {
    if (static_cast<size_t>(ins.op0) + static_cast<size_t>(ins.op1) > view_.extra_u32_count) {
        err = "cbpir: invoke args out of bounds";
        return false;
    }
    PirVal callable{};
    if (!eval_val(fctx, ins.op2, callable, err)) return false;
    if (is_block_terminated()) { out = {}; return true; }
    const auto* ct = types_.raw_type(callable.type_id);
    const bool is_c_fnptr = ct && ct->kind == CBPIR_TY_FNPTR;
    if (is_c_fnptr && (ct->flags & CBPIR_TYF_C_ABI) != 0u) {
        if (static_cast<size_t>(ct->extra_start) + static_cast<size_t>(ct->extra_len) > view_.extra_u32_count) {
            err = "cbpir: c-abi fnptr param types out of bounds";
            return false;
        }
        llvm::SmallVector<PirVal, 8> arg_vals;
        arg_vals.reserve(ins.op1);
        for (uint32_t i = 0; i < ins.op1; ++i) {
            PirVal av{};
            if (!eval_val(fctx, view_.extra_u32[ins.op0 + i], av, err)) return false;
            if (is_block_terminated()) { out = {}; return true; }
            arg_vals.push_back(av);
        }
        uint32_t c_ret_tid = (ct->first != CBPIR_NONE) ? ct->first : ins.type_id;
        const uint32_t* param_tids = ct->extra_len ? (view_.extra_u32 + ct->extra_start) : nullptr;
        llvm::FunctionType* expected_ft = nullptr;
        CAbiArg ret_abi{};
        std::vector<CAbiArg> param_abis;
        if (!build_c_abi_fn_type(c_ret_tid, param_tids, ct->extra_len, expected_ft, ret_abi, param_abis, err)) {
            return false;
        }
        if (arg_vals.size() != param_abis.size()) {
            err = "cbpir: c-abi fnptr argument count mismatch"; return false;
        }
        llvm::SmallVector<llvm::Value*, 12> call_args;
        PirPlace sret_slot{};
        if (ret_abi.mode == CAbiPass::Sret) {
            sret_slot = alloc_local(fctx, c_ret_tid, err, "cabi.sret");
            if (!sret_slot.ptr) return false;
            call_args.push_back(sret_slot.ptr);
        }
        const bool ret_is_text = ret_abi.is_text;
        const CAbiFamily fam = c_abi_family();
        auto* i8_ty = llvm::Type::getInt8Ty(ctx_);
        auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
        auto gep_off = [&](llvm::Value* base, uint64_t off) {
            return off ? builder_.CreateInBoundsGEP(i8_ty, base, llvm::ConstantInt::get(i64_ty, off)) : base;
        };
        for (uint32_t i = 0; i < arg_vals.size(); ++i) {
            PirVal av = arg_vals[i];
            const auto& pa = param_abis[i];
            if (!coerce_val(fctx, av, param_tids[i], av, err)) return false;
            if (pa.is_text || pa.enum_tag_ty) {
                llvm::SmallVector<unsigned, 4> path;
                if (!unwrap_transparent_type(av.type_id, path, err)) return false;
                if (!path.empty()) av.v = builder_.CreateExtractValue(av.v, path);
            }
            if (pa.is_text) {
                llvm::Value* p = nullptr;
                if (!(ret_is_text ? emit_string_address(fctx, av, p, err)
                                  : emit_string_as_cstr(fctx, av, p, err))) {
                    return false;
                }
                call_args.push_back(p);
            } else if (pa.enum_tag_ty) {
                llvm::Value* tag = builder_.CreateExtractValue(av.v, {0u});
                if (tag->getType() != pa.enum_tag_ty) {
                    tag = builder_.CreateIntCast(tag, pa.enum_tag_ty, false);
                }
                call_args.push_back(tag);
            } else if (pa.mode != CAbiPass::Direct) {
                uint64_t al = (pa.mode == CAbiPass::Byval)
                                  ? (fam == CAbiFamily::SysV ? std::max<uint64_t>(8u, pa.layout.align)
                                                             : std::max<uint64_t>(1u, pa.layout.align))
                                  : std::max<uint64_t>(fam == CAbiFamily::Win64 ? 16u : 1u, pa.layout.align);
                llvm::Type* vty = types_.get_type(param_tids[i], err);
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
                    call_args.push_back(builder_.CreateAlignedLoad(pc.llvm_ty, gep_off(slot, pc.offset), llvm::Align(1)));
                }
            }
        }
        if (call_args.size() != expected_ft->getNumParams()) {
            err = "cbpir: c-abi fnptr lowered argument count mismatch"; return false;
        }
        for (unsigned pi = 0; pi < expected_ft->getNumParams(); ++pi) {
            llvm::Type* ety = expected_ft->getParamType(pi);
            if (call_args[pi]->getType() == ety) continue;
            if (call_args[pi]->getType()->isIntegerTy() && ety->isIntegerTy()) {
                call_args[pi] = builder_.CreateIntCast(call_args[pi], ety, false);
            } else if (call_args[pi]->getType()->isPointerTy() && ety->isIntegerTy()) {
                call_args[pi] = builder_.CreatePtrToInt(call_args[pi], ety);
            } else if (call_args[pi]->getType()->isIntegerTy() && ety->isPointerTy()) {
                call_args[pi] = builder_.CreateIntToPtr(call_args[pi], ety);
            }
        }
        llvm::Value* entry = callable.v;
        if (auto* st = llvm::dyn_cast<llvm::StructType>(entry->getType());
            st && st->getNumElements() && st->getElementType(0)->isPointerTy()) {
            entry = builder_.CreateExtractValue(entry, {0u});
        }
        auto* call = builder_.CreateCall(expected_ft, entry, call_args);
        if (!apply_c_abi_call_attrs(call, sret_slot.align, ret_abi, param_abis, err)) return false;
        profile_call(fctx, call);
        if (ins.flags & CBPIR_IF_DYN_SYNC) call->addFnAttr(llvm::Attribute::get(ctx_, "keel.dyn_sync"));
        call->addFnAttr(llvm::Attribute::get(ctx_, "keel.c_abi_indirect"));

        uint32_t out_tid = (ins.type_id != CBPIR_NONE) ? ins.type_id : c_ret_tid;
        if (ret_abi.mode == CAbiPass::Sret) {
            llvm::Type* sty = types_.get_type(c_ret_tid, err);
            if (!sty) return false;
            PirVal raw{builder_.CreateAlignedLoad(sty, sret_slot.ptr, llvm::Align(sret_slot.align)), c_ret_tid, 0};
            if (ins.type_id != CBPIR_NONE && ins.type_id != c_ret_tid) {
                return coerce_val(fctx, raw, ins.type_id, out, err);
            }
            out = raw;
            return true;
        }
        if (types_.is_void(c_ret_tid) || ret_abi.pieces.empty() || call->getType()->isVoidTy()) {
            out = {nullptr, out_tid, 0};
            return true;
        }
        if (ret_abi.is_text || ret_abi.enum_tag_ty) {
            llvm::SmallVector<unsigned, 4> path;
            uint32_t inner = c_ret_tid;
            if (!unwrap_transparent_type(inner, path, err)) return false;
            llvm::Value* value = call;
            if (ret_abi.is_text) {
                if (value->getType()->isIntegerTy()) value = builder_.CreateIntToPtr(value, types_.ptr_type());
                PirVal tv{};
                if (!emit_from_cstr(fctx, value, inner, tv, err)) return false;
                value = tv.v;
            } else {
                path.push_back(0u);
                if (value->getType() != ret_abi.enum_tag_ty) {
                    value = builder_.CreateIntCast(value, ret_abi.enum_tag_ty, false);
                }
            }
            if (!path.empty()) {
                llvm::Type* ty = types_.get_type(c_ret_tid, err);
                if (!ty) return false;
                value = builder_.CreateInsertValue(llvm::Constant::getNullValue(ty), value, path);
            }
            PirVal raw{value, c_ret_tid, 0};
            if (ins.type_id != CBPIR_NONE && ins.type_id != c_ret_tid) {
                return coerce_val(fctx, raw, ins.type_id, out, err);
            }
            out = raw;
            return true;
        }
        llvm::Type* orig_ret_ty = types_.get_type(c_ret_tid, err);
        if (!orig_ret_ty) return false;
        if (call->getType() == orig_ret_ty) {
            PirVal raw{call, c_ret_tid, 0};
            if (ins.type_id != CBPIR_NONE && ins.type_id != c_ret_tid) {
                return coerce_val(fctx, raw, ins.type_id, out, err);
            }
            out = raw;
            return true;
        }
        uint64_t buf_sz = ret_abi.layout.size;
        for (const auto& pc : ret_abi.pieces) buf_sz = std::max(buf_sz, pc.offset + pc.size);
        llvm::Value* slot = create_entry_alloca(
            fctx, llvm::ArrayType::get(i8_ty, buf_sz), std::max<uint64_t>(8u, ret_abi.layout.align), "cabi.ret");
        for (size_t pi = 0; pi < ret_abi.pieces.size(); ++pi) {
            llvm::Value* pv = ret_abi.pieces.size() == 1u
                                  ? static_cast<llvm::Value*>(call)
                                  : builder_.CreateExtractValue(call, {static_cast<unsigned>(pi)});
            builder_.CreateAlignedStore(pv, gep_off(slot, ret_abi.pieces[pi].offset), llvm::Align(1));
        }
        PirVal raw{builder_.CreateAlignedLoad(orig_ret_ty, slot, llvm::Align(ret_abi.layout.align)), c_ret_tid, 0};
        if (ins.type_id != CBPIR_NONE && ins.type_id != c_ret_tid) {
            return coerce_val(fctx, raw, ins.type_id, out, err);
        }
        out = raw;
        return true;
    }
    const bool has_sig = is_c_fnptr || (ct && ct->kind == CBPIR_TY_CLOSURE);
    const uint32_t nparams = has_sig && size_t(ct->extra_start) + ct->extra_len <= view_.extra_u32_count
                                 ? ct->extra_len : 0;
    const uint32_t ret_tid = has_sig && ct->first != CBPIR_NONE ? ct->first : ins.type_id;
    auto* ret_ty = types_.get_type(ret_tid, err);
    if (!ret_ty) return false;

    llvm::SmallVector<llvm::Value*, 8> args;
    llvm::SmallVector<llvm::Type*, 8> arg_tys;
    for (uint32_t i = 0; i < std::max(ins.op1, nparams); ++i) {
        const auto tid = i < nparams ? view_.extra_u32[ct->extra_start + i] : CBPIR_NONE;
        const auto* param = types_.raw_type(tid);
        const bool by_ref = param && param->kind == CBPIR_TY_REF;
        PirVal av{};
        if (i < ins.op1) {
            const auto id = view_.extra_u32[ins.op0 + i];
            if (by_ref) {
                if (!eval_mut_arg(fctx, id, false, av.v, err)) return false;
            } else if (!eval_val(fctx, id, av, err)) return false;
            if (is_block_terminated()) { out = {}; return true; }
        }
        auto* ty = by_ref ? types_.ptr_type() : types_.get_type(tid, err);
        if (!ty) return false;
        if (tid == CBPIR_NONE && av.v) ty = av.v->getType();
        if (ty->isVoidTy()) {
            ty = builder_.getInt8Ty();
            av.v = nullptr;
        } else if (av.v && !by_ref && tid != CBPIR_NONE) {
            if (!coerce_val(fctx, av, tid, av, err)) return false;
            av.v = abi_arg(fctx, av.v, ty, !types_.is_unsigned(av.type_id));
        }
        arg_tys.push_back(ty);
        args.push_back(av.v ? av.v : llvm::Constant::getNullValue(ty));
    }

    auto* entry = callable.v;
    if (auto* st = llvm::dyn_cast<llvm::StructType>(entry->getType());
        st && st->getNumElements() && st->getElementType(0)->isPointerTy())
        entry = builder_.CreateExtractValue(entry, {0u});
    auto invoke = [&] {
        auto* ft = llvm::FunctionType::get(ret_ty, arg_tys, false);
        auto* call = builder_.CreateCall(ft, entry, args);
        profile_call(fctx, call);
        if (ins.flags & CBPIR_IF_DYN_SYNC) call->addFnAttr(llvm::Attribute::get(ctx_, "keel.dyn_sync"));
        if (is_c_fnptr) call->addFnAttr(llvm::Attribute::get(ctx_, "keel.c_abi_indirect"));
        return call;
    };
    llvm::Value* result = nullptr;
    if (callable.v->getType()->isPointerTy() || is_c_fnptr) {
        result = invoke();
    } else {
        // A closure takes an extra leading argument only when its environment is present.
        auto* env = builder_.CreateExtractValue(callable.v, {1u});
        auto* plain = llvm::BasicBlock::Create(ctx_, "inv.plain", fctx.fn);
        auto* captured = llvm::BasicBlock::Create(ctx_, "inv.cap", fctx.fn);
        auto* join = llvm::BasicBlock::Create(ctx_, "inv.join", fctx.fn);
        builder_.CreateCondBr(builder_.CreateIsNull(env), plain, captured);
        builder_.SetInsertPoint(plain);
        auto* plain_call = invoke();
        auto* plain_end = builder_.GetInsertBlock();
        builder_.CreateBr(join);
        builder_.SetInsertPoint(captured);
        args.insert(args.begin(), env);
        arg_tys.insert(arg_tys.begin(), types_.ptr_type());
        auto* cap_call = invoke();
        auto* cap_end = builder_.GetInsertBlock();
        builder_.CreateBr(join);
        builder_.SetInsertPoint(join);
        if (!ret_ty->isVoidTy()) {
            auto* phi = builder_.CreatePHI(ret_ty, 2);
            phi->addIncoming(plain_call, plain_end);
            phi->addIncoming(cap_call, cap_end);
            result = phi;
        }
    }
    if (ret_ty->isVoidTy()) { out = {nullptr, ins.type_id, 0}; return true; }
    PirVal raw{result, ret_tid, 0};
    if (ins.type_id != CBPIR_NONE && ins.type_id != ret_tid)
        return coerce_val(fctx, raw, ins.type_id, out, err);
    out = raw;
    return true;
}

void PirLowerer::profile_call(FnCtx& f, llvm::CallInst* call) {
    auto* r = site(f, f.cur_inst_local, 4);
    if (!r || !call->isIndirectCall()) return;
    if (!f.counters) {
        llvm::SmallVector<InstrProfValueData, 4> values;
        for (unsigned i = 3; i < 2 + r[1]; i += 2) {
            if (auto length = r[i] >> 32) {
                const auto& plan = *config_.pgo;
                auto* names = reinterpret_cast<const char*>(plan.plan_bytes + plan.plan_size - profile_[3]);
                values.push_back({llvm::IndexedInstrProf::ComputeHash({names + uint32_t(r[i]), length}), r[i+1]});
                continue;
            }
            auto* fn = funcs_[r[i]];
            if (view_.insts[f.pod->insts_start + f.cur_inst_local].opcode == CBPIR_OP_DYN_CALL) {
                auto thunk = profile_thunks_.find(r[i]);
                if (thunk == profile_thunks_.end()) continue;
                fn = thunk->second;
            }
            if (!fn || fn->getFunctionType() != call->getFunctionType() || fn->getCallingConv() != call->getCallingConv() ||
                fn->isInterposable() || fn->getFnAttribute("target-features") != f.fn->getFnAttribute("target-features")) continue;
            values.push_back({llvm::IndexedInstrProf::ComputeHash(llvm::getIRPGOFuncName(*fn)), r[i+1]});
        }
        llvm::annotateValueSite(mod_, *call, values, r[2], llvm::IPVK_IndirectCallTarget, 4);
        return;
    }
    // The worker owns this cache. Bracket compound updates for snapshot readers.
    auto& b = builder_;
    auto* update = llvm::BasicBlock::Create(ctx_, "kpgo.icp", f.fn);
    auto* done = llvm::BasicBlock::Create(ctx_, "kpgo.done", f.fn);
    b.CreateCondBr(b.CreateIsNull(f.counters), done, update);
    b.SetInsertPoint(update);
    auto* ty = b.getInt64Ty();
    auto* base = b.CreateConstGEP1_64(ty, f.counters, profile_[0] + 10 * r[0]);
    auto* rev = b.CreateLoad(b.getPtrTy(), b.CreateConstGEP1_64(ty, mod_.getNamedGlobal("kpgo_tls"), 4));
    auto load = [&](llvm::Value* p) { auto* v = b.CreateLoad(ty, p); v->setAtomic(llvm::AtomicOrdering::Monotonic); return v; };
    auto store = [&](llvm::Value* p, llvm::Value* v) { b.CreateStore(v, p)->setAtomic(llvm::AtomicOrdering::Release); };
    auto* version = load(rev);
    store(rev, b.CreateAdd(version, b.getInt64(1)));
    b.CreateFence(llvm::AtomicOrdering::Release);
    store(base, b.CreateAdd(load(base), b.getInt64(1)));
    auto* target = b.CreatePtrToInt(call->getCalledOperand(), ty);
    llvm::Value* hit = b.getFalse();
    for (unsigned i = 1; i < 9; i += 2) {
        auto* match = b.CreateICmpEQ(target, load(b.CreateConstGEP1_64(ty, base, i)));
        auto* count = b.CreateConstGEP1_64(ty, base, i + 1);
        store(count, b.CreateAdd(load(count), b.CreateZExt(match, ty)));
        hit = b.CreateOr(hit, match);
    }
    auto* miss = llvm::BasicBlock::Create(ctx_, "kpgo.miss", f.fn);
    auto* publish = llvm::BasicBlock::Create(ctx_, "kpgo.publish", f.fn);
    b.CreateCondBr(hit, publish, miss);
    b.SetInsertPoint(miss);
    b.CreateCall(get_runtime_fn("kpgo_icp_miss", b.getVoidTy(), {b.getPtrTy(), ty}), {base, target});
    b.CreateBr(publish);
    b.SetInsertPoint(publish);
    store(rev, b.CreateAdd(version, b.getInt64(2)));
    b.CreateBr(done);
    b.SetInsertPoint(done);
}

bool PirLowerer::lower_expr_op(FnCtx& fctx, const CbpirInst& ins, uint32_t inst_local,
                               bool as_stmt, PirVal& out, bool& handled, std::string& err) {
    handled = true;
    auto record_ssa = [&](const PirVal& v) {
        record_ssa_val(fctx, inst_local, as_stmt, v, out);
    };
    (void)record_ssa;
    switch (ins.opcode) {
    case CBPIR_OP_SIMD: {
        std::vector<TaggedArg> args;
        if (!parse_tagged_args(ins.op0, ins.op1, args, err)) return false;
        if (args.empty() || args.size() > 3) { err = "cbpir: invalid SIMD arity"; return false; }
        PirVal vals[3]{};
        for (size_t i = 0; i < args.size(); ++i) {
            if (args[i].tag != CBPIR_XTAG_VALUE) { err = "cbpir: expected SIMD value"; return false; }
            if (!eval_val(fctx, args[i].payload, vals[i], err)) return false;
            if (is_block_terminated()) { out = {}; return true; }
        }
        auto* result = types_.get_type(ins.type_id, err);
        if (!result || !vals[0].v) return false;
        const auto* t = types_.raw_type(vals[0].type_id);
        const bool inbounds = (ins.flags & CBPIR_FLAG_INBOUNDS) != 0u;
        auto* v = emit_simd_op(fctx, ins.op2, result, vals[0].v, vals[1].v, vals[2].v,
                               ins.op2 == CBPIR_SIMD_LSHR || (t && types_.is_unsigned(t->first)),
                               inbounds);
        if (!v || v->getType() != result) { err = "cbpir: invalid SIMD operands or shuffle mask"; return false; }
        if (ins.op2 == CBPIR_SIMD_STORE) out = {};
        else record_ssa({v, ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_PARAM: {
        if (ins.op0 >= fctx.param_vals.size()) {
            err = "cbpir: PARAM index out of bounds";
            return false;
        }
        record_ssa({fctx.param_vals[ins.op0],
                    ins.type_id != CBPIR_NONE ? ins.type_id : fctx.param_types[ins.op0], 0});
        return true;
    }

    case CBPIR_OP_CONST: {
        if (ins.op0 >= view_.const_count) {
            err = "cbpir: CONST id out of bounds";
            return false;
        }
        const auto& c = view_.consts[ins.op0];
        uint32_t tid = (ins.type_id != CBPIR_NONE) ? ins.type_id : c.type_id;
        if ((ins.flags & CBPIR_IF_AUX_A) != 0u && c.len_or_hi == CBPIR_CONST_UNDEF) {
            llvm::Type* ty = types_.get_type(tid, err);
            if (!ty) return false;
            record_ssa({ty->isVoidTy() ? nullptr : static_cast<llvm::Value*>(llvm::PoisonValue::get(ty)), tid, 0});
            return true;
        }
        if (types_.is_text(tid)) {
            std::string_view raw;
            if (!resolve_cbpir_strtab_span(view_.strtab, view_.strtab_len,
                                           c.bits_or_off, c.len_or_hi,
                                           /*require_nul=*/false, raw)) {
                err = "cbpir: string constant out of strtab bounds";
                return false;
            }
            record_ssa({make_kova_text_constant(raw), tid, 0});
            return true;
        }
        if (const auto* ctr = types_.raw_type(tid);
            ctr && (ctr->kind == CBPIR_TY_PTR || ctr->kind == CBPIR_TY_PTR_MUT)) {
            const auto* pte = types_.raw_type(ctr->first);
            if (pte && pte->kind == CBPIR_TY_U8 && c.len_or_hi > 0u) {
                std::string_view raw;
                if (!resolve_cbpir_strtab_span(view_.strtab, view_.strtab_len,
                                               c.bits_or_off, c.len_or_hi,
                                               /*require_nul=*/true, raw)) {
                    err = "cbpir: c-string constant out of strtab bounds or missing NUL terminator";
                    return false;
                }
                record_ssa({get_c_string_global(raw), tid, 0});
                return true;
            }
        }
        llvm::Type* ty = types_.get_type(tid, err);
        if (!ty) return false;
        if (ty->isVoidTy()) {
            record_ssa({nullptr, tid, 0});
            return true;
        }
        if (c.len_or_hi == CBPIR_CONST_UNDEF) {
            record_ssa({llvm::PoisonValue::get(ty), tid, 0});
            return true;
        }
        if (ty->isFloatTy()) {
            uint32_t bits32 = static_cast<uint32_t>(c.bits_or_off);
            float f = std::bit_cast<float>(bits32);
            record_ssa({llvm::ConstantFP::get(ty, f), tid, 0});
            return true;
        }
        if (ty->isDoubleTy()) {
            double d = std::bit_cast<double>(c.bits_or_off);
            record_ssa({llvm::ConstantFP::get(ty, d), tid, 0});
            return true;
        }
        if (ty->isIntegerTy()) {
            record_ssa({llvm::ConstantInt::get(ty, c.bits_or_off, !types_.is_unsigned(tid)), tid, 0});
            return true;
        }
        if (ty->isPointerTy()) {
            llvm::Value* v = (c.bits_or_off == 0u)
                ? static_cast<llvm::Value*>(llvm::ConstantPointerNull::get(types_.ptr_type()))
                : builder_.CreateIntToPtr(
                      llvm::ConstantInt::get(types_.word_type(), c.bits_or_off), types_.ptr_type());
            record_ssa({v, tid, 0});
            return true;
        }
        record_ssa({llvm::Constant::getNullValue(ty), tid, 0});
        return true;
    }

    case CBPIR_OP_COPY: {
        PirVal v{};
        if (!eval_val(fctx, ins.op0, v, err)) return false;
        record_ssa(v);
        return true;
    }

    case CBPIR_OP_ALLOCA: {
        uint32_t elem_tid = ins.type_id;
        if (const auto* pt = types_.raw_type(ins.type_id);
            pt && (pt->kind == CBPIR_TY_PTR || pt->kind == CBPIR_TY_PTR_MUT) &&
            pt->first != CBPIR_NONE) {
            elem_tid = pt->first;
        }
        PirPlace pl = alloc_local(fctx, elem_tid, err, "alloca");
        if (!pl.ptr) return false;
        if ((ins.flags & CBPIR_IF_AUX_A) != 0u && ins.op0 != CBPIR_NONE) {
            PirVal iv{};
            if (!eval_val(fctx, ins.op0, iv, err)) return false;
            if (!coerce_val(fctx, iv, elem_tid, iv, err)) return false;
            if (iv.v) builder_.CreateAlignedStore(iv.v, pl.ptr, llvm::Align(pl.align));
        }
        record_ssa({pl.ptr, ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_LOAD: {
        PirVal addr{};
        if (!eval_val(fctx, ins.op0, addr, err)) return false;
        llvm::Type* ty = types_.get_type(ins.type_id, err);
        if (!ty || ty->isVoidTy()) { out = {}; return true; }
        PirTypeLayout layout{};
        if (!types_.get_layout(ins.type_id, layout, err)) return false;
        auto* ld = builder_.CreateAlignedLoad(ty, addr.v, llvm::Align(std::max<uint64_t>(1u, layout.align)));
        if ((ins.flags & CBPIR_IF_VOLATILE) != 0u) ld->setVolatile(true);
        attach_nonnull_if_ref(ld, ins.type_id);
        if (fctx.stack_slots.count(addr.v)) attach_stack_md(ld, addr.v);
        record_ssa({ld, ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_STORE: {
        PirVal addr{}, val{};
        if (!eval_val(fctx, ins.op0, addr, err)) return false;
        if (!eval_val(fctx, ins.op1, val, err)) return false;
        if (val.v) {
            const auto* pt = types_.raw_type(addr.type_id);
            if (pt && (pt->kind == CBPIR_TY_PTR || pt->kind == CBPIR_TY_PTR_MUT) &&
                pt->first != CBPIR_NONE && !types_.is_void(pt->first)) {
                if (val.type_id != pt->first && !coerce_val(fctx, val, pt->first, val, err)) return false;
            }
            if (val.v && !llvm::isa<llvm::UndefValue>(val.v)) {
                uint64_t align = 1u;
                if (val.type_id != CBPIR_NONE) {
                    PirTypeLayout l{};
                    if (types_.get_layout(val.type_id, l, err)) align = std::max<uint64_t>(1u, l.align);
                }
                auto* st = builder_.CreateAlignedStore(val.v, addr.v, llvm::Align(align));
                if ((ins.flags & CBPIR_IF_VOLATILE) != 0u) st->setVolatile(true);
                if (fctx.stack_slots.count(addr.v)) attach_stack_md(st, addr.v);
            }
        }
        out = {};
        return true;
    }

    case CBPIR_OP_ADD:
    case CBPIR_OP_SUB:
    case CBPIR_OP_MUL:
    case CBPIR_OP_DIV:
    case CBPIR_OP_REM:
    case CBPIR_OP_EQ:
    case CBPIR_OP_NE:
    case CBPIR_OP_LT:
    case CBPIR_OP_LE:
    case CBPIR_OP_GT:
    case CBPIR_OP_GE:
    case CBPIR_OP_BIT_AND:
    case CBPIR_OP_BIT_OR:
    case CBPIR_OP_BIT_XOR:
    case CBPIR_OP_SHL:
    case CBPIR_OP_SHR:
    case CBPIR_OP_STR_CONCAT: {
        PirVal lhs{}, rhs{};
        if (!eval_val(fctx, ins.op0, lhs, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        if (!eval_val(fctx, ins.op1, rhs, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        PirVal res{};
        if (!emit_binary(fctx, ins, lhs, rhs, res, err)) return false;
        record_ssa(res);
        return true;
    }

    case CBPIR_OP_LOG_AND:
    case CBPIR_OP_LOG_OR: {
        // Short-circuiting boolean logic (matches llvm_lower_expr.kova:694-717)
        PirVal lhs{};
        if (!eval_val(fctx, ins.op0, lhs, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        const bool is_and = (ins.opcode == CBPIR_OP_LOG_AND);
        auto* rhs_bb = llvm::BasicBlock::Create(ctx_, "logic.rhs." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* short_bb = llvm::BasicBlock::Create(ctx_, "logic.short." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* exit_bb = llvm::BasicBlock::Create(ctx_, "logic.end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* br = is_and ? builder_.CreateCondBr(lhs.v, rhs_bb, short_bb)
                          : builder_.CreateCondBr(lhs.v, short_bb, rhs_bb);
        attach_branch_weights(br, lhs.likelihood);
        profile_branch(fctx, inst_local, br);

        builder_.SetInsertPoint(short_bb);
        builder_.CreateBr(exit_bb);

        builder_.SetInsertPoint(rhs_bb);
        PirVal rhs{};
        if (!eval_val(fctx, ins.op1, rhs, err)) return false;
        llvm::BasicBlock* eval_bb = builder_.GetInsertBlock();
        const bool rhs_live = !is_block_terminated();
        if (rhs_live) builder_.CreateBr(exit_bb);

        builder_.SetInsertPoint(exit_bb);
        llvm::Value* short_val = is_and ? llvm::ConstantInt::getFalse(ctx_)
                                        : llvm::ConstantInt::getTrue(ctx_);
        if (!rhs_live) {
            record_ssa({short_val, ins.type_id, 0});
        } else {
            auto* phi = builder_.CreatePHI(llvm::Type::getInt1Ty(ctx_), 2);
            phi->addIncoming(short_val, short_bb);
            phi->addIncoming(rhs.v, eval_bb);
            record_ssa({phi, ins.type_id, 0});
        }
        return true;
    }

    case CBPIR_OP_NEG: {
        PirVal v{};
        if (!eval_val(fctx, ins.op0, v, err)) return false;
        if (v.v->getType()->isFloatingPointTy()) {
            record_ssa({builder_.CreateFNeg(v.v), ins.type_id, 0});
        } else {
            PirVal zero{llvm::ConstantInt::get(v.v->getType(), 0), v.type_id, 0};
            CbpirInst sub_ins = ins;
            sub_ins.opcode = CBPIR_OP_SUB;
            PirVal res{};
            if (!emit_binary(fctx, sub_ins, zero, v, res, err)) return false;
            record_ssa(res);
        }
        return true;
    }

    case CBPIR_OP_NOT: {
        PirVal v{};
        if (!eval_val(fctx, ins.op0, v, err)) return false;
        record_ssa({builder_.CreateNot(v.v), ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_BIT_NOT: {
        PirVal v{};
        if (!eval_val(fctx, ins.op0, v, err)) return false;
        record_ssa({builder_.CreateNot(v.v), ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_DEREF: {
        PirPlace pl{};
        if (!eval_place(fctx, inst_local, pl, err)) return false; if (is_block_terminated()) { record_ssa({nullptr, CBPIR_NONE, 0}); return true; }
        llvm::Type* ty = types_.get_type(pl.type_id, err);
        if (!ty || ty->isVoidTy()) { out = {}; return true; }
        auto* ld = builder_.CreateAlignedLoad(ty, pl.ptr, llvm::Align(pl.align));
        record_ssa({ld, pl.type_id, 0});
        return true;
    }

    case CBPIR_OP_ADDR_LOCAL: {
        PirPlace pl{};
        if (ins.op1 == 0u && find_local(fctx, ins.op0, pl)) {
            record_ssa({pl.ptr, ins.type_id, 0});
            return true;
        }
        if (eval_place(fctx, ins.op0, pl, err)) {
            record_ssa({pl.ptr, ins.type_id, 0});
            return true;
        }
        err.clear();
        PirVal v{};
        if (!eval_val(fctx, ins.op0, v, err)) return false;
        PirPlace slot = alloc_local(fctx, v.type_id, err, "addr.tmp");
        if (!slot.ptr) return false;
        builder_.CreateAlignedStore(v.v, slot.ptr, llvm::Align(slot.align));
        record_ssa({slot.ptr, ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_INTOP: {
        PirVal a{}, b{};
        if (!eval_val(fctx, ins.op0, a, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        if (ins.op2 != CBPIR_INTOP_CTZ) { if (!eval_val(fctx, ins.op1, b, err)) return false; if (is_block_terminated()) { out = {}; return true; } }
        PirVal res{};
        if (!emit_intop(fctx, ins, a, b, res, err)) return false;
        record_ssa(res);
        return true;
    }

    case CBPIR_OP_CAST: {
        PirVal v{};
        if (!eval_val(fctx, ins.op0, v, err)) return false;
        PirVal res{};
        if (!emit_cast(fctx, v, ins.type_id, res, err)) return false;
        record_ssa(res);
        return true;
    }

    case CBPIR_OP_BITCAST: {
        PirVal v{};
        if (!eval_val(fctx, ins.op0, v, err)) return false;
        llvm::Type* dst_ty = types_.get_type(ins.type_id, err);
        if (!dst_ty || !v.v || (v.v->getType() != dst_ty && !llvm::CastInst::castIsValid(llvm::Instruction::BitCast, v.v, dst_ty))) { if (dst_ty) err = "cbpir: invalid bitcast"; return false; }
        llvm::Value* res = (v.v->getType() == dst_ty) ? v.v : builder_.CreateBitCast(v.v, dst_ty);
        record_ssa({res, ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_WIDEN: {
        PirVal v{};
        if (!eval_val(fctx, ins.op0, v, err)) return false;
        const auto* dt = types_.raw_type(ins.type_id);
        if (dt && dt->kind == CBPIR_TY_ERRUNION) {
            llvm::Type* eu_ty = types_.get_type(ins.type_id, err);
            if (!eu_ty) return false;
            llvm::Value* init = builder_.CreateInsertValue(
                llvm::Constant::getNullValue(eu_ty),
                llvm::ConstantInt::get(llvm::Type::getInt32Ty(ctx_), ins.op1), {0u});
            PirPlace slot = alloc_local(fctx, ins.type_id, err, "widen.eu");
            if (!slot.ptr) return false;
            builder_.CreateAlignedStore(init, slot.ptr, llvm::Align(slot.align));
            if (v.v && !types_.is_void(v.type_id)) {
                auto* pbase = builder_.CreateStructGEP(eu_ty, slot.ptr, 1u);
                builder_.CreateAlignedStore(v.v, pbase, llvm::Align(1));
            }
            auto* loaded = builder_.CreateAlignedLoad(eu_ty, slot.ptr, llvm::Align(slot.align));
            record_ssa({loaded, ins.type_id, 0});
            return true;
        }
        PirVal res{};
        if (!coerce_val(fctx, v, ins.type_id, res, err)) return false;
        record_ssa(res);
        return true;
    }

    case CBPIR_OP_SIZEOF: {
        PirTypeLayout l{};
        if (!types_.get_layout(ins.op0, l, err)) return false;
        record_ssa({llvm::ConstantInt::get(llvm::Type::getInt64Ty(ctx_), l.size), ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_ALIGNOF: {
        PirTypeLayout l{};
        if (!types_.get_layout(ins.op0, l, err)) return false;
        record_ssa({llvm::ConstantInt::get(llvm::Type::getInt64Ty(ctx_), l.align), ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_CALL:
    case CBPIR_OP_CALL_RESOLVED: {
        PirVal res{};
        if (!emit_call(fctx, ins, /*musttail=*/false, res, err)) return false;
        record_ssa(res);
        return true;
    }

    case CBPIR_OP_MUST_TAIL_CALL: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (!targs.empty() && targs[0].tag == CBPIR_XTAG_VALUE) {
            PirVal res{};
            if (!eval_val(fctx, targs[0].payload, res, err)) return false;
            if (!emit_return(fctx, res, true, err)) return false;
        }
        out = {};
        return true;
    }

    case CBPIR_OP_FN_ADDR:
    case CBPIR_OP_ADDRESS_OF: {
        const auto* ft_raw = types_.raw_type(ins.type_id);
        const bool is_closure_val = (ft_raw && ft_raw->kind == CBPIR_TY_CLOSURE);
        const bool want_c_abi =
            ft_raw && ft_raw->kind == CBPIR_TY_FNPTR && (ft_raw->flags & CBPIR_TYF_C_ABI) != 0u;
        llvm::Value* fn_ptr = nullptr;
        if (ins.opcode == CBPIR_OP_FN_ADDR && ins.op0 != CBPIR_NONE && ins.op0 < funcs_.size() && funcs_[ins.op0]) {
            fn_ptr = want_c_abi
                         ? resolve_c_abi_fn_ptr(funcs_[ins.op0], err)
                         : static_cast<llvm::Value*>(funcs_[ins.op0]);
            if (!fn_ptr) return false;
        } else {
            uint32_t sym = (ins.opcode == CBPIR_OP_FN_ADDR) ? ins.op1 : ins.op0;
            std::string_view sname = view_.sym_str(sym);
            fn_ptr = mod_.getFunction(llvm::StringRef(sname.data(), sname.size()));
            if (!fn_ptr) fn_ptr = mod_.getFunction("kova_fn_" + std::string(sname));
            if (!fn_ptr) fn_ptr = mod_.getFunction("keel_fn_" + std::string(sname));
            if (!fn_ptr) fn_ptr = mod_.getNamedGlobal(llvm::StringRef(sname.data(), sname.size()));
            if (fn_ptr && ins.opcode == CBPIR_OP_FN_ADDR && want_c_abi) {
                fn_ptr = resolve_c_abi_fn_ptr(fn_ptr, err);
                if (!fn_ptr) return false;
            }
            if (!fn_ptr) fn_ptr = llvm::ConstantPointerNull::get(types_.ptr_type());
        }
        if (is_closure_val) {
            llvm::Type* cl_ty = types_.get_type(ins.type_id, err);
            if (!cl_ty) return false;
            llvm::Value* cl = llvm::Constant::getNullValue(cl_ty);
            cl = builder_.CreateInsertValue(cl, fn_ptr, {0u});
            record_ssa({cl, ins.type_id, 0});
        } else {
            record_ssa({fn_ptr, ins.type_id, 0});
        }
        return true;
    }

    case CBPIR_OP_INVOKE: {
        PirVal res{};
        if (!emit_invoke(fctx, ins, res, err)) return false;
        record_ssa(res);
        return true;
    }

    case CBPIR_OP_PTR_LOAD:
    case CBPIR_OP_PTR_STORE: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 3u) { err = "cbpir: PTR_LOAD/STORE requires type, addr, index"; return false; }
        uint32_t elem_tid = (targs[0].tag == CBPIR_XTAG_TYPE) ? targs[0].payload : ins.type_id;
        llvm::Type* elem_ty = types_.get_type(elem_tid, err);
        PirTypeLayout el{};
        if (!types_.get_layout(elem_tid, el, err)) return false;
        PirVal addr{}, index{};
        if (!eval_val(fctx, targs[1].payload, addr, err)) return false;
        if (!eval_val(fctx, targs[2].payload, index, err)) return false;
        llvm::Value* base_ptr = addr.v->getType()->isPointerTy()
            ? addr.v : builder_.CreateIntToPtr(addr.v, types_.ptr_type());
        llvm::Value* widx = builder_.CreateIntCast(
            index.v,
            types_.word_type(),
            !types_.is_unsigned(index.type_id));
        const bool verified = (ins.flags & CBPIR_IF_VERIFIED) != 0u;
        llvm::Value* gep = verified ? builder_.CreateInBoundsGEP(elem_ty, base_ptr, {widx})
                                    : builder_.CreateGEP(elem_ty, base_ptr, {widx});
        uint64_t align = verified ? std::max<uint64_t>(1u, el.align) : 1u;
        if (ins.opcode == CBPIR_OP_PTR_LOAD) {
            auto* ld = builder_.CreateAlignedLoad(elem_ty, gep, llvm::Align(align));
            if ((ins.flags & CBPIR_IF_AUX_A) != 0u) {
                ld->setMetadata(llvm::LLVMContext::MD_invariant_load, md_empty_);
            }
            record_ssa({ld, elem_tid, 0});
        } else {
            if (targs.size() < 4u) { err = "cbpir: PTR_STORE missing value"; return false; }
            PirVal val{};
            if (!eval_val(fctx, targs[3].payload, val, err)) return false;
            builder_.CreateAlignedStore(val.v, gep, llvm::Align(align));
            out = {};
        }
        return true;
    }


    default:
        handled = false;
        return true;
    }
}

} // namespace kova::pir
