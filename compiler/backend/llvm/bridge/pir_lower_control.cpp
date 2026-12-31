// verify_cmd: KOVA_CGU_JOBS=2 cmake --build build-perf3 --target kova -j 2 && KOVA_BIN=build-perf3/kova python3 -B tests/verify/perf3_llvm_opt/test_perf3.py && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && python3 -B scripts/audit_stage1_boundaries.py
#include "pir_lower_internal.h"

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
#include <limits>
#include <optional>

namespace kova::pir {

using namespace kova::cbpir;

namespace {

bool fail_niche(std::string& err, std::string_view op, uint32_t type_id) {
    if (err.empty()) err = "cbpir: " + std::string(op) + " failed for type_id=" + std::to_string(type_id);
    return false;
}

llvm::Value* extract_nullable_opt_ptr(llvm::IRBuilder<>& builder, const PirTypeCache& types,
                                      uint32_t opt_type_id, llvm::Value* opt_val) {
    if (!opt_val) return nullptr;
    const auto* opt_ty = types.raw_type(opt_type_id);
    const auto* inner = opt_ty ? types.raw_type(opt_ty->first) : nullptr;
    if (inner && inner->kind == CBPIR_TY_DYN) {
        auto* st_ty = llvm::dyn_cast<llvm::StructType>(opt_val->getType());
        if (!st_ty || st_ty->getNumElements() < 2u) return nullptr;
        llvm::Value* vt = builder.CreateExtractValue(opt_val, {1u});
        return vt->getType()->isPointerTy() ? vt : nullptr;
    }
    return opt_val->getType()->isPointerTy() ? opt_val : nullptr;
}
} // namespace

bool PirLowerer::emit_atomic(FnCtx& fctx, const CbpirInst& ins, PirVal& out, std::string& err) {
    const llvm::AtomicOrdering succ_ord = to_llvm_ordering(unpack_atomic_ord(ins.flags));

    if (ins.opcode == CBPIR_OP_ATOMIC_SPIN_HINT) {
        llvm::Triple tr(config_.triple);
        if (tr.isX86()) {
            auto* asm_ty = llvm::FunctionType::get(llvm::Type::getVoidTy(ctx_), false);
            auto* ia = llvm::InlineAsm::get(asm_ty, "pause", "", /*hasSideEffects=*/true);
            builder_.CreateCall(ia);
        } else if (tr.isAArch64()) {
            auto* asm_ty = llvm::FunctionType::get(llvm::Type::getVoidTy(ctx_), false);
            auto* ia = llvm::InlineAsm::get(asm_ty, "yield", "", /*hasSideEffects=*/true);
            builder_.CreateCall(ia);
        }
        out = {nullptr, CBPIR_NONE, 0};
        return true;
    }

    if (ins.opcode == CBPIR_OP_ATOMIC_FENCE) {
        const bool single_thread = (ins.op0 == 1u) || ((ins.flags & CBPIR_IF_SCOPED) != 0u);
        auto ssid = single_thread ? llvm::SyncScope::SingleThread : llvm::SyncScope::System;
        builder_.CreateFence(succ_ord, ssid);
        out = {nullptr, CBPIR_NONE, 0};
        return true;
    }

    auto to_ptr = [&](const PirVal& addr_v) -> llvm::Value* {
        if (addr_v.v->getType()->isPointerTy()) return addr_v.v;
        return builder_.CreateIntToPtr(addr_v.v, types_.ptr_type());
    };

    if (ins.opcode == CBPIR_OP_ATOMIC_LOAD) {
        PirVal addr{};
        if (!eval_val(fctx, ins.op0, addr, err)) return false;
        llvm::Type* ty = width_sym_to_type(ins.op1, ins.type_id, err);
        if (!ty) return false;
        uint64_t align = std::max<uint64_t>(1u, mod_.getDataLayout().getTypeStoreSize(ty).getFixedValue());
        auto* ld = builder_.CreateAlignedLoad(ty, to_ptr(addr), llvm::Align(align));
        ld->setAtomic(succ_ord);
        out = {ld, ins.type_id, 0};
        return true;
    }

    if (ins.opcode == CBPIR_OP_ATOMIC_STORE) {
        PirVal addr{}, val{};
        if (!eval_val(fctx, ins.op0, addr, err)) return false;
        if (!eval_val(fctx, ins.op1, val, err)) return false;
        llvm::Type* ty = width_sym_to_type(ins.op2, val.type_id, err);
        if (!ty) return false;
        llvm::Value* sv = val.v;
        if (sv->getType() != ty && sv->getType()->isIntegerTy() && ty->isIntegerTy()) {
            sv = builder_.CreateIntCast(sv, ty, !types_.is_unsigned(val.type_id));
        }
        uint64_t align = std::max<uint64_t>(1u, mod_.getDataLayout().getTypeStoreSize(ty).getFixedValue());
        auto* st = builder_.CreateAlignedStore(sv, to_ptr(addr), llvm::Align(align));
        st->setAtomic(succ_ord);
        out = {nullptr, CBPIR_NONE, 0};
        return true;
    }

    if (ins.opcode == CBPIR_OP_ATOMIC_RMW) {
        PirVal addr{}, val{};
        if (!eval_val(fctx, ins.op0, addr, err)) return false;
        if (!eval_val(fctx, ins.op1, val, err)) return false;
        const bool is_uns = (ins.flags & CBPIR_IF_UNSIGNED) != 0u;
        llvm::AtomicRMWInst::BinOp bop = llvm::AtomicRMWInst::Add;
        switch (ins.op2) {
        case CBPIR_RMW_XCHG: bop = llvm::AtomicRMWInst::Xchg; break;
        case CBPIR_RMW_ADD:  bop = llvm::AtomicRMWInst::Add; break;
        case CBPIR_RMW_SUB:  bop = llvm::AtomicRMWInst::Sub; break;
        case CBPIR_RMW_AND:  bop = llvm::AtomicRMWInst::And; break;
        case CBPIR_RMW_OR:   bop = llvm::AtomicRMWInst::Or; break;
        case CBPIR_RMW_XOR:  bop = llvm::AtomicRMWInst::Xor; break;
        case CBPIR_RMW_MIN:  bop = is_uns ? llvm::AtomicRMWInst::UMin : llvm::AtomicRMWInst::Min; break;
        case CBPIR_RMW_MAX:  bop = is_uns ? llvm::AtomicRMWInst::UMax : llvm::AtomicRMWInst::Max; break;
        default:
            err = "cbpir: unknown atomic RMW op";
            return false;
        }
        uint64_t align = std::max<uint64_t>(
            1u, mod_.getDataLayout().getTypeStoreSize(val.v->getType()).getFixedValue());
        auto* rmw = builder_.CreateAtomicRMW(bop, to_ptr(addr), val.v, llvm::Align(align), succ_ord);
        out = {rmw, ins.type_id, 0};
        return true;
    }

    if (ins.opcode == CBPIR_OP_ATOMIC_CMPXCHG) {
        if (static_cast<size_t>(ins.op0) + 4u > view_.extra_u32_count) {
            err = "cbpir: atomic cmpxchg extra args out of bounds";
            return false;
        }
        PirVal addr{}, expected{}, desired{}, out_addr{};
        if (!eval_val(fctx, view_.extra_u32[ins.op0 + 0u], addr, err)) return false;
        if (!eval_val(fctx, view_.extra_u32[ins.op0 + 1u], expected, err)) return false;
        if (!eval_val(fctx, view_.extra_u32[ins.op0 + 2u], desired, err)) return false;
        if (!eval_val(fctx, view_.extra_u32[ins.op0 + 3u], out_addr, err)) return false;
        llvm::Type* ty = width_sym_to_type(ins.op1, expected.type_id, err);
        if (!ty) return false;
        llvm::Value* exp_v = expected.v;
        llvm::Value* des_v = desired.v;
        if (exp_v->getType() != ty && exp_v->getType()->isIntegerTy() && ty->isIntegerTy()) {
            exp_v = builder_.CreateIntCast(exp_v, ty, false);
        }
        if (des_v->getType() != ty && des_v->getType()->isIntegerTy() && ty->isIntegerTy()) {
            des_v = builder_.CreateIntCast(des_v, ty, false);
        }
        llvm::AtomicOrdering fail_ord = to_llvm_ordering(static_cast<uint16_t>(ins.op2));
        if (fail_ord == llvm::AtomicOrdering::Release || fail_ord == llvm::AtomicOrdering::AcquireRelease) {
            fail_ord = llvm::AtomicOrdering::Acquire;
        }
        uint64_t align = std::max<uint64_t>(1u, mod_.getDataLayout().getTypeStoreSize(ty).getFixedValue());
        auto* cx = builder_.CreateAtomicCmpXchg(to_ptr(addr), exp_v, des_v, llvm::Align(align),
                                                succ_ord, fail_ord);
        if ((ins.flags & CBPIR_IF_AUX_A) != 0u) cx->setWeak(true);
        auto* exchanged = builder_.CreateExtractValue(cx, {1u});
        auto* old_val = builder_.CreateExtractValue(cx, {0u});

        // Write observed value to out_addr when non-zero (matches llvm_lower_atomic.kova:26-37)
        auto* ci = llvm::dyn_cast<llvm::ConstantInt>(out_addr.v);
        if (!ci || !ci->isZero()) {
            llvm::Value* has_out = out_addr.v->getType()->isPointerTy()
                ? builder_.CreateICmpNE(out_addr.v, llvm::ConstantPointerNull::get(types_.ptr_type()))
                : builder_.CreateICmpNE(out_addr.v, llvm::ConstantInt::get(out_addr.v->getType(), 0));
            auto* write_bb = llvm::BasicBlock::Create(ctx_, "cx.out." + std::to_string(fctx.tmp_counter++), fctx.fn);
            auto* done_bb = llvm::BasicBlock::Create(ctx_, "cx.done." + std::to_string(fctx.tmp_counter++), fctx.fn);
            builder_.CreateCondBr(has_out, write_bb, done_bb);
            builder_.SetInsertPoint(write_bb);
            builder_.CreateAlignedStore(old_val, to_ptr(out_addr), llvm::Align(align));
            builder_.CreateBr(done_bb);
            builder_.SetInsertPoint(done_bb);
        }
        out = {exchanged, ins.type_id, 0};
        return true;
    }

    err = "cbpir: unknown atomic opcode";
    return false;
}

// Each live defer owns two lazy continuations. Returns carry the selected
// result and error predicate, loop exits carry a break/continue bit. Popping
// the lexical entry also drops its caches, even if a sibling reuses the depth.
enum class ExitKind { Fallthrough, Return, Loop };
static bool cleanup_chain(auto& fctx, size_t base_depth, ExitKind exit, llvm::Value*& payload,
                          llvm::Value* is_err_ret, llvm::IRBuilder<>& builder_,
                          auto runtime, auto lower) {
    auto& ctx_ = builder_.getContext();
    auto done = [&] { return !builder_.GetInsertBlock() || builder_.GetInsertBlock()->hasTerminator(); };
    llvm::Value* prev_shield = nullptr;
    llvm::Value* saved_cancelled = fctx.cleanup_cancelled;
    const bool saved_shield_flag = fctx.shield_cleanup;
    llvm::Value* active_cancelled = saved_cancelled;

    for (size_t i = fctx.cleanups.size(); i > base_depth && !done(); --i) {
        const PirCleanupEntry c = fctx.cleanups[i - 1];
        if (c.kind == PirCleanupEntry::Kind::MemPop) {
            auto* fn = runtime("keel_mem_pop", llvm::Type::getVoidTy(ctx_), {});
            builder_.CreateCall(fn, {});
        } else if (c.kind == PirCleanupEntry::Kind::CtxPop) {
            auto* fn = runtime("keel_evidence_ctx_pop", builder_.getVoidTy(), {builder_.getPtrTy(), builder_.getPtrTy()});
            builder_.CreateCall(fn, {c.arg0, c.arg1});
        } else if (c.kind == PirCleanupEntry::Kind::BufFree) {
            auto* fn = runtime("keel_buf_free", builder_.getVoidTy(), {builder_.getInt64Ty()});
            builder_.CreateCall(fn, {c.arg0});
        } else if (c.kind == PirCleanupEntry::Kind::DeferBlock && c.defer_block != CBPIR_NONE) {
            if (c.is_errdefer && is_err_ret == nullptr) {
                continue;
            }
            if (!prev_shield && saved_shield_flag) {
                if (auto* is_canc = fctx.fn->getParent()->getFunction("keel_task_is_cancelled")) {
                    active_cancelled = builder_.CreateCall(is_canc, {});
                    if (!active_cancelled->getType()->isIntegerTy(1)) {
                        active_cancelled = builder_.CreateICmpNE(
                            active_cancelled, llvm::ConstantInt::get(active_cancelled->getType(), 0));
                    }
                }
                auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
                auto* enter_fn = runtime("keel_cancel_shield_enter", i64_ty, {i64_ty});
                auto* enter_call = builder_.CreateCall(enter_fn, {llvm::ConstantInt::get(i64_ty, -1)});
                enter_call->addFnAttr(llvm::Attribute::get(ctx_, "keel.cleanup.enter"));
                prev_shield = enter_call;
            }
            if (exit != ExitKind::Fallthrough && !fctx.is_raw_ssa) {
                auto& entry = fctx.cleanups[i - 1];
                auto& cache = exit == ExitKind::Return ? entry.arg0 : entry.arg1;
                auto* pred = builder_.GetInsertBlock();
                bool reuse = cache != nullptr;
                if (!reuse) cache = llvm::BasicBlock::Create(ctx_, "defer.tail", fctx.fn);
                auto* tail = llvm::cast<llvm::BasicBlock>(cache);
                builder_.CreateBr(tail);
                if (!reuse) builder_.SetInsertPoint(tail);
                auto it = tail->begin();
                for (auto* state : {&payload, &is_err_ret, &prev_shield, &active_cancelled}) {
                    if (!*state) continue;
                    auto* phi = reuse ? llvm::cast<llvm::PHINode>(&*it++)
                                      : builder_.CreatePHI((*state)->getType(), 2);
                    phi->addIncoming(*state, pred);
                    *state = phi;
                }
                if (reuse) return true;
            }
            const size_t saved_locals = fctx.locals.size();
            const size_t saved_cleanups = fctx.cleanups.size();
            fctx.shield_cleanup = false;
            fctx.cleanup_cancelled = active_cancelled;
            bool ok = true;
            if (c.is_errdefer) {
                auto* run_bb = llvm::BasicBlock::Create(ctx_, "errdefer.run." + std::to_string(fctx.tmp_counter++), fctx.fn);
                auto* cont_bb = llvm::BasicBlock::Create(ctx_, "errdefer.cont." + std::to_string(fctx.tmp_counter++), fctx.fn);
                builder_.CreateCondBr(is_err_ret, run_bb, cont_bb);
                builder_.SetInsertPoint(run_bb);
                ok = lower(c.defer_block);
                if (ok && !done()) builder_.CreateBr(cont_bb);
                builder_.SetInsertPoint(cont_bb);
            } else {
                ok = lower(c.defer_block);
            }
            fctx.cleanup_cancelled = saved_cancelled;
            fctx.shield_cleanup = saved_shield_flag;
            if (!ok) return false;
            fctx.cleanups.resize(saved_cleanups);
            fctx.locals.resize(saved_locals);
        }
    }
    if (prev_shield && !done()) {
        auto* i64_ty = builder_.getInt64Ty();
        auto* leave_fn = runtime("keel_cancel_shield_leave", llvm::Type::getVoidTy(ctx_), {i64_ty});
        auto* leave_call = builder_.CreateCall(leave_fn, {prev_shield});
        leave_call->addFnAttr(llvm::Attribute::get(ctx_, "keel.cleanup.leave"));
    }
    return true;
}

bool PirLowerer::emit_cleanups_to(FnCtx& fctx, size_t base_depth, std::string& err,
                                  llvm::Value* is_err_ret) {
    llvm::Value* unused = nullptr;
    return cleanup_chain(fctx, base_depth, ExitKind::Fallthrough, unused, is_err_ret, builder_,
            [&](llvm::StringRef name, llvm::Type* ret, llvm::ArrayRef<llvm::Type*> args) {
                return get_runtime_fn(name, ret, args);
            }, [&](uint32_t block) { return lower_structured_block(fctx, block, nullptr, err); });
}

bool PirLowerer::emit_return(FnCtx& fctx, const PirVal& val, bool run_cleanups, std::string& err) {
    if (is_block_terminated()) return true;
    const auto& fd = view_.funcs[fctx.fn_id];
    PirVal coerced = val;
    if (!types_.is_void(fd.ret_type)) {
        if (!coerce_val(fctx, val, fd.ret_type, coerced, err)) return false;
    }
    // Snapshot the result before a defer can mutate a returned local. The
    // noalias destination also avoids carrying a large value through each PHI.
    if (fctx.is_dps_sret && coerced.v) {
        PirTypeLayout layout{};
        if (!types_.get_layout(fd.ret_type, layout, err)) return false;
        emit_store_val(fctx, coerced.v, fctx.dps_out_ptr, layout.align);
    }
    if (run_cleanups && !fctx.cleanups.empty()) {
        llvm::Value* is_err_ret = nullptr;
        const auto* rt = types_.raw_type(fd.ret_type);
        if (rt && rt->kind == CBPIR_TY_OPT && types_.is_nullable_opt(fd.ret_type)) {
            if (llvm::Value* nullable_ptr =
                    extract_nullable_opt_ptr(builder_, types_, fd.ret_type, coerced.v)) {
                is_err_ret = builder_.CreateICmpEQ(
                    nullable_ptr, llvm::ConstantPointerNull::get(types_.ptr_type()));
            }
        } else if (rt && rt->kind == CBPIR_TY_OPT && types_.is_niche_opt(fd.ret_type)) {
            is_err_ret = niche_is_none(builder_, types_, rt->first, coerced.v, err);
            if (!is_err_ret) return false;
        } else if (rt && (rt->kind == CBPIR_TY_RES || rt->kind == CBPIR_TY_OPT) &&
                   coerced.v && coerced.v->getType()->isStructTy()) {
            llvm::Value* tag = builder_.CreateExtractValue(coerced.v, {0u});
            if (tag->getType()->isIntegerTy()) {
                is_err_ret = builder_.CreateICmpEQ(tag, llvm::ConstantInt::get(tag->getType(), 0));
            }
        }
        if (fctx.is_dps_sret || types_.is_void(fd.ret_type)) coerced.v = nullptr;
        if (!cleanup_chain(fctx, 0, ExitKind::Return, coerced.v, is_err_ret, builder_,
            [&](llvm::StringRef name, llvm::Type* ret, llvm::ArrayRef<llvm::Type*> args) {
                return get_runtime_fn(name, ret, args);
            }, [&](uint32_t block) { return lower_structured_block(fctx, block, nullptr, err); })) return false;
        if (is_block_terminated()) return true;
    }
    if (fctx.profile_start) {
        auto* leave = get_runtime_fn("keel_bench_profile_leave", llvm::Type::getVoidTy(ctx_),
                                     {types_.ptr_type(), llvm::Type::getInt64Ty(ctx_)});
        builder_.CreateCall(leave, {fctx.fn, fctx.profile_start});
    }
    if (fctx.is_compact_result) {
        llvm::Type* compact_ty = fctx.fn->getReturnType();
        auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
        auto* status = builder_.CreateZExt(builder_.CreateExtractValue(coerced.v, {0u}), i64_ty);
        auto* payload = builder_.CreateExtractValue(coerced.v, {1u});
        auto* code = builder_.CreateZExt(builder_.CreateExtractValue(coerced.v, {2u, 0u}), i64_ty);
        auto* tags = builder_.CreateOr(status, builder_.CreateShl(code, llvm::ConstantInt::get(i64_ty, 1u)));
        llvm::Value* packed = llvm::PoisonValue::get(compact_ty);
        packed = builder_.CreateInsertValue(packed, payload, {0u});
        packed = builder_.CreateInsertValue(packed, tags, {1u});
        builder_.CreateRet(packed);
        return true;
    }
    if (fctx.fn->getReturnType()->isVoidTy()) {
        builder_.CreateRetVoid();
    } else {
        llvm::Value* rv = coerced.v ? coerced.v : llvm::Constant::getNullValue(fctx.fn->getReturnType());
        builder_.CreateRet(rv);
    }
    return true;
}

void PirLowerer::profile_branch(FnCtx& f, uint32_t local, llvm::CondBrInst* br) {
    auto* r = site(f, local, 2);
    if (!r) return;
    if (!f.counters) {
        br->setMetadata(llvm::LLVMContext::MD_prof, llvm::MDBuilder(ctx_).createBranchWeights(r[2], r[3]));
        return;
    }
    llvm::IRBuilder<> b(br);
    increment(f, b, b.CreateSelect(br->getCondition(), b.getInt64(r[0]), b.getInt64(r[0] + 1)));
}

void PirLowerer::profile_switch(FnCtx& f, uint32_t local, llvm::SwitchInst* sw) {
    auto* r = site(f, local, 3);
    if (!r || r[1] != sw->getNumSuccessors()) return;
    llvm::IRBuilder<> b(sw);
    llvm::Value* offset = b.getInt64(r[0] + r[2]);
    llvm::SmallVector<uint32_t, 8> weights{uint32_t(r[2])};
    for (auto item : sw->cases()) {
        auto w = r[2 + item.getSuccessorIndex()];
        if (f.counters) offset = b.CreateSelect(b.CreateICmpEQ(sw->getCondition(), item.getCaseValue()), b.getInt64(r[0] + w), offset);
        else weights.push_back(w);
    }
    if (f.counters) increment(f, b, offset);
    else sw->setMetadata(llvm::LLVMContext::MD_prof, llvm::MDBuilder(ctx_).createBranchWeights(weights));
}

bool PirLowerer::emit_match(FnCtx& fctx, const CbpirInst& ins, bool is_expr,
                            PirVal& out, std::string& err) {
    if (static_cast<size_t>(ins.op1) + static_cast<size_t>(ins.op2) > view_.extra_u32_count) {
        err = "cbpir: match arms out of bounds";
        return false;
    }
    PirVal scrutinee{};
    if (!eval_val(fctx, ins.op0, scrutinee, err)) return false;
    if (is_block_terminated()) { out = {}; return true; }

    PirPlace res_slot{};
    const bool has_res = is_expr && !types_.is_void(ins.type_id);
    if (has_res) {
        res_slot = alloc_local(fctx, ins.type_id, err, "match.res");
        if (!res_slot.ptr) return false;
    }
    auto* exit_bb = llvm::BasicBlock::Create(ctx_, "match.end." + std::to_string(fctx.tmp_counter++), fctx.fn);

    // Extract discriminant for tag-based patterns if aggregate.
    llvm::Value* tag_val = scrutinee.v;
    const auto* st = types_.raw_type(scrutinee.type_id);
    if (st && (st->kind == CBPIR_TY_ENUM || st->kind == CBPIR_TY_ERRUNION ||
               st->kind == CBPIR_TY_RES || (st->kind == CBPIR_TY_OPT && !types_.is_nullable_opt(scrutinee.type_id) &&
                                            !types_.is_niche_opt(scrutinee.type_id)))) {
        if (!scrutinee.v || !scrutinee.v->getType()->isStructTy()) {
            std::string tstr;
            if (scrutinee.v) { llvm::raw_string_ostream os(tstr); scrutinee.v->getType()->print(os); } else { tstr = "<null>"; }
            err = "cbpir: match on non-struct scrutinee (" + tstr + ") in " + (fctx.fn ? fctx.fn->getName().str() : "<unknown>");
            return false;
        }
        tag_val = builder_.CreateExtractValue(scrutinee.v, {0u});
    } else if (st && st->kind == CBPIR_TY_OPT && types_.is_niche_opt(scrutinee.type_id)) {
        auto* none = niche_is_none(builder_, types_, st->first, scrutinee.v, err);
        if (!none) return fail_niche(err, "niche_is_none", st->first);
        tag_val = builder_.CreateNot(none);
    } else if (st && st->kind == CBPIR_TY_OPT && types_.is_nullable_opt(scrutinee.type_id)) {
        llvm::Value* nullable_ptr =
            extract_nullable_opt_ptr(builder_, types_, scrutinee.type_id, scrutinee.v);
        if (!nullable_ptr) {
            err = "cbpir: match on invalid nullable option in " +
                  (fctx.fn ? fctx.fn->getName().str() : "<unknown>");
            return false;
        }
        tag_val = builder_.CreateICmpNE(
            nullable_ptr, llvm::ConstantPointerNull::get(types_.ptr_type()));
    }

    llvm::SwitchInst* dispatch = nullptr;
    // A profile row cannot certify arm shape. Compare constants at the selector width.
    auto literal_match = [&] {
        std::unordered_set<llvm::Constant*> tags;
        for (uint32_t i = 0; i < ins.op2; ++i) {
            auto id = view_.extra_u32[ins.op1 + i];
            if (id >= fctx.pod->insts_len) return false;
            const auto& arm = view_.insts[fctx.pod->insts_start + id];
            if (arm.opcode != CBPIR_OP_MATCH_ARM || size_t(arm.op2) + 4 > view_.extra_u32_count) return false;
            auto* meta = view_.extra_u32 + arm.op2;
            if (meta[3]) return false;
            if (i + 1 == ins.op2) return arm.op1 == CBPIR_PAT_DEFAULT;
            if (arm.op1 != CBPIR_PAT_INT && arm.op1 != CBPIR_PAT_BOOL) return false;
            if (!tags.insert(llvm::ConstantInt::get(tag_val->getType(), meta[0] | (uint64_t(meta[1]) << 32))).second) return false;
        }
        return false;
    };
    if (auto* row = site(fctx, fctx.cur_inst_local, 3);
        row && ins.op2 >= 2 && row[1] == ins.op2 && tag_val->getType()->isIntegerTy() && literal_match())
        dispatch = builder_.CreateSwitch(tag_val, exit_bb, ins.op2 - 1);
    bool any_live = false;
    for (uint32_t ai = 0; ai < ins.op2; ++ai) {
        uint32_t arm_inst_id = view_.extra_u32[ins.op1 + ai];
        if (arm_inst_id >= fctx.pod->insts_len) {
            err = "cbpir: match arm inst out of bounds";
            return false;
        }
        const auto& arm = view_.insts[fctx.pod->insts_start + arm_inst_id];
        if (arm.opcode != CBPIR_OP_MATCH_ARM) continue;
        if (static_cast<size_t>(arm.op2) + 4u > view_.extra_u32_count) {
            err = "cbpir: match arm metadata out of bounds";
            return false;
        }
        const uint32_t body_blk = arm.op0;
        const uint32_t pat_kind = arm.op1;
        const uint64_t pat_tag = static_cast<uint64_t>(view_.extra_u32[arm.op2]) |
                                 (static_cast<uint64_t>(view_.extra_u32[arm.op2 + 1u]) << 32);
        const uint32_t pat_member = view_.extra_u32[arm.op2 + 2u];
        const uint32_t bind_arg_count = view_.extra_u32[arm.op2 + 3u];
        struct MatchBinding {
            uint32_t sym = CBPIR_NONE;
            uint32_t type_id = CBPIR_NONE;
        };
        std::vector<MatchBinding> bindings;
        {
            uint32_t cur = arm.op2 + 4u;
            for (uint32_t bi = 0; bi < bind_arg_count && cur + 1u < view_.extra_u32_count; ++bi) {
                uint32_t tag = view_.extra_u32[cur];
                if (tag == CBPIR_XTAG_BINDING && cur + 2u < view_.extra_u32_count) {
                    bindings.push_back({view_.extra_u32[cur + 1u], view_.extra_u32[cur + 2u]});
                    cur += 3u;
                } else {
                    cur += 2u;
                }
            }
        }

        auto* arm_bb = llvm::BasicBlock::Create(ctx_, "match.arm." + std::to_string(fctx.tmp_counter++), fctx.fn);
        llvm::BasicBlock* next_bb = nullptr;

        uint32_t eu_mem_tid = CBPIR_NONE;
        if (pat_kind == CBPIR_PAT_ERRUNION && st && st->kind == CBPIR_TY_ERRUNION &&
            pat_member < st->extra_len &&
            static_cast<size_t>(st->extra_start) + pat_member < view_.extra_u32_count) {
            eu_mem_tid = view_.extra_u32[st->extra_start + pat_member];
        }

        if (dispatch) {
            if (pat_kind == CBPIR_PAT_DEFAULT) dispatch->setDefaultDest(arm_bb);
            else dispatch->addCase(llvm::ConstantInt::get(llvm::cast<llvm::IntegerType>(tag_val->getType()), pat_tag), arm_bb);
        } else if (pat_kind == CBPIR_PAT_DEFAULT || pat_kind == CBPIR_PAT_NONE) {
            builder_.CreateBr(arm_bb);
        } else {
            next_bb = llvm::BasicBlock::Create(ctx_, "match.next." + std::to_string(fctx.tmp_counter++), fctx.fn);
            llvm::Value* cond = nullptr;
            if (pat_kind == CBPIR_PAT_SOME || pat_kind == CBPIR_PAT_OK) {
                cond = tag_val;
            } else if (pat_kind == CBPIR_PAT_NONE_OPT || pat_kind == CBPIR_PAT_ERR) {
                cond = builder_.CreateNot(tag_val);
            } else if (pat_kind == CBPIR_PAT_ERRUNION) {
                uint64_t disc = (pat_member != CBPIR_NONE) ? static_cast<uint64_t>(pat_member) : pat_tag;
                cond = builder_.CreateICmpEQ(tag_val, llvm::ConstantInt::get(tag_val->getType(), disc));
                const auto* mt = (eu_mem_tid != CBPIR_NONE) ? types_.raw_type(eu_mem_tid) : nullptr;
                if (mt && mt->kind == CBPIR_TY_ENUM) {
                    auto* var_check_bb = llvm::BasicBlock::Create(
                        ctx_, "match.eu.var." + std::to_string(fctx.tmp_counter++), fctx.fn);
                    builder_.CreateCondBr(cond, var_check_bb, next_bb);
                    builder_.SetInsertPoint(var_check_bb);
                    PirPlace slot = alloc_local(fctx, scrutinee.type_id, err, "match.eu.chk");
                    if (!slot.ptr) return false;
                    builder_.CreateAlignedStore(scrutinee.v, slot.ptr, llvm::Align(slot.align));
                    llvm::Type* eu_ty = types_.get_type(scrutinee.type_id, err);
                    llvm::Type* m_ty = types_.get_type(eu_mem_tid, err);
                    if (!eu_ty || !m_ty) return false;
                    auto* pbase = builder_.CreateStructGEP(eu_ty, slot.ptr, 1u);
                    auto* mval = builder_.CreateAlignedLoad(m_ty, pbase, llvm::Align(1));
                    auto* mtag = builder_.CreateExtractValue(mval, {0u});
                    cond = builder_.CreateICmpEQ(mtag, llvm::ConstantInt::get(mtag->getType(), pat_tag));
                }
            } else {
                cond = builder_.CreateICmpEQ(tag_val, llvm::ConstantInt::get(tag_val->getType(), pat_tag));
            }
            profile_branch(fctx, arm_inst_id, builder_.CreateCondBr(cond, arm_bb, next_bb));
        }

        builder_.SetInsertPoint(arm_bb);
        const size_t saved_locals = fctx.locals.size();
        const size_t saved_cleanups = fctx.cleanups.size();
        if (!bindings.empty() && st) {
            if (pat_kind == CBPIR_PAT_SOME && st->kind == CBPIR_TY_OPT) {
                uint32_t ok_tid = st->first;
                llvm::Value* payload = nullptr;
                if (types_.is_nullable_opt(scrutinee.type_id)) payload = scrutinee.v;
                else if (types_.is_niche_opt(scrutinee.type_id)) {
                    payload = niche_payload(builder_, types_, ok_tid, scrutinee.v, err);
                    if (!payload) return fail_niche(err, "niche_payload", ok_tid);
                } else payload = builder_.CreateExtractValue(scrutinee.v, {1u});
                uint32_t btid = (bindings[0].type_id != CBPIR_NONE) ? bindings[0].type_id : ok_tid;
                if (!bind_local(fctx, bindings[0].sym, btid, {payload, ok_tid, 0}, err)) return false;
            } else if (pat_kind == CBPIR_PAT_OK && st->kind == CBPIR_TY_RES) {
                uint32_t ok_tid = st->first;
                llvm::Value* payload = builder_.CreateExtractValue(scrutinee.v, {1u});
                uint32_t btid = (bindings[0].type_id != CBPIR_NONE) ? bindings[0].type_id : ok_tid;
                if (!bind_local(fctx, bindings[0].sym, btid, {payload, ok_tid, 0}, err)) return false;
            } else if (pat_kind == CBPIR_PAT_ERR && st->kind == CBPIR_TY_RES) {
                uint32_t err_tid = st->second;
                llvm::Value* payload = builder_.CreateExtractValue(scrutinee.v, {2u});
                uint32_t btid = (bindings[0].type_id != CBPIR_NONE) ? bindings[0].type_id : err_tid;
                if (!bind_local(fctx, bindings[0].sym, btid, {payload, err_tid, 0}, err)) return false;
            } else if (pat_kind == CBPIR_PAT_ERRUNION && st->kind == CBPIR_TY_ERRUNION) {
                PirPlace eu_slot = alloc_local(fctx, scrutinee.type_id, err, "match.eu");
                if (!eu_slot.ptr) return false;
                builder_.CreateAlignedStore(scrutinee.v, eu_slot.ptr, llvm::Align(eu_slot.align));
                llvm::Type* eu_ty = types_.get_type(scrutinee.type_id, err);
                if (!eu_ty) return false;
                auto* eu_pbase = builder_.CreateStructGEP(eu_ty, eu_slot.ptr, 1u);
                const auto* mt = (eu_mem_tid != CBPIR_NONE) ? types_.raw_type(eu_mem_tid) : nullptr;
                if (mt && mt->kind == CBPIR_TY_ENUM) {
                    llvm::Type* enum_ty = types_.get_type(eu_mem_tid, err);
                    if (!enum_ty) return false;
                    auto* pbase = builder_.CreateStructGEP(enum_ty, eu_pbase, 1u);
                    const CbpirVariant* var_info = nullptr;
                    for (uint32_t vi = 0; vi < mt->extra_len; ++vi) {
                        const auto& v = view_.variants[mt->extra_start + vi];
                        if (v.tag == pat_tag) { var_info = &v; break; }
                    }
                    if (!var_info && pat_tag < mt->extra_len) {
                        var_info = &view_.variants[mt->extra_start + static_cast<uint32_t>(pat_tag)];
                    }
                    uint64_t offset = 0u;
                    for (size_t bi = 0; bi < bindings.size(); ++bi) {
                        uint32_t ftid = bindings[bi].type_id;
                        if (ftid == CBPIR_NONE && var_info && bi < var_info->params_len) {
                            ftid = view_.fields[var_info->params_start + bi].type_id;
                        }
                        if (ftid == CBPIR_NONE) continue;
                        PirTypeLayout pl{};
                        if (!types_.get_layout(ftid, pl, err)) return false;
                        if (!types_.is_void(ftid)) {
                            llvm::Type* f_llvm = types_.get_type(ftid, err);
                            if (!f_llvm) return false;
                            auto* fptr = builder_.CreateGEP(llvm::Type::getInt8Ty(ctx_), pbase,
                                                            {llvm::ConstantInt::get(types_.word_type(), offset)});
                            auto* loaded = builder_.CreateAlignedLoad(f_llvm, fptr, llvm::Align(1));
                            if (!bind_local(fctx, bindings[bi].sym, ftid, {loaded, ftid, 0}, err)) return false;
                        }
                        uint64_t step = std::max<uint64_t>(8u, pl.size);
                        offset += ((step + 7u) / 8u) * 8u;
                    }
                } else {
                    uint32_t btid = (bindings[0].type_id != CBPIR_NONE) ? bindings[0].type_id : eu_mem_tid;
                    if (btid != CBPIR_NONE && !types_.is_void(btid)) {
                        llvm::Type* b_llvm = types_.get_type(btid, err);
                        if (!b_llvm) return false;
                        auto* loaded = builder_.CreateAlignedLoad(b_llvm, eu_pbase, llvm::Align(1));
                        if (!bind_local(fctx, bindings[0].sym, btid, {loaded, btid, 0}, err)) return false;
                    }
                }
            } else if (pat_kind == CBPIR_PAT_VARIANT && st->kind == CBPIR_TY_ENUM) {
                PirPlace slot = alloc_local(fctx, scrutinee.type_id, err, "match.enum");
                if (!slot.ptr) return false;
                builder_.CreateAlignedStore(scrutinee.v, slot.ptr, llvm::Align(slot.align));
                llvm::Type* enum_ty = types_.get_type(scrutinee.type_id, err);
                if (!enum_ty) return false;
                auto* pbase = builder_.CreateStructGEP(enum_ty, slot.ptr, 1u);
                const CbpirVariant* var_info = nullptr;
                for (uint32_t vi = 0; vi < st->extra_len; ++vi) {
                    const auto& v = view_.variants[st->extra_start + vi];
                    if (v.tag == pat_tag) {
                        var_info = &v;
                        break;
                    }
                }
                if (!var_info && pat_tag < st->extra_len) {
                    var_info = &view_.variants[st->extra_start + static_cast<uint32_t>(pat_tag)];
                }
                uint64_t offset = 0u;
                for (size_t bi = 0; bi < bindings.size(); ++bi) {
                    uint32_t ftid = bindings[bi].type_id;
                    if (ftid == CBPIR_NONE && var_info && bi < var_info->params_len) {
                        ftid = view_.fields[var_info->params_start + bi].type_id;
                    }
                    if (ftid == CBPIR_NONE) continue;
                    PirTypeLayout pl{};
                    if (!types_.get_layout(ftid, pl, err)) return false;
                    if (!types_.is_void(ftid)) {
                        llvm::Type* f_llvm = types_.get_type(ftid, err);
                        if (!f_llvm) return false;
                        auto* fptr = builder_.CreateGEP(llvm::Type::getInt8Ty(ctx_), pbase,
                                                        {llvm::ConstantInt::get(types_.word_type(), offset)});
                        auto* loaded = builder_.CreateAlignedLoad(f_llvm, fptr, llvm::Align(1));
                        if (!bind_local(fctx, bindings[bi].sym, ftid, {loaded, ftid, 0}, err)) return false;
                    }
                    uint64_t step = std::max<uint64_t>(8u, pl.size);
                    offset += ((step + 7u) / 8u) * 8u;
                }
            } else if (pat_kind == CBPIR_PAT_DEFAULT) {
                uint32_t btid = (bindings[0].type_id != CBPIR_NONE) ? bindings[0].type_id : scrutinee.type_id;
                if (!bind_local(fctx, bindings[0].sym, btid, scrutinee, err)) return false;
            }
        }
        PirVal arm_val{};
        if ((arm.flags & CBPIR_IF_AUX_A) != 0u) {
            if (!eval_val(fctx, body_blk, arm_val, err)) return false;
        } else {
            if (!lower_structured_block(fctx, body_blk, has_res ? &arm_val : nullptr, err)) return false;
        }
        if (!is_block_terminated()) {
            if (has_res && arm_val.v) {
                PirVal coerced{};
                if (!coerce_val(fctx, arm_val, ins.type_id, coerced, err)) return false;
                builder_.CreateAlignedStore(coerced.v, res_slot.ptr, llvm::Align(res_slot.align));
            }
            if (!emit_cleanups_to(fctx, saved_cleanups, err)) return false;
            if (!is_block_terminated()) {
                builder_.CreateBr(exit_bb);
                any_live = true;
            }
        }
        fctx.cleanups.resize(saved_cleanups);
        fctx.locals.resize(saved_locals);

        if (dispatch) continue;
        if (!next_bb) break; // default arm terminates dispatch
        builder_.SetInsertPoint(next_bb);
    }
    if (dispatch) profile_switch(fctx, fctx.cur_inst_local, dispatch);

    if (!is_block_terminated()) {
        builder_.CreateBr(exit_bb);
        any_live = true;
    }

    if (any_live) {
        builder_.SetInsertPoint(exit_bb);
        if (has_res) {
            llvm::Type* rty = types_.get_type(ins.type_id, err);
            auto* ld = builder_.CreateAlignedLoad(rty, res_slot.ptr, llvm::Align(res_slot.align));
            out = {ld, ins.type_id, 0};
        } else {
            out = {nullptr, CBPIR_NONE, 0};
        }
    } else {
        exit_bb->eraseFromParent();
        out = {nullptr, CBPIR_NONE, 0};
    }
    return true;
}

bool PirLowerer::lower_control_op(FnCtx& fctx, const CbpirInst& ins, uint32_t inst_local,
                               bool as_stmt, PirVal& out, bool& handled, std::string& err) {
    handled = true;
    auto record_ssa = [&](const PirVal& v) {
        record_ssa_val(fctx, inst_local, as_stmt, v, out);
    };
    (void)record_ssa;
    switch (ins.opcode) {
    case CBPIR_OP_DEFER: {
        const bool is_errdefer = (ins.flags & CBPIR_IF_AUX_A) != 0u;
        fctx.cleanups.push_back({ins.op0, fctx.locals.size(), PirCleanupEntry::Kind::DeferBlock, nullptr, nullptr, is_errdefer});
        out = {};
        return true;
    }

    case CBPIR_OP_RETURN: {
        PirVal rv{};
        if (ins.op0 != CBPIR_NONE) {
            if (!eval_val(fctx, ins.op0, rv, err)) return false;
        }
        if (!emit_return(fctx, rv, /*run_cleanups=*/true, err)) return false;
        out = {};
        return true;
    }

    case CBPIR_OP_UNREACHABLE:
        builder_.CreateUnreachable();
        out = {};
        return true;

    case CBPIR_OP_JUMP: {
        if (ins.op0 >= fctx.cfg_bbs.size()) {
            err = "cbpir: JUMP target block out of bounds";
            return false;
        }
        builder_.CreateBr(fctx.cfg_bbs[ins.op0]);
        out = {};
        return true;
    }

    case CBPIR_OP_BRANCH: {
        PirVal cond{};
        if (!eval_val(fctx, ins.op0, cond, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        if (fctx.is_raw_ssa) {
            if (ins.op1 >= fctx.cfg_bbs.size() || ins.op2 >= fctx.cfg_bbs.size()) {
                err = "cbpir: BRANCH target block out of bounds";
                return false;
            }
            auto* br = builder_.CreateCondBr(cond.v, fctx.cfg_bbs[ins.op1], fctx.cfg_bbs[ins.op2]);
            attach_branch_weights(br, cond.likelihood);
            profile_branch(fctx, inst_local, br);
            out = {};
            return true;
        }
        // Structured IF statement
        auto* yes_bb = llvm::BasicBlock::Create(ctx_, "if.then." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* no_bb = llvm::BasicBlock::Create(ctx_, "if.else." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* join_bb = llvm::BasicBlock::Create(ctx_, "if.end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* br = builder_.CreateCondBr(cond.v, yes_bb, no_bb);
        attach_branch_weights(br, cond.likelihood);
        profile_branch(fctx, inst_local, br);

        builder_.SetInsertPoint(yes_bb);
        if (ins.op1 != CBPIR_NONE) {
            if (!lower_structured_block(fctx, ins.op1, nullptr, err)) return false;
        }
        const bool yes_live = !is_block_terminated();
        if (yes_live) builder_.CreateBr(join_bb);

        builder_.SetInsertPoint(no_bb);
        if (ins.op2 != CBPIR_NONE) {
            if (!lower_structured_block(fctx, ins.op2, nullptr, err)) return false;
        }
        const bool no_live = !is_block_terminated();
        if (no_live) builder_.CreateBr(join_bb);

        if (yes_live || no_live) {
            builder_.SetInsertPoint(join_bb);
        } else {
            join_bb->eraseFromParent();
        }
        out = {};
        return true;
    }

    case CBPIR_OP_IF_EXPR: {
        PirVal cond{};
        if (!eval_val(fctx, ins.op0, cond, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        const bool has_res = !types_.is_void(ins.type_id);
        PirPlace slot{};
        if (has_res) {
            slot = alloc_local(fctx, ins.type_id, err, "ifexpr.res");
            if (!slot.ptr) return false;
        }
        auto* yes_bb = llvm::BasicBlock::Create(ctx_, "ife.then." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* no_bb = llvm::BasicBlock::Create(ctx_, "ife.else." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* join_bb = llvm::BasicBlock::Create(ctx_, "ife.end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* br = builder_.CreateCondBr(cond.v, yes_bb, no_bb);
        attach_branch_weights(br, cond.likelihood);
        profile_branch(fctx, inst_local, br);

        builder_.SetInsertPoint(yes_bb);
        PirVal yv{};
        if (ins.op1 != CBPIR_NONE) {
            if ((ins.flags & CBPIR_IF_AUX_A) != 0u) {
                if (!eval_val(fctx, ins.op1, yv, err)) return false;
            } else {
                if (!lower_structured_block(fctx, ins.op1, has_res ? &yv : nullptr, err)) return false;
            }
        }
        const bool yes_live = !is_block_terminated();
        if (yes_live) {
            if (has_res && yv.v) {
                PirVal coerced{};
                if (!coerce_val(fctx, yv, ins.type_id, coerced, err)) return false;
                builder_.CreateAlignedStore(coerced.v, slot.ptr, llvm::Align(slot.align));
            }
            builder_.CreateBr(join_bb);
        }

        builder_.SetInsertPoint(no_bb);
        PirVal nv{};
        if (ins.op2 != CBPIR_NONE) {
            if ((ins.flags & CBPIR_IF_SCOPED) != 0u) {
                if (!eval_val(fctx, ins.op2, nv, err)) return false;
            } else {
                if (!lower_structured_block(fctx, ins.op2, has_res ? &nv : nullptr, err)) return false;
            }
        }
        const bool no_live = !is_block_terminated();
        if (no_live) {
            if (has_res && nv.v) {
                PirVal coerced{};
                if (!coerce_val(fctx, nv, ins.type_id, coerced, err)) return false;
                builder_.CreateAlignedStore(coerced.v, slot.ptr, llvm::Align(slot.align));
            }
            builder_.CreateBr(join_bb);
        }

        if (yes_live || no_live) {
            builder_.SetInsertPoint(join_bb);
            if (has_res) {
                llvm::Type* rty = types_.get_type(ins.type_id, err);
                record_ssa({builder_.CreateAlignedLoad(rty, slot.ptr, llvm::Align(slot.align)),
                            ins.type_id, 0});
            } else {
                out = {};
            }
        } else {
            join_bb->eraseFromParent();
            out = {};
        }
        return true;
    }

    case CBPIR_OP_SWITCH: {
        if (ins.op1 < 1u || static_cast<size_t>(ins.op0) + static_cast<size_t>(ins.op1) > view_.extra_u32_count) {
            err = "cbpir: SWITCH extra args out of bounds";
            return false;
        }
        PirVal sel{};
        if (!eval_val(fctx, ins.op2, sel, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        uint32_t def_blk = view_.extra_u32[ins.op0];
        const uint32_t num_cases = (ins.op1 - 1u) / 2u;

        if (fctx.is_raw_ssa) {
            if (def_blk >= fctx.cfg_bbs.size()) {
                err = "cbpir: SWITCH default block out of bounds";
                return false;
            }
            auto* sw = builder_.CreateSwitch(sel.v, fctx.cfg_bbs[def_blk], num_cases);
            auto* ity = llvm::cast<llvm::IntegerType>(sel.v->getType());
            for (uint32_t ci = 0; ci < num_cases; ++ci) {
                uint32_t cid = view_.extra_u32[ins.op0 + 1u + ci * 2u];
                uint32_t blk = view_.extra_u32[ins.op0 + 2u + ci * 2u];
                if (cid >= view_.const_count || blk >= fctx.cfg_bbs.size()) {
                    err = "cbpir: SWITCH case out of bounds";
                    return false;
                }
                sw->addCase(llvm::ConstantInt::get(ity, view_.consts[cid].bits_or_off), fctx.cfg_bbs[blk]);
            }
            profile_switch(fctx, inst_local, sw);
            out = {};
            return true;
        }

        // Structured SWITCH
        auto* def_bb = llvm::BasicBlock::Create(ctx_, "sw.def." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* join_bb = llvm::BasicBlock::Create(ctx_, "sw.end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* sw = builder_.CreateSwitch(sel.v, def_bb, num_cases);
        auto* ity = llvm::cast<llvm::IntegerType>(sel.v->getType());
        std::vector<std::pair<llvm::BasicBlock*, uint32_t>> case_bbs;
        case_bbs.reserve(num_cases);
        for (uint32_t ci = 0; ci < num_cases; ++ci) {
            uint32_t cid = view_.extra_u32[ins.op0 + 1u + ci * 2u];
            uint32_t blk = view_.extra_u32[ins.op0 + 2u + ci * 2u];
            if (cid >= view_.const_count) {
                err = "cbpir: SWITCH case const out of bounds";
                return false;
            }
            auto* cbb = llvm::BasicBlock::Create(ctx_, "sw.case." + std::to_string(fctx.tmp_counter++), fctx.fn);
            sw->addCase(llvm::ConstantInt::get(ity, view_.consts[cid].bits_or_off), cbb);
            case_bbs.push_back({cbb, blk});
        }
        profile_switch(fctx, inst_local, sw);
        bool any_live = false;
        for (const auto& [cbb, blk] : case_bbs) {
            builder_.SetInsertPoint(cbb);
            if (!lower_structured_block(fctx, blk, nullptr, err)) return false;
            if (!is_block_terminated()) {
                builder_.CreateBr(join_bb);
                any_live = true;
            }
        }
        builder_.SetInsertPoint(def_bb);
        if (def_blk != CBPIR_NONE && def_blk < fctx.pod->blocks_len) {
            if (!lower_structured_block(fctx, def_blk, nullptr, err)) return false;
        }
        if (!is_block_terminated()) {
            builder_.CreateBr(join_bb);
            any_live = true;
        }
        if (any_live) {
            builder_.SetInsertPoint(join_bb);
        } else {
            join_bb->eraseFromParent();
        }
        out = {};
        return true;
    }

    case CBPIR_OP_PHI: {
        llvm::Type* ty = types_.get_type(ins.type_id, err);
        if (!ty) return false;
        const uint32_t pairs = ins.op1 / 2u;
        auto* phi = builder_.CreatePHI(ty, pairs);
        fctx.pending_phis.push_back({phi, ins.op0, ins.op1, ins.type_id});
        record_ssa({phi, ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_WHILE: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 2u) { err = "cbpir: WHILE requires cond and body"; return false; }
        auto* head_bb = llvm::BasicBlock::Create(ctx_, "while.head." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* body_bb = llvm::BasicBlock::Create(ctx_, "while.body." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* exit_bb = llvm::BasicBlock::Create(ctx_, "while.end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* loop = site(fctx, inst_local, 5 | (1 << 8));
        if (loop && fctx.counters) increment(fctx, builder_, builder_.getInt64(loop[0] + 0));
        builder_.CreateBr(head_bb);

        builder_.SetInsertPoint(head_bb);
        PirVal cond{};
        if (!eval_val(fctx, targs[0].payload, cond, err)) return false;
        if (!is_block_terminated()) {
            auto* br = builder_.CreateCondBr(cond.v, body_bb, exit_bb);
            attach_branch_weights(br, cond.likelihood);
            profile_branch(fctx, inst_local, br);
        }

        fctx.loops.push_back({head_bb, exit_bb, fctx.cleanups.size(), nullptr, CBPIR_NONE});
        builder_.SetInsertPoint(body_bb);
        if (loop && fctx.counters) increment(fctx, builder_, builder_.getInt64(loop[0] + 1));
        if (targs[1].tag == CBPIR_XTAG_BLOCK) {
            if (!lower_structured_block(fctx, targs[1].payload, nullptr, err)) return false;
        }
        if (!is_block_terminated()) builder_.CreateBr(head_bb);
        fctx.loops.pop_back();

        builder_.SetInsertPoint(exit_bb);
        if (loop && fctx.counters) increment(fctx, builder_, builder_.getInt64(loop[0] + 2));
        out = {};
        return true;
    }

    case CBPIR_OP_FOR: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 3u) { err = "cbpir: FOR requires binding, range/iter, and body"; return false; }
        // Support:
        //  - 5-arg KIR/PIR form: [start, end, inclusive(0|1), binding, body_block]
        //  - 5-arg alt form:     [binding, start, end, inclusive(0|1), body_block]
        //  - 4-arg form:         [binding, start, end, body_block]
        //  - 3-arg form:         [binding, end, body_block]
        uint32_t bind_sym = CBPIR_NONE;
        uint32_t bind_tid = CBPIR_NONE;
        PirVal start_v{}, end_v{};
        uint32_t body_blk = CBPIR_NONE;
        bool inclusive = false;
        auto parse_inclusive = [&](const TaggedArg& a) -> bool {
            if (a.tag == CBPIR_XTAG_CONST && a.payload < view_.const_count) {
                return view_.consts[a.payload].bits_or_off != 0u;
            }
            if (a.tag == CBPIR_XTAG_SYM) {
                std::string_view sv = view_.sym_str(a.payload);
                return sv == "1" || sv == "true";
            }
            return false;
        };
        if (targs.size() >= 5u && targs[3].tag == CBPIR_XTAG_BINDING && targs[4].tag == CBPIR_XTAG_BLOCK) {
            if (!eval_val(fctx, targs[0].payload, start_v, err)) return false;
            if (!eval_val(fctx, targs[1].payload, end_v, err)) return false;
            inclusive = parse_inclusive(targs[2]);
            bind_sym = targs[3].payload;
            bind_tid = targs[3].extra;
            body_blk = targs[4].payload;
        } else if (targs.size() >= 5u && targs[4].tag == CBPIR_XTAG_BLOCK) {
            bind_sym = targs[0].payload;
            bind_tid = (targs[0].tag == CBPIR_XTAG_BINDING) ? targs[0].extra : CBPIR_NONE;
            if (!eval_val(fctx, targs[1].payload, start_v, err)) return false;
            if (!eval_val(fctx, targs[2].payload, end_v, err)) return false;
            inclusive = parse_inclusive(targs[3]);
            body_blk = targs[4].payload;
        } else if (targs.size() >= 4u && targs[3].tag == CBPIR_XTAG_BLOCK) {
            bind_sym = targs[0].payload;
            bind_tid = (targs[0].tag == CBPIR_XTAG_BINDING) ? targs[0].extra : CBPIR_NONE;
            if (!eval_val(fctx, targs[1].payload, start_v, err)) return false;
            if (!eval_val(fctx, targs[2].payload, end_v, err)) return false;
            body_blk = targs[3].payload;
        } else {
            bind_sym = targs[0].payload;
            bind_tid = (targs[0].tag == CBPIR_XTAG_BINDING) ? targs[0].extra : CBPIR_NONE;
            start_v = {llvm::ConstantInt::get(llvm::Type::getInt64Ty(ctx_), 0), CBPIR_NONE, 0};
            if (!eval_val(fctx, targs[1].payload, end_v, err)) return false;
            body_blk = targs[2].payload;
        }
        if (is_block_terminated()) { out = {}; return true; }
        if (bind_tid == CBPIR_NONE) bind_tid = start_v.type_id;
        llvm::Type* idx_ty = start_v.v ? start_v.v->getType() : llvm::Type::getInt64Ty(ctx_);
        const bool is_unsigned = types_.is_unsigned(bind_tid);
        const bool end_is_unsigned =
            (end_v.type_id != CBPIR_NONE) ? types_.is_unsigned(end_v.type_id) : is_unsigned;
        llvm::Value* end_val = end_v.v;
        if (end_val && end_val->getType() != idx_ty && idx_ty->isIntegerTy() && end_val->getType()->isIntegerTy()) {
            const unsigned end_bits = end_val->getType()->getIntegerBitWidth();
            const unsigned idx_bits = idx_ty->getIntegerBitWidth();
            const bool sext_end =
                (end_bits < idx_bits && !is_unsigned) ? !end_is_unsigned : !is_unsigned;
            end_val = builder_.CreateIntCast(end_val, idx_ty, sext_end);
        }
        llvm::Value* slot = create_entry_alloca(fctx, idx_ty, 8, "for.idx");
        builder_.CreateAlignedStore(start_v.v, slot, llvm::Align(8));

        auto* head_bb = llvm::BasicBlock::Create(ctx_, "for.head." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* body_bb = llvm::BasicBlock::Create(ctx_, "for.body." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* step_bb = llvm::BasicBlock::Create(ctx_, "for.step." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* exit_bb = llvm::BasicBlock::Create(ctx_, "for.end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* loop = site(fctx, inst_local, 5 | (1 << 8));
        if (loop && fctx.counters) increment(fctx, builder_, builder_.getInt64(loop[0] + 0));
        builder_.CreateBr(head_bb);

        builder_.SetInsertPoint(head_bb);
        auto* cur = builder_.CreateAlignedLoad(idx_ty, slot, llvm::Align(8));
        llvm::Value* cond = nullptr;
        if (inclusive) {
            cond = is_unsigned ? builder_.CreateICmpULE(cur, end_val) : builder_.CreateICmpSLE(cur, end_val);
        } else {
            cond = is_unsigned ? builder_.CreateICmpULT(cur, end_val) : builder_.CreateICmpSLT(cur, end_val);
        }
        profile_branch(fctx, inst_local, builder_.CreateCondBr(cond, body_bb, exit_bb));

        const size_t saved_locals = fctx.locals.size();
        fctx.locals.push_back({bind_sym, bind_tid, slot, 8u});
        fctx.loops.push_back({step_bb, exit_bb, fctx.cleanups.size(), nullptr, CBPIR_NONE});
        builder_.SetInsertPoint(body_bb);
        if (loop && fctx.counters) increment(fctx, builder_, builder_.getInt64(loop[0] + 1));
        if (body_blk != CBPIR_NONE) {
            if (!lower_structured_block(fctx, body_blk, nullptr, err)) return false;
        }
        if (!is_block_terminated()) builder_.CreateBr(step_bb);
        fctx.loops.pop_back();
        fctx.locals.resize(saved_locals);

        builder_.SetInsertPoint(step_bb);
        // Increment the SSA value tested at the head, even if the binding was spilled.
        if (inclusive) {
            auto* done = builder_.CreateICmpEQ(cur, end_val);
            auto* inc_bb = llvm::BasicBlock::Create(ctx_, "for.inc." + std::to_string(fctx.tmp_counter++), fctx.fn);
            builder_.CreateCondBr(done, exit_bb, inc_bb);
            builder_.SetInsertPoint(inc_bb);
        }
        auto* next = builder_.CreateAdd(cur, llvm::ConstantInt::get(idx_ty, 1), "", is_unsigned, !is_unsigned);
        builder_.CreateAlignedStore(next, slot, llvm::Align(8));
        emit_finite_backedge(head_bb);

        builder_.SetInsertPoint(exit_bb);
        if (loop && fctx.counters) increment(fctx, builder_, builder_.getInt64(loop[0] + 2));
        out = {};
        return true;
    }

    case CBPIR_OP_BREAK:
    case CBPIR_OP_CONTINUE: {
        if (fctx.loops.empty()) { err = "cbpir: loop exit outside loop"; return false; }
        const auto loop = fctx.loops.back();
        llvm::Value* breaking = builder_.getInt1(ins.opcode == CBPIR_OP_BREAK);
        if (!cleanup_chain(fctx, loop.cleanup_depth, ExitKind::Loop, breaking, nullptr, builder_,
            [&](llvm::StringRef name, llvm::Type* ret, llvm::ArrayRef<llvm::Type*> args) {
                return get_runtime_fn(name, ret, args);
            }, [&](uint32_t block) { return lower_structured_block(fctx, block, nullptr, err); })) return false;
        if (!is_block_terminated()) {
            if (auto* bit = llvm::dyn_cast<llvm::ConstantInt>(breaking))
                builder_.CreateBr(bit->isOne() ? loop.break_bb : loop.cont_bb);
            else builder_.CreateCondBr(breaking, loop.break_bb, loop.cont_bb);
        }
        out = {};
        return true;
    }

    case CBPIR_OP_MATCH: {
        const bool is_expr = (ins.flags & CBPIR_IF_AUX_A) != 0u || !as_stmt;
        PirVal res{};
        if (!emit_match(fctx, ins, is_expr, res, err)) return false;
        record_ssa(res);
        return true;
    }

    case CBPIR_OP_MATCH_ARM:
        out = {};
        return true;

    case CBPIR_OP_TRY:
    case CBPIR_OP_ORELSE:
    case CBPIR_OP_CATCH: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.empty()) { err = "cbpir: propagate op missing operand"; return false; }
        PirVal val{};
        if (!eval_val(fctx, targs[0].payload, val, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        const auto* vt = types_.raw_type(val.type_id);
        const bool is_opt = (ins.opcode == CBPIR_OP_ORELSE) || (vt && vt->kind == CBPIR_TY_OPT);
        uint32_t ok_tid = vt ? vt->first : ins.type_id;
        uint32_t err_tid = (vt && !is_opt) ? vt->second : CBPIR_NONE;

        llvm::Value* present = nullptr;
        if (is_opt && types_.is_niche_opt(val.type_id)) {
            auto* none = niche_is_none(builder_, types_, vt->first, val.v, err);
            if (!none) return fail_niche(err, "niche_is_none", vt->first);
            present = builder_.CreateNot(none);
        } else if (is_opt && types_.is_nullable_opt(val.type_id)) {
            llvm::Value* nullable_ptr =
                extract_nullable_opt_ptr(builder_, types_, val.type_id, val.v);
            if (!nullable_ptr) {
                err = "cbpir: propagate op on null value in " + (fctx.fn ? fctx.fn->getName().str() : "<unknown>");
                return false;
            }
            present = builder_.CreateICmpNE(
                nullable_ptr, llvm::ConstantPointerNull::get(types_.ptr_type()));
        } else {
            if (!val.v || !val.v->getType()->isStructTy()) {
                std::string tstr;
                if (val.v) { llvm::raw_string_ostream os(tstr); val.v->getType()->print(os); } else { tstr = "<null>"; }
                err = "cbpir: propagate op (" + std::to_string(ins.opcode) + ") on non-struct LLVM value (" + tstr +
                      ") in " + (fctx.fn ? fctx.fn->getName().str() : "<unknown>");
                return false;
            }
            present = builder_.CreateExtractValue(val.v, {0u});
        }

        const bool has_ok = !types_.is_void(ok_tid);
        PirPlace slot{};
        if (has_ok) {
            slot = alloc_local(fctx, ok_tid, err, "prop.ok");
            if (!slot.ptr) return false;
        }
        auto* yes_bb = llvm::BasicBlock::Create(ctx_, "prop.yes." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* no_bb = llvm::BasicBlock::Create(ctx_, "prop.no." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* exit_bb = llvm::BasicBlock::Create(ctx_, "prop.end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* br = builder_.CreateCondBr(present, yes_bb, no_bb);
        if (ins.opcode == CBPIR_OP_TRY) attach_branch_weights(br, 1);
        profile_branch(fctx, inst_local, br);

        builder_.SetInsertPoint(no_bb);
        if (ins.opcode == CBPIR_OP_TRY) {
            if (targs.size() >= 2u && targs[1].tag == CBPIR_XTAG_VALUE) {
                PirVal hook{};
                if (!eval_val(fctx, targs[1].payload, hook, err)) return false;
            }
            PirVal wrapped{};
            if (is_opt) {
                if (!emit_wrap(fctx, CBPIR_WRAP_NONE, view_.funcs[fctx.fn_id].ret_type, PirVal{}, wrapped, err)) {
                    return false;
                }
            } else {
                PirVal err_val{builder_.CreateExtractValue(val.v, {2u}), err_tid, 0};
                if (!emit_wrap(fctx, CBPIR_WRAP_ERR, view_.funcs[fctx.fn_id].ret_type, err_val, wrapped, err)) {
                    return false;
                }
            }
            if (!emit_return(fctx, wrapped, true, err)) return false;
        } else {
            const size_t saved_locals = fctx.locals.size();
            uint32_t handler_blk = CBPIR_NONE;
            if (!is_opt) {
                for (size_t i = 1u; i < targs.size(); ++i) {
                    if (targs[i].tag == CBPIR_XTAG_SYM || targs[i].tag == CBPIR_XTAG_BINDING) {
                        uint32_t bind_tid = (targs[i].tag == CBPIR_XTAG_BINDING && targs[i].extra != CBPIR_NONE)
                            ? targs[i].extra : err_tid;
                        PirVal err_val{builder_.CreateExtractValue(val.v, {2u}), err_tid, 0};
                        if (!bind_local(fctx, targs[i].payload, bind_tid, err_val, err)) return false;
                        break;
                    }
                }
            }
            for (size_t i = 1u; i < targs.size(); ++i) {
                if (targs[i].tag == CBPIR_XTAG_BLOCK) handler_blk = targs[i].payload;
            }
            PirVal fb{};
            if (handler_blk != CBPIR_NONE) {
                if (!lower_structured_block(fctx, handler_blk, has_ok ? &fb : nullptr, err)) return false;
            } else if (targs.size() >= 2u && targs.back().tag == CBPIR_XTAG_VALUE) {
                if (!eval_val(fctx, targs.back().payload, fb, err)) return false;
            }
            fctx.locals.resize(saved_locals);
            if (!is_block_terminated()) {
                if (has_ok && fb.v) {
                    PirVal coerced{};
                    if (!coerce_val(fctx, fb, ok_tid, coerced, err)) return false;
                    builder_.CreateAlignedStore(coerced.v, slot.ptr, llvm::Align(slot.align));
                }
                builder_.CreateBr(exit_bb);
            }
        }

        builder_.SetInsertPoint(yes_bb);
        if (has_ok) {
            llvm::Value* payload = nullptr;
            if (is_opt && types_.is_nullable_opt(val.type_id)) payload = val.v;
            else if (is_opt && types_.is_niche_opt(val.type_id)) {
                payload = niche_payload(builder_, types_, ok_tid, val.v, err);
                if (!payload) return fail_niche(err, "niche_payload", ok_tid);
            } else payload = builder_.CreateExtractValue(val.v, {1u});
            builder_.CreateAlignedStore(payload, slot.ptr, llvm::Align(slot.align));
        }
        builder_.CreateBr(exit_bb);

        builder_.SetInsertPoint(exit_bb);
        if (has_ok) {
            llvm::Type* oty = types_.get_type(ok_tid, err);
            record_ssa({builder_.CreateAlignedLoad(oty, slot.ptr, llvm::Align(slot.align)), ok_tid, 0});
        } else {
            out = {};
        }
        return true;
    }

    case CBPIR_OP_SUSPEND_YIELD:
    case CBPIR_OP_SUSPEND_SLEEP:
    case CBPIR_OP_SUSPEND_RECV:
    case CBPIR_OP_SUSPEND_SEND:
    case CBPIR_OP_SUSPEND_CHUNK: {
        PirVal res{};
        if (!emit_call(fctx, ins, /*musttail=*/false, res, err)) return false;
        record_ssa(res);
        return true;
    }

    case CBPIR_OP_ATOMIC_LOAD:
    case CBPIR_OP_ATOMIC_STORE:
    case CBPIR_OP_ATOMIC_RMW:
    case CBPIR_OP_ATOMIC_CMPXCHG:
    case CBPIR_OP_ATOMIC_FENCE:
    case CBPIR_OP_ATOMIC_SPIN_HINT: {
        PirVal res{};
        if (!emit_atomic(fctx, ins, res, err)) return false;
        record_ssa(res);
        return true;
    }

    case CBPIR_OP_BRANCH_HINT: {
        PirVal v{};
        if (!eval_val(fctx, ins.op0, v, err)) return false;
        if ((ins.flags & (CBPIR_IF_LIKELY | CBPIR_IF_UNLIKELY)) != 0u) {
            v.likelihood = ((ins.flags & CBPIR_IF_LIKELY) != 0u) ? 1 : -1;
            if (v.v && v.v->getType()->isIntegerTy(1)) {
                auto* expect = llvm::Intrinsic::getOrInsertDeclaration(&mod_, llvm::Intrinsic::expect, {builder_.getInt1Ty()});
                v.v = builder_.CreateCall(expect, {v.v, builder_.getInt1(v.likelihood > 0)});
            }
        }
        record_ssa(v);
        return true;
    }

    case CBPIR_OP_ASSERT: {
        const bool is_assume = (ins.flags & CBPIR_IF_AUX_A) != 0u;
        std::vector<TaggedArg> targs;
        if (ins.op1 && !parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if ((!is_assume && targs.size() < 2u) || (ins.op1 && targs.empty())) {
            err = "cbpir: missing ASSERT operands";
            return false;
        }
        PirVal ok{}, msg{};
        if (!eval_val(fctx, ins.op1 ? targs[0].payload : ins.op0, ok, err)) return false;
        if (is_assume && config_.optimized) {
            builder_.CreateAssumption(ok.v);
            out = {};
            return true;
        }
        auto* fail_bb = llvm::BasicBlock::Create(ctx_, "assert.fail." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* next_bb = llvm::BasicBlock::Create(ctx_, "assert.ok." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* br = builder_.CreateCondBr(ok.v, next_bb, fail_bb);
        attach_branch_weights(br, 1);

        builder_.SetInsertPoint(fail_bb);
        llvm::Value* cstr = nullptr;
        if (targs.size() < 2u) {
            cstr = builder_.CreateGlobalString("assumption failed");
        } else {
            if (!eval_val(fctx, targs[1].payload, msg, err)) return false;
            cstr = msg.v;
            if (types_.is_text(msg.type_id) && !emit_string_as_cstr(fctx, msg, cstr, err)) return false;
        }
        auto* trap_fn = get_runtime_fn("keel_trap_with_kind", llvm::Type::getVoidTy(ctx_),
                                       {llvm::Type::getInt32Ty(ctx_), types_.ptr_type()});
        builder_.CreateCall(trap_fn, {llvm::ConstantInt::get(llvm::Type::getInt32Ty(ctx_), 8), cstr});
        builder_.CreateUnreachable();

        builder_.SetInsertPoint(next_bb);
        out = {};
        return true;
    }


    default:
        handled = false;
        return true;
    }
}

} // namespace kova::pir
