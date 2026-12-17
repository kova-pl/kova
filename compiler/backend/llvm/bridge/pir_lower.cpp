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

namespace keel::pir {

namespace {

using namespace keel::cbpir;

struct PirVal {
    llvm::Value* v = nullptr;
    uint32_t type_id = CBPIR_NONE;
    int8_t likelihood = 0; // +1 likely, -1 unlikely
};

struct PirPlace {
    llvm::Value* ptr = nullptr;
    uint32_t type_id = CBPIR_NONE;
    uint64_t align = 1;
};

struct PirLoopFrame {
    llvm::BasicBlock* cont_bb = nullptr;
    llvm::BasicBlock* break_bb = nullptr;
    size_t cleanup_depth = 0;
    llvm::Value* break_slot = nullptr;
    uint32_t break_type_id = CBPIR_NONE;
};

struct PirCleanupEntry {
    uint32_t defer_block = CBPIR_NONE;
    size_t local_depth = 0;
    enum class Kind { DeferBlock, MemPop, CtxPop, BufFree } kind = Kind::DeferBlock;
    llvm::Value* arg0 = nullptr;
    llvm::Value* arg1 = nullptr;
};

struct PirLocalSlot {
    uint32_t name_sym = CBPIR_NONE;
    uint32_t type_id = CBPIR_NONE;
    llvm::Value* ptr = nullptr;
    uint64_t align = 1;
};

llvm::AtomicOrdering to_llvm_ordering(uint16_t ord) noexcept {
    switch (ord) {
    case CBPIR_ORD_MONOTONIC: return llvm::AtomicOrdering::Monotonic;
    case CBPIR_ORD_ACQUIRE:   return llvm::AtomicOrdering::Acquire;
    case CBPIR_ORD_RELEASE:   return llvm::AtomicOrdering::Release;
    case CBPIR_ORD_ACQ_REL:   return llvm::AtomicOrdering::AcquireRelease;
    case CBPIR_ORD_SEQ_CST:   return llvm::AtomicOrdering::SequentiallyConsistent;
    default:                  return llvm::AtomicOrdering::SequentiallyConsistent;
    }
}

uint16_t unpack_atomic_ord(uint16_t flags) noexcept {
    return static_cast<uint16_t>((flags & CBPIR_IF_ATOMIC_ORD_MASK) >> CBPIR_IF_ATOMIC_ORD_SHIFT);
}

bool starts_with(std::string_view s, std::string_view prefix) noexcept {
    return s.size() >= prefix.size() && s.substr(0, prefix.size()) == prefix;
}

struct TaggedArg {
    uint32_t tag = 0;
    uint32_t payload = 0;
    uint32_t extra = CBPIR_NONE; // for XTAG_BINDING: type_id
};

class PirLowerer {
public:
    PirLowerer(const CbpirView& view, const PirLowerConfig& config,
               llvm::LLVMContext& ctx, llvm::Module& mod)
        : view_(view),
          config_(config),
          ctx_(ctx),
          mod_(mod),
          types_(view, config, ctx, mod),
          dwarf_(view, config, mod),
          builder_(ctx) {}

    bool run(std::string& err);

private:
    bool validate_tables(std::string& err);
    void init_memory_metadata();
    bool predeclare_functions(std::string& err);
    bool emit_globals(std::string& err);
    llvm::Function* emit_vtable_thunk(std::string_view vtable_name, uint32_t fn_id, std::string& err);
    bool lower_all_pods(std::string& err);
    bool emit_export_wrapper(uint32_t fn_id, std::string& err);
    bool emit_entry_wrapper(std::string& err);

    enum class CAbiFamily { SysV, Aapcs64, Win64, Wasm };
    enum class CAbiPass { Direct, Sret, CallerCopy, Byval };
    struct CAbiPiece {
        llvm::Type* llvm_ty = nullptr;
        uint64_t offset = 0;
        uint64_t size = 0;
    };
    struct CAbiLeaf {
        llvm::Type* llvm_ty = nullptr;
        uint64_t offset = 0;
        uint64_t size = 0;
        uint64_t align = 1;
    };
    struct CAbiArg {
        CAbiPass mode = CAbiPass::Direct;
        llvm::Attribute::AttrKind extend = llvm::Attribute::None;
        PirTypeLayout layout{};
        uint32_t orig_type_id = CBPIR_NONE;
        bool is_text = false;
        llvm::Type* enum_tag_ty = nullptr;
        std::vector<CAbiPiece> pieces;
    };

    CAbiFamily c_abi_family() const noexcept;
    bool collect_c_abi_leaves(uint32_t type_id, uint64_t offset,
                              std::vector<CAbiLeaf>& leaves, size_t limit, std::string& err);
    bool classify_c_abi(uint32_t type_id, bool is_ret, int& gpr_left, int& fpr_left,
                        CAbiArg& out, std::string& err);
    llvm::Type* c_abi_ret_llvm_type(const CAbiArg& arg);
    bool build_c_abi_fn_type(const CbpirFuncDecl& f, bool include_attrs,
                             llvm::FunctionType*& out_ft, CAbiArg& out_ret,
                             std::vector<CAbiArg>& out_params, std::string& err);
    void apply_c_abi_fn_attrs(llvm::Function* fn, const CAbiArg& ret_abi,
                              const std::vector<CAbiArg>& param_abis);
    struct FnCtx;
    bool emit_string_address(FnCtx& fctx, const PirVal& str_val, llvm::Value*& out_ptr, std::string& err);
    bool emit_string_view(FnCtx& fctx, const PirVal& str_val, llvm::Value*& out_ptr, std::string& err);
    bool emit_from_cstr(FnCtx& fctx, llvm::Value* cstr_ptr, uint32_t str_tid, PirVal& out, std::string& err);
    bool emit_text_ffi(FnCtx& fctx, std::string_view name, const CbpirInst& ins, PirVal& out, std::string& err);
    bool emit_math_intrinsic(FnCtx& fctx, std::string_view name, const CbpirFuncDecl& cf,
                             const CbpirInst& ins, PirVal& out, std::string& err);
    bool emit_foreign_call(FnCtx& fctx, uint32_t callee_id, const CbpirInst& ins,
                           bool musttail, PirVal& out, std::string& err);

    llvm::Function* get_runtime_fn(llvm::StringRef name, llvm::Type* ret_ty,
                                   llvm::ArrayRef<llvm::Type*> param_tys,
                                   bool is_vararg = false);
    llvm::CallInst* create_coerced_call(llvm::Function* fn, llvm::ArrayRef<llvm::Value*> args);
    llvm::GlobalVariable* get_c_string_global(std::string_view bytes);
    llvm::Constant* make_keel_text_constant(std::string_view raw_bytes);
    llvm::Value* make_zero_value(uint32_t type_id, std::string& err);
    llvm::Type* width_sym_to_type(uint32_t sym_id, uint32_t fallback_type_id, std::string& err);
    bool parse_tagged_args(uint32_t start, uint32_t word_len, std::vector<TaggedArg>& out, std::string& err);

    void attach_stack_md(llvm::Instruction* inst, llvm::Value* ptr);
    void attach_vtable_load_md(llvm::LoadInst* load);
    void attach_nonnull_if_ref(llvm::LoadInst* load, uint32_t type_id);
    void attach_branch_weights(llvm::Instruction* br, int8_t likelihood);

    // Per-function lowering context
    struct FnCtx {
        uint32_t fn_id = CBPIR_NONE;
        const CbpirPod* pod = nullptr;
        llvm::Function* fn = nullptr;
        llvm::DISubprogram* sp = nullptr;
        uint32_t fn_file_id = 0;
        bool is_raw_ssa = false;
        bool is_dps_sret = false;
        bool is_compact_result = false;
        llvm::Value* dps_out_ptr = nullptr;
        llvm::Value* profile_start = nullptr;
        llvm::Value* cleanup_cancelled = nullptr;
        bool shield_cleanup = false;
        llvm::BasicBlock* entry_bb = nullptr;

        std::vector<llvm::Value*> ssa_vals;
        std::vector<uint32_t> ssa_types;
        std::vector<uint32_t> result_to_inst;
        std::vector<llvm::BasicBlock*> cfg_bbs;
        std::vector<llvm::Value*> param_vals;
        std::vector<uint32_t> param_types;

        struct PendingPhi {
            llvm::PHINode* phi = nullptr;
            uint32_t extra_start = 0;
            uint32_t extra_len = 0;
            uint32_t type_id = CBPIR_NONE;
        };
        std::vector<PendingPhi> pending_phis;

        std::vector<PirLocalSlot> locals;
        std::vector<PirLoopFrame> loops;
        std::vector<PirCleanupEntry> cleanups;
        std::unordered_set<llvm::Value*> stack_slots;
        unsigned tmp_counter = 0;
        uint16_t cur_opcode = 0;
        uint32_t cur_inst_local = 0;
    };

    llvm::Value* create_entry_alloca(FnCtx& fctx, llvm::Type* ty, uint64_t align,
                                     const llvm::Twine& name = "");
    PirPlace alloc_local(FnCtx& fctx, uint32_t type_id, std::string& err, const llvm::Twine& name = "");
    bool bind_local(FnCtx& fctx, uint32_t name_sym, uint32_t type_id, const PirVal& val, std::string& err);
    bool find_local(FnCtx& fctx, uint32_t name_sym, PirPlace& out);
    bool is_block_terminated() const noexcept;
    void emit_trap_if(FnCtx& fctx, llvm::Value* cond, int32_t kind, std::string_view msg);

    bool lower_pod(uint32_t fn_id, const CbpirPod& pod, std::string& err);
    bool lower_structured_block(FnCtx& fctx, uint32_t blk_local, PirVal* out_tail, std::string& err);
    bool lower_stmt_or_expr(FnCtx& fctx, uint32_t inst_local, bool as_stmt, PirVal& out, std::string& err);
    bool eval_val(FnCtx& fctx, uint32_t val_or_inst_id, PirVal& out, std::string& err);
    bool eval_place(FnCtx& fctx, uint32_t inst_local, PirPlace& out, std::string& err);
    bool coerce_val(FnCtx& fctx, const PirVal& in, uint32_t dst_type_id, PirVal& out, std::string& err);
    bool emit_cleanups_to(FnCtx& fctx, size_t base_depth, std::string& err);
    bool emit_return(FnCtx& fctx, const PirVal& val, bool run_cleanups, std::string& err);
    bool emit_cast(FnCtx& fctx, const PirVal& src, uint32_t dst_tid, PirVal& out, std::string& err);
    bool emit_binary(FnCtx& fctx, const CbpirInst& ins, const PirVal& lhs, const PirVal& rhs,
                     PirVal& out, std::string& err);
    bool emit_equal(FnCtx& fctx, const PirVal& a, const PirVal& b, PirVal& out, std::string& err);
    bool emit_intop(FnCtx& fctx, const CbpirInst& ins, const PirVal& a, const PirVal& b,
                    PirVal& out, std::string& err);
    bool emit_atomic(FnCtx& fctx, const CbpirInst& ins, PirVal& out, std::string& err);
    bool emit_call(FnCtx& fctx, const CbpirInst& ins, bool musttail, PirVal& out, std::string& err);
    bool emit_invoke(FnCtx& fctx, const CbpirInst& ins, PirVal& out, std::string& err);
    bool emit_dyn_call(FnCtx& fctx, const CbpirInst& ins, PirVal& out, std::string& err);
    bool emit_wrap(FnCtx& fctx, uint32_t wrap_kind, uint32_t res_tid, const PirVal& payload,
                   PirVal& out, std::string& err);
    bool emit_arena_alloc(FnCtx& fctx, llvm::Value* mgr_ptr, llvm::Value* size_i64,
                          uint64_t align, llvm::Value*& out_ptr);
    bool emit_string_as_cstr(FnCtx& fctx, const PirVal& str_val, llvm::Value*& out_ptr, std::string& err);
    bool emit_slice_len(FnCtx& fctx, const PirVal& val, PirVal& out, std::string& err);
    bool emit_match(FnCtx& fctx, const CbpirInst& ins, bool is_expr, PirVal& out, std::string& err);

    const CbpirView& view_;
    const PirLowerConfig& config_;
    llvm::LLVMContext& ctx_;
    llvm::Module& mod_;
    PirTypeCache types_;
    PirDwarfBuilder dwarf_;
    llvm::IRBuilder<> builder_;

    std::vector<llvm::Function*> funcs_;
    std::vector<bool> fn_is_defined_;
    std::vector<bool> fn_is_dps_sret_;
    std::vector<bool> fn_is_compact_res_;
    std::unordered_map<uint32_t, llvm::GlobalVariable*> tls_globals_;
    std::unordered_map<uint32_t, llvm::GlobalVariable*> vtable_globals_;
    std::unordered_map<std::string, uint64_t> ctx_slot_ids_;
    std::unordered_map<std::string, uint32_t> private_trait_vtable_; // trait_name -> unique vtable global idx
    std::unordered_map<uint32_t, std::vector<llvm::Function*>> vtable_thunks_;
    std::unordered_map<std::string, llvm::GlobalVariable*> cstr_literals_;
    std::unordered_set<std::string> pinned_fns_;
    bool has_coro_ = false;
    unsigned select_cursor_seq_ = 0;

