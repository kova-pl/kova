#include "llvm_stackless.hpp"

#include <llvm/ADT/DenseMap.h>
#include <llvm/ADT/DenseSet.h>
#include <llvm/ADT/SmallPtrSet.h>
#include <llvm/ADT/SmallVector.h>
#include <llvm/IR/Attributes.h>
#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/DebugInfo.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/InstIterator.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/IntrinsicInst.h>
#include <llvm/IR/Intrinsics.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/Transforms/Utils/Cloning.h>

#include <functional>
#include <map>
#include <set>
#include <string>
#include <utility>
#include <vector>

namespace keel::codegen {
namespace {

using namespace llvm;

constexpr const char* kSpawnNative = "keel_vthread_spawn_native";
constexpr const char* kSpawnStackless = "keel_vthread_spawn_stackless";

// Keel ABI declarations occasionally reach the backend through a bitcast
// (e.g. `free`), which `getCalledFunction` reports as an indirect callee.
Function* direct_callee(const CallBase* call) {
    if (Function* callee = call->getCalledFunction()) return callee;
    if (!call->getCalledOperand()) return nullptr;
    return dyn_cast<Function>(call->getCalledOperand()->stripPointerCasts());
}

bool is_primitive_name(StringRef name) {
    return name == "keel_coro_yield" || name == "keel_io_reactor_sleep_ns" ||
           name == "keel_sync_chan_recv" || name == "keel_sync_chan_send" || name == kWasmRequireChunk;
}

bool is_unsupported_callee(const Function& callee) {
    const StringRef name = callee.getName();
    if (callee.getParent()->getTargetTriple().isWasm() &&
        (name.starts_with("keel_cleanup_") || name.starts_with("keel_evidence_mem_") ||
         name == "keel_mem_push" || name == "keel_mem_pop")) return false;
    static constexpr StringLiteral prefixes[] = {
        "keel_rt_trap_try_call",
        "keel_rt_isolate_call",
        "keel_cleanup_",
        "keel_evidence_",
        "keel_sync_mutex_lock",
        "keel_sync_sem_acquire",
        "keel_sync_completion_wait",
        "keel_vthread_chan_recv",
        "keel_vthread_chan_send",
        "keel_vthread_scope_",
        "keel_vthread_select",
        "keel_mpmc_chan_send_wait",
        "keel_mpmc_chan_recv_wait",
        "keel_mpmc_chan_wait_op_",
        "keel_reactor_",
        "keel_comutex_",
        "keel_semaphore_",
        "keel_completion_",
        "keel_once_",
        "keel_singleflight_",
        "keel_ffi_offload_blocking",
        "keel_coro_park_with_waker",
        "keel_select_",
        "keel_abi_select_",
        "keel_mem_push",
        "keel_mem_pop",
        "keel_ctx_push",
        "keel_ctx_pop",
        "keel_err_mgr_push",
        "keel_err_mgr_pop",
        "keel_arena_push",
        "keel_arena_pop",
        "keel_tcp_",
        "keel_net_",
        "keel_http_",
        "keel_vthread_join",
        "keel_vthread_destroy",
        "keel_ws_sched_",
        "keel_local_sched_",
        "keel_os_sched_",
        "keel_io_offload_",
        "setjmp",
        "longjmp",
        "_setjmp",
        "sigsetjmp",
    };
    for (StringLiteral prefix : prefixes) {
        if (name.starts_with(prefix)) return true;
    }
    return false;
}

bool is_allowed_external(StringRef name) {
    if (name.starts_with("llvm.") || is_primitive_name(name)) return true;

    static constexpr StringLiteral runtime_prefixes[] = {
        "keel_async_",
        "keel_sl_",
        "keel_alloc_",
        "keel_rt_alloc",
        "keel_rt_free",
        "keel_mem_scoped_alloc",
        "keel_chunk_mgr_",
        "keel_str_",
        "keel_string_",
        "keel_bytes_",
        "keel_buf_",
        "keel_collection_",
        "keel_typed_buf_",
        "keel_array_",
        "keel_vec_",
        "keel_math_",
        "keel_atomic_",
        "keel_print",
        "keel_fmt_",
        "keel_panic",
        "keel_trap",
        "keel_vthread_slot_",
        "keel_vthread_chan_try_",
    };
    for (StringLiteral prefix : runtime_prefixes) {
        if (name.starts_with(prefix)) return true;
    }

    static constexpr StringLiteral exact[] = {
        "abort",   "calloc",  "free",    "malloc",  "realloc", "memchr",
        "memcmp",  "memcpy",  "memmove", "memset",  "strlen",  "strnlen",
        "strcmp",  "strncmp", "strcpy",  "strncpy", "strchr",  "strrchr",
        "strcat",  "strncat", "fabs",    "fabsf",   "floor",   "floorf",
        "ceil",    "ceilf",   "round",   "roundf",  "trunc",   "truncf",
        "sqrt",    "sqrtf",   "pow",     "powf",    "fmod",    "fmodf",
        "sin",     "sinf",    "cos",     "cosf",    "tan",     "tanf",
        "exp",     "expf",    "log",     "logf",    "log10",   "log10f",
    };
    for (StringLiteral candidate : exact) {
        if (name == candidate) return true;
    }
    return false;
}

struct Sink {
    Module& module;
    LLVMContext& ctx;
    bool compact_wasm;
    PointerType* ptr_ty;
    IntegerType* word_ty;
    IntegerType* i64_ty;
    IntegerType* i32_ty;
    IntegerType* i8_ty;
    Type* token_ty;
    StructType* header_ty;
    Function* coro_id = nullptr;
    Function* coro_size = nullptr;
    Function* coro_begin = nullptr;
    Function* coro_suspend = nullptr;
    Function* coro_end = nullptr;
    FunctionCallee frame_alloc;
    FunctionCallee frame_free;
    FunctionCallee slab_alloc;
    FunctionCallee slab_free;
    FunctionCallee frame_push;
    FunctionCallee frame_pop;
    FunctionCallee set_point;
    FunctionCallee yield_arm;
    FunctionCallee sleep_arm;
    FunctionCallee sleep_poll;
    FunctionCallee timer_release;
    FunctionCallee recv_try;
    FunctionCallee recv_arm;
    FunctionCallee send_try;
    FunctionCallee send_arm;
    FunctionCallee last_status;
    FunctionCallee coro_step;
    FunctionCallee coro_destroy;
    FunctionCallee spawn_stackless;
    unsigned name_sequence = 0;
    DenseMap<Function*, GlobalVariable*> name_globals;

