#include "pir_lower_internal.h"

#include <llvm/IR/Attributes.h>
#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/DebugInfo.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/GlobalVariable.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/Intrinsics.h>
#include <llvm/Transforms/Utils/Cloning.h>
#include <llvm/Transforms/Utils/ValueMapper.h>

#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace keel::pir {

namespace {

bool is_suspend_primitive_name(llvm::StringRef name) noexcept {
    return name == "keel_coro_yield" ||
           name == "keel_io_reactor_sleep_ns" ||
           name == "keel_sync_chan_recv" ||
           name == "keel_sync_chan_send" ||
           name == "keel_wasm_require_chunk";
}

class PirStacklessPass {
public:
    PirStacklessPass(const cbpir::CbpirView& view, const PirLowerConfig& config,
                     llvm::Module& mod, const std::unordered_set<std::string>& pinned_fns)
        : view_(view),
          config_(config),
          ctx_(mod.getContext()),
          mod_(mod),
          pinned_fns_(pinned_fns),
          word_ty_(llvm::Type::getIntNTy(ctx_, config.pointer_bits)),
          ptr_ty_(llvm::PointerType::get(ctx_, 0)),
          i1_ty_(llvm::Type::getInt1Ty(ctx_)),
          i8_ty_(llvm::Type::getInt8Ty(ctx_)),
          i32_ty_(llvm::Type::getInt32Ty(ctx_)),
          i64_ty_(llvm::Type::getInt64Ty(ctx_)),
          void_ty_(llvm::Type::getVoidTy(ctx_)) {}

    bool run(std::string& err);

private:
    llvm::Function* get_decl(llvm::StringRef name, llvm::Type* ret,
                             llvm::ArrayRef<llvm::Type*> params) {
        if (auto* f = mod_.getFunction(name)) return f;
        auto* ft = llvm::FunctionType::get(ret, params, false);
        return llvm::Function::Create(ft, llvm::GlobalValue::ExternalLinkage, name, mod_);
    }

    llvm::GlobalVariable* make_name_global(llvm::StringRef sym_name) {
        std::string gname = "__keel_sl_name_" + std::to_string(name_seq_++);
        while (mod_.getNamedValue(gname)) {
            gname += "_" + std::to_string(name_seq_++);
        }
        auto* data = llvm::ConstantDataArray::getString(ctx_, sym_name, /*AddNull=*/true);
        auto* gv = new llvm::GlobalVariable(mod_, data->getType(), true,
                                            llvm::GlobalValue::PrivateLinkage, data, gname);
        gv->setUnnamedAddr(llvm::GlobalValue::UnnamedAddr::Global);
        return gv;
    }

    llvm::StructType* slot_type(llvm::Type* ret_ty) {
        if (ret_ty->isVoidTy()) return llvm::StructType::get(ctx_, {ptr_ty_}, false);
        return llvm::StructType::get(ctx_, {ptr_ty_, ret_ty}, false);
    }

    struct CoroRampState {
        llvm::Function* clone = nullptr;
        llvm::BasicBlock* entry_bb = nullptr;
        llvm::BasicBlock* cleanup_bb = nullptr;
        llvm::BasicBlock* suspend_bb = nullptr;
        llvm::BasicBlock* final_bb = nullptr;
        llvm::Value* header_slot = nullptr;
        llvm::Value* slab_arg = nullptr;
        llvm::Value* ctx_arg = nullptr;
        llvm::Value* out_arg = nullptr;
        llvm::Value* coro_size = nullptr;
        llvm::Value* coro_mem = nullptr;
        llvm::Value* coro_handle = nullptr;
        llvm::Value* is_current_slab = nullptr;
        bool explicit_slab = false;
        bool compact = false;
        bool managed = false;
        uint32_t next_point = 1u;
    };

    void emit_suspend_switch(llvm::IRBuilder<>& b, CoroRampState& st, uint32_t point,
                             llvm::BasicBlock* resume_bb, llvm::BasicBlock* destroy_bb,
                             bool is_final);
    bool build_coro_clone(llvm::Function* orig, llvm::Function* clone, bool explicit_slab,
                          std::string& err);
    bool rewrite_suspend_call(CoroRampState& st, llvm::CallInst* call, std::string& err);
    void build_poll_wrapper(llvm::Function* orig, llvm::Function* clone, llvm::StringRef poll_name);

    const cbpir::CbpirView& view_;
    const PirLowerConfig& config_;
    llvm::LLVMContext& ctx_;
    llvm::Module& mod_;
    const std::unordered_set<std::string>& pinned_fns_;

    llvm::Type* word_ty_;
    llvm::PointerType* ptr_ty_;
    llvm::Type* i1_ty_;
    llvm::Type* i8_ty_;
    llvm::Type* i32_ty_;
    llvm::Type* i64_ty_;
    llvm::Type* void_ty_;