    // Memory / alias metadata
    llvm::MDNode* md_empty_ = nullptr;
    llvm::MDNode* md_stack_scope_ = nullptr;
    llvm::MDNode* md_vtable_scope_ = nullptr;
    llvm::MDNode* md_tbaa_tag_ = nullptr;
};

bool PirLowerer::validate_tables(std::string& err) {
    if (view_.header->entry_fn_id != CBPIR_NONE && view_.header->entry_fn_id >= view_.func_count) {
        err = "cbpir: entry_fn_id out of bounds";
        return false;
    }
    for (size_t i = 0; i < view_.sym_count; ++i) {
        const auto& s = view_.syms[i];
        if (static_cast<size_t>(s.str_off) + static_cast<size_t>(s.str_len) > view_.strtab_len) {
            err = "cbpir: symbol string slice out of bounds";
            return false;
        }
    }
    for (size_t i = 0; i < view_.func_count; ++i) {
        const auto& f = view_.funcs[i];
        if (static_cast<size_t>(f.params_start) + static_cast<size_t>(f.params_len) > view_.field_count) {
            err = "cbpir: function params out of bounds";
            return false;
        }
        if (f.pod_index != CBPIR_NONE && f.pod_index >= view_.pod_count) {
            err = "cbpir: function pod_index out of bounds";
            return false;
        }
        if (f.tls_dtor_fn != CBPIR_NONE && f.tls_dtor_fn >= view_.func_count) {
            err = "cbpir: function tls_dtor_fn out of bounds";
            return false;
        }
    }
    for (size_t i = 0; i < view_.global_count; ++i) {
        const auto& g = view_.globals[i];
        if (static_cast<size_t>(g.extra_start) + static_cast<size_t>(g.extra_len) > view_.extra_u32_count) {
            err = "cbpir: global extra_u32 range out of bounds";
            return false;
        }
    }
    for (size_t i = 0; i < view_.pod_count; ++i) {
        const auto& p = view_.pods[i];
        if (p.fn_id >= view_.func_count) {
            err = "cbpir: pod fn_id out of bounds";
            return false;
        }
        if (static_cast<size_t>(p.blocks_start) + static_cast<size_t>(p.blocks_len) > view_.block_count) {
            err = "cbpir: pod blocks out of bounds";
            return false;
        }
        if (static_cast<size_t>(p.insts_start) + static_cast<size_t>(p.insts_len) > view_.inst_count) {
            err = "cbpir: pod insts out of bounds";
            return false;
        }
        if (p.blocks_len > 0u && p.entry_block >= p.blocks_len) {
            err = "cbpir: pod entry_block out of bounds";
            return false;
        }
    }
    for (size_t i = 0; i < view_.block_count; ++i) {
        const auto& b = view_.blocks[i];
        if (static_cast<size_t>(b.insts_start) + static_cast<size_t>(b.insts_len) > view_.extra_u32_count) {
            err = "cbpir: block inst list out of bounds";
            return false;
        }
        if (static_cast<size_t>(b.cleanups_start) + static_cast<size_t>(b.cleanups_len) > view_.extra_u32_count) {
            err = "cbpir: block cleanups list out of bounds";
            return false;
        }
    }
    for (size_t i = 0; i < view_.inst_count; ++i) {
        if (view_.insts[i].opcode >= CBPIR_OP_COUNT) {
            err = "cbpir: instruction opcode out of range";
            return false;
        }
    }
    for (uint32_t fid : config_.shard_fns) {
        if (fid == CBPIR_NONE) continue;
        if (fid >= view_.func_count) {
            err = "cbpir: shard_fn_id out of bounds";
            return false;
        }
    }
    return true;
}

void PirLowerer::init_memory_metadata() {
    md_empty_ = llvm::MDNode::get(ctx_, {});
    if (!config_.optimized) return;
    llvm::MDBuilder mdb(ctx_);
    auto* domain = mdb.createAnonymousAliasScopeDomain("Keel storage");
    auto* stack_s = mdb.createAnonymousAliasScope(domain, "entry allocas");
    auto* vtable_s = mdb.createAnonymousAliasScope(domain, "immutable vtables");
    md_stack_scope_ = llvm::MDNode::get(ctx_, {stack_s});
    md_vtable_scope_ = llvm::MDNode::get(ctx_, {vtable_s});
    auto* tbaa_root = mdb.createTBAARoot("Keel memory");
    auto* tbaa_bytes = mdb.createTBAAScalarTypeNode("byte access", tbaa_root);
    md_tbaa_tag_ = mdb.createTBAAStructTagNode(tbaa_bytes, tbaa_bytes, 0);
}

void PirLowerer::attach_stack_md(llvm::Instruction* inst, llvm::Value* ptr) {
    (void)ptr;
    if (!config_.optimized || !md_tbaa_tag_) return;
    inst->setMetadata(llvm::LLVMContext::MD_tbaa, md_tbaa_tag_);
    inst->setMetadata(llvm::LLVMContext::MD_alias_scope, md_stack_scope_);
    inst->setMetadata(llvm::LLVMContext::MD_noalias, md_vtable_scope_);
}

void PirLowerer::attach_vtable_load_md(llvm::LoadInst* load) {
    load->setMetadata(llvm::LLVMContext::MD_invariant_load, md_empty_);
    if (!config_.optimized || !md_tbaa_tag_) return;
    load->setMetadata(llvm::LLVMContext::MD_tbaa, md_tbaa_tag_);
    load->setMetadata(llvm::LLVMContext::MD_alias_scope, md_vtable_scope_);
    load->setMetadata(llvm::LLVMContext::MD_noalias, md_stack_scope_);
}

void PirLowerer::attach_nonnull_if_ref(llvm::LoadInst* load, uint32_t type_id) {
    const auto* t = types_.raw_type(type_id);
    if (t && t->kind == CBPIR_TY_REF) {
        load->setMetadata(llvm::LLVMContext::MD_nonnull, md_empty_);
    }
}

void PirLowerer::attach_branch_weights(llvm::Instruction* br, int8_t likelihood) {
    if (likelihood == 0 || !br || !llvm::isa<llvm::CondBrInst>(br)) return;
    llvm::MDBuilder mdb(ctx_);
    auto* weights = (likelihood > 0) ? mdb.createBranchWeights(2000, 1)
                                     : mdb.createBranchWeights(1, 2000);
    br->setMetadata(llvm::LLVMContext::MD_prof, weights);
}

llvm::Function* PirLowerer::get_runtime_fn(llvm::StringRef name, llvm::Type* ret_ty,
                                           llvm::ArrayRef<llvm::Type*> param_tys,
                                           bool is_vararg) {
    if (auto* existing = mod_.getFunction(name)) return existing;
    auto* ft = llvm::FunctionType::get(ret_ty, param_tys, is_vararg);
    auto* fn = llvm::Function::Create(ft, llvm::GlobalValue::ExternalLinkage, name, mod_);
    if (name == "keel_trap_with_kind" || name == "keel_trap") {
        fn->addFnAttr(llvm::Attribute::Cold);
        fn->addFnAttr(llvm::Attribute::NoReturn);
    } else if (name == "keel_obs_record_err_origin" || name == "keel_obs_record_err_propagation") {
        fn->addFnAttr(llvm::Attribute::Cold);
        fn->addFnAttr(llvm::Attribute::NoUnwind);
    } else if (name == "keel_evidence_compiler_get" || name == "keel_evidence_manager_get" ||
               name == "keel_scope_get") {
        fn->addFnAttr(llvm::Attribute::NoUnwind);
        fn->addFnAttr(llvm::Attribute::WillReturn);
        fn->setOnlyReadsMemory();
    }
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

llvm::Constant* PirLowerer::make_keel_text_constant(std::string_view raw_bytes) {
    if (raw_bytes.empty()) {
        return llvm::ConstantAggregateZero::get(types_.text_type());
    }
    auto* gv = get_c_string_global(raw_bytes);
    auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
    auto* i8_ty = llvm::Type::getInt8Ty(ctx_);
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
    auto* null_ptr = llvm::ConstantPointerNull::get(types_.ptr_type());
    auto* tag_arr = llvm::ConstantDataArray::get(
        ctx_, llvm::ArrayRef<uint8_t>{0u, 0u, 0u, 0x40u});
    auto* zero_align = llvm::ConstantAggregateZero::get(llvm::ArrayType::get(i64_ty, 0));
    auto* len_c = llvm::ConstantInt::get(i32_ty, static_cast<uint32_t>(raw_bytes.size()));
    (void)i8_ty;
    if (config_.is_wasm32) {
        auto* zero32 = llvm::ConstantInt::get(i32_ty, 0);
        return llvm::ConstantStruct::get(types_.text_type(),
            {gv, zero32, null_ptr, zero32, len_c, tag_arr, zero_align});
    }
    return llvm::ConstantStruct::get(types_.text_type(),
        {gv, null_ptr, len_c, tag_arr, zero_align});
}

llvm::Value* PirLowerer::make_zero_value(uint32_t type_id, std::string& err) {
    llvm::Type* ty = types_.get_type(type_id, err);
    if (!ty) return nullptr;
    if (ty->isVoidTy()) return nullptr;
    return llvm::Constant::getNullValue(ty);
}

llvm::Type* PirLowerer::width_sym_to_type(uint32_t sym_id, uint32_t fallback_type_id, std::string& err) {
    std::string_view w = view_.sym_str(sym_id);
    if (w == "i8" || w == "u8") return llvm::Type::getInt8Ty(ctx_);
    if (w == "i16" || w == "u16") return llvm::Type::getInt16Ty(ctx_);
    if (w == "i32" || w == "u32") return llvm::Type::getInt32Ty(ctx_);
    if (w == "i64" || w == "u64") return llvm::Type::getInt64Ty(ctx_);
    if (w == "isize" || w == "usize") return types_.word_type();
    if (w == "bool") return llvm::Type::getInt1Ty(ctx_);
    if (fallback_type_id != CBPIR_NONE) return types_.get_type(fallback_type_id, err);
    return llvm::Type::getInt64Ty(ctx_);
}

bool PirLowerer::parse_tagged_args(uint32_t start, uint32_t word_len,
                                   std::vector<TaggedArg>& out, std::string& err) {
    out.clear();
    if (static_cast<size_t>(start) + static_cast<size_t>(word_len) > view_.extra_u32_count) {
        err = "cbpir: tagged extra args out of bounds";
        return false;
    }
    uint32_t i = 0;
    while (i < word_len) {
        uint32_t tag = view_.extra_u32[start + i];
        if (tag == CBPIR_XTAG_BINDING) {
            if (i + 3u > word_len) {
                err = "cbpir: truncated XTAG_BINDING";
                return false;
            }
            out.push_back({tag, view_.extra_u32[start + i + 1u], view_.extra_u32[start + i + 2u]});
            i += 3u;
        } else {
            if (i + 2u > word_len) {
                err = "cbpir: truncated tagged arg";
                return false;
            }
            out.push_back({tag, view_.extra_u32[start + i + 1u], CBPIR_NONE});
            i += 2u;
        }
    }
    return true;
}

bool PirLowerer::predeclare_functions(std::string& err) {
    funcs_.assign(view_.func_count, nullptr);
    fn_is_defined_.assign(view_.func_count, false);
    fn_is_dps_sret_.assign(view_.func_count, false);
    fn_is_compact_res_.assign(view_.func_count, false);

    if ((view_.header->module_flags & CBPIR_MOD_HAS_CORO) != 0u) {
        has_coro_ = true;
    }

    // Track address-taken and vtable-referenced functions across the entire CBPIR blob so
    // indirect/closure calls never mismatch a hidden dps_sret or compact_result ABI.
    std::unordered_map<std::string_view, uint32_t> sym_to_fn;
    sym_to_fn.reserve(view_.func_count * 2u + 1u);
    for (uint32_t i = 0; i < view_.func_count; ++i) {
        std::string_view ln = view_.sym_str(view_.funcs[i].name_sym);
        if (!ln.empty()) sym_to_fn.emplace(ln, i);
        std::string_view lk = view_.sym_str(view_.funcs[i].link_sym);
        if (!lk.empty()) sym_to_fn.emplace(lk, i);
    }
    std::vector<bool> fn_addr_taken(view_.func_count, false);
    auto mark_addr_taken_sym = [&](uint32_t sym_id) {
        std::string_view s = view_.sym_str(sym_id);
        auto it = sym_to_fn.find(s);
        if (it != sym_to_fn.end()) fn_addr_taken[it->second] = true;
    };
    for (uint32_t ii = 0; ii < view_.inst_count; ++ii) {
        const auto& ins = view_.insts[ii];
        if (ins.opcode == CBPIR_OP_CLOSURE) {
            if (ins.op0 != CBPIR_NONE && ins.op0 < view_.func_count) fn_addr_taken[ins.op0] = true;
            else mark_addr_taken_sym(ins.op2);
        } else if (ins.opcode == CBPIR_OP_FN_ADDR || ins.opcode == CBPIR_OP_ADDRESS_OF) {
            if (ins.op0 != CBPIR_NONE && ins.op0 < view_.func_count) fn_addr_taken[ins.op0] = true;
            else mark_addr_taken_sym(ins.opcode == CBPIR_OP_FN_ADDR ? ins.op1 : ins.op0);
        } else if (ins.opcode == CBPIR_OP_SPAWN_CLOSURE) {
            uint32_t pos = 0u;
            while (pos + 1u < ins.op1 && static_cast<size_t>(ins.op0) + pos + 1u < view_.extra_u32_count) {
                uint32_t tag = view_.extra_u32[ins.op0 + pos];
                if (tag == CBPIR_XTAG_BINDING) { pos += 3u; continue; }
                if (tag == CBPIR_XTAG_SYM) mark_addr_taken_sym(view_.extra_u32[ins.op0 + pos + 1u]);
                pos += 2u;
            }
        }
    }
    for (uint32_t gi = 0; gi < view_.global_count; ++gi) {
        const auto& g = view_.globals[gi];
        if (g.kind == CBPIR_GLOBAL_VTABLE &&
            static_cast<size_t>(g.extra_start) + static_cast<size_t>(g.extra_len) <= view_.extra_u32_count) {
            for (uint32_t mi = 0; mi < g.extra_len; ++mi) {
                uint32_t mfn = view_.extra_u32[g.extra_start + mi];
                if (mfn < view_.func_count) fn_addr_taken[mfn] = true;
            }
        }
    }

    for (uint32_t i = 0; i < view_.func_count; ++i) {
        const auto& f = view_.funcs[i];
        std::string_view logical_name = view_.sym_str(f.name_sym);
        std::string_view link_name = view_.sym_str(f.link_sym);
        if (link_name.empty()) link_name = logical_name;

        if ((f.flags & CBPIR_FN_MAY_SUSPEND) != 0u) has_coro_ = true;
        if ((f.flags & CBPIR_FN_PINNED) != 0u) {
            pinned_fns_.insert(std::string(link_name));
        }

        // TLS cell accessors are lowered to thread_local globals, not LLVM functions.
        if ((f.flags & CBPIR_FN_TLS_CELL) != 0u || starts_with(logical_name, "$tls.")) {
            continue;
        }
        // Compiler-synthesized place/slice intrinsics are lowered inline at call sites.
        if ((f.flags & CBPIR_FN_EXTERN) != 0u &&
            (starts_with(logical_name, "$scoped_mut.address.") ||
             starts_with(logical_name, "$ffi.slice_ptr."))) {
            continue;
        }

        const bool is_extern = (f.flags & CBPIR_FN_EXTERN) != 0u;
        const bool is_imported = (f.flags & CBPIR_FN_IMPORTED) != 0u;
        const bool in_shard = !config_.has_shard || config_.shard_fns.count(i) > 0u;
        const bool defined = !is_extern && !is_imported && f.pod_index != CBPIR_NONE && in_shard;
        fn_is_defined_[i] = defined;

        const bool compact_res = !fn_addr_taken[i] && types_.is_compact_result_eligible(i, err);
        if (!err.empty()) return false;
        const bool dps_sret = !fn_addr_taken[i] && !compact_res && types_.is_dps_sret_eligible(i, err);
        if (!err.empty()) return false;
        fn_is_compact_res_[i] = compact_res;
        fn_is_dps_sret_[i] = dps_sret;

        llvm::FunctionType* ft = nullptr;
        CAbiArg ext_ret_abi{};
        std::vector<CAbiArg> ext_param_abis;
        if (is_extern) {
            if (!build_c_abi_fn_type(f, true, ft, ext_ret_abi, ext_param_abis, err)) return false;
        } else {
            llvm::Type* ret_ty = nullptr;
            if (dps_sret) {
                ret_ty = llvm::Type::getVoidTy(ctx_);
            } else if (compact_res) {
                ret_ty = types_.get_compact_result_type(f.ret_type, err);
            } else {
                ret_ty = types_.get_type(f.ret_type, err);
            }
            if (!ret_ty) return false;

            llvm::SmallVector<llvm::Type*, 8> param_tys;
            if (dps_sret) {
                param_tys.push_back(types_.ptr_type());
            }
            for (uint32_t pi = 0; pi < f.params_len; ++pi) {
                const auto& p = view_.fields[f.params_start + pi];
                const bool is_mut_self = (pi == 0u && (f.flags & CBPIR_FN_BORROW_MUT_SELF) != 0u);
                if (is_mut_self) {
                    param_tys.push_back(types_.ptr_type());
                } else {
                    llvm::Type* pty = types_.get_type(p.type_id, err);
                    if (!pty) return false;
                    if (pty->isVoidTy()) pty = llvm::Type::getInt8Ty(ctx_);
                    param_tys.push_back(pty);
                }
            }
            ft = llvm::FunctionType::get(ret_ty, param_tys, /*isVarArg=*/false);
        }
        llvm::GlobalValue::LinkageTypes linkage = llvm::GlobalValue::ExternalLinkage;
        llvm::GlobalValue::VisibilityTypes vis = llvm::GlobalValue::DefaultVisibility;
        if (defined) {
            if (config_.export_only()) {
                linkage = llvm::GlobalValue::InternalLinkage;
            } else if ((f.flags & CBPIR_FN_WEAK_ODR) != 0u) {
                linkage = llvm::GlobalValue::WeakODRLinkage;
                vis = llvm::GlobalValue::HiddenVisibility;
            } else if (config_.coff_exe() && logical_name != "main" && f.export_sym == CBPIR_NONE) {
                linkage = llvm::GlobalValue::InternalLinkage;
            } else if ((config_.shared() || config_.has_shard) && logical_name != "main" &&
                       f.export_sym == CBPIR_NONE) {
                vis = llvm::GlobalValue::HiddenVisibility;
            }
        }

        llvm::Function* fn = mod_.getFunction(llvm::StringRef(link_name.data(), link_name.size()));
        if (!fn) {
            fn = llvm::Function::Create(ft, linkage,
                                        llvm::StringRef(link_name.data(), link_name.size()), mod_);
            if (is_extern) {
                apply_c_abi_fn_attrs(fn, ext_ret_abi, ext_param_abis);
            }
        } else if (defined) {
            fn->setLinkage(linkage);
        }
        if (defined && config_.export_only() && !config_.is_wasm) {
            fn->setUWTableKind(llvm::UWTableKind::Default);
        }
        if (vis != llvm::GlobalValue::DefaultVisibility) {
            fn->setVisibility(vis);
        }
        if (linkage == llvm::GlobalValue::InternalLinkage ||
            vis == llvm::GlobalValue::HiddenVisibility) {
            fn->setDSOLocal(true);
        }

        // Parameter attributes (non-extern only; extern attrs applied via apply_c_abi_fn_attrs)
        if (!is_extern) {
            unsigned arg_idx = 0u;
            if (dps_sret) {
                llvm::Type* sret_ty = types_.get_type(f.ret_type, err);
                if (!sret_ty) return false;
                PirTypeLayout sl{};
                if (!types_.get_layout(f.ret_type, sl, err)) return false;
                fn->addParamAttr(0, llvm::Attribute::NoAlias);
                fn->addParamAttr(0, llvm::Attribute::WriteOnly);
                fn->addParamAttr(0, llvm::Attribute::getWithStructRetType(ctx_, sret_ty));
                if (sl.align > 1u) {
                    fn->addParamAttr(0, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(sl.align)));
                }
                arg_idx = 1u;
            }
            const bool is_mut_fn = (link_name.find(".$mut") != std::string_view::npos);
            bool all_scalar = true;
            if (is_mut_fn) {
                for (uint32_t pi = 0; pi < f.params_len; ++pi) {
                    const auto& p = view_.fields[f.params_start + pi];
                    uint32_t ptid = p.type_id;
                    if ((p.flags & CBPIR_FIELDF_SCOPED_MUT) != 0u) {
                        const auto* rt = types_.raw_type(ptid);
                        if (rt && rt->first != CBPIR_NONE) ptid = rt->first;
                    }
                    if (!types_.is_integer(ptid) && !types_.is_float(ptid)) {
                        all_scalar = false;
                        break;
                    }
                }
            }
            const bool exclusive = !is_mut_fn || all_scalar;
            for (uint32_t pi = 0; pi < f.params_len; ++pi) {
                const auto& p = view_.fields[f.params_start + pi];
                unsigned llvm_arg = arg_idx + pi;
                if ((pi == 0u && (f.flags & CBPIR_FN_BORROW_MUT_SELF) != 0u) ||
                    (p.flags & CBPIR_FIELDF_SCOPED_MUT) != 0u) {
                    if (exclusive) {
                        fn->addParamAttr(llvm_arg, llvm::Attribute::NoAlias);
                    }
                    fn->addParamAttr(llvm_arg, llvm::Attribute::getWithCaptureInfo(
                                                   ctx_, llvm::CaptureInfo::none()));
                    fn->addParamAttr(llvm_arg, llvm::Attribute::NonNull);
                }
            }
        }

        // Function attributes
        if ((f.flags & CBPIR_FN_HOT) != 0u) fn->addFnAttr(llvm::Attribute::Hot);
        if ((f.flags & CBPIR_FN_COLD) != 0u) fn->addFnAttr(llvm::Attribute::Cold);
        if ((f.flags & CBPIR_FN_ALWAYSINLINE) != 0u) fn->addFnAttr(llvm::Attribute::AlwaysInline);
        if ((f.flags & CBPIR_FN_NOINLINE) != 0u) fn->addFnAttr(llvm::Attribute::NoInline);
        if ((f.flags & CBPIR_FN_INLINEHINT) != 0u) fn->addFnAttr(llvm::Attribute::InlineHint);
        if ((f.flags & CBPIR_FN_NO_SANITIZE) != 0u) {
            fn->addFnAttr(llvm::Attribute::DisableSanitizerInstrumentation);
            fn->addFnAttr(llvm::Attribute::NoInline);
        }
        if ((f.flags & CBPIR_FN_NO_SUSPEND) != 0u) {
            fn->addFnAttr("keel.no_suspend");
        }
        if ((f.flags & CBPIR_FN_MAY_SUSPEND) != 0u) {
            fn->addFnAttr("keel.may_suspend",
                          llvm::StringRef(logical_name.data(), logical_name.size()));
        }
        if ((f.flags & CBPIR_FN_HAS_DEFER) != 0u) {
            fn->addFnAttr("keel.has_defer");
        }
        if (defined) {
            fn->addFnAttr(llvm::Attribute::NoUnwind);
            if (config_.opt_level == 4u) {
                fn->addFnAttr(llvm::Attribute::OptimizeForSize);
            } else if (config_.opt_level == 5u) {
                fn->addFnAttr(llvm::Attribute::OptimizeForSize);
                fn->addFnAttr(llvm::Attribute::MinSize);
            }
        }

        funcs_[i] = fn;
    }
    return true;
}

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
    const bool borrowed = (f.flags & CBPIR_FN_BORROW_MUT_SELF) != 0u;
    llvm::Type* receiver_ty = nullptr;
    if (f.params_len > 0u) {
        const auto& p0 = view_.fields[f.params_start];
        receiver_ty = types_.get_type(p0.type_id, err);
        if (!receiver_ty) return nullptr;
    }
    for (uint32_t pi = 1u; pi < f.params_len; ++pi) {
        llvm::Type* pty = types_.get_type(view_.fields[f.params_start + pi].type_id, err);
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

bool PirLowerer::emit_globals(std::string& err) {
    // Track private-trait vtable counts for devirtualization.
    std::unordered_map<std::string, uint32_t> trait_vtable_count;
    for (uint32_t i = 0; i < view_.global_count; ++i) {
        const auto& g = view_.globals[i];
        if (g.kind == CBPIR_GLOBAL_VTABLE) {
            std::string trait_name(view_.sym_str(g.target_sym));
            trait_vtable_count[trait_name]++;
            if ((g.flags & CBPIR_GLOBALF_PRIVATE_TRAIT) != 0u) {
                private_trait_vtable_[trait_name] = i;
            }
        }
    }
    for (auto it = private_trait_vtable_.begin(); it != private_trait_vtable_.end();) {
        if (trait_vtable_count[it->first] != 1u) {
            it = private_trait_vtable_.erase(it);
        } else {
            ++it;
        }
    }

    for (uint32_t i = 0; i < view_.global_count; ++i) {
        const auto& g = view_.globals[i];
        std::string_view gname = view_.sym_str(g.name_sym);
        if (g.kind == CBPIR_GLOBAL_CTX_SLOT || g.kind == CBPIR_GLOBAL_CTX_KEY) {
            if (!gname.empty()) {
                ctx_slot_ids_[std::string(gname)] = g.context_id;
            }
            continue;
        }
        if (g.kind == CBPIR_GLOBAL_TLS) {
            // Find matching $tls.* FuncDecl for canonical link_sym.
            std::string cell_name;
            uint32_t matched_fn = CBPIR_NONE;
            for (uint32_t fi = 0; fi < view_.func_count; ++fi) {
                if (view_.funcs[fi].name_sym == g.name_sym) {
                    matched_fn = fi;
                    std::string_view ls = view_.sym_str(view_.funcs[fi].link_sym);
                    cell_name = std::string(ls.empty() ? gname : ls) + ".cell";
                    break;
                }
            }
            if (cell_name.empty()) {
                cell_name = "keel_fn_" + std::string(gname) + ".cell";
            }
            llvm::Type* slot_ty = types_.get_type(g.type_id, err);
            if (!slot_ty) return false;
            if (slot_ty->isVoidTy()) slot_ty = llvm::Type::getInt8Ty(ctx_);
            PirTypeLayout sl{};
            if (!types_.get_layout(g.type_id, sl, err)) return false;

            auto* gv = new llvm::GlobalVariable(
                mod_, slot_ty, /*isConstant=*/false,
                llvm::GlobalValue::InternalLinkage,
                llvm::Constant::getNullValue(slot_ty),
                cell_name);
            gv->setAlignment(llvm::Align(std::max<uint64_t>(1u, sl.align)));
            if (!config_.is_wasm) {
                if (config_.is_linux) {
                    gv->setThreadLocalMode((config_.shared() || config_.tls_pic())
                                               ? llvm::GlobalValue::LocalDynamicTLSModel
                                               : llvm::GlobalValue::InitialExecTLSModel);
                } else {
                    gv->setThreadLocalMode(llvm::GlobalValue::GeneralDynamicTLSModel);
                }
            }
            if (matched_fn != CBPIR_NONE) {
                tls_globals_[matched_fn] = gv;
            }
            continue;
        }
        if (g.kind == CBPIR_GLOBAL_VTABLE) {
            auto* arr_ty = llvm::ArrayType::get(types_.ptr_type(), g.extra_len);
            if (config_.defines_vtables()) {
                llvm::SmallVector<llvm::Constant*, 8> entries;
                std::vector<llvm::Function*> thunks;
                entries.reserve(g.extra_len);
                thunks.reserve(g.extra_len);
                for (uint32_t mi = 0; mi < g.extra_len; ++mi) {
                    uint32_t mfid = view_.extra_u32[g.extra_start + mi];
                    if (mfid == CBPIR_NONE) {
                        entries.push_back(llvm::ConstantPointerNull::get(types_.ptr_type()));
                        thunks.push_back(nullptr);
                        continue;
                    }
                    auto* thunk = emit_vtable_thunk(gname, mfid, err);
                    if (!thunk) return false;
                    entries.push_back(thunk);
                    thunks.push_back(thunk);
                }
                vtable_thunks_[i] = std::move(thunks);
                auto* init = llvm::ConstantArray::get(arr_ty, entries);
                llvm::GlobalValue::LinkageTypes linkage = llvm::GlobalValue::InternalLinkage;
                llvm::GlobalValue::VisibilityTypes vis = llvm::GlobalValue::DefaultVisibility;
                if (config_.has_shard) {
                    linkage = starts_with(gname, "$vtable.import.")
                                  ? llvm::GlobalValue::WeakODRLinkage
                                  : llvm::GlobalValue::ExternalLinkage;
                    vis = llvm::GlobalValue::HiddenVisibility;
                }
                auto* gv = new llvm::GlobalVariable(
                    mod_, arr_ty, /*isConstant=*/true, linkage, init,
                    llvm::StringRef(gname.data(), gname.size()));
                if (!config_.has_shard) {
                    gv->setUnnamedAddr(llvm::GlobalValue::UnnamedAddr::Global);
                } else {
                    gv->setVisibility(vis);
                }
                vtable_globals_[i] = gv;
            } else {
                auto* gv = new llvm::GlobalVariable(
                    mod_, arr_ty, /*isConstant=*/true,
                    llvm::GlobalValue::ExternalLinkage, nullptr,
                    llvm::StringRef(gname.data(), gname.size()));
                gv->setVisibility(llvm::GlobalValue::HiddenVisibility);
                vtable_globals_[i] = gv;
            }
        }
    }

    // Also synthesize TLS globals for any CBPIR_FN_TLS_CELL func without an explicit GlobalTab row.
    for (uint32_t fi = 0; fi < view_.func_count; ++fi) {
        const auto& f = view_.funcs[fi];
        if ((f.flags & CBPIR_FN_TLS_CELL) == 0u || tls_globals_.count(fi) > 0u) continue;
        std::string_view ls = view_.sym_str(f.link_sym);
        std::string cell_name = std::string(ls.empty() ? view_.sym_str(f.name_sym) : ls) + ".cell";
        uint32_t slot_tid = f.ret_type;
        if (const auto* rt = types_.raw_type(f.ret_type);
            rt && (rt->kind == CBPIR_TY_PTR || rt->kind == CBPIR_TY_PTR_MUT) &&
            rt->first != CBPIR_NONE) {
            slot_tid = rt->first;
        }
        llvm::Type* slot_ty = types_.get_type(slot_tid, err);
        if (!slot_ty) return false;
        if (slot_ty->isVoidTy()) slot_ty = llvm::Type::getInt8Ty(ctx_);
        PirTypeLayout sl{};
        if (!types_.get_layout(slot_tid, sl, err)) return false;
        auto* gv = new llvm::GlobalVariable(
            mod_, slot_ty, false, llvm::GlobalValue::InternalLinkage,
            llvm::Constant::getNullValue(slot_ty), cell_name);
        gv->setAlignment(llvm::Align(std::max<uint64_t>(1u, sl.align)));
        if (!config_.is_wasm) {
            if (config_.is_linux) {
                gv->setThreadLocalMode((config_.shared() || config_.tls_pic())
                                           ? llvm::GlobalValue::LocalDynamicTLSModel
                                           : llvm::GlobalValue::InitialExecTLSModel);
            } else {
                gv->setThreadLocalMode(llvm::GlobalValue::GeneralDynamicTLSModel);
            }
        }
        tls_globals_[fi] = gv;
    }
    return true;
}

llvm::Value* PirLowerer::create_entry_alloca(FnCtx& fctx, llvm::Type* ty, uint64_t align,
                                             const llvm::Twine& name) {
    llvm::IRBuilder<> eb(ctx_);
    auto it = fctx.entry_bb->getFirstInsertionPt();
    if (it != fctx.entry_bb->end()) {
        eb.SetInsertPoint(&*it);
    } else {
        eb.SetInsertPoint(fctx.entry_bb);
    }
    auto* alloca = eb.CreateAlloca(ty, nullptr, name);
    alloca->setAlignment(llvm::Align(std::max<uint64_t>(1u, align)));
    if (config_.optimized) {
        fctx.stack_slots.insert(alloca);
    }
    return alloca;
}

PirPlace PirLowerer::alloc_local(FnCtx& fctx, uint32_t type_id, std::string& err,
                                 const llvm::Twine& name) {
    llvm::Type* ty = types_.get_type(type_id, err);
    if (!ty || ty->isVoidTy()) return {};
    PirTypeLayout layout{};
    if (!types_.get_layout(type_id, layout, err)) return {};
    uint64_t a = std::max<uint64_t>(1u, layout.align);
    llvm::Value* slot = create_entry_alloca(fctx, ty, a, name);
    return {slot, type_id, a};
}

bool PirLowerer::bind_local(FnCtx& fctx, uint32_t name_sym, uint32_t type_id,
                            const PirVal& val, std::string& err) {
    std::string_view n = view_.sym_str(name_sym);
    if (n == "_") return true;
    uint32_t eff_tid = (type_id != CBPIR_NONE) ? type_id : val.type_id;
    if (types_.is_void(eff_tid)) return true;
    PirPlace slot = alloc_local(fctx, eff_tid, err, llvm::StringRef(n.data(), n.size()));
    if (!slot.ptr) return false;
    PirVal coerced{};
    if (!coerce_val(fctx, val, eff_tid, coerced, err)) return false;
    auto* st = builder_.CreateAlignedStore(coerced.v, slot.ptr, llvm::Align(slot.align));
    if (fctx.stack_slots.count(slot.ptr)) attach_stack_md(st, slot.ptr);
    fctx.locals.push_back({name_sym, eff_tid, slot.ptr, slot.align});
    return true;
}

bool PirLowerer::find_local(FnCtx& fctx, uint32_t name_sym, PirPlace& out) {
    for (size_t i = fctx.locals.size(); i > 0; --i) {
        const auto& l = fctx.locals[i - 1];
        if (l.name_sym == name_sym) {
            out = {l.ptr, l.type_id, l.align};
            return true;
        }
    }
    return false;
}

bool PirLowerer::is_block_terminated() const noexcept {
    auto* bb = builder_.GetInsertBlock();
    return !bb || bb->hasTerminator();
}

void PirLowerer::emit_trap_if(FnCtx& fctx, llvm::Value* cond, int32_t kind, std::string_view msg) {
    if (is_block_terminated()) return;
    auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
    auto* trap_fn = get_runtime_fn("keel_trap_with_kind", llvm::Type::getVoidTy(ctx_),
                                   {i32_ty, types_.ptr_type()});
    auto* trap_bb = llvm::BasicBlock::Create(ctx_, "trap." + std::to_string(fctx.tmp_counter++), fctx.fn);
    auto* cont_bb = llvm::BasicBlock::Create(ctx_, "ok." + std::to_string(fctx.tmp_counter++), fctx.fn);
    auto* br = builder_.CreateCondBr(cond, trap_bb, cont_bb);
    attach_branch_weights(br, -1); // trap unlikely
    builder_.SetInsertPoint(trap_bb);
    auto* msg_gv = get_c_string_global(msg);
    builder_.CreateCall(trap_fn, {llvm::ConstantInt::get(i32_ty, kind), msg_gv});
    builder_.CreateUnreachable();
    builder_.SetInsertPoint(cont_bb);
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
    if (dst_type_id == CBPIR_NONE || in.type_id == dst_type_id) {
        out = in;
        if (dst_type_id != CBPIR_NONE) out.type_id = dst_type_id;
        return true;
    }
    llvm::Type* dst_ty = types_.get_type(dst_type_id, err);
    if (!dst_ty) return false;
    if (dst_ty->isVoidTy()) {
        out = {nullptr, dst_type_id, 0};
        return true;
    }
    if (!in.v) {
        out = {llvm::Constant::getNullValue(dst_ty), dst_type_id, 0};
        return true;
    }
    if (in.v->getType() == dst_ty) {
        out = {in.v, dst_type_id, in.likelihood};
        return true;
    }
    const auto* src_t = types_.raw_type(in.type_id);
    const auto* dst_t = types_.raw_type(dst_type_id);
    // Implicit ref<T> -> T load coercion
    if (src_t && src_t->kind == CBPIR_TY_REF && src_t->first == dst_type_id && in.v->getType()->isPointerTy()) {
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
    if (src_ty == dst_ty) {
        out = {src.v, dst_tid, src.likelihood};
        return true;
    }
    const bool src_uns = types_.is_unsigned(src.type_id);
    const bool dst_uns = types_.is_unsigned(dst_tid);
    const auto* dst_t = types_.raw_type(dst_tid);

    // Unicode scalar check for char casts
    if (dst_t && dst_t->kind == CBPIR_TY_CHAR && src_ty->isIntegerTy() && src.type_id != dst_tid) {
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
        std::string sstr, dstr;
        llvm::raw_string_ostream ss(sstr), ds(dstr);
        src_ty->print(ss);
        dst_ty->print(ds);
        std::string fname = fctx.fn ? fctx.fn->getName().str() : "<unknown>";
        err = "cbpir: unsupported cast between incompatible LLVM types in " + fname + " (" + sstr + " -> " + dstr + ")";
    }
    return false;
}

bool PirLowerer::emit_string_as_cstr(FnCtx& fctx, const PirVal& str_val,
                                     llvm::Value*& out_ptr, std::string& err) {
    PirPlace slot = alloc_local(fctx, str_val.type_id, err, "str.tmp");
    if (!slot.ptr) return false;
    builder_.CreateAlignedStore(str_val.v, slot.ptr, llvm::Align(slot.align));
    auto* scratch = create_entry_alloca(
        fctx, llvm::ArrayType::get(llvm::Type::getInt8Ty(ctx_), 24), 8, "cstr.buf");
    auto* fn = get_runtime_fn("keel_str_value_cstr", types_.ptr_type(),
                              {types_.ptr_type(), types_.ptr_type()});
    out_ptr = builder_.CreateCall(fn, {slot.ptr, scratch});
    return true;
}

bool PirLowerer::emit_string_address(FnCtx& fctx, const PirVal& str_val,
                                     llvm::Value*& out_ptr, std::string& err) {
    PirPlace slot = alloc_local(fctx, str_val.type_id, err, "str.addr.tmp");
    if (!slot.ptr) return false;
    builder_.CreateAlignedStore(str_val.v, slot.ptr, llvm::Align(slot.align));
    auto* fn = get_runtime_fn("keel_str_value_address", types_.ptr_type(), {types_.ptr_type()});
    out_ptr = builder_.CreateCall(fn, {slot.ptr});
    return true;
}

bool PirLowerer::emit_string_view(FnCtx& fctx, const PirVal& str_val,
                                  llvm::Value*& out_ptr, std::string& err) {
    PirPlace slot = alloc_local(fctx, str_val.type_id, err, "str.view.tmp");
    if (!slot.ptr) return false;
    builder_.CreateAlignedStore(str_val.v, slot.ptr, llvm::Align(slot.align));
    const unsigned meta_idx = config_.is_wasm32 ? 5u : 3u;
    auto* tag = builder_.CreateExtractValue(str_val.v, {meta_idx, 3u});
    auto* is_inline = builder_.CreateICmpULT(tag, llvm::ConstantInt::get(llvm::Type::getInt8Ty(ctx_), 64u));
    auto* ext_ptr = builder_.CreateExtractValue(str_val.v, {0u});
    out_ptr = builder_.CreateSelect(is_inline, slot.ptr, ext_ptr);
    return true;
}

bool PirLowerer::emit_from_cstr(FnCtx& fctx, llvm::Value* cstr_ptr, uint32_t str_tid,
                                PirVal& out, std::string& err) {
    PirPlace slot = alloc_local(fctx, str_tid, err, "cstr.out");
    if (!slot.ptr) return false;
    auto* fn = get_runtime_fn("keel_str_value_borrow_cstr", llvm::Type::getVoidTy(ctx_),
                              {types_.ptr_type(), types_.ptr_type()});
    builder_.CreateCall(fn, {slot.ptr, cstr_ptr});
    out = {builder_.CreateAlignedLoad(types_.text_type(), slot.ptr, llvm::Align(slot.align)),
           str_tid, 0};
    return true;
}

PirLowerer::CAbiFamily PirLowerer::c_abi_family() const noexcept {
    if (config_.is_wasm) return CAbiFamily::Wasm;
    if (starts_with(config_.triple, "aarch64") || starts_with(config_.triple, "arm64")) {
        return CAbiFamily::Aapcs64;
    }
    if (config_.is_windows) return CAbiFamily::Win64;
    return CAbiFamily::SysV;
}

bool PirLowerer::collect_c_abi_leaves(uint32_t type_id, uint64_t offset,
                                      std::vector<CAbiLeaf>& leaves, size_t limit,
                                      std::string& err) {
    PirTypeLayout layout{};
    if (!types_.get_layout(type_id, layout, err)) return false;
    if (layout.size == 0u) return true;
    const auto* t = types_.raw_type(type_id);
    if (!t) return true;
    if (t->kind == CBPIR_TY_ARRAY) {
        uint64_t count = 0;
        if (t->second < view_.const_count) count = view_.consts[t->second].bits_or_off;
        PirTypeLayout el{};
        if (!types_.get_layout(t->first, el, err)) return false;
        if (el.size == 0u) return true;
        for (uint64_t i = 0; i < count; ++i) {
            if (!collect_c_abi_leaves(t->first, offset + el.size * i, leaves, limit, err)) return false;
            if (leaves.size() >= limit) break;
        }
        return true;
    }
    if (t->kind != CBPIR_TY_STRUCT) {
        llvm::Type* lty = nullptr;
        if (t->kind == CBPIR_TY_ENUM) {
            lty = types_.get_enum_tag_type(*t);
        } else if (types_.is_text(type_id)) {
            lty = types_.ptr_type();
        } else {
            lty = types_.get_type(type_id, err);
            if (!lty) return false;
        }
        leaves.push_back({lty, offset, layout.size, std::max<uint64_t>(1u, layout.align)});
        return true;
    }
    if ((t->flags & CBPIR_TYF_C_ARRAY) != 0u) {
        uint64_t count = 0;
        if (t->second < view_.const_count) count = view_.consts[t->second].bits_or_off;
        PirTypeLayout el{};
        if (!types_.get_layout(t->first, el, err)) return false;
        if (el.size == 0u) return true;
        for (uint64_t i = 0; i < count; ++i) {
            if (!collect_c_abi_leaves(t->first, offset + el.size * i, leaves, limit, err)) return false;
            if (leaves.size() >= limit) break;
        }
        return true;
    }
    const bool packed = (t->flags & CBPIR_TYF_PACKED) != 0u;
    uint64_t consumed = 0;
    for (uint32_t fi = 0; fi < t->extra_len; ++fi) {
        const auto& fld = view_.fields[t->extra_start + fi];
        PirTypeLayout fl{};
        if (!types_.get_layout(fld.type_id, fl, err)) return false;
        uint64_t fa = packed ? 1u : std::max<uint64_t>(1u, fl.align);
        if (fld.align > fa) fa = fld.align;
        uint64_t pos = (consumed + fa - 1u) & ~(fa - 1u);
        if (!collect_c_abi_leaves(fld.type_id, offset + pos, leaves, limit, err)) return false;
        if (leaves.size() >= limit) break;
        consumed = pos + fl.size;
    }
    return true;
}

bool PirLowerer::classify_c_abi(uint32_t type_id, bool is_ret, int& gpr_left, int& fpr_left,
                                CAbiArg& out, std::string& err) {
    out = {};
    out.orig_type_id = type_id;
    const CAbiFamily fam = c_abi_family();
    const uint64_t word_size = config_.pointer_bits / 8u;

    if (types_.is_void(type_id)) {
        out.mode = CAbiPass::Direct;
        out.layout = {0, 1};
        return true;
    }
    if (types_.is_text(type_id)) {
        out.mode = CAbiPass::Direct;
        out.is_text = true;
        out.layout = {word_size, word_size};
        out.pieces.push_back({types_.ptr_type(), 0, word_size});
        if (fam == CAbiFamily::SysV && !is_ret && gpr_left > 0) gpr_left -= 1;
        return true;
    }

    const auto* t = types_.raw_type(type_id);
    if (!t) {
        err = "cbpir: invalid C ABI type id";
        return false;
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
            const bool narrow_ext = (fam == CAbiFamily::SysV || fam == CAbiFamily::Wasm ||
                                     (fam == CAbiFamily::Aapcs64 && config_.is_macos));
            if (narrow_ext && (bits == 8u || bits == 16u)) {
                out.extend = llvm::Attribute::ZExt;
            }
            out.pieces.push_back({tag_ty, 0, sz});
            if (fam == CAbiFamily::SysV && !is_ret && gpr_left > 0) gpr_left -= 1;
            return true;
        }
    }

    PirTypeLayout layout{};
    if (!types_.get_layout(type_id, layout, err)) return false;
    out.layout = layout;
    if (layout.size == 0u) {
        out.mode = CAbiPass::Direct;
        return true;
    }

    llvm::Type* llvm_ty = types_.get_type(type_id, err);
    if (!llvm_ty) return false;

    if (t->kind != CBPIR_TY_STRUCT) {
        out.mode = CAbiPass::Direct;
        const bool narrow_ext = (fam == CAbiFamily::SysV || fam == CAbiFamily::Wasm ||
                                 (fam == CAbiFamily::Aapcs64 && config_.is_macos));
        if (t->kind == CBPIR_TY_BOOL) {
            if (narrow_ext || fam == CAbiFamily::Win64) out.extend = llvm::Attribute::ZExt;
        } else if (types_.is_integer(type_id)) {
            unsigned bits = types_.integer_bits(type_id);
            if (narrow_ext && (bits == 8u || bits == 16u)) {
                out.extend = types_.is_unsigned(type_id) ? llvm::Attribute::ZExt : llvm::Attribute::SExt;
            }
        }
        out.pieces.push_back({llvm_ty, 0, layout.size});
        if (fam == CAbiFamily::SysV && !is_ret) {
            if (types_.is_float(type_id)) {
                if (fpr_left > 0) fpr_left -= 1;
            } else {
                int need = (types_.integer_bits(type_id) == 128u) ? 2 : 1;
                if (gpr_left >= need) gpr_left -= need;
            }
        }
        return true;
    }

    auto indirect_mode = [&]() -> CAbiPass {
        if (is_ret) return CAbiPass::Sret;
        if (fam == CAbiFamily::SysV || fam == CAbiFamily::Wasm) return CAbiPass::Byval;
        return CAbiPass::CallerCopy;
    };

    if (fam == CAbiFamily::Win64) {
        if (layout.size <= 8u && (layout.size & (layout.size - 1u)) == 0u) {
            out.mode = CAbiPass::Direct;
            out.pieces.push_back({llvm::Type::getIntNTy(ctx_, static_cast<unsigned>(layout.size * 8u)),
                                  0, layout.size});
        } else {
            out.mode = indirect_mode();
        }
        return true;
    }

    if ((fam == CAbiFamily::SysV && layout.size > 16u) ||
        (fam == CAbiFamily::Aapcs64 && layout.size > 32u)) {
        out.mode = indirect_mode();
        if (out.mode == CAbiPass::Sret && fam == CAbiFamily::SysV && gpr_left > 0) gpr_left -= 1;
        return true;
    }

    std::vector<CAbiLeaf> leaves;
    if (!collect_c_abi_leaves(type_id, 0, leaves, fam == CAbiFamily::Wasm ? 2u : 32u, err)) {
        return false;
    }

    if (fam == CAbiFamily::Wasm) {
        if (leaves.size() == 1u && leaves[0].offset == 0u && leaves[0].size == layout.size &&
            !(leaves[0].llvm_ty->isIntegerTy(128))) {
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
            for (size_t i = 0; hfa && i < leaves.size(); ++i) {
                hfa = (leaves[i].llvm_ty == first_ty && leaves[i].offset == i * leaves[0].size);
            }
            if (hfa) {
                llvm::Type* phys = is_ret ? llvm_ty : llvm::ArrayType::get(first_ty, leaves.size());
                out.mode = CAbiPass::Direct;
                out.pieces.push_back({phys, 0, layout.size});
                return true;
            }
        }
        if (layout.size > 16u) {
            out.mode = indirect_mode();
            return true;
        }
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
    int need_gpr = 0;
    int need_fpr = 0;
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
            uint64_t sz = phys->isFloatTy() ? 4u : 8u;
            out.pieces.push_back({phys, byte, sz});
            need_fpr += 1;
        }
    }
    if (!is_ret && (gpr_left < need_gpr || fpr_left < need_fpr)) {
        out.pieces.clear();
        out.mode = CAbiPass::Byval;
        return true;
    }
    if (!is_ret) {
        gpr_left -= need_gpr;
        fpr_left -= need_fpr;
    }
    out.mode = CAbiPass::Direct;
    return true;
}

llvm::Type* PirLowerer::c_abi_ret_llvm_type(const CAbiArg& arg) {
    if (arg.mode == CAbiPass::Sret || arg.pieces.empty()) {
        return llvm::Type::getVoidTy(ctx_);
    }
    if (arg.pieces.size() == 1u) {
        return arg.pieces[0].llvm_ty;
    }
    llvm::SmallVector<llvm::Type*, 4> elem_tys;
    for (const auto& p : arg.pieces) elem_tys.push_back(p.llvm_ty);
    return llvm::StructType::get(ctx_, elem_tys, false);
}

bool PirLowerer::build_c_abi_fn_type(const CbpirFuncDecl& f, bool /*include_attrs*/,
                                     llvm::FunctionType*& out_ft, CAbiArg& out_ret,
                                     std::vector<CAbiArg>& out_params, std::string& err) {
    int gpr_left = 6;
    int fpr_left = 8;
    if (!classify_c_abi(f.ret_type, true, gpr_left, fpr_left, out_ret, err)) return false;
    llvm::Type* ret_ty = c_abi_ret_llvm_type(out_ret);
    llvm::SmallVector<llvm::Type*, 12> param_tys;
    if (out_ret.mode == CAbiPass::Sret) {
        param_tys.push_back(types_.ptr_type());
    }
    out_params.clear();
    out_params.reserve(f.params_len);
    for (uint32_t pi = 0; pi < f.params_len; ++pi) {
        const auto& p = view_.fields[f.params_start + pi];
        CAbiArg pa{};
        if (!classify_c_abi(p.type_id, false, gpr_left, fpr_left, pa, err)) return false;
        if (pa.mode != CAbiPass::Direct) {
            param_tys.push_back(types_.ptr_type());
        } else {
            for (const auto& piece : pa.pieces) {
                param_tys.push_back(piece.llvm_ty);
            }
        }
        out_params.push_back(std::move(pa));
    }
    out_ft = llvm::FunctionType::get(ret_ty, param_tys, false);
    return true;
}

void PirLowerer::apply_c_abi_fn_attrs(llvm::Function* fn, const CAbiArg& ret_abi,
                                      const std::vector<CAbiArg>& param_abis) {
    if (ret_abi.extend != llvm::Attribute::None && !fn->getReturnType()->isVoidTy()) {
        fn->addRetAttr(ret_abi.extend);
    }
    unsigned idx = 0u;
    if (ret_abi.mode == CAbiPass::Sret) {
        std::string tmp_err;
        llvm::Type* sty = types_.get_type(ret_abi.orig_type_id, tmp_err);
        if (sty) {
            fn->addParamAttr(0, llvm::Attribute::getWithStructRetType(ctx_, sty));
            if (ret_abi.layout.align > 1u) {
                fn->addParamAttr(0, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(ret_abi.layout.align)));
            }
        }
        idx = 1u;
    }
    for (const auto& pa : param_abis) {
        if (pa.mode == CAbiPass::Byval) {
            std::string tmp_err;
            llvm::Type* bty = types_.get_type(pa.orig_type_id, tmp_err);
            if (bty && idx < fn->arg_size()) {
                fn->addParamAttr(idx, llvm::Attribute::getWithByValType(ctx_, bty));
                uint64_t al = std::max<uint64_t>(8u, pa.layout.align);
                fn->addParamAttr(idx, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(al)));
            }
            idx += 1u;
        } else if (pa.mode == CAbiPass::CallerCopy) {
            idx += 1u;
        } else {
            if (pa.pieces.size() == 1u && pa.extend != llvm::Attribute::None && idx < fn->arg_size()) {
                fn->addParamAttr(idx, pa.extend);
            }
            idx += static_cast<unsigned>(pa.pieces.size());
        }
    }
}