    explicit Sink(Module& mod, bool compact = false)
        : module(mod),
          ctx(mod.getContext()),
          compact_wasm(compact),
          ptr_ty(PointerType::get(mod.getContext(), 0)),
          word_ty(mod.getDataLayout().getIntPtrType(mod.getContext())),
          i64_ty(Type::getInt64Ty(mod.getContext())),
          i32_ty(Type::getInt32Ty(mod.getContext())),
          i8_ty(Type::getInt8Ty(mod.getContext())),
          token_ty(Type::getTokenTy(mod.getContext())),
          header_ty(StructType::get(mod.getContext(), {ptr_ty, ptr_ty, i32_ty, i32_ty})) {
        coro_id = Intrinsic::getOrInsertDeclaration(&module, Intrinsic::coro_id);
        coro_size = Intrinsic::getOrInsertDeclaration(&module, Intrinsic::coro_size, {word_ty});
        coro_begin = Intrinsic::getOrInsertDeclaration(&module, Intrinsic::coro_begin);
        coro_suspend = Intrinsic::getOrInsertDeclaration(&module, Intrinsic::coro_suspend);
        coro_end = Intrinsic::getOrInsertDeclaration(&module, Intrinsic::coro_end);
        frame_alloc = module.getOrInsertFunction("keel_async_frame_alloc", ptr_ty, word_ty);
        frame_free = module.getOrInsertFunction("keel_async_frame_free", Type::getVoidTy(ctx),
                                                ptr_ty, word_ty);
        slab_alloc = module.getOrInsertFunction("keel_async_slab_alloc", ptr_ty, ptr_ty, word_ty);
        slab_free = module.getOrInsertFunction("keel_async_slab_free", Type::getVoidTy(ctx),
                                               ptr_ty, ptr_ty, word_ty);
        frame_push = module.getOrInsertFunction("keel_async_frame_push", Type::getVoidTy(ctx),
                                                ptr_ty, ptr_ty, i32_ty);
        frame_pop = module.getOrInsertFunction("keel_async_frame_pop", Type::getVoidTy(ctx), ptr_ty);
        set_point = module.getOrInsertFunction("keel_async_frame_set_point", Type::getVoidTy(ctx),
                                               ptr_ty, i32_ty);
        yield_arm = module.getOrInsertFunction("keel_sl_yield_arm", i32_ty);
        sleep_arm = module.getOrInsertFunction("keel_sl_reactor_sleep_arm", i32_ty,
                                              i64_ty, i64_ty, i64_ty, ptr_ty);
        sleep_poll = module.getOrInsertFunction("keel_sl_reactor_sleep_poll", i32_ty, ptr_ty);
        timer_release = module.getOrInsertFunction("keel_reactor_timer_release", Type::getVoidTy(ctx),
                                                   ptr_ty);
        recv_try = module.getOrInsertFunction("keel_sl_chan_recv_try", i32_ty, i64_ty, i64_ty);
        recv_arm = module.getOrInsertFunction("keel_sl_chan_recv_arm", i32_ty, i64_ty, i64_ty);
        send_try = module.getOrInsertFunction("keel_sl_chan_send_try", i32_ty, i64_ty, i64_ty);
        send_arm = module.getOrInsertFunction("keel_sl_chan_send_arm", i32_ty, i64_ty, i64_ty);
        last_status = module.getOrInsertFunction("keel_sl_last_status", i64_ty);
        coro_step = module.getOrInsertFunction("keel_sl_coro_step", i32_ty, ptr_ty);
        coro_destroy = module.getOrInsertFunction("keel_sl_coro_destroy", Type::getVoidTy(ctx), ptr_ty);
        spawn_stackless = module.getOrInsertFunction(kSpawnStackless, i64_ty, i64_ty, ptr_ty, ptr_ty);
    }