    std::unordered_map<llvm::Function*, llvm::Function*> orig_to_clone_;
    std::unordered_map<llvm::Function*, std::string> orig_to_poll_name_;
    std::unordered_map<llvm::Function*, bool> orig_explicit_slab_;
    unsigned name_seq_ = 0;
};

void PirStacklessPass::emit_suspend_switch(llvm::IRBuilder<>& b, CoroRampState& st, uint32_t point,
                                           llvm::BasicBlock* resume_bb,
                                           llvm::BasicBlock* destroy_bb, bool is_final) {
    if (!st.compact && point != 0u && st.header_slot) {
        auto* set_pt = get_decl("keel_async_frame_set_point", void_ty_, {ptr_ty_, i32_ty_});
        b.CreateCall(set_pt, {st.header_slot, llvm::ConstantInt::get(i32_ty_, point)});
    }
    auto* coro_susp = llvm::Intrinsic::getOrInsertDeclaration(&mod_, llvm::Intrinsic::coro_suspend);
    auto* state = b.CreateCall(coro_susp, {llvm::ConstantTokenNone::get(ctx_),
                                           llvm::ConstantInt::get(i1_ty_, is_final ? 1 : 0)});
    auto* sw = b.CreateSwitch(state, st.suspend_bb, 2);
    sw->addCase(llvm::ConstantInt::get(llvm::cast<llvm::IntegerType>(i8_ty_), 0), resume_bb);
    sw->addCase(llvm::ConstantInt::get(llvm::cast<llvm::IntegerType>(i8_ty_), 1), destroy_bb);
}

bool PirStacklessPass::rewrite_suspend_call(CoroRampState& st, llvm::CallInst* call, std::string& err) {
    llvm::Function* callee = call->getCalledFunction();
    if (!callee) return true;
    llvm::StringRef cname = callee->getName();

    llvm::BasicBlock* cur_bb = call->getParent();
    llvm::BasicBlock* cont_bb = cur_bb->splitBasicBlock(call->getNextNode(), "sl.cont");
    // Remove the unconditional branch inserted by splitBasicBlock at the end of cur_bb.
    cur_bb->getTerminator()->eraseFromParent();

    const uint32_t point = st.compact ? 0u : st.next_point++;
    llvm::IRBuilder<> b(cur_bb);

    if (cname == "keel_coro_yield") {
        auto* yield_arm = get_decl("keel_sl_yield_arm", i32_ty_, {});
        b.CreateCall(yield_arm, {});
        emit_suspend_switch(b, st, point, cont_bb, st.cleanup_bb, false);
        call->eraseFromParent();
        return true;
    }

    if (cname == "keel_io_reactor_sleep_ns") {
        if (call->arg_size() < 2u || call->arg_size() > 3u) {
            err = "stackless: invalid keel_io_reactor_sleep_ns arity";
            return false;
        }
        // Hoist timer slot into entry block before coro.begin
        llvm::IRBuilder<> eb(&st.entry_bb->front());
        auto* timer_slot = eb.CreateAlloca(ptr_ty_, nullptr, "sl.timer");

        auto* arm_bb = llvm::BasicBlock::Create(ctx_, "sl.sleep.arm", st.clone);
        auto* wait_bb = llvm::BasicBlock::Create(ctx_, "sl.sleep.wait", st.clone);
        auto* poll_bb = llvm::BasicBlock::Create(ctx_, "sl.sleep.poll", st.clone);
        auto* cancel_bb = llvm::BasicBlock::Create(ctx_, "sl.sleep.cancel", st.clone);

        b.CreateBr(arm_bb);
        b.SetInsertPoint(arm_bb);
        llvm::Value* cancel_tok = nullptr;
        if (call->arg_size() == 3u) {
            cancel_tok = call->getArgOperand(2);
        } else {
            auto* cur_cancel = get_decl("keel_cancel_current", ptr_ty_, {});
            cancel_tok = b.CreatePtrToInt(b.CreateCall(cur_cancel, {}), i64_ty_);
        }
        auto* sleep_arm = get_decl("keel_sl_reactor_sleep_arm", i32_ty_,
                                   {i64_ty_, i64_ty_, i64_ty_, ptr_ty_});
        auto* status = b.CreateCall(sleep_arm, {call->getArgOperand(0), call->getArgOperand(1),
                                                cancel_tok, timer_slot});
        b.CreateCondBr(b.CreateICmpEQ(status, llvm::ConstantInt::get(i32_ty_, 1)), wait_bb, cont_bb);

        b.SetInsertPoint(wait_bb);
        emit_suspend_switch(b, st, point, poll_bb, cancel_bb, false);

        b.SetInsertPoint(poll_bb);
        auto* sleep_poll = get_decl("keel_sl_reactor_sleep_poll", i32_ty_, {ptr_ty_});
        auto* polled = b.CreateCall(sleep_poll, {timer_slot});
        b.CreateCondBr(b.CreateICmpEQ(polled, llvm::ConstantInt::get(i32_ty_, 1)), wait_bb, cont_bb);

        b.SetInsertPoint(cancel_bb);
        auto* rel = get_decl("keel_reactor_timer_release", void_ty_, {ptr_ty_});
        auto* handle = b.CreateLoad(ptr_ty_, timer_slot);
        b.CreateCall(rel, {handle});
        b.CreateBr(st.cleanup_bb);

        if (!call->use_empty()) {
            b.SetInsertPoint(&cont_bb->front());
            auto* phi = b.CreatePHI(i32_ty_, 2, "sl.sleep.res");
            phi->addIncoming(status, arm_bb);
            phi->addIncoming(polled, poll_bb);
            auto* wide = b.CreateZExt(phi, call->getType());
            call->replaceAllUsesWith(wide);
        }
        call->eraseFromParent();
        return true;
    }

    if (cname == "keel_sync_chan_recv" || cname == "keel_sync_chan_send") {
        const bool is_recv = (cname == "keel_sync_chan_recv");
        llvm::Value* a0 = call->arg_size() > 0u ? call->getArgOperand(0)
                                                : llvm::ConstantInt::get(i64_ty_, 0);
        llvm::Value* a1 = call->arg_size() > 1u ? call->getArgOperand(1)
                                                : llvm::ConstantInt::get(i64_ty_, 0);
        auto* try_fn = get_decl(is_recv ? "keel_sl_chan_recv_try" : "keel_sl_chan_send_try",
                                i32_ty_, {i64_ty_, i64_ty_});
        auto* arm_fn = get_decl(is_recv ? "keel_sl_chan_recv_arm" : "keel_sl_chan_send_arm",
                                i32_ty_, {i64_ty_, i64_ty_});
        auto* last_fn = get_decl("keel_sl_last_status", i64_ty_, {});

        auto* arm_bb = llvm::BasicBlock::Create(ctx_, "sl.chan.arm", st.clone);
        auto* wait_bb = llvm::BasicBlock::Create(ctx_, "sl.chan.wait", st.clone);

        auto* st_try = b.CreateCall(try_fn, {a0, a1});
        b.CreateCondBr(b.CreateICmpEQ(st_try, llvm::ConstantInt::get(i32_ty_, 1)), arm_bb, cont_bb);

        b.SetInsertPoint(arm_bb);
        auto* st_arm = b.CreateCall(arm_fn, {a0, a1});
        b.CreateCondBr(b.CreateICmpEQ(st_arm, llvm::ConstantInt::get(i32_ty_, 1)), wait_bb, cont_bb);

        b.SetInsertPoint(wait_bb);
        emit_suspend_switch(b, st, point, cont_bb, st.cleanup_bb, false);

        b.SetInsertPoint(&cont_bb->front());
        auto* res = b.CreateCall(last_fn, {});
        if (!call->use_empty()) {
            call->replaceAllUsesWith(res);
        }
        call->eraseFromParent();
        return true;
    }

    if (cname == "keel_wasm_require_chunk") {
        auto* req_fn = get_decl("keel_wasm_request_chunk", i32_ty_, {ptr_ty_});
        llvm::Value* arg0 = call->arg_size() > 0u ? call->getArgOperand(0)
                                                  : llvm::ConstantPointerNull::get(ptr_ty_);
        auto* retry_bb = llvm::BasicBlock::Create(ctx_, "sl.chunk.retry", st.clone);
        auto* wait_bb = llvm::BasicBlock::Create(ctx_, "sl.chunk.wait", st.clone);
        b.CreateBr(retry_bb);
        b.SetInsertPoint(retry_bb);
        auto* pending = b.CreateCall(req_fn, {arg0});
        b.CreateCondBr(b.CreateICmpEQ(pending, llvm::ConstantInt::get(i32_ty_, 0)), cont_bb, wait_bb);
        b.SetInsertPoint(wait_bb);
        emit_suspend_switch(b, st, point, retry_bb, st.cleanup_bb, false);
        call->eraseFromParent();
        return true;
    }

    // Nested suspendable Keel callee -> await via child coroutine clone or poll wrapper
    auto cit = orig_to_clone_.find(callee);
    if (cit != orig_to_clone_.end()) {
        llvm::Function* child_clone = cit->second;
        llvm::Type* child_ret = callee->getReturnType();
        const bool child_slab = orig_explicit_slab_[callee];

        llvm::IRBuilder<> eb(&st.entry_bb->front());
        auto* handle_slot = eb.CreateAlloca(ptr_ty_, nullptr, "sl.child.handle");
        llvm::Value* result_slot = nullptr;
        if (!child_ret->isVoidTy()) {
            result_slot = eb.CreateAlloca(child_ret, nullptr, "sl.child.out");
        }

        llvm::SmallVector<llvm::Value*, 8> call_args;
        if (child_slab) {
            call_args.push_back(st.explicit_slab ? st.slab_arg : llvm::ConstantPointerNull::get(ptr_ty_));
            call_args.push_back(st.explicit_slab ? st.ctx_arg : llvm::ConstantPointerNull::get(ptr_ty_));
        }
        for (auto& a : call->args()) call_args.push_back(a.get());
        if (result_slot) call_args.push_back(result_slot);

        auto* child_h = b.CreateCall(child_clone, call_args);
        b.CreateStore(child_h, handle_slot);

        auto* step_bb = llvm::BasicBlock::Create(ctx_, "sl.await.step", st.clone);
        auto* pend_bb = llvm::BasicBlock::Create(ctx_, "sl.await.pend", st.clone);
        auto* cancel_bb = llvm::BasicBlock::Create(ctx_, "sl.await.cancel", st.clone);
        b.CreateBr(step_bb);

        b.SetInsertPoint(step_bb);
        auto* step_fn = get_decl("keel_sl_coro_step", i32_ty_, {ptr_ty_});
        auto* destroy_fn = get_decl("keel_sl_coro_destroy", void_ty_, {ptr_ty_});
        auto* cur_h = b.CreateLoad(ptr_ty_, handle_slot);
        auto* status = b.CreateCall(step_fn, {cur_h});
        b.CreateCondBr(b.CreateICmpEQ(status, llvm::ConstantInt::get(i32_ty_, 0)), cont_bb, pend_bb);

        b.SetInsertPoint(pend_bb);
        emit_suspend_switch(b, st, point, step_bb, cancel_bb, false);

        b.SetInsertPoint(cancel_bb);
        auto* ab_h = b.CreateLoad(ptr_ty_, handle_slot);
        b.CreateCall(destroy_fn, {ab_h});
        b.CreateBr(st.cleanup_bb);

        b.SetInsertPoint(&cont_bb->front());
        auto* fin_h = b.CreateLoad(ptr_ty_, handle_slot);
        b.CreateCall(destroy_fn, {fin_h});
        if (result_slot && !call->use_empty()) {
            auto* loaded = b.CreateLoad(child_ret, result_slot);
            call->replaceAllUsesWith(loaded);
        }
        call->eraseFromParent();
        return true;
    }

    return true;
}

bool PirStacklessPass::build_coro_clone(llvm::Function* orig, llvm::Function* clone,
                                        bool explicit_slab, std::string& err) {
    llvm::ValueToValueMapTy vmap;
    unsigned arg_offset = explicit_slab ? 2u : 0u;
    for (unsigned i = 0; i < orig->arg_size(); ++i) {
        vmap[orig->getArg(i)] = clone->getArg(arg_offset + i);
    }

    llvm::SmallVector<llvm::ReturnInst*, 4> returns;
    llvm::CloneFunctionInto(clone, orig, vmap, llvm::CloneFunctionChangeType::LocalChangesOnly, returns);
    // Restore internal linkage & dso_local after CloneFunctionInto copies orig's linkage/flags.
    clone->setLinkage(llvm::GlobalValue::InternalLinkage);
    clone->setVisibility(llvm::GlobalValue::DefaultVisibility);
    clone->setDSOLocal(true);
    // Strip debug metadata from coroutine clones (matches llvm_ir_stackless_emit.kova:303,429)
    llvm::stripDebugInfo(*clone);
    clone->removeFnAttr(llvm::Attribute::OptimizeNone);
    clone->addFnAttr(llvm::Attribute::PresplitCoroutine);

    CoroRampState st;
    st.clone = clone;
    st.explicit_slab = explicit_slab;
    st.compact = config_.compact_wasm();
    st.managed = orig->hasFnAttribute("keel.has_defer") && !config_.is_wasm;
    if (explicit_slab) {
        st.slab_arg = clone->getArg(0);
        st.slab_arg->setName("keel.sl.slab");
        st.ctx_arg = clone->getArg(1);
        st.ctx_arg->setName("keel.sl.context");
    }
    if (!orig->getReturnType()->isVoidTy()) {
        st.out_arg = clone->getArg(clone->arg_size() - 1u);
        st.out_arg->setName("keel.sl.out");
    }

    llvm::BasicBlock* orig_entry = &clone->getEntryBlock();
    st.entry_bb = llvm::BasicBlock::Create(ctx_, "keel.sl.entry", clone, orig_entry);
    st.cleanup_bb = llvm::BasicBlock::Create(ctx_, "keel.sl.cleanup", clone);
    st.suspend_bb = llvm::BasicBlock::Create(ctx_, "keel.sl.suspend", clone);
    st.final_bb = llvm::BasicBlock::Create(ctx_, "keel.sl.final", clone);
    auto* final_dead = llvm::BasicBlock::Create(ctx_, "keel.sl.final.dead", clone);

    // Move all leading AllocaInsts from orig_entry into st.entry_bb before coro.id/begin.
    llvm::SmallVector<llvm::AllocaInst*, 16> allocas;
    for (auto& inst : *orig_entry) {
        if (auto* ai = llvm::dyn_cast<llvm::AllocaInst>(&inst)) {
            allocas.push_back(ai);
        }
    }
    llvm::IRBuilder<> b(st.entry_bb);
    for (auto* ai : allocas) {
        ai->moveBefore(st.entry_bb->end());
    }

    // Build coroutine prologue
    const llvm::StringRef owner_name = clone->getName();
    if (!st.compact) {
        auto* hdr_ty = llvm::StructType::get(ctx_, {ptr_ty_, ptr_ty_, i32_ty_, i32_ty_}, false);
        st.header_slot = b.CreateAlloca(hdr_ty, nullptr, "keel.sl.header");
    }

    auto* coro_id_fn = llvm::Intrinsic::getOrInsertDeclaration(&mod_, llvm::Intrinsic::coro_id);
    auto* coro_size_fn = llvm::Intrinsic::getOrInsertDeclaration(&mod_, llvm::Intrinsic::coro_size, {word_ty_});
    auto* coro_begin_fn = llvm::Intrinsic::getOrInsertDeclaration(&mod_, llvm::Intrinsic::coro_begin);
    auto* coro_end_fn = llvm::Intrinsic::getOrInsertDeclaration(&mod_, llvm::Intrinsic::coro_end);

    auto* null_p = llvm::ConstantPointerNull::get(ptr_ty_);
    auto* id = b.CreateCall(coro_id_fn, {llvm::ConstantInt::get(i32_ty_, 0), null_p, null_p, null_p}, "keel.sl.id");
    st.coro_size = b.CreateCall(coro_size_fn, {}, "keel.sl.size");

    auto* frame_alloc = get_decl("keel_async_frame_alloc", ptr_ty_, {word_ty_});
    auto* frame_free = get_decl("keel_async_frame_free", void_ty_, {ptr_ty_, word_ty_});
    auto* slab_alloc = get_decl("keel_async_slab_alloc", ptr_ty_, {ptr_ty_, word_ty_});
    auto* slab_free = get_decl("keel_async_slab_free", void_ty_, {ptr_ty_, ptr_ty_, word_ty_});
    auto* frame_push = get_decl("keel_async_frame_push", void_ty_, {ptr_ty_, ptr_ty_, i32_ty_});
    auto* frame_pop = get_decl("keel_async_frame_pop", void_ty_, {ptr_ty_});

    if (st.explicit_slab && !st.compact) {
        st.is_current_slab = b.CreateICmpEQ(st.slab_arg, null_p, "keel.sl.current");
        auto* alloc_cur = llvm::BasicBlock::Create(ctx_, "keel.sl.alloc.current", clone, orig_entry);
        auto* alloc_slab = llvm::BasicBlock::Create(ctx_, "keel.sl.alloc.slab", clone, orig_entry);
        auto* alloc_done = llvm::BasicBlock::Create(ctx_, "keel.sl.alloc.done", clone, orig_entry);
        b.CreateCondBr(st.is_current_slab, alloc_cur, alloc_slab);

        b.SetInsertPoint(alloc_cur);
        auto* cur_mem = b.CreateCall(frame_alloc, {st.coro_size}, "keel.sl.current.mem");
        cur_mem->addFnAttr(llvm::Attribute::get(ctx_, "keel.frame.owner", owner_name));
        b.CreateBr(alloc_done);

        b.SetInsertPoint(alloc_slab);
        auto* sl_mem = b.CreateCall(slab_alloc, {st.slab_arg, st.coro_size}, "keel.sl.slab.mem");
        sl_mem->addFnAttr(llvm::Attribute::get(ctx_, "keel.frame.owner", owner_name));
        b.CreateBr(alloc_done);

        b.SetInsertPoint(alloc_done);
        auto* mem_phi = b.CreatePHI(ptr_ty_, 2, "keel.sl.memory");
        mem_phi->addIncoming(cur_mem, alloc_cur);
        mem_phi->addIncoming(sl_mem, alloc_slab);
        st.coro_mem = mem_phi;
    } else {
        auto* mem = b.CreateCall(frame_alloc, {st.coro_size}, "keel.sl.memory");
        mem->addFnAttr(llvm::Attribute::get(ctx_, "keel.frame.owner", owner_name));
        st.coro_mem = mem;
    }

    st.coro_handle = b.CreateCall(coro_begin_fn, {id, st.coro_mem}, "keel.sl.handle");
    if (!st.compact) {
        llvm::Value* hdr_sz = (config_.pointer_bits == 32u)
                                  ? st.coro_size
                                  : b.CreateTrunc(st.coro_size, i32_ty_, "keel.sl.header.size");
        auto* name_gv = make_name_global(orig->getName());
        auto* push_call = b.CreateCall(frame_push, {st.header_slot, name_gv, hdr_sz});
        push_call->addFnAttr(llvm::Attribute::get(ctx_, "keel.frame.owner", owner_name));
    }

    // Initial suspend -> resumes into orig_entry, destroys into cleanup_bb
    emit_suspend_switch(b, st, 0u, orig_entry, st.cleanup_bb, false);

    // Insert pinned / managed cleanup hooks at start of orig_entry
    b.SetInsertPoint(&orig_entry->front());
    if (pinned_fns_.count(orig->getName().str()) > 0u) {
        auto* pin_fn = get_decl("keel_sl_pin_current", void_ty_, {});
        b.CreateCall(pin_fn, {});
    }
    if (st.managed) {
        auto* claim_fn = get_decl("keel_sl_cleanup_claim", void_ty_, {});
        b.CreateCall(claim_fn, {});
    }

    // Collect suspendable calls & return instructions in the cloned body.
    llvm::SmallVector<llvm::CallInst*, 16> suspend_calls;
    llvm::SmallVector<llvm::CallInst*, 8> managed_calls;
    for (auto& bb : *clone) {
        if (&bb == st.entry_bb || &bb == st.cleanup_bb || &bb == st.suspend_bb ||
            &bb == st.final_bb || &bb == final_dead) {
            continue;
        }
        for (auto& inst : bb) {
            auto* ci = llvm::dyn_cast<llvm::CallInst>(&inst);
            if (!ci) continue;
            llvm::Function* cf = ci->getCalledFunction();
            if (!cf) continue;
            llvm::StringRef cn = cf->getName();
            if (is_suspend_primitive_name(cn) || orig_to_clone_.count(cf) > 0u) {
                suspend_calls.push_back(ci);
            } else if (st.managed && (cn == "keel_task_is_cancelled" ||
                                      cn == "keel_cancel_shield_enter" ||
                                      cn == "keel_cancel_shield_leave")) {
                managed_calls.push_back(ci);
            }
        }
    }

    for (auto* ci : managed_calls) {
        llvm::IRBuilder<> mb(ci);
        llvm::StringRef cn = ci->getCalledFunction()->getName();
        if (cn == "keel_task_is_cancelled") {
            auto* f = get_decl("keel_sl_cleanup_cancelled", i1_ty_, {});
            auto* nc = mb.CreateCall(f, {});
            ci->replaceAllUsesWith(nc);
            ci->eraseFromParent();
        } else if (cn == "keel_cancel_shield_enter") {
            auto* f = get_decl("keel_sl_cleanup_enter", void_ty_, {});
            mb.CreateCall(f, {});
            if (!ci->use_empty()) ci->replaceAllUsesWith(llvm::ConstantInt::get(ci->getType(), 0));
            ci->eraseFromParent();
        } else if (cn == "keel_cancel_shield_leave") {
            auto* f = get_decl("keel_sl_cleanup_leave", void_ty_, {});
            mb.CreateCall(f, {});
            ci->eraseFromParent();
        }
    }

    for (auto* ci : suspend_calls) {
        if (!rewrite_suspend_call(st, ci, err)) return false;
    }

    // Rewrite every ReturnInst in the cloned body to store into out_arg and jump to final_bb.
    llvm::SmallVector<llvm::ReturnInst*, 8> body_rets;
    for (auto& bb : *clone) {
        if (&bb == st.suspend_bb || !bb.hasTerminator()) continue;
        if (auto* ri = llvm::dyn_cast<llvm::ReturnInst>(bb.getTerminator())) {
            body_rets.push_back(ri);
        }
    }
    for (auto* ri : body_rets) {
        llvm::IRBuilder<> rb(ri);
        if (st.out_arg && ri->getReturnValue()) {
            rb.CreateStore(ri->getReturnValue(), st.out_arg);
        }
        rb.CreateBr(st.final_bb);
        ri->eraseFromParent();
    }

    // Build epilogue: cleanup_bb, suspend_bb, final_bb, final_dead
    b.SetInsertPoint(st.cleanup_bb);
    if (!st.compact) {
        b.CreateCall(frame_pop, {st.header_slot});
    }
    if (st.explicit_slab && !st.compact) {
        auto* free_cur = llvm::BasicBlock::Create(ctx_, "keel.sl.free.current", clone, st.suspend_bb);
        auto* free_sl = llvm::BasicBlock::Create(ctx_, "keel.sl.free.slab", clone, st.suspend_bb);
        b.CreateCondBr(st.is_current_slab, free_cur, free_sl);
        b.SetInsertPoint(free_cur);
        b.CreateCall(frame_free, {st.coro_mem, st.coro_size});
        b.CreateBr(st.suspend_bb);
        b.SetInsertPoint(free_sl);
        b.CreateCall(slab_free, {st.slab_arg, st.coro_mem, st.coro_size});
        b.CreateBr(st.suspend_bb);
    } else {
        b.CreateCall(frame_free, {st.coro_mem, st.coro_size});
        b.CreateBr(st.suspend_bb);
    }

    b.SetInsertPoint(st.suspend_bb);
    b.CreateCall(coro_end_fn, {st.coro_handle, llvm::ConstantInt::getFalse(ctx_),
                               llvm::ConstantTokenNone::get(ctx_)});
    b.CreateRet(st.coro_handle);

    b.SetInsertPoint(st.final_bb);
    if (st.managed) {
        auto* fin = get_decl("keel_sl_cleanup_finish", void_ty_, {});
        b.CreateCall(fin, {});
    }
    emit_suspend_switch(b, st, 0u, final_dead, st.cleanup_bb, /*is_final=*/true);

    b.SetInsertPoint(final_dead);
    b.CreateUnreachable();

    return true;
}

void PirStacklessPass::build_poll_wrapper(llvm::Function* orig, llvm::Function* clone,
                                          llvm::StringRef poll_name) {
    if (mod_.getFunction(poll_name)) return;
    llvm::SmallVector<llvm::Type*, 8> params;
    params.push_back(ptr_ty_); // slab
    params.push_back(ptr_ty_); // context
    for (auto& a : orig->args()) params.push_back(a.getType());
    params.push_back(ptr_ty_); // slot
    auto* ft = llvm::FunctionType::get(i32_ty_, params, false);
    auto* poll_fn = llvm::Function::Create(ft, llvm::GlobalValue::ExternalLinkage, poll_name, mod_);
    poll_fn->addFnAttr(llvm::Attribute::NoUnwind);
    if (config_.has_shard || config_.shared()) {
        poll_fn->setVisibility(llvm::GlobalValue::HiddenVisibility);
        poll_fn->setDSOLocal(true);
    }
    if (!clone) return; // declaration-only for imported may_suspend function

    auto* entry = llvm::BasicBlock::Create(ctx_, "entry", poll_fn);
    auto* completed = llvm::BasicBlock::Create(ctx_, "completed", poll_fn);
    auto* unfinished = llvm::BasicBlock::Create(ctx_, "unfinished", poll_fn);
    auto* start = llvm::BasicBlock::Create(ctx_, "start", poll_fn);
    auto* step = llvm::BasicBlock::Create(ctx_, "step", poll_fn);
    auto* ready = llvm::BasicBlock::Create(ctx_, "ready", poll_fn);
    auto* pending = llvm::BasicBlock::Create(ctx_, "pending", poll_fn);

    llvm::Type* ret_ty = orig->getReturnType();
    llvm::StructType* st_ty = slot_type(ret_ty);
    llvm::Value* slot_arg = poll_fn->getArg(poll_fn->arg_size() - 1u);
    auto* sentinel = llvm::ConstantExpr::getIntToPtr(llvm::ConstantInt::get(word_ty_, 1), ptr_ty_);

    llvm::IRBuilder<> b(entry);
    auto* state_ptr = b.CreateStructGEP(st_ty, slot_arg, 0u, "slot.state");
    auto* existing = b.CreateLoad(ptr_ty_, state_ptr, "existing");
    b.CreateCondBr(b.CreateICmpEQ(existing, sentinel), completed, unfinished);

    b.SetInsertPoint(completed);
    b.CreateRet(llvm::ConstantInt::get(i32_ty_, 0));

    b.SetInsertPoint(unfinished);
    b.CreateCondBr(b.CreateICmpEQ(existing, llvm::ConstantPointerNull::get(ptr_ty_)), start, step);

    b.SetInsertPoint(start);
    llvm::SmallVector<llvm::Value*, 8> clone_args;
    for (unsigned i = 0; i + 1u < poll_fn->arg_size(); ++i) {
        clone_args.push_back(poll_fn->getArg(i));
    }
    if (!ret_ty->isVoidTy()) {
        clone_args.push_back(b.CreateStructGEP(st_ty, slot_arg, 1u, "slot.res"));
    }
    auto* fresh = b.CreateCall(clone, clone_args, "fresh");
    b.CreateStore(fresh, state_ptr);
    b.CreateBr(step);

    b.SetInsertPoint(step);
    auto* cur = b.CreatePHI(ptr_ty_, 2, "current");
    cur->addIncoming(existing, unfinished);
    cur->addIncoming(fresh, start);
    auto* step_fn = get_decl("keel_sl_coro_step", i32_ty_, {ptr_ty_});
    auto* status = b.CreateCall(step_fn, {cur});
    b.CreateCondBr(b.CreateICmpEQ(status, llvm::ConstantInt::get(i32_ty_, 0)), ready, pending);

    b.SetInsertPoint(ready);
    auto* destroy_fn = get_decl("keel_sl_coro_destroy", void_ty_, {ptr_ty_});
    b.CreateCall(destroy_fn, {cur});
    b.CreateStore(sentinel, state_ptr);
    b.CreateRet(llvm::ConstantInt::get(i32_ty_, 0));

    b.SetInsertPoint(pending);
    b.CreateRet(llvm::ConstantInt::get(i32_ty_, 1));
}

bool PirStacklessPass::run(std::string& err) {
    (void)view_;
    // Pass 1: identify all may_suspend functions and functions calling suspend primitives.
    std::vector<llvm::Function*> roots;
    std::unordered_set<llvm::Function*> root_set;

    auto mark_root = [&](llvm::Function* f, bool explicit_slab) {
        if (!f || f->isDeclaration()) return;
        if (root_set.insert(f).second) {
            roots.push_back(f);
            orig_explicit_slab_[f] = explicit_slab;
        } else if (explicit_slab) {
            orig_explicit_slab_[f] = true;
        }
    };

    for (auto& fn : mod_) {
        if (fn.hasFnAttribute("keel.may_suspend")) {
            auto attr = fn.getFnAttribute("keel.may_suspend").getValueAsString();
            std::string logical = attr.empty() ? fn.getName().str() : attr.str();
            orig_to_poll_name_[&fn] = "keel_sl_fn_" + logical;
            if (!fn.isDeclaration()) {
                mark_root(&fn, /*explicit_slab=*/true);
            }
        }
    }

    // Also scan for legacy spawn targets (`keel_vthread_spawn_native`) when enabled.
    if (config_.legacy_spawn()) {
        for (auto& fn : mod_) {
            for (auto& bb : fn) {
                for (auto& inst : bb) {
                    auto* ci = llvm::dyn_cast<llvm::CallInst>(&inst);
                    if (!ci || !ci->getCalledFunction()) continue;
                    if (ci->getCalledFunction()->getName() != "keel_vthread_spawn_native") continue;
                    if (ci->arg_size() != 3u) continue;
                    if (auto* target = llvm::dyn_cast<llvm::Function>(ci->getArgOperand(1)->stripPointerCasts())) {
                        if (!target->isDeclaration() && target->arg_size() == 1u &&
                            target->getArg(0)->getType()->isPointerTy() &&
                            target->getReturnType()->isVoidTy()) {
                            mark_root(target, /*explicit_slab=*/false);
                        }
                    }
                }
            }
        }
    }

    if (roots.empty() && orig_to_poll_name_.empty()) return true;

    // Pass 2: pre-create `.sl` clone function prototypes so nested calls resolve cleanly.
    for (auto* orig : roots) {
        const bool explicit_slab = orig_explicit_slab_[orig];
        llvm::SmallVector<llvm::Type*, 8> clone_params;
        if (explicit_slab) {
            clone_params.push_back(ptr_ty_);
            clone_params.push_back(ptr_ty_);
        }
        for (auto& a : orig->args()) clone_params.push_back(a.getType());
        if (!orig->getReturnType()->isVoidTy()) clone_params.push_back(ptr_ty_);

        std::string clone_name = orig->getName().str() + ".sl";
        unsigned suffix = 0u;
        while (mod_.getNamedValue(clone_name)) {
            clone_name = orig->getName().str() + ".sl." + std::to_string(++suffix);
        }
        auto* ft = llvm::FunctionType::get(ptr_ty_, clone_params, false);
        auto* clone = llvm::Function::Create(ft, llvm::GlobalValue::InternalLinkage, clone_name, mod_);
        clone->addFnAttr(llvm::Attribute::PresplitCoroutine);
        clone->addFnAttr(llvm::Attribute::NoUnwind);
        orig_to_clone_[orig] = clone;
    }

    // Pass 3: populate clone bodies with LLVM coroutine intrinsics.
    for (auto* orig : roots) {
        if (!build_coro_clone(orig, orig_to_clone_[orig], orig_explicit_slab_[orig], err)) {
            return false;
        }
    }

    // Pass 4: emit `keel_sl_fn_<name>` poll wrappers for all may_suspend functions.
    for (const auto& [orig, poll_name] : orig_to_poll_name_) {
        auto it = orig_to_clone_.find(orig);
        llvm::Function* clone = (it != orig_to_clone_.end()) ? it->second : nullptr;
        build_poll_wrapper(orig, clone, poll_name);
    }

    // Pass 5: rewrite `keel_vthread_spawn_native` -> `keel_vthread_spawn_stackless` for lowered targets.
    if (config_.legacy_spawn()) {
        auto* sl_spawn = get_decl("keel_vthread_spawn_stackless", i64_ty_, {i64_ty_, ptr_ty_, ptr_ty_});
        for (auto& fn : mod_) {
            for (auto& bb : fn) {
                for (auto& inst : bb) {
                    auto* ci = llvm::dyn_cast<llvm::CallInst>(&inst);
                    if (!ci || !ci->getCalledFunction()) continue;
                    if (ci->getCalledFunction()->getName() != "keel_vthread_spawn_native") continue;
                    if (ci->arg_size() != 3u) continue;
                    if (auto* target = llvm::dyn_cast<llvm::Function>(ci->getArgOperand(1)->stripPointerCasts())) {
                        auto it = orig_to_clone_.find(target);
                        if (it != orig_to_clone_.end() && !orig_explicit_slab_[target]) {
                            ci->setCalledFunction(sl_spawn);
                            ci->setArgOperand(1, it->second);
                        }
                    }
                }
            }
        }
    }

    return true;
}

} // namespace

bool run_pir_stackless_lowering(const cbpir::CbpirView& view, const PirLowerConfig& config,
                                llvm::Module& mod,
                                const std::unordered_set<std::string>& pinned_fns,
                                std::string& err) {
    PirStacklessPass pass(view, config, mod, pinned_fns);
    return pass.run(err);
}

} // namespace keel::pir