bool PirLowerer::emit_text_ffi(FnCtx& fctx, std::string_view name, const CbpirInst& ins,
                               PirVal& out, std::string& err) {
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
    if (ins.op1 < 1u) {
        err = "cbpir: text FFI missing argument";
        return false;
    }
    PirVal text{};
    if (!eval_val(fctx, view_.extra_u32[ins.op0], text, err)) return false;
    if (name == "keel_str_byte_len") {
        if (!emit_slice_len(fctx, text, out, err)) return false;
        out.type_id = ins.type_id;
        return true;
    }
    if (name == "keel_str_address") {
        llvm::Value* p = nullptr;
        if (!emit_string_address(fctx, text, p, err)) return false;
        out = {builder_.CreatePtrToInt(p, i64_ty), ins.type_id, 0};
        return true;
    }
    if (name == "keel_str_eq_cstr") {
        if (ins.op1 < 2u) { err = "cbpir: keel_str_eq_cstr needs 2 args"; return false; }
        PirVal rhs{};
        if (!eval_val(fctx, view_.extra_u32[ins.op0 + 1u], rhs, err)) return false;
        PirVal eq{};
        if (!emit_equal(fctx, text, rhs, eq, err)) return false;
        out = {builder_.CreateZExt(eq.v, i64_ty), ins.type_id, 0};
        return true;
    }
    if (name == "keel_str_byte_at") {
        if (ins.op1 < 2u) { err = "cbpir: keel_str_byte_at needs 2 args"; return false; }
        PirVal idx{};
        if (!eval_val(fctx, view_.extra_u32[ins.op0 + 1u], idx, err)) return false;
        llvm::Value* base = nullptr;
        if (!emit_string_view(fctx, text, base, err)) return false;
        PirVal len{};
        if (!emit_slice_len(fctx, text, len, err)) return false;
        llvm::Value* iv = idx.v;
        if (iv->getType() != i64_ty) iv = builder_.CreateIntCast(iv, i64_ty, true);
        auto* fn = get_runtime_fn("keel_str_byte_at_known", i64_ty,
                                  {types_.ptr_type(), i64_ty, i64_ty});
        out = {builder_.CreateCall(fn, {base, len.v, iv}), ins.type_id, 0};
        return true;
    }
    if (name == "keel_str_slice_cstr" || name == "keel_str_slice_bytes") {
        if (ins.op1 < 3u) { err = "cbpir: keel_str_slice_bytes needs 3 args"; return false; }
        PirVal first{}, last{};
        if (!eval_val(fctx, view_.extra_u32[ins.op0 + 1u], first, err)) return false;
        if (!eval_val(fctx, view_.extra_u32[ins.op0 + 2u], last, err)) return false;
        PirPlace in_slot = alloc_local(fctx, text.type_id, err, "str.slice.in");
        PirPlace out_slot = alloc_local(fctx, ins.type_id, err, "str.slice.out");
        if (!in_slot.ptr || !out_slot.ptr) return false;
        builder_.CreateAlignedStore(text.v, in_slot.ptr, llvm::Align(in_slot.align));
        llvm::Value* fv = first.v->getType() == i64_ty ? first.v : builder_.CreateIntCast(first.v, i64_ty, true);
        llvm::Value* lv = last.v->getType() == i64_ty ? last.v : builder_.CreateIntCast(last.v, i64_ty, true);
        auto* fn = get_runtime_fn("keel_str_value_slice_bytes", llvm::Type::getVoidTy(ctx_),
                                  {types_.ptr_type(), types_.ptr_type(), i64_ty, i64_ty});
        builder_.CreateCall(fn, {out_slot.ptr, in_slot.ptr, fv, lv});
        out = {builder_.CreateAlignedLoad(types_.text_type(), out_slot.ptr, llvm::Align(out_slot.align)),
               ins.type_id, 0};
        return true;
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

    if (ins.op1 == 1u && (rty->isIntegerTy(32) || rty->isIntegerTy(64))) {
        std::string_view suffix = rty->isIntegerTy(32) ? "32" : "64";
        if (op.size() > 2u && op.substr(op.size() - 2u) == suffix) {
            std::string_view base = op.substr(0, op.size() - 2u);
            llvm::Intrinsic::ID iid = llvm::Intrinsic::not_intrinsic;
            bool zero_undef = false;
            if (base == "ctlz") { iid = llvm::Intrinsic::ctlz; zero_undef = true; }
            else if (base == "cttz") { iid = llvm::Intrinsic::cttz; zero_undef = true; }
            else if (base == "ctpop") { iid = llvm::Intrinsic::ctpop; }
            else if (base == "bitreverse") { iid = llvm::Intrinsic::bitreverse; }
            else if (base == "bswap") { iid = llvm::Intrinsic::bswap; }
            if (iid != llvm::Intrinsic::not_intrinsic) {
                llvm::SmallVector<llvm::Value*, 4> vals;
                if (!eval_args(vals)) return false;
                auto* intr = llvm::Intrinsic::getOrInsertDeclaration(&mod_, iid, {rty});
                if (zero_undef) {
                    out = {builder_.CreateCall(intr, {vals[0], llvm::ConstantInt::getFalse(ctx_)}),
                           ins.type_id != CBPIR_NONE ? ins.type_id : cf.ret_type, 0};
                } else {
                    out = {builder_.CreateCall(intr, {vals[0]}),
                           ins.type_id != CBPIR_NONE ? ins.type_id : cf.ret_type, 0};
                }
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

    const bool ret_is_text = types_.is_text(cf.ret_type);
    const CAbiFamily fam = c_abi_family();
    auto* i8_ty = llvm::Type::getInt8Ty(ctx_);
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);

    for (uint32_t i = 0; i < ins.op1 && i < param_abis.size(); ++i) {
        PirVal av{};
        if (!eval_val(fctx, view_.extra_u32[ins.op0 + i], av, err)) return false;
        const auto& pa = param_abis[i];
        uint32_t expected_tid = view_.fields[cf.params_start + i].type_id;
        if (!coerce_val(fctx, av, expected_tid, av, err)) return false;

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
            uint64_t al = pa.layout.align;
            if (fam == CAbiFamily::Win64) al = std::max<uint64_t>(16u, al);
            else if (fam == CAbiFamily::SysV && pa.mode == CAbiPass::Byval) al = std::max<uint64_t>(8u, al);
            llvm::Type* vty = types_.get_type(expected_tid, err);
            if (!vty) return false;
            llvm::Value* slot = create_entry_alloca(fctx, vty, al, "cabi.arg");
            builder_.CreateAlignedStore(av.v, slot, llvm::Align(al));
            call_args.push_back(slot);
        } else if (pa.pieces.size() == 1u && av.v && pa.pieces[0].llvm_ty == av.v->getType()) {
            call_args.push_back(av.v);
        } else if (!pa.pieces.empty()) {
            uint64_t buf_sz = pa.layout.size;
            for (const auto& pc : pa.pieces) {
                buf_sz = std::max(buf_sz, pc.offset + pc.size);
            }
            uint64_t al = std::max<uint64_t>(8u, pa.layout.align);
            llvm::Value* slot = create_entry_alloca(fctx, llvm::ArrayType::get(i8_ty, buf_sz), al, "cabi.pack");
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

    auto* call = builder_.CreateCall(callee, call_args);
    if (ret_abi.mode == CAbiPass::Sret) {
        llvm::Type* sty = types_.get_type(cf.ret_type, err);
        if (!sty) return false;
        call->addParamAttr(0, llvm::Attribute::getWithStructRetType(ctx_, sty));
        if (sret_slot.align > 1u) {
            call->addParamAttr(0, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(sret_slot.align)));
        }
    }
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
    if (ret_abi.is_text) {
        llvm::Value* cptr = call;
        if (cptr->getType()->isIntegerTy()) cptr = builder_.CreateIntToPtr(cptr, types_.ptr_type());
        return emit_from_cstr(fctx, cptr, out_tid, out, err);
    }
    if (ret_abi.enum_tag_ty) {
        llvm::Type* ety = types_.get_type(cf.ret_type, err);
        if (!ety) return false;
        llvm::Value* z = llvm::Constant::getNullValue(ety);
        llvm::Value* tag = call;
        if (tag->getType() != ret_abi.enum_tag_ty) {
            tag = builder_.CreateIntCast(tag, ret_abi.enum_tag_ty, false);
        }
        out = {builder_.CreateInsertValue(z, tag, {0u}), out_tid, 0};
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

bool PirLowerer::emit_export_wrapper(uint32_t fn_id, std::string& err) {
    const auto& fd = view_.funcs[fn_id];
    if (fd.export_sym == CBPIR_NONE) return true;
    std::string_view exp_name = view_.sym_str(fd.export_sym);
    if (exp_name.empty()) return true;
    llvm::Function* target = funcs_[fn_id];
    if (!target) return true;

    llvm::FunctionType* wrapper_ft = nullptr;
    CAbiArg ret_abi{};
    std::vector<CAbiArg> param_abis;
    if (!build_c_abi_fn_type(fd, true, wrapper_ft, ret_abi, param_abis, err)) return false;

    llvm::StringRef ename(exp_name.data(), exp_name.size());
    llvm::Function* wrapper = mod_.getFunction(ename);
    if (wrapper) {
        if (!wrapper->isDeclaration()) return true;
        if (wrapper->getFunctionType() != wrapper_ft) {
            // Forward-declared with a different prototype; rename old decl and replace.
            wrapper->setName(ename + ".decl_old");
            wrapper = nullptr;
        }
    }
    if (!wrapper) {
        wrapper = llvm::Function::Create(wrapper_ft, llvm::GlobalValue::ExternalLinkage, ename, mod_);
    } else {
        wrapper->setLinkage(llvm::GlobalValue::ExternalLinkage);
        wrapper->setVisibility(llvm::GlobalValue::DefaultVisibility);
    }
    apply_c_abi_fn_attrs(wrapper, ret_abi, param_abis);
    if (config_.export_only() && !config_.is_wasm) {
        wrapper->setUWTableKind(llvm::UWTableKind::Default);
    } else {
        wrapper->addFnAttr(llvm::Attribute::NoUnwind);
    }
    if (config_.is_wasm) {
        wrapper->addFnAttr("wasm-export-name", ename);
    }

    auto saved_ip = builder_.saveIP();
    auto* entry_bb = llvm::BasicBlock::Create(ctx_, "entry", wrapper);
    builder_.SetInsertPoint(entry_bb);

    FnCtx wctx;
    wctx.fn_id = fn_id;
    wctx.fn = wrapper;
    wctx.entry_bb = entry_bb;

    auto* i8_ty = llvm::Type::getInt8Ty(ctx_);
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);

    unsigned arg_idx = 0u;
    llvm::Value* sret_ptr = nullptr;
    if (ret_abi.mode == CAbiPass::Sret) {
        sret_ptr = wrapper->getArg(0);
        sret_ptr->setName("result");
        arg_idx = 1u;
    }

    llvm::SmallVector<llvm::Value*, 8> call_args;
    for (uint32_t pi = 0; pi < fd.params_len; ++pi) {
        const auto& p = view_.fields[fd.params_start + pi];
        const auto& pa = param_abis[pi];
        llvm::Type* orig_ty = types_.get_type(p.type_id, err);
        if (!orig_ty) return false;

        if (pa.is_text) {
            PirVal tv{};
            if (!emit_from_cstr(wctx, wrapper->getArg(arg_idx++), p.type_id, tv, err)) return false;
            call_args.push_back(tv.v);
        } else if (pa.enum_tag_ty) {
            llvm::Value* z = llvm::Constant::getNullValue(orig_ty);
            llvm::Value* tag = wrapper->getArg(arg_idx++);
            if (tag->getType() != pa.enum_tag_ty) tag = builder_.CreateIntCast(tag, pa.enum_tag_ty, false);
            call_args.push_back(builder_.CreateInsertValue(z, tag, {0u}));
        } else if (pa.mode != CAbiPass::Direct) {
            llvm::Value* ptr = wrapper->getArg(arg_idx++);
            call_args.push_back(builder_.CreateAlignedLoad(orig_ty, ptr, llvm::Align(pa.layout.align)));
        } else if (pa.pieces.empty()) {
            call_args.push_back(llvm::Constant::getNullValue(orig_ty->isVoidTy() ? i8_ty : orig_ty));
        } else if (pa.pieces.size() == 1u && pa.pieces[0].llvm_ty == orig_ty) {
            call_args.push_back(wrapper->getArg(arg_idx++));
        } else {
            uint64_t buf_sz = pa.layout.size;
            for (const auto& pc : pa.pieces) buf_sz = std::max(buf_sz, pc.offset + pc.size);
            uint64_t al = std::max<uint64_t>(8u, pa.layout.align);
            llvm::Value* slot = create_entry_alloca(wctx, llvm::ArrayType::get(i8_ty, buf_sz), al, "cabi.unpack");
            for (const auto& pc : pa.pieces) {
                llvm::Value* paddr = (pc.offset == 0u)
                                         ? slot
                                         : builder_.CreateInBoundsGEP(i8_ty, slot, llvm::ConstantInt::get(i64_ty, pc.offset));
                builder_.CreateAlignedStore(wrapper->getArg(arg_idx++), paddr, llvm::Align(1));
            }
            call_args.push_back(builder_.CreateAlignedLoad(orig_ty, slot, llvm::Align(pa.layout.align)));
        }
    }

    auto* res = builder_.CreateCall(target, call_args);
    if (ret_abi.mode == CAbiPass::Sret) {
        builder_.CreateAlignedStore(res, sret_ptr, llvm::Align(ret_abi.layout.align));
        builder_.CreateRetVoid();
    } else if (types_.is_void(fd.ret_type) || ret_abi.pieces.empty()) {
        builder_.CreateRetVoid();
    } else if (ret_abi.is_text) {
        llvm::Value* p = nullptr;
        if (!emit_string_address(wctx, {res, fd.ret_type, 0}, p, err)) return false;
        builder_.CreateRet(p);
    } else if (ret_abi.enum_tag_ty) {
        llvm::Value* tag = builder_.CreateExtractValue(res, {0u});
        if (tag->getType() != wrapper->getReturnType()) {
            tag = builder_.CreateIntCast(tag, wrapper->getReturnType(), false);
        }
        builder_.CreateRet(tag);
    } else if (wrapper->getReturnType() == res->getType()) {
        builder_.CreateRet(res);
    } else {
        uint64_t buf_sz = ret_abi.layout.size;
        for (const auto& pc : ret_abi.pieces) buf_sz = std::max(buf_sz, pc.offset + pc.size);
        uint64_t al = std::max<uint64_t>(8u, ret_abi.layout.align);
        llvm::Value* slot = create_entry_alloca(wctx, llvm::ArrayType::get(i8_ty, buf_sz), al, "cabi.retpack");
        builder_.CreateAlignedStore(res, slot, llvm::Align(ret_abi.layout.align));
        if (ret_abi.pieces.size() == 1u) {
            const auto& pc = ret_abi.pieces[0];
            llvm::Value* paddr = (pc.offset == 0u)
                                     ? slot
                                     : builder_.CreateInBoundsGEP(i8_ty, slot, llvm::ConstantInt::get(i64_ty, pc.offset));
            builder_.CreateRet(builder_.CreateAlignedLoad(pc.llvm_ty, paddr, llvm::Align(1)));
        } else {
            llvm::Value* comb = llvm::Constant::getNullValue(wrapper->getReturnType());
            for (size_t pi = 0; pi < ret_abi.pieces.size(); ++pi) {
                const auto& pc = ret_abi.pieces[pi];
                llvm::Value* paddr = (pc.offset == 0u)
                                         ? slot
                                         : builder_.CreateInBoundsGEP(i8_ty, slot, llvm::ConstantInt::get(i64_ty, pc.offset));
                llvm::Value* pv = builder_.CreateAlignedLoad(pc.llvm_ty, paddr, llvm::Align(1));
                comb = builder_.CreateInsertValue(comb, pv, {static_cast<unsigned>(pi)});
            }
            builder_.CreateRet(comb);
        }
    }

    builder_.restoreIP(saved_ip);
    return true;
}

bool PirLowerer::emit_arena_alloc(FnCtx& fctx, llvm::Value* mgr_ptr, llvm::Value* size_i64,
                                  uint64_t align, llvm::Value*& out_ptr) {
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
    auto* alloc_fn = get_runtime_fn("keel_arena_alloc", types_.ptr_type(),
                                    {types_.ptr_type(), i64_ty});
    llvm::Value* req_size = size_i64;
    if (align > 16u) {
        req_size = builder_.CreateAdd(size_i64, llvm::ConstantInt::get(i64_ty, align - 1u));
    }
    llvm::Value* raw_ptr = create_coerced_call(alloc_fn, {mgr_ptr, req_size});
    if (!raw_ptr->getType()->isPointerTy()) {
        raw_ptr = builder_.CreateIntToPtr(raw_ptr, types_.ptr_type());
    }
    if (align <= 16u) {
        out_ptr = raw_ptr;
        return true;
    }
    (void)fctx;
    auto* wty = types_.word_type();
    llvm::Value* addr = builder_.CreatePtrToInt(raw_ptr, wty);
    llvm::Value* rounded = builder_.CreateAdd(addr, llvm::ConstantInt::get(wty, align - 1u));
    llvm::Value* mask = llvm::ConstantInt::get(wty, ~static_cast<uint64_t>(align - 1u));
    out_ptr = builder_.CreateIntToPtr(builder_.CreateAnd(rounded, mask), types_.ptr_type());
    return true;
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
        out = {builder_.CreateZExt(sel, i64_ty), CBPIR_NONE, 0};
        return true;
    }
    (void)fctx;
    (void)err;
    if (val.v->getType()->isStructTy() && val.v->getType()->getStructNumElements() >= 2u) {
        auto* len = builder_.CreateExtractValue(val.v, {1u});
        if (len->getType() != i64_ty) len = builder_.CreateZExt(len, i64_ty);
        out = {len, CBPIR_NONE, 0};
        return true;
    }
    out = {llvm::ConstantInt::get(i64_ty, 0), CBPIR_NONE, 0};
    return true;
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
        out = {builder_.CreateICmpEQ(a.v, b.v), CBPIR_NONE, 0};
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
    if (const auto* t = types_.raw_type(a.type_id);
        t && (t->kind == CBPIR_TY_ENUM || t->kind == CBPIR_TY_ERRUNION ||
              t->kind == CBPIR_TY_OPT || t->kind == CBPIR_TY_RES)) {
        auto* t0 = builder_.CreateExtractValue(a.v, {0u});
        auto* t1 = builder_.CreateExtractValue(b.v, {0u});
        out = {builder_.CreateICmpEQ(t0, t1), CBPIR_NONE, 0};
        return true;
    }
    out = {llvm::ConstantInt::getFalse(ctx_), CBPIR_NONE, 0};
    return true;
}

bool PirLowerer::emit_binary(FnCtx& fctx, const CbpirInst& ins, const PirVal& lhs_in,
                             const PirVal& rhs_in, PirVal& out, std::string& err) {
    PirVal lhs = lhs_in;
    PirVal rhs = rhs_in;
    if (lhs.v && rhs.v && lhs.v->getType() != rhs.v->getType()) {
        if (!coerce_val(fctx, rhs, lhs.type_id, rhs, err)) return false;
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
        // Raw SSA with explicit nuw/nsw or checked arithmetic with overflow trap
        const bool has_nuw = (ins.flags & CBPIR_IF_NUW) != 0u;
        const bool has_nsw = (ins.flags & CBPIR_IF_NSW) != 0u;
        if (fctx.is_raw_ssa || has_nuw || has_nsw) {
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
        if (!fctx.is_raw_ssa) {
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
        if (!fctx.is_raw_ssa) {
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
        out = {builder_.CreateCall(fn, {a.v, a.v, b.v}), ins.type_id, 0};
        return true;
    }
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
                (name == "println" || name == "keel_println" || name == "print_str" ||
                 name == "keel_print_str" || name == "trap" || name == "keel_trap")) {
                if (!emit_string_as_cstr(fctx, av, v, err)) return false;
            }
            args.push_back(v);
            arg_tys.push_back(v->getType());
        }
        std::string sym(name);
        if (!starts_with(sym, "keel_") && !starts_with(sym, "llvm.") &&
            (sym == "println" || sym == "print_str" || sym == "print_i64" ||
             sym == "print_bool" || sym == "print_f64" || sym == "trap" ||
             sym == "assert_eq" || sym == "arena_create" || sym == "arena_destroy" ||
             sym == "arena_used" || sym == "arena_live")) {
            sym = "keel_" + sym;
        }
        llvm::Type* rty = types_.get_type(ins.type_id, err);
        if (!rty) return false;
        auto* fn = get_runtime_fn(sym, rty, arg_tys);
        auto* call = builder_.CreateCall(fn, args);
        if (sym == "keel_trap") {
            builder_.CreateUnreachable();
            out = {nullptr, ins.type_id, 0};
            return true;
        }
        out = {rty->isVoidTy() ? nullptr : static_cast<llvm::Value*>(call), ins.type_id, 0};
        return true;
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
    if ((cf.flags & CBPIR_FN_EXTERN) != 0u) {
        if (cname == "keel_str_byte_len" || cname == "keel_str_address" ||
            cname == "keel_str_eq_cstr" || cname == "keel_str_byte_at" ||
            cname == "keel_str_slice_cstr" || cname == "keel_str_slice_bytes") {
            return emit_text_ffi(fctx, cname, ins, out, err);
        }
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

    llvm::SmallVector<llvm::Value*, 8> call_args;
    PirPlace dps_slot{};
    if (dps_sret) {
        dps_slot = alloc_local(fctx, cf.ret_type, err, "dps.ret");
        if (!dps_slot.ptr) return false;
        call_args.push_back(dps_slot.ptr);
    }

    for (uint32_t i = 0; i < ins.op1; ++i) {
        uint32_t arg_id = view_.extra_u32[ins.op0 + i];
        if (i == 0u && borrowed) {
            PirPlace pl{};
            if (eval_place(fctx, arg_id, pl, err)) {
                call_args.push_back(pl.ptr);
                continue;
            }
            err.clear();
            PirVal v{};
            if (!eval_val(fctx, arg_id, v, err)) return false;
            if (v.v->getType()->isPointerTy()) {
                call_args.push_back(v.v);
            } else {
                PirPlace tmp = alloc_local(fctx, v.type_id, err, "self.tmp");
                if (!tmp.ptr) return false;
                builder_.CreateAlignedStore(v.v, tmp.ptr, llvm::Align(tmp.align));
                call_args.push_back(tmp.ptr);
            }
            continue;
        }
        PirVal av{};
        if (!eval_val(fctx, arg_id, av, err)) return false;
        if (i < cf.params_len) {
            uint32_t expected_tid = view_.fields[cf.params_start + i].type_id;
            if (!coerce_val(fctx, av, expected_tid, av, err)) return false;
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

    auto* call = builder_.CreateCall(callee, call_args);
    if (dps_sret) {
        llvm::Type* sret_ty = types_.get_type(cf.ret_type, err);
        call->addParamAttr(0, llvm::Attribute::NoAlias);
        call->addParamAttr(0, llvm::Attribute::WriteOnly);
        call->addParamAttr(0, llvm::Attribute::getWithStructRetType(ctx_, sret_ty));
        if (dps_slot.align > 1u) {
            call->addParamAttr(0, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(dps_slot.align)));
        }
        auto* loaded = builder_.CreateAlignedLoad(sret_ty, dps_slot.ptr, llvm::Align(dps_slot.align));
        out = {loaded, ins.type_id != CBPIR_NONE ? ins.type_id : cf.ret_type, 0};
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
    out = {call, ins.type_id != CBPIR_NONE ? ins.type_id : cf.ret_type, 0};
    return true;
}

bool PirLowerer::emit_invoke(FnCtx& fctx, const CbpirInst& ins, PirVal& out, std::string& err) {
    if (static_cast<size_t>(ins.op0) + static_cast<size_t>(ins.op1) > view_.extra_u32_count) {
        err = "cbpir: invoke args out of bounds";
        return false;
    }
    PirVal callable{};
    if (!eval_val(fctx, ins.op2, callable, err)) return false;

    llvm::SmallVector<llvm::Value*, 8> args;
    llvm::SmallVector<llvm::Type*, 8> arg_tys;
    for (uint32_t i = 0; i < ins.op1; ++i) {
        PirVal av{};
        if (!eval_val(fctx, view_.extra_u32[ins.op0 + i], av, err)) return false;
        args.push_back(av.v);
        arg_tys.push_back(av.v->getType());
    }

    llvm::Type* ret_ty = types_.get_type(ins.type_id, err);
    if (!ret_ty) return false;
    const bool dyn_sync = (ins.flags & CBPIR_IF_DYN_SYNC) != 0u;

    const auto* ct = types_.raw_type(callable.type_id);
    if (callable.v->getType()->isPointerTy() || (ct && ct->kind == CBPIR_TY_FNPTR)) {
        auto* ft = llvm::FunctionType::get(ret_ty, arg_tys, false);
        auto* call = builder_.CreateCall(ft, callable.v, args);
        if (dyn_sync) call->addFnAttr(llvm::Attribute::get(ctx_, "keel.dyn_sync"));
        out = {ret_ty->isVoidTy() ? nullptr : static_cast<llvm::Value*>(call), ins.type_id, 0};
        return true;
    }

    // Closure { fn_ptr, env_ptr } (matches llvm_lower_expr.kova:799-820)
    auto* entry_ptr = builder_.CreateExtractValue(callable.v, {0u});
    auto* env_ptr = builder_.CreateExtractValue(callable.v, {1u});
    auto* has_env = builder_.CreateICmpNE(env_ptr, llvm::ConstantPointerNull::get(types_.ptr_type()));

    PirPlace res_slot{};
    if (!ret_ty->isVoidTy()) {
        res_slot = alloc_local(fctx, ins.type_id, err, "invoke.res");
        if (!res_slot.ptr) return false;
    }

    auto* cap_bb = llvm::BasicBlock::Create(ctx_, "inv.cap." + std::to_string(fctx.tmp_counter++), fctx.fn);
    auto* plain_bb = llvm::BasicBlock::Create(ctx_, "inv.plain." + std::to_string(fctx.tmp_counter++), fctx.fn);
    auto* join_bb = llvm::BasicBlock::Create(ctx_, "inv.join." + std::to_string(fctx.tmp_counter++), fctx.fn);
    builder_.CreateCondBr(has_env, cap_bb, plain_bb);

    // Captured path: prepend env_ptr
    builder_.SetInsertPoint(cap_bb);
    llvm::SmallVector<llvm::Type*, 8> cap_tys;
    llvm::SmallVector<llvm::Value*, 8> cap_args;
    cap_tys.push_back(types_.ptr_type());
    cap_args.push_back(env_ptr);
    cap_tys.append(arg_tys.begin(), arg_tys.end());
    cap_args.append(args.begin(), args.end());
    auto* cap_ft = llvm::FunctionType::get(ret_ty, cap_tys, false);
    auto* cap_call = builder_.CreateCall(cap_ft, entry_ptr, cap_args);
    if (dyn_sync) cap_call->addFnAttr(llvm::Attribute::get(ctx_, "keel.dyn_sync"));
    if (!ret_ty->isVoidTy()) {
        builder_.CreateAlignedStore(cap_call, res_slot.ptr, llvm::Align(res_slot.align));
    }
    builder_.CreateBr(join_bb);

    // Plain path: no env_ptr
    builder_.SetInsertPoint(plain_bb);
    auto* plain_ft = llvm::FunctionType::get(ret_ty, arg_tys, false);
    auto* plain_call = builder_.CreateCall(plain_ft, entry_ptr, args);
    if (dyn_sync) plain_call->addFnAttr(llvm::Attribute::get(ctx_, "keel.dyn_sync"));
    if (!ret_ty->isVoidTy()) {
        builder_.CreateAlignedStore(plain_call, res_slot.ptr, llvm::Align(res_slot.align));
    }
    builder_.CreateBr(join_bb);

    builder_.SetInsertPoint(join_bb);
    if (ret_ty->isVoidTy()) {
        out = {nullptr, ins.type_id, 0};
    } else {
        auto* loaded = builder_.CreateAlignedLoad(ret_ty, res_slot.ptr, llvm::Align(res_slot.align));
        out = {loaded, ins.type_id, 0};
    }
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
        out = {zero, res_tid, 0};
        return true;
    }
    if (wrap_kind == CBPIR_WRAP_SOME) {
        if (types_.is_nullable_opt(res_tid)) {
            out = {payload.v ? payload.v : zero, res_tid, 0};
            return true;
        }
        llvm::Value* v = builder_.CreateInsertValue(zero, llvm::ConstantInt::getTrue(ctx_), {0u});
        if (payload.v) {
            v = builder_.CreateInsertValue(v, payload.v, {1u});
        }
        out = {v, res_tid, 0};
        return true;
    }
    if (wrap_kind == CBPIR_WRAP_OK) {
        llvm::Value* v = builder_.CreateInsertValue(zero, llvm::ConstantInt::getTrue(ctx_), {0u});
        if (payload.v) {
            v = builder_.CreateInsertValue(v, payload.v, {1u});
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

bool PirLowerer::emit_cleanups_to(FnCtx& fctx, size_t base_depth, std::string& err) {
    llvm::Value* prev_shield = nullptr;
    llvm::Value* saved_cancelled = fctx.cleanup_cancelled;
    const bool saved_shield_flag = fctx.shield_cleanup;
    llvm::Value* active_cancelled = saved_cancelled;

    for (size_t i = fctx.cleanups.size(); i > base_depth && !is_block_terminated(); --i) {
        const PirCleanupEntry c = fctx.cleanups[i - 1];
        if (c.kind == PirCleanupEntry::Kind::MemPop) {
            auto* fn = get_runtime_fn("keel_mem_pop", llvm::Type::getVoidTy(ctx_), {});
            builder_.CreateCall(fn, {});
        } else if (c.kind == PirCleanupEntry::Kind::CtxPop) {
            auto* fn = get_runtime_fn("keel_evidence_ctx_pop", llvm::Type::getVoidTy(ctx_),
                                      {types_.ptr_type(), types_.ptr_type()});
            builder_.CreateCall(fn, {c.arg0, c.arg1});
        } else if (c.kind == PirCleanupEntry::Kind::BufFree) {
            auto* fn = get_runtime_fn("keel_buf_free", llvm::Type::getVoidTy(ctx_),
                                      {llvm::Type::getInt64Ty(ctx_)});
            builder_.CreateCall(fn, {c.arg0});
        } else if (c.kind == PirCleanupEntry::Kind::DeferBlock && c.defer_block != CBPIR_NONE) {
            if (!prev_shield && saved_shield_flag && !config_.is_wasm) {
                if (auto* is_canc = mod_.getFunction("keel_task_is_cancelled")) {
                    active_cancelled = create_coerced_call(is_canc, {});
                    if (!active_cancelled->getType()->isIntegerTy(1)) {
                        active_cancelled = builder_.CreateICmpNE(
                            active_cancelled, llvm::ConstantInt::get(active_cancelled->getType(), 0));
                    }
                }
                auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
                auto* enter_fn = get_runtime_fn("keel_cancel_shield_enter", i64_ty, {i64_ty});
                auto* enter_call = create_coerced_call(enter_fn, {llvm::ConstantInt::get(i64_ty, -1)});
                enter_call->addFnAttr(llvm::Attribute::get(ctx_, "keel.cleanup.enter"));
                prev_shield = enter_call;
            }
            const size_t saved_locals = fctx.locals.size();
            const size_t saved_cleanups = fctx.cleanups.size();
            fctx.shield_cleanup = false;
            fctx.cleanup_cancelled = active_cancelled;
            const bool ok = lower_structured_block(fctx, c.defer_block, nullptr, err);
            fctx.cleanup_cancelled = saved_cancelled;
            fctx.shield_cleanup = saved_shield_flag;
            if (!ok) return false;
            fctx.cleanups.resize(saved_cleanups);
            fctx.locals.resize(saved_locals);
        }
    }
    if (prev_shield && !is_block_terminated()) {
        auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
        auto* leave_fn = get_runtime_fn("keel_cancel_shield_leave", llvm::Type::getVoidTy(ctx_), {i64_ty});
        auto* leave_call = create_coerced_call(leave_fn, {prev_shield});
        leave_call->addFnAttr(llvm::Attribute::get(ctx_, "keel.cleanup.leave"));
    }
    return true;
}

bool PirLowerer::emit_return(FnCtx& fctx, const PirVal& val, bool run_cleanups, std::string& err) {
    if (is_block_terminated()) return true;
    const auto& fd = view_.funcs[fctx.fn_id];
    PirVal coerced = val;
    if (!types_.is_void(fd.ret_type)) {
        if (!coerce_val(fctx, val, fd.ret_type, coerced, err)) return false;
    }
    if (run_cleanups) {
        if (!emit_cleanups_to(fctx, 0u, err)) return false;
        if (is_block_terminated()) return true;
    }
    if (fctx.profile_start) {
        auto* leave = get_runtime_fn("keel_bench_profile_leave", llvm::Type::getVoidTy(ctx_),
                                     {types_.ptr_type(), llvm::Type::getInt64Ty(ctx_)});
        builder_.CreateCall(leave, {fctx.fn, fctx.profile_start});
    }
    if (fctx.is_dps_sret) {
        PirTypeLayout layout{};
        if (!types_.get_layout(fd.ret_type, layout, err)) return false;
        builder_.CreateAlignedStore(coerced.v, fctx.dps_out_ptr, llvm::Align(std::max<uint64_t>(1u, layout.align)));
        builder_.CreateRetVoid();
        return true;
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
            if (!eval_val(fctx, ins.op0, bv, err)) return false;
            const auto* bt = types_.raw_type(bv.type_id);
            if (bt && (bt->kind == CBPIR_TY_REF || bt->kind == CBPIR_TY_PTR || bt->kind == CBPIR_TY_PTR_MUT)) {
                base = {bv.v, bt->first, 1u};
            } else {
                base = alloc_local(fctx, bv.type_id, err, "fld.tmp");
                if (!base.ptr) return false;
                builder_.CreateAlignedStore(bv.v, base.ptr, llvm::Align(base.align));
            }
        } else if (const auto* bt = types_.raw_type(base.type_id);
                   bt && (bt->kind == CBPIR_TY_REF || bt->kind == CBPIR_TY_PTR || bt->kind == CBPIR_TY_PTR_MUT)) {
            auto* ptr_val = builder_.CreateAlignedLoad(types_.ptr_type(), base.ptr, llvm::Align(base.align));
            base = {ptr_val, bt->first, 1u};
        }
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
        llvm::Type* struct_ty = types_.get_type(base.type_id, err);
        if (!struct_ty) return false;
        llvm::SmallVector<llvm::Value*, 3> gep_idx;
        auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
        gep_idx.push_back(llvm::ConstantInt::get(i32_ty, 0));
        if (fld->custom_layout) gep_idx.push_back(llvm::ConstantInt::get(i32_ty, 0));
        gep_idx.push_back(llvm::ConstantInt::get(i32_ty, fld->phys_index));
        auto* fptr = builder_.CreateInBoundsGEP(struct_ty, base.ptr, gep_idx);
        out = {fptr, fld->type_id, fld->field_align};
        return true;
    }
    if (ins.opcode == CBPIR_OP_SLICE_INDEX) {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 2u) { err = "cbpir: SLICE_INDEX place requires slice and index"; return false; }
        PirVal sv{}, idx{};
        if (!eval_val(fctx, targs[0].payload, sv, err)) return false;
        if (!eval_val(fctx, targs[1].payload, idx, err)) return false;
        PirVal len{};
        if (!emit_slice_len(fctx, sv, len, err)) return false;
        llvm::Value* idx_i64 = (idx.v->getType() == len.v->getType())
                                   ? idx.v
                                   : builder_.CreateIntCast(idx.v, len.v->getType(), true);
        auto* oob = builder_.CreateICmpUGE(idx_i64, len.v);
        emit_trap_if(fctx, oob, 2, "slice index out of bounds");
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
        }
        auto* gep = builder_.CreateInBoundsGEP(elem_ty, base_ptr,
                                               {builder_.CreateIntCast(idx_i64, types_.word_type(), false)});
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
        if (!eval_place(fctx, targs[0].payload, base, err)) return false;
        PirVal idx{};
        if (!eval_val(fctx, targs[1].payload, idx, err)) return false;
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
        llvm::Value* idx_i64 = (idx.v->getType() == i64_ty) ? idx.v : builder_.CreateIntCast(idx.v, i64_ty, true);
        auto* oob = builder_.CreateICmpUGE(idx_i64, llvm::ConstantInt::get(i64_ty, arr_len));
        emit_trap_if(fctx, oob, 2, "fixed array index is out of bounds");
        auto* gep = builder_.CreateInBoundsGEP(
            arr_ty, base.ptr, {llvm::ConstantInt::get(i64_ty, 0), idx_i64});
        PirTypeLayout el{};
        uint64_t ealign = 1u;
        if (types_.get_layout(elem_tid, el, err)) ealign = std::max<uint64_t>(1u, el.align);
        else err.clear();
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

bool PirLowerer::eval_val(FnCtx& fctx, uint32_t val_or_inst_id, PirVal& out, std::string& err) {
    if (val_or_inst_id == CBPIR_NONE) {
        out = {nullptr, CBPIR_NONE, 0};
        return true;
    }
    // Check already-materialized SSA values first.
    if (val_or_inst_id < fctx.ssa_vals.size() && fctx.ssa_vals[val_or_inst_id]) {
        out = {fctx.ssa_vals[val_or_inst_id], fctx.ssa_types[val_or_inst_id], 0};
        return true;
    }
    uint32_t inst_local = val_or_inst_id;
    if (val_or_inst_id < fctx.result_to_inst.size() && fctx.result_to_inst[val_or_inst_id] != CBPIR_NONE) {
        inst_local = fctx.result_to_inst[val_or_inst_id];
        if (inst_local < fctx.ssa_vals.size() && fctx.ssa_vals[inst_local]) {
            out = {fctx.ssa_vals[inst_local], fctx.ssa_types[inst_local], 0};
            return true;
        }
    }
    if (inst_local >= fctx.pod->insts_len) {
        err = "cbpir: operand inst/value id " + std::to_string(val_or_inst_id) +
              " out of bounds (insts_len=" + std::to_string(fctx.pod->insts_len) +
              ", op=" + std::to_string(fctx.cur_opcode) +
              ", at=" + std::to_string(fctx.cur_inst_local) + ") in fn " +
              std::string(fctx.fn ? fctx.fn->getName() : "<null>");
        return false;
    }
    return lower_stmt_or_expr(fctx, inst_local, /*as_stmt=*/false, out, err);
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
               st->kind == CBPIR_TY_RES || (st->kind == CBPIR_TY_OPT && !types_.is_nullable_opt(scrutinee.type_id)))) {
        tag_val = builder_.CreateExtractValue(scrutinee.v, {0u});
    } else if (st && st->kind == CBPIR_TY_OPT && types_.is_nullable_opt(scrutinee.type_id)) {
        const auto* inner = types_.raw_type(st->first);
        if (inner && inner->kind == CBPIR_TY_DYN) {
            auto* vt = builder_.CreateExtractValue(scrutinee.v, {1u});
            tag_val = builder_.CreateICmpNE(vt, llvm::ConstantPointerNull::get(types_.ptr_type()));
        } else {
            tag_val = builder_.CreateICmpNE(scrutinee.v, llvm::ConstantPointerNull::get(types_.ptr_type()));
        }
    }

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

        if (pat_kind == CBPIR_PAT_DEFAULT || pat_kind == CBPIR_PAT_NONE) {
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
            builder_.CreateCondBr(cond, arm_bb, next_bb);
        }

        builder_.SetInsertPoint(arm_bb);
        const size_t saved_locals = fctx.locals.size();
        const size_t saved_cleanups = fctx.cleanups.size();
        if (!bindings.empty() && st) {
            if (pat_kind == CBPIR_PAT_SOME && st->kind == CBPIR_TY_OPT) {
                uint32_t ok_tid = st->first;
                llvm::Value* payload = types_.is_nullable_opt(scrutinee.type_id)
                                           ? scrutinee.v
                                           : builder_.CreateExtractValue(scrutinee.v, {1u});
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

        if (!next_bb) break; // default arm terminates dispatch
        builder_.SetInsertPoint(next_bb);
    }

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

bool PirLowerer::lower_stmt_or_expr(FnCtx& fctx, uint32_t inst_local, bool as_stmt,
                                    PirVal& out, std::string& err) {
    if (is_block_terminated()) {
        out = {};
        return true;
    }
    if (inst_local >= fctx.pod->insts_len) {
        err = "cbpir: instruction index " + std::to_string(inst_local) + " out of bounds (insts_len=" +
              std::to_string(fctx.pod->insts_len) + ") in fn " +
              std::string(fctx.fn ? fctx.fn->getName() : "<null>");
        return false;
    }
    const auto& ins = view_.insts[fctx.pod->insts_start + inst_local];
    const uint16_t prev_op = fctx.cur_opcode;
    const uint32_t prev_loc = fctx.cur_inst_local;
    fctx.cur_opcode = ins.opcode;
    fctx.cur_inst_local = inst_local;
    struct OpcodeGuard {
        FnCtx& ctx; uint16_t op; uint32_t loc;
        ~OpcodeGuard() { ctx.cur_opcode = op; ctx.cur_inst_local = loc; }
    } op_guard{fctx, prev_op, prev_loc};
    dwarf_.set_span_location(builder_, fctx.sp, fctx.fn_file_id, *fctx.pod, ins.span_id);

    auto record_ssa = [&](const PirVal& v) {
        out = v;
        if (as_stmt || fctx.is_raw_ssa) {
            if (inst_local < fctx.ssa_vals.size() && v.v) {
                fctx.ssa_vals[inst_local] = v.v;
                fctx.ssa_types[inst_local] = v.type_id;
            }
        }
    };

    switch (ins.opcode) {
    case CBPIR_OP_NOP:
    case CBPIR_OP_BLOCK:
    case CBPIR_OP_VOID_VAL:
        out = {nullptr, CBPIR_NONE, 0};
        return true;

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
        if (types_.is_text(tid)) {
            if (c.bits_or_off + c.len_or_hi > view_.strtab_len) {
                err = "cbpir: string constant out of strtab bounds";
                return false;
            }
            std::string_view raw(view_.strtab + c.bits_or_off, c.len_or_hi);
            record_ssa({make_keel_text_constant(raw), tid, 0});
            return true;
        }
        llvm::Type* ty = types_.get_type(tid, err);
        if (!ty) return false;
        if (ty->isVoidTy()) {
            record_ssa({nullptr, tid, 0});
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
            uint64_t align = 1u;
            if (val.type_id != CBPIR_NONE) {
                PirTypeLayout l{};
                if (types_.get_layout(val.type_id, l, err)) align = std::max<uint64_t>(1u, l.align);
            }
            auto* st = builder_.CreateAlignedStore(val.v, addr.v, llvm::Align(align));
            if ((ins.flags & CBPIR_IF_VOLATILE) != 0u) st->setVolatile(true);
            if (fctx.stack_slots.count(addr.v)) attach_stack_md(st, addr.v);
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
        if (!eval_place(fctx, inst_local, pl, err)) return false;
        llvm::Type* ty = types_.get_type(pl.type_id, err);
        if (!ty || ty->isVoidTy()) { out = {}; return true; }
        auto* ld = builder_.CreateAlignedLoad(ty, pl.ptr, llvm::Align(pl.align));
        record_ssa({ld, pl.type_id, 0});
        return true;
    }

    case CBPIR_OP_ADDR_LOCAL: {
        PirPlace pl{};
        if (find_local(fctx, ins.op0, pl)) {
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
        if (!eval_val(fctx, ins.op1, b, err)) return false;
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
        if (!dst_ty) return false;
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

    case CBPIR_OP_VAR: {
        PirPlace pl{};
        if (!find_local(fctx, ins.op0, pl)) {
            err = "cbpir: unknown local variable '" + std::string(view_.sym_str(ins.op0)) + "'";
            return false;
        }
        llvm::Type* ty = types_.get_type(pl.type_id, err);
        if (!ty || ty->isVoidTy()) { out = {}; return true; }
        auto* ld = builder_.CreateAlignedLoad(ty, pl.ptr, llvm::Align(pl.align));
        attach_nonnull_if_ref(ld, pl.type_id);
        if (fctx.stack_slots.count(pl.ptr)) attach_stack_md(ld, pl.ptr);
        record_ssa({ld, pl.type_id, 0});
        return true;
    }

    case CBPIR_OP_LET: {
        PirVal init{};
        if (!eval_val(fctx, ins.op1, init, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        uint32_t bind_tid = (ins.op2 != CBPIR_NONE) ? ins.op2 : init.type_id;
        if (!bind_local(fctx, ins.op0, bind_tid, init, err)) return false;
        out = {};
        return true;
    }

    case CBPIR_OP_SET: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 2u) { err = "cbpir: SET requires 2 args"; return false; }
        PirPlace pl{};
        if (targs[0].tag == CBPIR_XTAG_SYM || targs[0].tag == CBPIR_XTAG_BINDING) {
            if (!find_local(fctx, targs[0].payload, pl)) {
                err = "cbpir: SET target local not found: " + std::string(view_.sym_str(targs[0].payload));
                return false;
            }
        } else {
            if (!eval_place(fctx, targs[0].payload, pl, err)) return false;
        }
        PirVal rhs{};
        if (!eval_val(fctx, targs[1].payload, rhs, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        PirVal coerced{};
        if (!coerce_val(fctx, rhs, pl.type_id, coerced, err)) return false;
        auto* st = builder_.CreateAlignedStore(coerced.v, pl.ptr, llvm::Align(pl.align));
        if (fctx.stack_slots.count(pl.ptr)) attach_stack_md(st, pl.ptr);
        out = {};
        return true;
    }

    case CBPIR_OP_UPDATE: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        size_t idx = (targs.size() >= 3u && targs[0].tag == CBPIR_XTAG_SYM) ? 1u : 0u;
        if (targs.size() < idx + 2u) { err = "cbpir: UPDATE requires place and rhs"; return false; }
        PirPlace pl{};
        if (targs[idx].tag == CBPIR_XTAG_SYM || targs[idx].tag == CBPIR_XTAG_BINDING) {
            if (!find_local(fctx, targs[idx].payload, pl)) {
                err = "cbpir: UPDATE target not found: " + std::string(view_.sym_str(targs[idx].payload));
                return false;
            }
        } else {
            if (!eval_place(fctx, targs[idx].payload, pl, err)) return false;
        }
        llvm::Type* pty = types_.get_type(pl.type_id, err);
        auto* cur_ld = builder_.CreateAlignedLoad(pty, pl.ptr, llvm::Align(pl.align));
        PirVal lhs{cur_ld, pl.type_id, 0};
        PirVal rhs{};
        if (!eval_val(fctx, targs[idx + 1u].payload, rhs, err)) return false;
        uint16_t bin_op = CBPIR_OP_ADD;
        switch (ins.op2) {
        case CBPIR_UPD_ADD: bin_op = CBPIR_OP_ADD; break;
        case CBPIR_UPD_SUB: bin_op = CBPIR_OP_SUB; break;
        case CBPIR_UPD_MUL: bin_op = CBPIR_OP_MUL; break;
        case CBPIR_UPD_DIV: bin_op = CBPIR_OP_DIV; break;
        case CBPIR_UPD_REM: bin_op = CBPIR_OP_REM; break;
        case CBPIR_UPD_AND: bin_op = CBPIR_OP_BIT_AND; break;
        case CBPIR_UPD_OR:  bin_op = CBPIR_OP_BIT_OR; break;
        case CBPIR_UPD_XOR: bin_op = CBPIR_OP_BIT_XOR; break;
        case CBPIR_UPD_SHL: bin_op = CBPIR_OP_SHL; break;
        case CBPIR_UPD_SHR: bin_op = CBPIR_OP_SHR; break;
        default: break;
        }
        CbpirInst bin = ins;
        bin.opcode = bin_op;
        bin.type_id = pl.type_id;
        PirVal updated{};
        if (!emit_binary(fctx, bin, lhs, rhs, updated, err)) return false;
        auto* st = builder_.CreateAlignedStore(updated.v, pl.ptr, llvm::Align(pl.align));
        if (fctx.stack_slots.count(pl.ptr)) attach_stack_md(st, pl.ptr);
        out = {};
        return true;
    }

    case CBPIR_OP_EXPR_STMT: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        for (const auto& a : targs) {
            if (a.tag == CBPIR_XTAG_VALUE) {
                PirVal tmp{};
                if (!eval_val(fctx, a.payload, tmp, err)) return false;
            }
        }
        out = {};
        return true;
    }

    case CBPIR_OP_DEFER: {
        fctx.cleanups.push_back({ins.op0, fctx.locals.size(), PirCleanupEntry::Kind::DeferBlock, nullptr, nullptr});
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
            out = {};
            return true;
        }
        // Structured IF statement
        auto* yes_bb = llvm::BasicBlock::Create(ctx_, "if.then." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* no_bb = llvm::BasicBlock::Create(ctx_, "if.else." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* join_bb = llvm::BasicBlock::Create(ctx_, "if.end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* br = builder_.CreateCondBr(cond.v, yes_bb, no_bb);
        attach_branch_weights(br, cond.likelihood);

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
        builder_.CreateBr(head_bb);

        builder_.SetInsertPoint(head_bb);
        PirVal cond{};
        if (!eval_val(fctx, targs[0].payload, cond, err)) return false;
        if (!is_block_terminated()) {
            auto* br = builder_.CreateCondBr(cond.v, body_bb, exit_bb);
            attach_branch_weights(br, cond.likelihood);
        }

        fctx.loops.push_back({head_bb, exit_bb, fctx.cleanups.size(), nullptr, CBPIR_NONE});
        builder_.SetInsertPoint(body_bb);
        if (targs[1].tag == CBPIR_XTAG_BLOCK) {
            if (!lower_structured_block(fctx, targs[1].payload, nullptr, err)) return false;
        }
        if (!is_block_terminated()) builder_.CreateBr(head_bb);
        fctx.loops.pop_back();

        builder_.SetInsertPoint(exit_bb);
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
        llvm::Value* end_val = end_v.v;
        if (end_val && end_val->getType() != idx_ty && idx_ty->isIntegerTy() && end_val->getType()->isIntegerTy()) {
            end_val = builder_.CreateIntCast(end_val, idx_ty, !is_unsigned);
        }
        llvm::Value* slot = create_entry_alloca(fctx, idx_ty, 8, "for.idx");
        builder_.CreateAlignedStore(start_v.v, slot, llvm::Align(8));

        auto* head_bb = llvm::BasicBlock::Create(ctx_, "for.head." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* body_bb = llvm::BasicBlock::Create(ctx_, "for.body." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* step_bb = llvm::BasicBlock::Create(ctx_, "for.step." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* exit_bb = llvm::BasicBlock::Create(ctx_, "for.end." + std::to_string(fctx.tmp_counter++), fctx.fn);
        builder_.CreateBr(head_bb);

        builder_.SetInsertPoint(head_bb);
        auto* cur = builder_.CreateAlignedLoad(idx_ty, slot, llvm::Align(8));
        llvm::Value* cond = nullptr;
        if (inclusive) {
            cond = is_unsigned ? builder_.CreateICmpULE(cur, end_val) : builder_.CreateICmpSLE(cur, end_val);
        } else {
            cond = is_unsigned ? builder_.CreateICmpULT(cur, end_val) : builder_.CreateICmpSLT(cur, end_val);
        }
        builder_.CreateCondBr(cond, body_bb, exit_bb);

        const size_t saved_locals = fctx.locals.size();
        fctx.locals.push_back({bind_sym, bind_tid, slot, 8u});
        fctx.loops.push_back({step_bb, exit_bb, fctx.cleanups.size(), nullptr, CBPIR_NONE});
        builder_.SetInsertPoint(body_bb);
        if (body_blk != CBPIR_NONE) {
            if (!lower_structured_block(fctx, body_blk, nullptr, err)) return false;
        }
        if (!is_block_terminated()) builder_.CreateBr(step_bb);
        fctx.loops.pop_back();
        fctx.locals.resize(saved_locals);

        builder_.SetInsertPoint(step_bb);
        auto* cur2 = builder_.CreateAlignedLoad(idx_ty, slot, llvm::Align(8));
        if (inclusive) {
            auto* done = builder_.CreateICmpEQ(cur2, end_val);
            auto* inc_bb = llvm::BasicBlock::Create(ctx_, "for.inc." + std::to_string(fctx.tmp_counter++), fctx.fn);
            builder_.CreateCondBr(done, exit_bb, inc_bb);
            builder_.SetInsertPoint(inc_bb);
            auto* next = builder_.CreateAdd(cur2, llvm::ConstantInt::get(idx_ty, 1));
            builder_.CreateAlignedStore(next, slot, llvm::Align(8));
            builder_.CreateBr(head_bb);
        } else {
            auto* next = builder_.CreateAdd(cur2, llvm::ConstantInt::get(idx_ty, 1));
            builder_.CreateAlignedStore(next, slot, llvm::Align(8));
            builder_.CreateBr(head_bb);
        }

        builder_.SetInsertPoint(exit_bb);
        out = {};
        return true;
    }

    case CBPIR_OP_BREAK: {
        if (fctx.loops.empty()) { err = "cbpir: BREAK outside loop"; return false; }
        const auto loop = fctx.loops.back();
        if (!emit_cleanups_to(fctx, loop.cleanup_depth, err)) return false;
        if (!is_block_terminated()) builder_.CreateBr(loop.break_bb);
        out = {};
        return true;
    }

    case CBPIR_OP_CONTINUE: {
        if (fctx.loops.empty()) { err = "cbpir: CONTINUE outside loop"; return false; }
        const auto loop = fctx.loops.back();
        if (!emit_cleanups_to(fctx, loop.cleanup_depth, err)) return false;
        if (!is_block_terminated()) builder_.CreateBr(loop.cont_bb);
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
        const bool is_opt = (ins.opcode == CBPIR_OP_ORELSE);
        const auto* vt = types_.raw_type(val.type_id);
        uint32_t ok_tid = vt ? vt->first : ins.type_id;
        uint32_t err_tid = (vt && !is_opt) ? vt->second : CBPIR_NONE;

        llvm::Value* present = nullptr;
        if (is_opt && types_.is_nullable_opt(val.type_id)) {
            const auto* inner = types_.raw_type(ok_tid);
            llvm::Value* p = (inner && inner->kind == CBPIR_TY_DYN)
                ? builder_.CreateExtractValue(val.v, {1u})
                : val.v;
            present = builder_.CreateICmpNE(p, llvm::ConstantPointerNull::get(types_.ptr_type()));
        } else {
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

        builder_.SetInsertPoint(no_bb);
        if (ins.opcode == CBPIR_OP_TRY) {
            if (targs.size() >= 2u && targs[1].tag == CBPIR_XTAG_VALUE) {
                PirVal hook{};
                if (!eval_val(fctx, targs[1].payload, hook, err)) return false;
            }
            PirVal err_val{builder_.CreateExtractValue(val.v, {2u}), err_tid, 0};
            PirVal wrapped{};
            if (!emit_wrap(fctx, CBPIR_WRAP_ERR, view_.funcs[fctx.fn_id].ret_type, err_val, wrapped, err)) {
                return false;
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
            llvm::Value* payload = (is_opt && types_.is_nullable_opt(val.type_id))
                ? val.v
                : builder_.CreateExtractValue(val.v, {1u});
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

    case CBPIR_OP_AGGREGATE: {
        llvm::Type* agg_ty = types_.get_type(ins.type_id, err);
        if (!agg_ty) return false;
        if (static_cast<size_t>(ins.op0) + static_cast<size_t>(ins.op1) > view_.extra_u32_count) {
            err = "cbpir: AGGREGATE extra args out of bounds";
            return false;
        }
        const auto* sinfo = types_.get_struct_fields(ins.type_id, err);
        if (!sinfo) {
            err.clear();
            // Generic non-struct aggregate
            llvm::Value* acc = llvm::Constant::getNullValue(agg_ty);
            for (uint32_t i = 0; i < ins.op1; ++i) {
                PirVal fv{};
                if (!eval_val(fctx, view_.extra_u32[ins.op0 + i], fv, err)) return false;
                if (fv.v) acc = builder_.CreateInsertValue(acc, fv.v, {i});
            }
            record_ssa({acc, ins.type_id, 0});
            return true;
        }

        llvm::Value* acc = llvm::Constant::getNullValue(agg_ty);
        // Explicit tagged flag (set by cbpir_encode for `struct` intrinsic) with
        // fallback check for hand-constructed tagged blobs.
        const auto* st = types_.raw_type(ins.type_id);
        const bool is_tagged = ((ins.flags & CBPIR_IF_AUX_A) != 0u) ||
                               (ins.op1 >= 2u && st &&
                                view_.extra_u32[ins.op0] == CBPIR_XTAG_SYM &&
                                view_.extra_u32[ins.op0 + 1u] == st->name_sym &&
                                ins.op1 != sinfo->fields.size());
        if (is_tagged) {
            std::vector<TaggedArg> targs;
            if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
            for (size_t i = 1u; i + 1u < targs.size(); i += 2u) {
                std::string_view key = view_.sym_str(targs[i].payload);
                if (!key.empty() && key.back() == '=') key.remove_suffix(1);
                PirVal fv{};
                if (!eval_val(fctx, targs[i + 1u].payload, fv, err)) return false;
                for (const auto& f : sinfo->fields) {
                    if (f.name == key) {
                        PirVal coerced{};
                        if (!coerce_val(fctx, fv, f.type_id, coerced, err)) return false;
                        llvm::SmallVector<unsigned, 2> path;
                        if (f.custom_layout) path.push_back(0u);
                        path.push_back(f.phys_index);
                        if (coerced.v) acc = builder_.CreateInsertValue(acc, coerced.v, path);
                        break;
                    }
                }
            }
        } else {
            for (uint32_t i = 0; i < ins.op1 && i < sinfo->fields.size(); ++i) {
                const auto& f = sinfo->fields[i];
                PirVal fv{};
                if (!eval_val(fctx, view_.extra_u32[ins.op0 + i], fv, err)) return false;
                PirVal coerced{};
                if (!coerce_val(fctx, fv, f.type_id, coerced, err)) return false;
                llvm::SmallVector<unsigned, 2> path;
                if (f.custom_layout) path.push_back(0u);
                path.push_back(f.phys_index);
                if (coerced.v) acc = builder_.CreateInsertValue(acc, coerced.v, path);
            }
        }
        record_ssa({acc, ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_STRUCT_SPREAD: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        const auto* sinfo = types_.get_struct_fields(ins.type_id, err);
        if (!sinfo) return false;
        llvm::Type* sty = types_.get_type(ins.type_id, err);
        llvm::Value* acc = llvm::Constant::getNullValue(sty);
        size_t i = 1u;
        if ((ins.flags & CBPIR_IF_AUX_A) == 0u && i < targs.size() && targs[i].tag == CBPIR_XTAG_VALUE) {
            PirVal base{};
            if (!eval_val(fctx, targs[i].payload, base, err)) return false;
            acc = base.v;
            ++i;
        }
        while (i + 1u < targs.size()) {
            std::string_view key = view_.sym_str(targs[i].payload);
            if (!key.empty() && key.back() == '=') key.remove_suffix(1);
            PirVal fv{};
            if (!eval_val(fctx, targs[i + 1u].payload, fv, err)) return false;
            for (const auto& f : sinfo->fields) {
                if (f.name == key) {
                    PirVal coerced{};
                    if (!coerce_val(fctx, fv, f.type_id, coerced, err)) return false;
                    llvm::SmallVector<unsigned, 2> path;
                    if (f.custom_layout) path.push_back(0u);
                    path.push_back(f.phys_index);
                    if (coerced.v) acc = builder_.CreateInsertValue(acc, coerced.v, path);
                    break;
                }
            }
            i += 2u;
        }
        record_ssa({acc, ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_EXTRACT: {
        PirVal agg{};
        if (!eval_val(fctx, ins.op0, agg, err)) return false;
        record_ssa({builder_.CreateExtractValue(agg.v, {ins.op1}), ins.type_id, 0});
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
        PirPlace base_pl{};
        if (eval_place(fctx, ins.op0, base_pl, err)) {
            const auto* bt = types_.raw_type(base_pl.type_id);
            if (bt && (bt->kind == CBPIR_TY_REF || bt->kind == CBPIR_TY_PTR || bt->kind == CBPIR_TY_PTR_MUT)) {
                base_ptr = builder_.CreateAlignedLoad(types_.ptr_type(), base_pl.ptr,
                                                      llvm::Align(std::max<uint64_t>(1u, base_pl.align)));
                struct_tid = bt->first;
            } else {
                base_ptr = base_pl.ptr;
                struct_tid = base_pl.type_id;
            }
        } else {
            err.clear();
            if (!eval_val(fctx, ins.op0, base, err)) return false;
            const auto* bt = types_.raw_type(base.type_id);
            const bool is_ref = bt && (bt->kind == CBPIR_TY_REF || bt->kind == CBPIR_TY_PTR || bt->kind == CBPIR_TY_PTR_MUT);
            if (is_ref) {
                base_ptr = base.v;
                struct_tid = bt->first;
            } else {
                struct_tid = base.type_id;
            }
        }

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
        llvm::Value* res = nullptr;
        if (base_ptr) {
            llvm::Type* struct_ty = types_.get_type(struct_tid, err);
            llvm::Type* field_ty = types_.get_type(fld->type_id, err);
            if (auto* sty = llvm::dyn_cast<llvm::StructType>(struct_ty)) {
                llvm::StructType* container = sty;
                if (fld->custom_layout && container->getNumElements() > 0u) {
                    container = llvm::dyn_cast<llvm::StructType>(container->getElementType(0u));
                }
                if (container && fld->phys_index < container->getNumElements()) {
                    field_ty = container->getElementType(fld->phys_index);
                }
            }
            auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
            llvm::SmallVector<llvm::Value*, 3> idx{llvm::ConstantInt::get(i32_ty, 0)};
            if (fld->custom_layout) idx.push_back(llvm::ConstantInt::get(i32_ty, 0));
            idx.push_back(llvm::ConstantInt::get(i32_ty, fld->phys_index));
            auto* gep = builder_.CreateInBoundsGEP(struct_ty, base_ptr, idx);
            res = builder_.CreateAlignedLoad(field_ty, gep, llvm::Align(fld->field_align));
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
            builder_.CreateAlignedStore(pv.v, dst, llvm::Align(1));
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
            if (!fn_ptr) {
                std::string kname = "keel_fn_" + std::string(ename);
                fn_ptr = mod_.getFunction(kname);
            }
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

    case CBPIR_OP_FN_ADDR:
    case CBPIR_OP_ADDRESS_OF: {
        llvm::Value* fn_ptr = nullptr;
        if (ins.op0 != CBPIR_NONE && ins.op0 < funcs_.size() && funcs_[ins.op0]) {
            fn_ptr = funcs_[ins.op0];
        } else {
            uint32_t sym = (ins.opcode == CBPIR_OP_FN_ADDR) ? ins.op1 : ins.op0;
            std::string_view sname = view_.sym_str(sym);
            fn_ptr = mod_.getFunction(llvm::StringRef(sname.data(), sname.size()));
            if (!fn_ptr) {
                std::string kname = "keel_fn_" + std::string(sname);
                fn_ptr = mod_.getFunction(kname);
            }
            if (!fn_ptr) fn_ptr = llvm::ConstantPointerNull::get(types_.ptr_type());
        }
        record_ssa({fn_ptr, ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_INVOKE: {
        PirVal res{};
        if (!emit_invoke(fctx, ins, res, err)) return false;
        record_ssa(res);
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
            builder_.CreateAlignedStore(val.v, data_ptr, llvm::Align(std::max<uint64_t>(1u, vl.align)));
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
        if ((ins.flags & CBPIR_IF_LIKELY) != 0u) v.likelihood = 1;
        else if ((ins.flags & CBPIR_IF_UNLIKELY) != 0u) v.likelihood = -1;
        record_ssa(v);
        return true;
    }

    case CBPIR_OP_ASSERT: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 2u) { err = "cbpir: ASSERT requires cond and message"; return false; }
        PirVal ok{}, msg{};
        if (!eval_val(fctx, targs[0].payload, ok, err)) return false;
        auto* fail_bb = llvm::BasicBlock::Create(ctx_, "assert.fail." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* next_bb = llvm::BasicBlock::Create(ctx_, "assert.ok." + std::to_string(fctx.tmp_counter++), fctx.fn);
        auto* br = builder_.CreateCondBr(ok.v, next_bb, fail_bb);
        attach_branch_weights(br, 1);

        builder_.SetInsertPoint(fail_bb);
        if (!eval_val(fctx, targs[1].payload, msg, err)) return false;
        llvm::Value* cstr = nullptr;
        if (types_.is_text(msg.type_id)) {
            if (!emit_string_as_cstr(fctx, msg, cstr, err)) return false;
        } else {
            cstr = msg.v;
        }
        auto* trap_fn = get_runtime_fn("keel_trap_with_kind", llvm::Type::getVoidTy(ctx_),
                                       {llvm::Type::getInt32Ty(ctx_), types_.ptr_type()});
        builder_.CreateCall(trap_fn, {llvm::ConstantInt::get(llvm::Type::getInt32Ty(ctx_), 8), cstr});
        builder_.CreateUnreachable();

        builder_.SetInsertPoint(next_bb);
        out = {};
        return true;
    }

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
            PirPlace slot = alloc_local(fctx, ins.type_id, err, "arr.rep");
            if (!slot.ptr) return false;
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
            builder_.CreateAlignedStore(val.v, ep, llvm::Align(1));
            builder_.CreateAlignedStore(builder_.CreateAdd(ci, llvm::ConstantInt::get(wty, 1), "", true, false),
                                        idx_slot, llvm::Align(config_.pointer_bits / 8u));
            builder_.CreateBr(hbb);
            builder_.SetInsertPoint(ebb);
            record_ssa({builder_.CreateAlignedLoad(aty, slot.ptr, llvm::Align(slot.align)), ins.type_id, 0});
            return true;
        }
        llvm::Value* acc = llvm::Constant::getNullValue(aty);
        unsigned idx = 0u;
        for (size_t i = 1u; i < targs.size() && idx < aty->getNumElements(); ++i, ++idx) {
            PirVal ev{};
            if (!eval_val(fctx, targs[i].payload, ev, err)) return false;
            acc = builder_.CreateInsertValue(acc, ev.v, {idx});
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
        if (ins.opcode == CBPIR_OP_ARRAY_WITH || !eval_place(fctx, targs[0].payload, slot, err)) {
            err.clear();
            PirVal bv{};
            if (!eval_val(fctx, targs[0].payload, bv, err)) return false;
            slot = alloc_local(fctx, bv.type_id, err, "arr.tmp");
            if (!slot.ptr) return false;
            builder_.CreateAlignedStore(bv.v, slot.ptr, llvm::Align(slot.align));
        }
        PirVal idx{};
        if (!eval_val(fctx, targs[1].payload, idx, err)) return false;
        llvm::Type* aty = types_.get_type(slot.type_id, err);
        auto* arr_ty = llvm::cast<llvm::ArrayType>(aty);
        auto* oob = builder_.CreateICmpUGE(idx.v, llvm::ConstantInt::get(idx.v->getType(), arr_ty->getNumElements()));
        emit_trap_if(fctx, oob, 2, "fixed array index is out of bounds");
        llvm::Value* widx = builder_.CreateIntCast(idx.v, types_.word_type(), false);
        auto* ep = builder_.CreateInBoundsGEP(arr_ty, slot.ptr,
                                              {llvm::ConstantInt::get(llvm::Type::getInt32Ty(ctx_), 0), widx});
        if (ins.opcode == CBPIR_OP_ARRAY_GET) {
            record_ssa({builder_.CreateAlignedLoad(arr_ty->getElementType(), ep, llvm::Align(1)),
                        ins.type_id, 0});
            return true;
        }
        PirVal nv{};
        if (targs.size() >= 3u && !eval_val(fctx, targs[2].payload, nv, err)) return false;
        if (nv.v) builder_.CreateAlignedStore(nv.v, ep, llvm::Align(1));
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
        PirVal len{};
        if (!emit_slice_len(fctx, sv, len, err)) return false;
        auto* oob = builder_.CreateICmpUGE(idx.v, len.v);
        emit_trap_if(fctx, oob, 2, "slice index out of bounds");
        llvm::Value* base_ptr = nullptr;
        llvm::Type* elem_ty = types_.get_type(ins.type_id, err);
        if (types_.is_text(sv.type_id)) {
            PirPlace tmp = alloc_local(fctx, sv.type_id, err, "str.idx");
            builder_.CreateAlignedStore(sv.v, tmp.ptr, llvm::Align(tmp.align));
            auto* fn = get_runtime_fn("keel_str_value_address", types_.ptr_type(), {types_.ptr_type()});
            base_ptr = builder_.CreateCall(fn, {tmp.ptr});
            elem_ty = llvm::Type::getInt8Ty(ctx_);
        } else {
            base_ptr = builder_.CreateExtractValue(sv.v, {0u});
        }
        auto* gep = builder_.CreateInBoundsGEP(elem_ty, base_ptr,
                                               {builder_.CreateIntCast(idx.v, types_.word_type(), false)});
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
            if (eval_place(fctx, targs[0].payload, pl, err)) {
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
        auto* bad = builder_.CreateOr(builder_.CreateICmpUGT(end_v.v, total_len),
                                      builder_.CreateICmpUGT(start_v.v, end_v.v));
        emit_trap_if(fctx, bad, 2, "slice range out of bounds");
        auto* count = builder_.CreateSub(end_v.v, start_v.v, "", true, false);
        auto* ptr = builder_.CreateGEP(elem_ty, base_ptr,
                                       {builder_.CreateIntCast(start_v.v, types_.word_type(), false)});
        if (ins.opcode == CBPIR_OP_STRING_SUB) {
            PirPlace out_slot = alloc_local(fctx, ins.type_id, err, "str.sub.out");
            auto* fn = get_runtime_fn("keel_str_value_copy", llvm::Type::getVoidTy(ctx_),
                                      {types_.ptr_type(), types_.ptr_type(), types_.word_type(), llvm::Type::getInt32Ty(ctx_)});
            builder_.CreateCall(fn, {out_slot.ptr, ptr, builder_.CreateIntCast(count, types_.word_type(), false),
                                     llvm::ConstantInt::get(llvm::Type::getInt32Ty(ctx_), 0)});
            record_ssa({builder_.CreateAlignedLoad(types_.text_type(), out_slot.ptr, llvm::Align(out_slot.align)),
                        ins.type_id, 0});
            return true;
        }
        llvm::Type* out_ty = types_.get_type(ins.type_id, err);
        llvm::Value* res = llvm::Constant::getNullValue(out_ty);
        res = builder_.CreateInsertValue(res, ptr, {0u});
        res = builder_.CreateInsertValue(res, builder_.CreateIntCast(count, types_.word_type(), false), {1u});
        record_ssa({res, ins.type_id, 0});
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
        llvm::Value* widx = builder_.CreateIntCast(index.v, types_.word_type(), false);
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
        if (val.v) builder_.CreateAlignedStore(val.v, ptr, llvm::Align(std::max<uint64_t>(1u, vl.align)));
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
        auto* size = builder_.CreateMul(count.v, llvm::ConstantInt::get(i64_ty, width), "", true, true);
        llvm::Value* ptr = nullptr;
        if (!emit_arena_alloc(fctx, llvm::ConstantPointerNull::get(types_.ptr_type()), size, el.align, ptr)) {
            return false;
        }
        record_ssa({builder_.CreatePtrToInt(ptr, i64_ty), ins.type_id, 0});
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
            llvm::Value* p = v.v->getType()->isPointerTy() ? v.v : builder_.CreateIntToPtr(v.v, types_.ptr_type());
            create_coerced_call(free_fn, {p});
            out = {};
            return true;
        }
        if (ins.opcode == CBPIR_OP_BOX_OP && ins.op2 == CBPIR_BOX_ALLOC) {
            PirVal v{};
            if (!targs.empty() && !eval_val(fctx, targs[0].payload, v, err)) return false;
            PirTypeLayout vl{};
            if (!types_.get_layout(v.type_id, vl, err)) return false;
            llvm::Value* p = create_coerced_call(malloc_fn, {llvm::ConstantInt::get(types_.word_type(), std::max<uint64_t>(1u, vl.size))});
            if (!p->getType()->isPointerTy()) p = builder_.CreateIntToPtr(p, types_.ptr_type());
            if (v.v) builder_.CreateAlignedStore(v.v, p, llvm::Align(1));
            record_ssa({builder_.CreatePtrToInt(p, i64_ty), ins.type_id, 0});
            return true;
        }
        // BOX_LOAD, CHANNEL_PACK, CHANNEL_UNPACK, CHANNEL_DISCARD
        if (targs.size() < 2u) { out = {}; return true; }
        uint32_t tid = (targs[0].tag == CBPIR_XTAG_TYPE) ? targs[0].payload : ins.type_id;
        PirVal val{};
        if (!eval_val(fctx, targs[1].payload, val, err)) return false;
        PirTypeLayout tl{};
        if (!types_.get_layout(tid, tl, err)) return false;
        llvm::Type* ty = types_.get_type(tid, err);
        const bool boxed = (ins.opcode == CBPIR_OP_BOX_OP && ins.op2 == CBPIR_BOX_LOAD) || tl.size > 8u;
        if (ins.opcode == CBPIR_OP_CHANNEL_OP && ins.op2 == CBPIR_CHAN_PACK) {
            if (boxed) {
                llvm::Value* p = create_coerced_call(malloc_fn, {llvm::ConstantInt::get(types_.word_type(), std::max<uint64_t>(1u, tl.size))});
                if (!p->getType()->isPointerTy()) p = builder_.CreateIntToPtr(p, types_.ptr_type());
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
        llvm::SmallVector<llvm::Value*, 4> vals;
        for (const auto& a : targs) {
            if (a.tag == CBPIR_XTAG_VALUE) {
                PirVal v{};
                if (!eval_val(fctx, a.payload, v, err)) return false;
                vals.push_back(v.v);
            } else if (a.tag == CBPIR_XTAG_SYM) {
                std::string_view s = view_.sym_str(a.payload);
                llvm::Function* f = mod_.getFunction(llvm::StringRef(s.data(), s.size()));
                if (!f) f = mod_.getFunction("keel_fn_" + std::string(s));
                vals.push_back(f ? static_cast<llvm::Value*>(f)
                                 : llvm::ConstantPointerNull::get(types_.ptr_type()));
            }
        }
        const bool scoped = (ins.flags & CBPIR_IF_SCOPED) != 0u;
        const char* sym = scoped ? "keel_vscope_spawn" : "keel_vthread_spawn_native";
        auto* fn = get_runtime_fn(sym, i64_ty, {i64_ty, types_.ptr_type(), types_.ptr_type()});
        llvm::Value* a0 = vals.size() > 0u ? vals[0] : llvm::ConstantInt::get(i64_ty, 0);
        llvm::Value* a1 = vals.size() > 1u ? vals[1] : llvm::ConstantPointerNull::get(types_.ptr_type());
        llvm::Value* a2 = vals.size() > 2u ? vals[2] : llvm::ConstantPointerNull::get(types_.ptr_type());
        if (!a0->getType()->isIntegerTy(64)) a0 = builder_.CreatePtrToInt(a0, i64_ty);
        if (!a1->getType()->isPointerTy()) a1 = builder_.CreateIntToPtr(a1, types_.ptr_type());
        if (!a2->getType()->isPointerTy()) a2 = builder_.CreateIntToPtr(a2, types_.ptr_type());
        record_ssa({create_coerced_call(fn, {a0, a1, a2}), ins.type_id, 0});
        return true;
    }

    case CBPIR_OP_WITH_MEM:
    case CBPIR_OP_WITH_CTX:
    case CBPIR_OP_WITH_EXPR:
    case CBPIR_OP_MEM_OP: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;

        auto push_ctx_args = [&](const std::vector<TaggedArg>& args) -> bool {
            uint64_t cid = 0u;
            uint32_t val_id = CBPIR_NONE;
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
                    val_id = ca.payload;
                }
            }
            if (val_id == CBPIR_NONE) return true;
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
                if (!push_ctx_args(targs)) return false;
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
            if (!push_ctx_args(targs)) return false;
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
                        if (!push_ctx_args(sub_args)) return false;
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

        auto push_cstr = [&](llvm::Value* cptr) {
            llvm::Value* clen = create_coerced_call(strlen_fn, {cptr});
            create_coerced_call(buf_span, {buf, cptr, clen});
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
            } else {
                const bool is_fp = types_.is_float(item.type_id) || item.v->getType()->isFloatingPointTy();
                const bool is_signed = !is_fp && !types_.is_unsigned(item.type_id) && spec != "x" && spec != "X";
                llvm::Value* arg = item.v;
                if (is_fp) {
                    if (arg->getType() != f64_ty) arg = builder_.CreateFPExt(arg, f64_ty);
                } else if (arg->getType()->isPointerTy()) {
                    arg = builder_.CreatePtrToInt(arg, i64_ty);
                } else if (arg->getType() != i64_ty) {
                    arg = is_signed ? builder_.CreateSExtOrTrunc(arg, i64_ty)
                                    : builder_.CreateZExtOrTrunc(arg, i64_ty);
                }
                if (config_.is_wasm && !is_fp && is_signed) {
                    auto* push_i64 = get_runtime_fn("keel_buf_push_i64", void_ty, {i64_ty, i64_ty});
                    create_coerced_call(push_i64, {buf, arg});
                } else {
                    const bool has_prec = !spec.empty() && spec[0] == '.';
                    std::string fmt;
                    if (is_fp) fmt = has_prec ? ("%" + spec) : "%.17g";
                    else if (spec == "x") fmt = "%llx";
                    else if (spec == "X") fmt = "%llX";
                    else if (is_signed) fmt = "%lld";
                    else fmt = "%llu";
                    auto* temp = create_entry_alloca(fctx, llvm::ArrayType::get(i8_ty, 384), 1, "fmt.tmp");
                    const char* fname = config_.is_wasm ? "snprintf" : "keel_format_snprintf";
                    auto* snp = get_runtime_fn(fname, i32_ty, {ptr_ty, word_ty, ptr_ty}, /*is_vararg=*/true);
                    auto* fmt_gv = get_c_string_global(fmt);
                    builder_.CreateCall(snp->getFunctionType(), snp,
                                        {temp, llvm::ConstantInt::get(word_ty, 384), fmt_gv, arg});
                    llvm::Value* text_ptr = temp;
                    if (is_fp) {
                        if (!has_prec) {
                            auto* bits = builder_.CreateBitCast(arg, i64_ty);
                            auto* negz = builder_.CreateICmpEQ(
                                bits, llvm::ConstantInt::get(i64_ty, static_cast<uint64_t>(1ULL << 63)));
                            text_ptr = builder_.CreateSelect(negz, get_c_string_global("-0.0"), text_ptr);
                        }
                        auto* is_nan = builder_.CreateFCmpUNO(arg, arg);
                        text_ptr = builder_.CreateSelect(is_nan, get_c_string_global("nan"), text_ptr);
                    }
                    push_cstr(text_ptr);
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
        err = "cbpir: unsupported instruction opcode " + std::to_string(ins.opcode);
        return false;
    }
}

bool PirLowerer::lower_structured_block(FnCtx& fctx, uint32_t blk_local, PirVal* out_tail,
                                        std::string& err) {
    if (blk_local >= fctx.pod->blocks_len) {
        err = "cbpir: block index " + std::to_string(blk_local) + " out of bounds (blocks_len=" +
              std::to_string(fctx.pod->blocks_len) + ") in fn " +
              std::string(fctx.fn ? fctx.fn->getName() : "<null>");
        return false;
    }
    const auto& blk = view_.blocks[fctx.pod->blocks_start + blk_local];
    const size_t saved_locals = fctx.locals.size();
    const size_t saved_cleanups = fctx.cleanups.size();

    for (uint32_t i = 0; i < blk.insts_len; ++i) {
        if (is_block_terminated()) break;
        uint32_t inst_local = view_.extra_u32[blk.insts_start + i];
        PirVal tmp{};
        if (!lower_stmt_or_expr(fctx, inst_local, /*as_stmt=*/true, tmp, err)) return false;
    }

    if (!is_block_terminated() && blk.tail_inst != CBPIR_NONE) {
        PirVal tail_val{};
        if (!eval_val(fctx, blk.tail_inst, tail_val, err)) return false;
        if (out_tail) *out_tail = tail_val;
    }
    if (!is_block_terminated()) {
        if (!emit_cleanups_to(fctx, saved_cleanups, err)) return false;
    }
    fctx.cleanups.resize(saved_cleanups);
    fctx.locals.resize(saved_locals);
    return true;
}

bool PirLowerer::lower_pod(uint32_t fn_id, const CbpirPod& pod, std::string& err) {
    llvm::Function* fn = funcs_[fn_id];
    const auto& fd = view_.funcs[fn_id];
    std::string_view logical_name = view_.sym_str(fd.name_sym);

    FnCtx fctx;
    fctx.fn_id = fn_id;
    fctx.pod = &pod;
    fctx.fn = fn;
    fctx.is_dps_sret = fn_is_dps_sret_[fn_id];
    fctx.is_compact_result = fn_is_compact_res_[fn_id];
    fctx.shield_cleanup = !config_.is_wasm;
    fctx.ssa_vals.assign(pod.insts_len, nullptr);
    fctx.ssa_types.assign(pod.insts_len, CBPIR_NONE);

    // Map result_id -> inst_local and detect raw SSA CFG vs structured PIR pod.
    uint32_t max_res = pod.insts_len;
    bool has_ssa_ctrl = false;
    for (uint32_t i = 0; i < pod.insts_len; ++i) {
        const auto& ins = view_.insts[pod.insts_start + i];
        if (ins.result_id != CBPIR_NONE && ins.result_id >= max_res) max_res = ins.result_id + 1u;
        if (ins.opcode == CBPIR_OP_PHI || ins.opcode == CBPIR_OP_JUMP ||
            ins.opcode == CBPIR_OP_PARAM || ins.opcode == CBPIR_OP_BLOCK) {
            has_ssa_ctrl = true;
        }
    }
    fctx.is_raw_ssa = has_ssa_ctrl;
    fctx.result_to_inst.assign(max_res, CBPIR_NONE);
    for (uint32_t i = 0; i < pod.insts_len; ++i) {
        const auto& ins = view_.insts[pod.insts_start + i];
        if (ins.result_id != CBPIR_NONE) {
            fctx.result_to_inst[ins.result_id] = i;
        }
    }

    // DWARF subprogram setup
    uint32_t fn_line = 1u;
    if (fd.decl_span != CBPIR_NONE && fd.decl_span < view_.span_scope_count) {
        const auto spn = view_.span_at(fd.decl_span);
        fn_line = spn.line > 0u ? spn.line : 1u;
        fctx.fn_file_id = spn.file_id;
    } else if (pod.decl_span_id != CBPIR_NONE) {
        uint32_t abs_s = pod.spans_start + pod.decl_span_id;
        if (abs_s < view_.span_scope_count) {
            const auto spn = view_.span_at(abs_s);
            fn_line = spn.line > 0u ? spn.line : 1u;
            fctx.fn_file_id = spn.file_id;
        }
    }
    fctx.sp = dwarf_.create_subprogram(fn, logical_name, fn->getName(), fctx.fn_file_id, fn_line, false);

    // Entry block
    fctx.entry_bb = llvm::BasicBlock::Create(ctx_, "entry", fn);
    builder_.SetInsertPoint(fctx.entry_bb);
    dwarf_.set_location(builder_, fctx.sp, fctx.fn_file_id, fn_line, 1u, fctx.fn_file_id);

    // Bind parameters
    unsigned arg_offset = 0u;
    if (fctx.is_dps_sret) {
        fctx.dps_out_ptr = fn->getArg(0);
        fctx.dps_out_ptr->setName("__dps.out");
        arg_offset = 1u;
    }
    const bool borrowed = (fd.flags & CBPIR_FN_BORROW_MUT_SELF) != 0u;
    fctx.param_vals.reserve(fd.params_len);
    fctx.param_types.reserve(fd.params_len);
    for (uint32_t pi = 0; pi < fd.params_len; ++pi) {
        const auto& p = view_.fields[fd.params_start + pi];
        llvm::Argument* arg = fn->getArg(arg_offset + pi);
        std::string_view pname = view_.sym_str(p.name_sym);
        if (!pname.empty()) {
            arg->setName(std::string(pname) + "." + std::to_string(pi));
        }
        fctx.param_vals.push_back(arg);
        fctx.param_types.push_back(p.type_id);
        if (!fctx.is_raw_ssa && p.name_sym != CBPIR_NONE) {
            if (pi == 0u && borrowed) {
                PirTypeLayout pl{};
                if (!types_.get_layout(p.type_id, pl, err)) return false;
                fctx.locals.push_back({p.name_sym, p.type_id, arg, std::max<uint64_t>(1u, pl.align)});
            } else {
                if (!bind_local(fctx, p.name_sym, p.type_id, {arg, p.type_id, 0}, err)) return false;
            }
        }
    }

    // Optional bench profile hook
    if (config_.bench_profile() && (fd.flags & CBPIR_FN_MAY_SUSPEND) == 0u) {
        auto* enter = get_runtime_fn("keel_bench_profile_enter", llvm::Type::getInt64Ty(ctx_), {});
        fctx.profile_start = builder_.CreateCall(enter, {});
    }

    if (pod.blocks_len == 0u) {
        PirVal zero{make_zero_value(fd.ret_type, err), fd.ret_type, 0};
        if (!err.empty()) return false;
        return emit_return(fctx, zero, false, err);
    }

    if (fctx.is_raw_ssa) {
        // Create 1:1 LLVM BasicBlocks for every CbpirBlock in this pod.
        fctx.cfg_bbs.resize(pod.blocks_len, nullptr);
        for (uint32_t bi = 0; bi < pod.blocks_len; ++bi) {
            if (bi == pod.entry_block) {
                fctx.cfg_bbs[bi] = llvm::BasicBlock::Create(ctx_, "bb.0", fn);
            } else {
                fctx.cfg_bbs[bi] = llvm::BasicBlock::Create(ctx_, "bb." + std::to_string(bi), fn);
            }
        }
        builder_.CreateBr(fctx.cfg_bbs[pod.entry_block]);

        for (uint32_t bi = 0; bi < pod.blocks_len; ++bi) {
            builder_.SetInsertPoint(fctx.cfg_bbs[bi]);
            const auto& blk = view_.blocks[pod.blocks_start + bi];
            for (uint32_t ii = 0; ii < blk.insts_len; ++ii) {
                if (is_block_terminated()) break;
                uint32_t inst_local = view_.extra_u32[blk.insts_start + ii];
                PirVal tmp{};
                if (!lower_stmt_or_expr(fctx, inst_local, /*as_stmt=*/true, tmp, err)) return false;
            }
            if (!is_block_terminated()) {
                PirVal zero{make_zero_value(fd.ret_type, err), fd.ret_type, 0};
                if (!err.empty()) return false;
                if (!emit_return(fctx, zero, false, err)) return false;
            }
        }

        // Resolve deferred PHI incoming edges.
        for (const auto& pp : fctx.pending_phis) {
            if (static_cast<size_t>(pp.extra_start) + static_cast<size_t>(pp.extra_len) > view_.extra_u32_count) {
                err = "cbpir: PHI incoming list out of bounds";
                return false;
            }
            for (uint32_t i = 0; i + 1u < pp.extra_len; i += 2u) {
                uint32_t pred_blk = view_.extra_u32[pp.extra_start + i];
                uint32_t val_id = view_.extra_u32[pp.extra_start + i + 1u];
                if (pred_blk >= fctx.cfg_bbs.size()) {
                    err = "cbpir: PHI predecessor block out of bounds";
                    return false;
                }
                llvm::Value* iv = nullptr;
                if (val_id < fctx.ssa_vals.size() && fctx.ssa_vals[val_id]) {
                    iv = fctx.ssa_vals[val_id];
                } else if (val_id < fctx.result_to_inst.size() &&
                           fctx.result_to_inst[val_id] < fctx.ssa_vals.size()) {
                    iv = fctx.ssa_vals[fctx.result_to_inst[val_id]];
                }
                if (!iv) iv = llvm::Constant::getNullValue(pp.phi->getType());
                pp.phi->addIncoming(iv, fctx.cfg_bbs[pred_blk]);
            }
        }
    } else {
        // Structured PIR pod: start from entry_block (typically 0).
        if (!lower_structured_block(fctx, pod.entry_block, nullptr, err)) return false;
        if (!is_block_terminated()) {
            PirVal zero{make_zero_value(fd.ret_type, err), fd.ret_type, 0};
            if (!err.empty()) return false;
            if (!emit_return(fctx, zero, /*run_cleanups=*/true, err)) return false;
        }
    }

    builder_.SetCurrentDebugLocation(llvm::DebugLoc());
    return true;
}

bool PirLowerer::lower_all_pods(std::string& err) {
    for (uint32_t pi = 0; pi < view_.pod_count; ++pi) {
        const auto& pod = view_.pods[pi];
        if (!fn_is_defined_[pod.fn_id] || !funcs_[pod.fn_id]) continue;
        if (!lower_pod(pod.fn_id, pod, err)) return false;
        if (view_.funcs[pod.fn_id].export_sym != CBPIR_NONE) {
            if (!emit_export_wrapper(pod.fn_id, err)) return false;
        }
    }
    return true;
}

bool PirLowerer::emit_entry_wrapper(std::string& err) {
    if (!config_.entry() || config_.is_wasm) return true;
    uint32_t entry_id = view_.header->entry_fn_id;
    if (entry_id == CBPIR_NONE) {
        for (uint32_t i = 0; i < view_.func_count; ++i) {
            if (view_.sym_str(view_.funcs[i].name_sym) == "main" &&
                (view_.funcs[i].flags & CBPIR_FN_EXTERN) == 0u) {
                entry_id = i;
                break;
            }
        }
    }
    if (entry_id == CBPIR_NONE || entry_id >= funcs_.size() || !funcs_[entry_id]) return true;
    const auto& ef = view_.funcs[entry_id];
    llvm::Function* entry_fn = funcs_[entry_id];
    if (mod_.getFunction("main")) return true;

    auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
    auto* void_ty = llvm::Type::getVoidTy(ctx_);
    auto* set_args = get_runtime_fn("keel_rt_set_args", void_ty, {i32_ty, types_.ptr_type()});
    auto* boot = get_runtime_fn("keel_rt_domain_boot", void_ty, {});
    auto* shutdown = get_runtime_fn("keel_rt_domain_shutdown", void_ty, {});

    auto* main_ft = llvm::FunctionType::get(i32_ty, {i32_ty, types_.ptr_type()}, false);
    auto* main_fn = llvm::Function::Create(main_ft, llvm::GlobalValue::ExternalLinkage, "main", mod_);
    main_fn->addFnAttr(llvm::Attribute::NoUnwind);
    main_fn->getArg(0)->setName("argc");
    main_fn->getArg(1)->setName("argv");

    llvm::DISubprogram* sp = nullptr;
    if (dwarf_.enabled() && config_.optimized) {
        sp = dwarf_.create_subprogram(main_fn, "main", "main", 0u, 1u, /*artificial=*/true);
    }

    auto* bb = llvm::BasicBlock::Create(ctx_, "entry", main_fn);
    builder_.SetInsertPoint(bb);
    if (sp) dwarf_.set_location(builder_, sp, 0u, 1u, 1u, 0u);

    builder_.CreateCall(set_args, {main_fn->getArg(0), main_fn->getArg(1)});
    builder_.CreateCall(boot, {});
    llvm::CallInst* status = builder_.CreateCall(entry_fn, {});
    builder_.CreateCall(shutdown, {});

    if (entry_fn->getReturnType()->isIntegerTy(64)) {
        auto* exit_code = builder_.CreateTrunc(status, i32_ty, "exit");
        builder_.CreateRet(exit_code);
    } else if (entry_fn->getReturnType()->isIntegerTy(32)) {
        builder_.CreateRet(status);
    } else {
        (void)ef;
        builder_.CreateRet(llvm::ConstantInt::get(i32_ty, 0));
    }
    builder_.SetCurrentDebugLocation(llvm::DebugLoc());
    (void)err;
    return true;
}

bool PirLowerer::run(std::string& err) {
    if (!validate_tables(err)) return false;
    init_memory_metadata();
    if (!types_.define_named_types(err)) return false;
    if (!predeclare_functions(err)) return false;
    if (!emit_globals(err)) return false;
    if (!types_.emit_debug_type_metadata(err)) return false;
    if (!lower_all_pods(err)) return false;
    if (!emit_entry_wrapper(err)) return false;
    if (has_coro_ || config_.legacy_spawn()) {
        if (!run_pir_stackless_lowering(view_, config_, mod_, pinned_fns_, err)) return false;
    }
    dwarf_.finalize();
    return true;
}

} // namespace

bool lower_cbpir_to_module(const cbpir::CbpirView& view, const PirLowerConfig& config,
                           llvm::LLVMContext& ctx, llvm::Module& mod, std::string& err) {
    PirLowerer lowerer(view, config, ctx, mod);
    return lowerer.run(err);
}

} // namespace keel::pir