    GlobalVariable* function_name(StringRef name) {
        const std::string key = name.str();
        for (auto& [fn, global] : name_globals) {
            (void)fn;
            if (global->getName().starts_with("__keel_sl_name_")) {
                auto* data = dyn_cast<ConstantDataArray>(global->getInitializer());
                if (data && data->isString() && data->getAsCString() == key) return global;
            }
        }
        const std::string global_name = "__keel_sl_name_" + std::to_string(name_sequence++);
        auto* data = ConstantDataArray::getString(ctx, name, true);
        auto* global = new GlobalVariable(module, data->getType(), true,
                                          GlobalValue::PrivateLinkage, data, global_name);
        global->setUnnamedAddr(GlobalValue::UnnamedAddr::Global);
        global->setDSOLocal(true);
        global->setVisibility(GlobalValue::DefaultVisibility);
        return global;
    }
};

struct Analysis {
    DenseSet<Function*> may_suspend;
    DenseSet<Function*> requires_poll;
    DenseMap<Function*, SmallVector<Function*, 16>> direct_callees;
};

void analyze_module(Module& module, Analysis& analysis) {
    for (Function& fn : module) {
        if (fn.hasFnAttribute(kMaySuspend)) {
            analysis.may_suspend.insert(&fn);
            analysis.requires_poll.insert(&fn);
        }
        if (fn.isDeclaration()) continue;
        for (Instruction& inst : instructions(fn)) {
            auto* call = dyn_cast<CallBase>(&inst);
            if (!call) continue;
            Function* callee = direct_callee(call);
            if (callee) analysis.direct_callees[&fn].push_back(callee);
        }
    }

    bool changed = true;
    while (changed) {
        changed = false;
        for (Function& fn : module) {
            if (fn.isDeclaration()) continue;
            for (Function* callee : analysis.direct_callees.lookup(&fn)) {
                if (is_primitive_name(callee->getName()) || analysis.may_suspend.contains(callee))
                    changed |= analysis.may_suspend.insert(&fn).second;
                if (analysis.requires_poll.contains(callee))
                    changed |= analysis.requires_poll.insert(&fn).second;
            }
        }
    }
}

bool collect_root_subgraph(Function* root, const Analysis& analysis,
                           SmallPtrSetImpl<Function*>& reachable, std::string& reason) {
    if (!root || root->isDeclaration()) {
        reason = "spawn trampoline is not a defined function";
        return false;
    }
    const std::function<void(Function*)> walk = [&](Function* fn) {
        if (!reachable.insert(fn).second) return;
        for (Instruction& inst : instructions(*fn)) {
            auto* call = dyn_cast<CallBase>(&inst);
            if (!call) continue;
            Function* callee = direct_callee(call);
            if (!callee || callee->isDeclaration()) continue;
            walk(callee);
        }
    };
    walk(root);

    // Tier 4 is enabled by default at -O2/-O3, so eligibility must be sound for
    // every reachable function. An indirect call can hide either a suspension
    // point or a blocking runtime call, and an unknown C declaration has no
    // proven non-blocking contract. Either one keeps the whole spawn root on
    // the stackful fallback.
    for (Function* fn : reachable) {
        const bool suspends = fn == root || analysis.may_suspend.contains(fn);
        if (suspends && fn->isVarArg()) {
            reason = "vararg function `" + fn->getName().str() + "` cannot be lowered";
            return false;
        }
        for (Instruction& inst : instructions(*fn)) {
            auto* call = dyn_cast<CallBase>(&inst);
            if (!call) continue;
            Function* callee = direct_callee(call);
            if (!callee) {
                reason = "indirect call in `" + fn->getName().str() + "` has unknown suspension";
                return false;
            }
            if (is_unsupported_callee(*callee)) {
                reason = "blocking callee `" + callee->getName().str() + "` requires stackful fallback";
                return false;
            }
            const auto name = callee->getName();
            const bool wasm_core = fn->getParent()->getTargetTriple().isWasm() &&
                (name.starts_with("keel_arena_") || name.starts_with("keel_cleanup_") ||
                 name.starts_with("keel_evidence_mem_") || name.starts_with("keel_json_") ||
                 name.starts_with("keel_local_gc_") || name.starts_with("keel_island_") ||
                 name.starts_with("keel_cold_err_") || name.starts_with("keel_rt_audit_") ||
                 name == "keel_mem_push" || name == "keel_mem_pop" || name == "keel_mem_cell_alloc" ||
                 name == "keel_wasm_alloc_bytes" || name == "keel_wasm_free_bytes" || name == "keel_assert_eq");
            if (callee->isDeclaration() && !callee->hasFnAttribute(kMaySuspend) &&
                !callee->hasFnAttribute(kNoSuspend) && !wasm_core && !is_allowed_external(name)) {
                reason = "external callee `" + callee->getName().str() +
                         "` has no proven non-blocking contract";
                return false;
            }
        }
    }
    return true;
}

std::pair<BasicBlock*, BasicBlock*> split_around_call(CallInst* call, StringRef prefix) {
    BasicBlock* block = call->getParent();
    BasicBlock* try_block = block;
    BasicBlock* cont_block = try_block->splitBasicBlock(call, prefix.str() + ".cont");
    try_block->getTerminator()->eraseFromParent();
    return {try_block, cont_block};
}

void emit_suspend_switch(IRBuilder<>& builder, Function* coro_suspend, BasicBlock* suspend,
                         BasicBlock* destroy_target, BasicBlock* resume_target) {
    Value* suspended = builder.CreateCall(
        coro_suspend, {ConstantTokenNone::get(builder.getContext()), builder.getFalse()});
    // `-1` (the default) means this is the first time the coroutine reaches
    // this suspend point, so the ramp/resume function must return the handle
    // instead of unwinding the frame through the destroy path.
    auto* sw = builder.CreateSwitch(suspended, suspend, 2);
    sw->addCase(builder.getInt8(0), resume_target);
    sw->addCase(builder.getInt8(1), destroy_target);
}

struct CloneContext {
    Sink& sink;
    Function* original;
    Function* clone;
    Value* slab;
    Value* context_frame;
    Value* handle;
    Value* memory;
    Value* size;
    AllocaInst* header;
    Instruction* prologue;
    BasicBlock* body;
    BasicBlock* cleanup;
    BasicBlock* suspend;
    unsigned suspend_id = 0;
    bool has_out;
    Argument* out_arg;

    void mark_suspend(IRBuilder<>& builder) {
        if (header) builder.CreateCall(sink.set_point, {header, builder.getInt32(++suspend_id)});
    }
};

void rewrite_primitive(CallInst* call, CloneContext& ctx) {
    Sink& sink = ctx.sink;
    LLVMContext& ctx_llvm = sink.ctx;
    Function* callee = direct_callee(call);
    const StringRef name = callee ? callee->getName() : StringRef();
    const std::string prefix = "sl." + name.str();
    auto [try_block, cont_block] = split_around_call(call, prefix);
    IRBuilder<> builder(try_block);

    if (name == kWasmRequireChunk) {
        // Resume at the load check so evaluating the call arguments and
        // other effects before the suspension point happens only once.
        auto* retry = BasicBlock::Create(ctx_llvm, "sl.chunk.retry", ctx.clone, cont_block);
        builder.CreateBr(retry);
        builder.SetInsertPoint(retry);
        const auto request = sink.module.getOrInsertFunction("keel_wasm_request_chunk", sink.i32_ty, sink.ptr_ty);
        auto* pending = builder.CreateCall(request, {call->getArgOperand(0)});
        auto* wait = BasicBlock::Create(ctx_llvm, "sl.chunk.wait", ctx.clone);
        builder.CreateCondBr(builder.CreateIsNull(pending), cont_block, wait);
        IRBuilder<> suspend(wait);
        ctx.mark_suspend(suspend);
        emit_suspend_switch(suspend, sink.coro_suspend, ctx.suspend, ctx.cleanup, retry);
        call->eraseFromParent();
        return;
    }

    if (name == "keel_coro_yield") {
        builder.CreateCall(sink.yield_arm, {});
        ctx.mark_suspend(builder);
        emit_suspend_switch(builder, sink.coro_suspend, ctx.suspend, ctx.cleanup, cont_block);
        call->eraseFromParent();
        return;
    }

    if (name == "keel_io_reactor_sleep_ns") {
        IRBuilder<> slots(ctx.prologue->getParent(), ctx.prologue->getIterator());
        auto* timer = slots.CreateAlloca(sink.ptr_ty, nullptr, "sl.sleep.timer");
        Value* reactor = call->getArgOperand(0);
        Value* ns = call->getArgOperand(1);
        Value* cancel;
        if (call->arg_size() == 3) {
            cancel = call->getArgOperand(2);
        } else {
            // The two-argument std.io entry uses the ambient token.
            auto current_cancel = sink.module.getOrInsertFunction("keel_cancel_current", sink.ptr_ty);
            cancel = builder.CreatePtrToInt(builder.CreateCall(current_cancel), sink.i64_ty);
        }
        Value* status = builder.CreateCall(sink.sleep_arm, {reactor, ns, cancel, timer});
        auto* wait = BasicBlock::Create(ctx_llvm, prefix + ".suspend", ctx.clone);
        auto* poll = BasicBlock::Create(ctx_llvm, prefix + ".poll", ctx.clone);
        auto* cancel_wait = BasicBlock::Create(ctx_llvm, prefix + ".cancel", ctx.clone);
        builder.CreateCondBr(builder.CreateICmpEQ(status, builder.getInt32(1)), wait, cont_block);

        IRBuilder<> resume(poll);
        Value* result = resume.CreateCall(sink.sleep_poll, {timer});
        resume.CreateCondBr(resume.CreateICmpEQ(result, resume.getInt32(1)), wait, cont_block);

        IRBuilder<> destroy(cancel_wait);
        destroy.CreateCall(sink.timer_release, {destroy.CreateLoad(sink.ptr_ty, timer)});
        destroy.CreateBr(ctx.cleanup);

        IRBuilder<> suspend(wait);
        ctx.mark_suspend(suspend);
        emit_suspend_switch(suspend, sink.coro_suspend, ctx.suspend, cancel_wait, poll);

        IRBuilder<> cont(&*cont_block->getFirstInsertionPt());
        auto* final_status = cont.CreatePHI(sink.i32_ty, 2, "sl.sleep.status");
        final_status->addIncoming(status, try_block);
        final_status->addIncoming(result, poll);
        call->replaceAllUsesWith(cont.CreateZExt(final_status, sink.i64_ty));
        call->eraseFromParent();
        return;
    }

    const bool is_recv = name == "keel_sync_chan_recv";
    Value* channel = call->getArgOperand(0);
    Value* slot_or_value = call->getArgOperand(1);
    FunctionCallee try_fn = is_recv ? sink.recv_try : sink.send_try;
    FunctionCallee arm_fn = is_recv ? sink.recv_arm : sink.send_arm;

    Value* status = builder.CreateCall(try_fn, {channel, slot_or_value});
    Value* pending = builder.CreateICmpEQ(status, builder.getInt32(1));
    auto* arm_block = BasicBlock::Create(ctx_llvm, prefix + ".arm", ctx.clone);
    builder.CreateCondBr(pending, arm_block, cont_block);

    IRBuilder<> arm(arm_block);
    Value* arm_status = arm.CreateCall(arm_fn, {channel, slot_or_value});
    Value* armed_pending = arm.CreateICmpEQ(arm_status, arm.getInt32(1));
    auto* arm_suspend = BasicBlock::Create(ctx_llvm, prefix + ".suspend", ctx.clone);
    arm.CreateCondBr(armed_pending, arm_suspend, cont_block);

    IRBuilder<> arm_suspend_builder(arm_suspend);
    ctx.mark_suspend(arm_suspend_builder);
    emit_suspend_switch(arm_suspend_builder, sink.coro_suspend, ctx.suspend, ctx.cleanup,
                        cont_block);

    IRBuilder<> cont(&*cont_block->getFirstInsertionPt());
    Value* final_status = cont.CreateCall(sink.last_status, {});
    call->replaceAllUsesWith(final_status);
    call->eraseFromParent();
}

void rewrite_nested_call(CallInst* call, Function* original_callee, Function* child,
                         bool child_has_slab, CloneContext& ctx) {
    Sink& sink = ctx.sink;
    LLVMContext& ctx_llvm = sink.ctx;
    const std::string prefix = "sl.await." + original_callee->getName().str();
    auto [try_block, cont_block] = split_around_call(call, prefix);

    Type* return_type = original_callee->getReturnType();
    AllocaInst* return_slot = nullptr;
    // These slots must live in the coroutine frame: allocas anywhere but the
    // prologue (before coro.begin) become dynamic stack allocas that would not
    // survive a suspension.
    IRBuilder<> slot_builder(ctx.prologue->getParent(), ctx.prologue->getIterator());
    if (!return_type->isVoidTy()) return_slot = slot_builder.CreateAlloca(return_type, nullptr, "sl.ret");
    AllocaInst* child_slot = slot_builder.CreateAlloca(sink.ptr_ty, nullptr, "sl.child");

    IRBuilder<> builder(try_block);
    SmallVector<Value*, 8> args;
    if (child_has_slab) args.append({ctx.slab, ctx.context_frame});
    args.append(call->arg_begin(), call->arg_end());
    if (return_slot) args.push_back(return_slot);
    Value* child_handle = builder.CreateCall(child, args);
    builder.CreateStore(child_handle, child_slot);
    auto* step_block = BasicBlock::Create(ctx_llvm, prefix + ".step", ctx.clone);
    auto* arm_block = BasicBlock::Create(ctx_llvm, prefix + ".arm", ctx.clone);
    builder.CreateBr(step_block);

    IRBuilder<> step(step_block);
    Value* current = step.CreateLoad(sink.ptr_ty, child_slot, "sl.child.cur");
    Value* running = step.CreateCall(sink.coro_step, {current});
    Value* not_done = step.CreateICmpNE(running, step.getInt32(0));
    step.CreateCondBr(not_done, arm_block, cont_block);

    auto* child_cleanup = BasicBlock::Create(ctx_llvm, prefix + ".cleanup", ctx.clone);
    IRBuilder<> child_cleanup_builder(child_cleanup);
    Value* unborn = child_cleanup_builder.CreateLoad(sink.ptr_ty, child_slot, "sl.child.abort");
    child_cleanup_builder.CreateCall(sink.coro_destroy, {unborn});
    child_cleanup_builder.CreateBr(ctx.cleanup);

    IRBuilder<> arm(arm_block);
    ctx.mark_suspend(arm);
    // Resume re-checks the child; the child itself is created exactly once.
    emit_suspend_switch(arm, sink.coro_suspend, ctx.suspend, child_cleanup, step_block);

    IRBuilder<> cont(&*cont_block->getFirstInsertionPt());
    Value* finished = cont.CreateLoad(sink.ptr_ty, child_slot, "sl.child.done");
    cont.CreateCall(sink.coro_destroy, {finished});
    if (return_slot) {
        Value* result = cont.CreateLoad(return_type, return_slot, "sl.result");
        call->replaceAllUsesWith(result);
    }
    call->eraseFromParent();
}

CloneContext create_clone(Function* original, Sink& sink, bool explicit_slab) {
    LLVMContext& ctx = sink.ctx;
    SmallVector<Type*, 8> params;
    if (explicit_slab) params.append({sink.ptr_ty, sink.ptr_ty});
    params.append(original->getFunctionType()->params().begin(), original->getFunctionType()->params().end());
    const bool has_out = !original->getReturnType()->isVoidTy();
    if (has_out) params.push_back(sink.ptr_ty);
    FunctionType* type = FunctionType::get(sink.ptr_ty, params, false);
    Function* clone = Function::Create(type, GlobalValue::InternalLinkage,
                                       original->getName() + ".sl", &sink.module);
    clone->copyAttributesFrom(original);
    clone->setCallingConv(original->getCallingConv());

    ValueToValueMapTy vmap;
    for (unsigned i = 0; i < original->arg_size(); ++i)
        vmap[original->getArg(i)] = clone->getArg(i + (explicit_slab ? 2 : 0));
    SmallVector<ReturnInst*, 8> returns;
    CloneFunctionInto(clone, original, vmap, CloneFunctionChangeType::LocalChangesOnly, returns);
    // CloneFunctionInto re-applies the source attributes, linkage and
    // visibility. Re-assert everything that makes this a presplit coroutine
    // and a local Mach-O/COFF symbol.
    clone->setLinkage(GlobalValue::InternalLinkage);
    clone->setDSOLocal(true);
    clone->setVisibility(GlobalValue::DefaultVisibility);
    clone->removeFnAttr(Attribute::OptimizeNone);
    clone->removeFnAttr(Attribute::NoInline);
    if (explicit_slab) {
        const auto attributes = original->getAttributes();
        SmallVector<AttributeSet, 8> params(clone->arg_size());
        for (unsigned i = 0; i < original->arg_size(); ++i) params[i + 2] = attributes.getParamAttrs(i);
        clone->setAttributes(AttributeList::get(ctx, attributes.getFnAttrs(), {}, params));
    }
    clone->removeFnAttr(kMaySuspend);
    clone->addFnAttr(Attribute::PresplitCoroutine);
    stripDebugInfo(*clone);

    BasicBlock* entry = &clone->getEntryBlock();
    BasicBlock* body = entry->splitBasicBlock(entry->begin(), clone->getName() + ".body");
    entry->getTerminator()->eraseFromParent();
    BasicBlock* cleanup = BasicBlock::Create(ctx, clone->getName() + ".cleanup", clone);
    BasicBlock* suspend = BasicBlock::Create(ctx, clone->getName() + ".suspend", clone);
    // LLVM requires exactly one final suspend per coroutine, so every return
    // funnels through this block.
    BasicBlock* final_suspend = BasicBlock::Create(ctx, clone->getName() + ".final", clone);

    // Keel lowers locals to entry-block allocas. They must be placed before
    // coro.begin so CoroSplit materializes them in the coroutine frame.
    SmallVector<AllocaInst*, 16> hoisted;
    for (Instruction& inst : *body) {
        if (auto* alloca = dyn_cast<AllocaInst>(&inst)) hoisted.push_back(alloca);
        else if (!isa<PHINode>(inst)) break;
    }
    for (auto it = hoisted.rbegin(); it != hoisted.rend(); ++it) (*it)->moveBefore(*entry, entry->begin());

    IRBuilder<> builder(entry);
    Value* null_ptr = ConstantPointerNull::get(sink.ptr_ty);
    AllocaInst* header = sink.compact_wasm ? nullptr : builder.CreateAlloca(sink.header_ty, nullptr, "sl.hdr");
    Value* id = builder.CreateCall(sink.coro_id, {builder.getInt32(0), null_ptr, null_ptr, null_ptr});
    Value* size = builder.CreateCall(sink.coro_size, {});
    Value* slab = explicit_slab ? static_cast<Value*>(clone->getArg(0)) : null_ptr;
    Value* context_frame = explicit_slab ? static_cast<Value*>(clone->getArg(1)) : null_ptr;
    Value* memory = nullptr;
    if (explicit_slab && !sink.compact_wasm) {
        auto* implicit = BasicBlock::Create(ctx, "sl.alloc.current", clone);
        auto* supplied = BasicBlock::Create(ctx, "sl.alloc.slab", clone);
        auto* merge = BasicBlock::Create(ctx, "sl.alloc.done", clone);
        builder.CreateCondBr(builder.CreateIsNull(slab), implicit, supplied);
        IRBuilder<> implicit_builder(implicit), supplied_builder(supplied);
        auto* a = implicit_builder.CreateCall(sink.frame_alloc, {size});
        implicit_builder.CreateBr(merge);
        auto* b = supplied_builder.CreateCall(sink.slab_alloc, {slab, size});
        supplied_builder.CreateBr(merge);
        builder.SetInsertPoint(merge);
        auto* selected = builder.CreatePHI(sink.ptr_ty, 2);
        selected->addIncoming(a, implicit);
        selected->addIncoming(b, supplied);
        memory = selected;
    } else {
        memory = builder.CreateCall(sink.frame_alloc, {size});
    }
    Value* handle = builder.CreateCall(sink.coro_begin, {id, memory});
    if (header) {
        auto* name_global = sink.function_name(original->getName());
        builder.CreateCall(sink.frame_push,
                           {header, name_global, builder.CreateZExtOrTrunc(size, sink.i32_ty)});
    }
    Value* initial = builder.CreateCall(
        sink.coro_suspend, {ConstantTokenNone::get(ctx), builder.getFalse()});
    // The ramp function branches on `-1` for the initial suspend; that path
    // must return the handle to the scheduler without freeing the frame.
    auto* initial_switch = builder.CreateSwitch(initial, suspend, 2);
    initial_switch->addCase(builder.getInt8(0), body);
    initial_switch->addCase(builder.getInt8(1), cleanup);

    IRBuilder<> cleanup_builder(cleanup);
    if (header) cleanup_builder.CreateCall(sink.frame_pop, {header});
    if (explicit_slab && !sink.compact_wasm) {
        auto* implicit = BasicBlock::Create(ctx, "sl.free.current", clone);
        auto* supplied = BasicBlock::Create(ctx, "sl.free.slab", clone);
        cleanup_builder.CreateCondBr(cleanup_builder.CreateIsNull(slab), implicit, supplied);
        cleanup_builder.SetInsertPoint(implicit);
        cleanup_builder.CreateCall(sink.frame_free, {memory, size});
        cleanup_builder.CreateBr(suspend);
        cleanup_builder.SetInsertPoint(supplied);
        cleanup_builder.CreateCall(sink.slab_free, {slab, memory, size});
        cleanup_builder.CreateBr(suspend);
    } else {
        cleanup_builder.CreateCall(sink.frame_free, {memory, size});
        cleanup_builder.CreateBr(suspend);
    }

    IRBuilder<> suspend_builder(suspend);
    suspend_builder.CreateCall(sink.coro_end,
                               {handle, suspend_builder.getFalse(), ConstantTokenNone::get(ctx)});
    suspend_builder.CreateRet(handle);

    Argument* out_arg = has_out ? clone->getArg(clone->arg_size() - 1) : nullptr;
    for (ReturnInst* ret : returns) {
        IRBuilder<> ret_builder(ret);
        if (out_arg && ret->getReturnValue()) ret_builder.CreateStore(ret->getReturnValue(), out_arg);
        ret_builder.CreateBr(final_suspend);
        ret->eraseFromParent();
    }
    BasicBlock* final_unreachable = BasicBlock::Create(ctx, clone->getName() + ".final.dead", clone);
    IRBuilder<> final_builder(final_suspend);
    Value* final_state = final_builder.CreateCall(
        sink.coro_suspend, {ConstantTokenNone::get(ctx), final_builder.getTrue()});
    // A normal resume reaches the final suspend and must return to the
    // scheduler with the frame still allocated. Only destroy (1) is allowed to
    // run cleanup; resuming a completed coroutine (0) is undefined.
    auto* final_switch = final_builder.CreateSwitch(final_state, suspend, 2);
    final_switch->addCase(final_builder.getInt8(1), cleanup);
    final_switch->addCase(final_builder.getInt8(0), final_unreachable);

    IRBuilder<> dead_builder(final_unreachable);
    dead_builder.CreateUnreachable();

    auto* prologue = cast<Instruction>(id);
    return CloneContext{sink, original, clone, slab, context_frame, handle, memory, size, header, prologue, body,
                        cleanup, suspend, 0, has_out, out_arg};
}

StructType* poll_slot_type(Function& original, Sink& sink) {
    SmallVector<Type*, 2> fields{sink.ptr_ty};
    if (!original.getReturnType()->isVoidTy()) fields.push_back(original.getReturnType());
    return StructType::get(sink.ctx, fields);
}

Function* declare_poll(Function& original, Sink& sink, std::string& error_out) {
    SmallVector<Type*, 8> params{sink.ptr_ty, sink.ptr_ty};
    params.append(original.getFunctionType()->params().begin(), original.getFunctionType()->params().end());
    params.push_back(sink.ptr_ty);
    auto* signature = FunctionType::get(sink.i32_ty, params, false);
    const auto name = "keel_sl_fn_" + original.getFnAttribute(kMaySuspend).getValueAsString().str();
    if (sink.module.getNamedValue(name)) {
        error_out = "duplicate stackless poll symbol " + name;
        return nullptr;
    }
    auto* poll = Function::Create(signature, GlobalValue::ExternalLinkage, name, &sink.module);
    poll->addFnAttr(Attribute::NoUnwind);
    return poll;
}

void define_poll(Function& poll, CloneContext& lowered) {
    auto& sink = lowered.sink;
    auto* slot_type = poll_slot_type(*lowered.original, sink);
    auto* slot = poll.getArg(poll.arg_size() - 1);
    auto* start = BasicBlock::Create(sink.ctx, "entry", &poll);
    auto* unfinished = BasicBlock::Create(sink.ctx, "unfinished", &poll);
    auto* completed = BasicBlock::Create(sink.ctx, "completed", &poll);
    auto* create = BasicBlock::Create(sink.ctx, "start", &poll);
    auto* step = BasicBlock::Create(sink.ctx, "step", &poll);
    auto* ready = BasicBlock::Create(sink.ctx, "ready", &poll);
    auto* pending = BasicBlock::Create(sink.ctx, "pending", &poll);
    IRBuilder<> builder(start);
    auto* state = builder.CreateStructGEP(slot_type, slot, 0);
    auto* existing = builder.CreateLoad(sink.ptr_ty, state);
    auto* sentinel = ConstantExpr::getIntToPtr(ConstantInt::get(sink.word_ty, 1), sink.ptr_ty);
    builder.CreateCondBr(builder.CreateICmpEQ(existing, sentinel), completed, unfinished);

    builder.SetInsertPoint(unfinished);
    builder.CreateCondBr(builder.CreateIsNull(existing), create, step);

    // A completed slot still holds its original result.
    builder.SetInsertPoint(completed);
    builder.CreateRet(builder.getInt32(0));

    builder.SetInsertPoint(create);
    SmallVector<Value*, 8> args;
    for (auto& arg : poll.args()) {
        if (&arg != slot) args.push_back(&arg);
    }
    if (lowered.has_out) args.push_back(builder.CreateStructGEP(slot_type, slot, 1));
    auto* fresh = builder.CreateCall(lowered.clone, args);
    builder.CreateStore(fresh, state);
    builder.CreateBr(step);

    builder.SetInsertPoint(step);
    auto* handle = builder.CreatePHI(sink.ptr_ty, 2);
    handle->addIncoming(existing, unfinished);
    handle->addIncoming(fresh, create);
    auto* status = builder.CreateCall(sink.coro_step, {handle});
    builder.CreateCondBr(builder.CreateIsNull(status), ready, pending);

    builder.SetInsertPoint(ready);
    builder.CreateCall(sink.coro_destroy, {handle});
    builder.CreateStore(sentinel, state);
    builder.CreateRet(builder.getInt32(0));
    builder.SetInsertPoint(pending);
    builder.CreateRet(builder.getInt32(1));
}

void emit_wasm_poll_entry(Function& original, Function& poll, Sink& sink) {
    auto* slot = poll_slot_type(original, sink);
    const auto& layout = sink.module.getDataLayout();
    const auto size = layout.getTypeAllocSize(slot).getFixedValue();
    const auto alignment = layout.getABITypeAlign(slot);
    auto* word = layout.getIntPtrType(sink.ctx);
    const auto exported = [&](StringRef name, Type* result, ArrayRef<Type*> args) {
        auto* fn = Function::Create(FunctionType::get(result, args, false),
                                    GlobalValue::ExternalLinkage, name, sink.module);
        fn->addFnAttr("wasm-export-name", name);
        return fn;
    };
    const auto constant_export = [&](StringRef name, uint64_t value) {
        auto* fn = exported(name, sink.i32_ty, {});
        IRBuilder<> builder(BasicBlock::Create(sink.ctx, "entry", fn));
        builder.CreateRet(builder.getInt32(value));
    };

    auto* alloc = exported("keel_wasm_slot_alloc", sink.ptr_ty, {});
    IRBuilder<> builder(BasicBlock::Create(sink.ctx, "entry", alloc));
    auto allocator = sink.module.getOrInsertFunction("keel_wasm_aligned_alloc", sink.ptr_ty, word, word);
    auto* address = builder.CreateCall(allocator, {ConstantInt::get(word, alignment.value()),
                                                   ConstantInt::get(word, size)});
    auto* zero = BasicBlock::Create(sink.ctx, "zero", alloc);
    auto* done = BasicBlock::Create(sink.ctx, "done", alloc);
    builder.CreateCondBr(builder.CreateIsNull(address), done, zero);
    builder.SetInsertPoint(zero);
    builder.CreateMemSet(address, builder.getInt8(0), size, alignment);
    builder.CreateBr(done);
    builder.SetInsertPoint(done);
    builder.CreateRet(address);

    auto* result = original.getReturnType();
    const bool has_result = !result->isVoidTy();
    uint32_t kind = 0; // Other values are exposed as a copy of their ABI bytes.
    if (result->isIntegerTy()) kind = result->getIntegerBitWidth();
    else if (result->isFloatTy()) kind = 132;
    else if (result->isDoubleTy()) kind = 164;
    constant_export("keel_wasm_result_kind", kind);
    constant_export("keel_wasm_result_offset", has_result ? layout.getStructLayout(slot)->getElementOffset(1) : 0);
    constant_export("keel_wasm_result_size", has_result ? layout.getTypeAllocSize(result).getFixedValue() : 0);

    auto* void_type = Type::getVoidTy(sink.ctx);
    auto* start = exported("keel_wasm_start", void_type, {sink.ptr_ty});
    builder.SetInsertPoint(BasicBlock::Create(sink.ctx, "entry", start));
    const auto run = sink.module.getOrInsertFunction("keel_wasm_run", void_type, sink.ptr_ty, sink.ptr_ty);
    builder.CreateCall(run, {&poll, start->getArg(0)});
    builder.CreateRetVoid();
}

void rewrite_poll_call(CallInst* call, Function& original, Function* poll, CloneContext& ctx) {
    auto& sink = ctx.sink;
    const auto prefix = "sl.poll." + original.getName().str();
    auto [start, cont] = split_around_call(call, prefix);
    auto* layout = poll_slot_type(original, sink);
    IRBuilder<> allocas(ctx.prologue->getParent(), ctx.prologue->getIterator());
    auto* slot = allocas.CreateAlloca(layout, nullptr, "sl.call");
    auto* step = BasicBlock::Create(sink.ctx, prefix + ".step", ctx.clone);
    auto* pending = BasicBlock::Create(sink.ctx, prefix + ".pending", ctx.clone);
    auto* cancel = BasicBlock::Create(sink.ctx, prefix + ".cancel", ctx.clone);
    IRBuilder<> builder(start);
    auto* state = builder.CreateStructGEP(layout, slot, 0);
    builder.CreateStore(ConstantPointerNull::get(sink.ptr_ty), state);
    builder.CreateBr(step);

    builder.SetInsertPoint(step);
    SmallVector<Value*, 8> args{ctx.slab, ctx.context_frame};
    args.append(call->arg_begin(), call->arg_end());
    args.push_back(slot);
    auto* status = builder.CreateCall(poll, args);
    builder.CreateCondBr(builder.CreateIsNull(status), cont, pending);

    builder.SetInsertPoint(cancel);
    builder.CreateCall(sink.coro_destroy, {builder.CreateLoad(sink.ptr_ty, state)});
    builder.CreateBr(ctx.cleanup);

    builder.SetInsertPoint(pending);
    ctx.mark_suspend(builder);
    emit_suspend_switch(builder, sink.coro_suspend, ctx.suspend, cancel, step);

    if (!call->getType()->isVoidTy()) {
        builder.SetInsertPoint(call);
        auto* result = builder.CreateLoad(call->getType(), builder.CreateStructGEP(layout, slot, 1));
        call->replaceAllUsesWith(result);
    }
    call->eraseFromParent();
}

void rewrite_spawn_calls(Module& module, const DenseMap<Function*, Function*>& clones, Sink& sink) {
    SmallVector<CallInst*, 16> spawns;
    for (Function& fn : module) {
        if (fn.isDeclaration()) continue;
        for (Instruction& inst : instructions(fn)) {
            auto* call = dyn_cast<CallInst>(&inst);
            if (!call) continue;
            Function* callee = direct_callee(call);
            if (!callee || callee->getName() != kSpawnNative) continue;
            spawns.push_back(call);
        }
    }
    for (CallInst* call : spawns) {
        if (call->arg_size() != 3) continue;
        Value* trampoline = call->getArgOperand(1)->stripPointerCasts();
        auto* function = dyn_cast<Function>(trampoline);
        if (!function) continue;
        auto replacement = clones.find(function);
        if (replacement == clones.end()) continue;
        IRBuilder<> builder(call);
        auto* entry = replacement->second;
        // A spawn trampoline always retains the legacy one-argument ramp.
        if (entry->arg_size() != 1) continue;
        Value* rewritten = builder.CreateCall(
            sink.spawn_stackless,
            {call->getArgOperand(0), entry, call->getArgOperand(2)});
        call->replaceAllUsesWith(rewritten);
        call->eraseFromParent();
    }
}

}  // namespace

std::unordered_set<std::string> infer_stackless_functions(llvm::Module& module) {
    Analysis analysis;
    analyze_module(module, analysis);
    std::unordered_set<std::string> names;
    for (const auto* fn : analysis.may_suspend) names.insert(fn->getName().str());
    return names;
}

bool run_stackless_coro_lowering(llvm::Module& module, bool legacy_spawn, std::string& error_out,
                                  bool wasm_entry, bool compact_wasm, bool collect_frames) {
    Analysis analysis;
    analyze_module(module, analysis);
    SmallVector<Function*, 16> annotated, spawn_roots;
    DenseSet<Function*> seen_spawn;
    for (Function& fn : module) {
        if (fn.hasFnAttribute(kMaySuspend)) annotated.push_back(&fn);
        if (fn.hasFnAttribute(kNoSuspend) && analysis.may_suspend.contains(&fn)) {
            error_out = "no_suspend function " + fn.getName().str() + " can suspend";
            return false;
        }
        if (!legacy_spawn || fn.isDeclaration()) continue;
        for (Instruction& inst : instructions(fn)) {
            auto* call = dyn_cast<CallInst>(&inst);
            if (!call) continue;
            Function* callee = direct_callee(call);
            if (!callee || callee->getName() != kSpawnNative || call->arg_size() != 3) continue;
            auto* root = dyn_cast<Function>(call->getArgOperand(1)->stripPointerCasts());
            if (root && seen_spawn.insert(root).second) spawn_roots.push_back(root);
        }
    }
    if (annotated.empty() && spawn_roots.empty()) return true;

    Sink sink(module, compact_wasm);
    DenseMap<Function*, Function*> polls, clones;
    DenseSet<Function*> explicit_slab;
    SmallVector<Function*, 32> ordered;
    const auto plan = [&](Function* root, bool required) {
        SmallPtrSet<Function*, 32> reachable;
        std::string reason;
        if (!collect_root_subgraph(root, analysis, reachable, reason)) {
            if (required) error_out = "cannot lower " + root->getName().str() + " to stackless ABI: " + reason;
            return !required;
        }
        // Use module order to keep generated symbols deterministic.
        for (Function& fn : module) {
            if (!reachable.contains(&fn) || (&fn != root && !analysis.may_suspend.contains(&fn))) continue;
            if (required) explicit_slab.insert(&fn);
            if (clones.try_emplace(&fn, nullptr).second) ordered.push_back(&fn);
        }
        return true;
    };
    for (Function* fn : annotated) {
        auto* poll = declare_poll(*fn, sink, error_out);
        if (!poll) return false;
        polls[fn] = poll;
        if (!fn->isDeclaration() && !plan(fn, true)) return false;
    }
    for (Function* root : spawn_roots) {
        if (!plan(root, false)) return false;
    }
    for (Function& fn : module) {
        if (analysis.requires_poll.contains(&fn) && !fn.isDeclaration() && !clones.contains(&fn)) {
            error_out = "stackless call in " + fn.getName().str() + " requires a may_suspend contract";
            return false;
        }
    }
    if (ordered.empty()) return true;

    std::vector<CloneContext> contexts;
    contexts.reserve(ordered.size());
    for (Function* original : ordered) {
        CloneContext context = create_clone(original, sink, explicit_slab.contains(original));
        if (collect_frames) context.clone->addFnAttr(kCoroFrameOrigin, original->getName());
        clones[original] = context.clone;
        contexts.push_back(context);
    }

    for (CloneContext& context : contexts) {
        SmallVector<CallInst*, 32> calls;
        for (Instruction& inst : instructions(*context.clone)) {
            if (auto* call = dyn_cast<CallInst>(&inst)) calls.push_back(call);
        }
        for (CallInst* call : calls) {
            Function* callee = direct_callee(call);
            if (!callee) continue;
            if (const auto poll = polls.find(callee); poll != polls.end()) {
                rewrite_poll_call(call, *callee, poll->second, context);
            } else if (is_primitive_name(callee->getName())) {
                rewrite_primitive(call, context);
            } else if (const auto child = clones.find(callee); child != clones.end()) {
                rewrite_nested_call(call, callee, child->second, explicit_slab.contains(callee), context);
            }
        }
        if (const auto poll = polls.find(context.original); poll != polls.end()) {
            define_poll(*poll->second, context);
            if (wasm_entry && poll->second->getName() == "keel_sl_fn_main")
                emit_wasm_poll_entry(*context.original, *poll->second, sink);
        }
    }

    rewrite_spawn_calls(module, clones, sink);
    // Remove the synchronous drafts after all cross-boundary calls and legacy
    // spawns have been redirected. Reject address-taking through the old ABI.
    for (Function* fn : analysis.requires_poll) {
        if (!fn->isDeclaration()) fn->deleteBody();
    }
    for (Function* fn : analysis.requires_poll) {
        fn->removeDeadConstantUsers();
        if (!fn->use_empty()) {
            error_out = "synchronous reference to suspendable function " + fn->getName().str();
            return false;
        }
        fn->eraseFromParent();
    }

    std::string diagnostics;
    raw_string_ostream stream(diagnostics);
    if (verifyModule(module, &stream)) {
        error_out = "LLVM IR verification failed after stackless lowering:\n" + diagnostics;
        return false;
    }
    return true;
}

}  // namespace keel::codegen
