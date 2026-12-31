// verify_cmd: cmake --build build --target kova_llvm_bridge && ctest --test-dir build -R '^kova_llvm_bridge_worker_cache$' --output-on-failure
#ifndef KOVA_LLVM_BRIDGE_PIR_LOWER_INTERNAL_H
#define KOVA_LLVM_BRIDGE_PIR_LOWER_INTERNAL_H

#include "cbpir_wire.h"
#include "llvm_bridge.h"

#include <llvm/IR/Attributes.h>
#include <llvm/IR/DIBuilder.h>
#include <llvm/IR/DebugInfoMetadata.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/Support/AtomicOrdering.h>
#include <llvm/TargetParser/Triple.h>

#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace kova::pir {



inline bool vectorization_remarks_requested(const char* value) noexcept {
    if (!value || !*value) return false;
    std::string_view rest(value);
    while (true) {
        const size_t comma = rest.find(',');
        std::string_view tok = comma == std::string_view::npos ? rest : rest.substr(0, comma);
        while (!tok.empty() && (tok.front() == ' ' || tok.front() == '\t' || tok.front() == '\r' ||
                                tok.front() == '\n' || tok.front() == '\v' || tok.front() == '\f'))
            tok.remove_prefix(1);
        while (!tok.empty() && (tok.back() == ' ' || tok.back() == '\t' || tok.back() == '\r' ||
                                tok.back() == '\n' || tok.back() == '\v' || tok.back() == '\f'))
            tok.remove_suffix(1);
        if (tok == "vec" || tok == "all") return true;
        if (comma == std::string_view::npos) return false;
        rest.remove_prefix(comma + 1);
    }
}

struct PirLowerConfig {
    const kova_llvm_bridge_pgo_plan_v2* pgo = nullptr;
    uint32_t opt_level = 0;
    uint32_t flags = 0;
    uint32_t sanitizer = KOVA_LLVM_BRIDGE_SANITIZER_NONE;
    bool optimized = false;
    bool is_wasm = false;
    bool is_wasm32 = false;
    bool is_windows = false;
    bool is_linux = false;
    bool is_macos = false;
    unsigned pointer_bits = 64;
    std::string triple;
    std::string data_layout;
    std::string split_dwarf_name;
    std::string module_name;
    std::unordered_set<uint32_t> shard_fns;
    const CguAnalysisV1* analysis = nullptr;
    bool has_shard = false;

    bool flag(uint32_t bit) const noexcept { return (flags & bit) != 0u; }
    bool entry() const noexcept { return flag(KOVA_LLVM_BRIDGE_PIR_FLAG_ENTRY); }
    bool line_tables() const noexcept {
        return flag(KOVA_LLVM_BRIDGE_PIR_FLAG_LINE_TABLES) ||
               vectorization_remarks_requested(std::getenv("KOVA_OPT_REMARKS"));
    }
    bool shared() const noexcept { return flag(KOVA_LLVM_BRIDGE_PIR_FLAG_SHARED); }
    bool export_only() const noexcept { return flag(KOVA_LLVM_BRIDGE_PIR_FLAG_EXPORT_ONLY); }
    bool package_object() const noexcept { return flag(KOVA_LLVM_BRIDGE_PIR_FLAG_PACKAGE_OBJECT); }
    bool coff_exe() const noexcept { return flag(KOVA_LLVM_BRIDGE_PIR_FLAG_COFF_EXE); }
    bool tls_pic() const noexcept { return flag(KOVA_LLVM_BRIDGE_PIR_FLAG_TLS_PIC); }
    bool bench_profile() const noexcept { return flag(KOVA_LLVM_BRIDGE_PIR_FLAG_BENCH_PROFILE); }
    bool legacy_spawn() const noexcept { return flag(KOVA_LLVM_BRIDGE_PIR_FLAG_LEGACY_SPAWN); }
    bool compact_wasm() const noexcept { return flag(KOVA_LLVM_BRIDGE_PIR_FLAG_COMPACT_WASM); }
    bool defines_vtables() const noexcept {
        return !has_shard || flag(KOVA_LLVM_BRIDGE_PIR_FLAG_DEFINES_VTABLES);
    }
    bool defines_tls() const noexcept { return defines_vtables(); }
};

struct PirTypeLayout {
    uint64_t size = 0;
    uint64_t align = 1;
};

struct PirStructFieldInfo {
    std::string_view name;
    uint32_t type_id = cbpir::CBPIR_NONE;
    uint32_t field_align = 1;
    bool custom_layout = false;
    unsigned phys_index = 0;
    bool omitted_zst = false;
};

struct PirStructLayoutInfo {
    bool custom = false;
    std::vector<PirStructFieldInfo> fields;
};

class PirTypeCache {
public:
    PirTypeCache(const cbpir::CbpirView& view, const PirLowerConfig& config,
                 llvm::LLVMContext& ctx, llvm::Module& mod);

    llvm::Type* word_type() const noexcept { return word_ty_; }
    llvm::PointerType* ptr_type() const noexcept { return ptr_ty_; }
    llvm::StructType* text_type() const noexcept { return text_ty_; }
    llvm::StructType* dyn_trait_type() const noexcept { return dyn_trait_ty_; }

    llvm::Type* get_type(uint32_t type_id, std::string& err);
    bool get_layout(uint32_t type_id, PirTypeLayout& out, std::string& err, unsigned depth = 0);
    const PirStructLayoutInfo* get_struct_fields(uint32_t type_id, std::string& err);

    llvm::Type* get_enum_tag_type(const cbpir::CbpirType& t) const noexcept;
    uint64_t get_enum_payload_size(uint32_t type_id, std::string& err, unsigned depth = 0);
    uint64_t get_errunion_payload_size(uint32_t type_id, std::string& err, unsigned depth = 0);

    bool is_integer(uint32_t type_id) const noexcept;
    unsigned integer_bits(uint32_t type_id) const noexcept;
    bool is_unsigned(uint32_t type_id) const noexcept;
    bool is_float(uint32_t type_id) const noexcept;
    bool is_text(uint32_t type_id) const noexcept;
    bool is_nullable_opt(uint32_t type_id) const noexcept;
    bool is_niche_opt(uint32_t type_id) const noexcept;
    bool is_void(uint32_t type_id) const noexcept;
    bool is_aggregate_for_sret(uint32_t type_id) const noexcept;

    llvm::Type* get_compact_result_type(uint32_t res_type_id, std::string& err);
    bool is_dps_sret_eligible(uint32_t fn_id, std::string& err);
    bool is_compact_result_eligible(uint32_t fn_id, std::string& err);

    bool define_named_types(std::string& err);
    bool emit_debug_type_metadata(std::string& err);

    const cbpir::CbpirType* raw_type(uint32_t type_id) const noexcept {
        return type_id < view_.type_count ? &view_.types[type_id] : nullptr;
    }
    const cbpir::CbpirView& view() const noexcept { return view_; }
    std::string_view type_name(uint32_t type_id) const noexcept { const auto* t = raw_type(type_id); return t ? view_.sym_str(t->name_sym) : std::string_view{}; }

private:
    llvm::Type* get_option_payload_type(uint32_t inner_id, std::string& err);
    bool get_option_payload_layout(uint32_t inner_id, PirTypeLayout& out, std::string& err, unsigned depth);
    llvm::Type* make_align_field(uint64_t align);
    bool build_struct_body(uint32_t type_id, llvm::StructType* st, std::string& err);
    bool build_enum_body(uint32_t type_id, llvm::StructType* st, std::string& err);

    const cbpir::CbpirView& view_;
    const PirLowerConfig& config_;
    llvm::LLVMContext& ctx_;
    llvm::Module& mod_;
    const llvm::DataLayout& dl_;

    llvm::Type* word_ty_ = nullptr;
    llvm::PointerType* ptr_ty_ = nullptr;
    llvm::StructType* text_ty_ = nullptr;
    llvm::StructType* dyn_trait_ty_ = nullptr;

    std::vector<llvm::Type*> cache_;
    std::vector<uint8_t> layout_done_;
    std::vector<PirTypeLayout> layout_cache_;
    std::unordered_map<uint32_t, PirStructLayoutInfo> struct_info_;
};

llvm::Value* niche_is_none(llvm::IRBuilder<>&, PirTypeCache&, uint32_t, llvm::Value*, std::string&); llvm::Value* niche_payload(llvm::IRBuilder<>&, PirTypeCache&, uint32_t, llvm::Value*, std::string&);

class PirDwarfBuilder {
public:
    PirDwarfBuilder(const cbpir::CbpirView& view, const PirLowerConfig& config,
                    llvm::Module& mod);

    bool enabled() const noexcept { return di_builder_ != nullptr; }
    llvm::DIFile* get_file(uint32_t file_id);
    llvm::DISubprogram* create_subprogram(llvm::Function* fn, std::string_view name,
                                          std::string_view linkage_name, uint32_t file_id,
                                          uint32_t line, bool artificial);
    void set_location(llvm::IRBuilder<>& builder, llvm::DISubprogram* sp,
                      uint32_t fn_file_id, uint32_t line, uint32_t col, uint32_t file_id);
    void set_span_location(llvm::IRBuilder<>& builder, llvm::DISubprogram* sp,
                           uint32_t fn_file_id, const cbpir::CbpirPod& pod, uint32_t span_id);
    void finalize();

private:
    const cbpir::CbpirView& view_;
    const PirLowerConfig& config_;
    llvm::Module& mod_;
    std::unique_ptr<llvm::DIBuilder> di_builder_;
    llvm::DICompileUnit* cu_ = nullptr;
    llvm::DISubroutineType* empty_fn_ty_ = nullptr;
    std::vector<llvm::DIFile*> files_;
    std::unordered_map<uint64_t, llvm::DILexicalBlockFile*> block_files_;
};

// Lowers a validated CBPIR v1 blob directly into a fresh llvm::Module.
bool validate_cgu_analysis(const cbpir::CbpirView& view, const uint8_t* pir_blob,
                           size_t pir_size, const CguAnalysisV1* an, std::string& err);
bool lower_cbpir_to_module(const cbpir::CbpirView& view, const PirLowerConfig& config,
                           llvm::LLVMContext& ctx, llvm::Module& mod, std::string& err);

struct PirVal {
    llvm::Value* v = nullptr;
    uint32_t type_id = cbpir::CBPIR_NONE;
    int8_t likelihood = 0; // +1 likely, -1 unlikely
};

struct PirPlace {
    llvm::Value* ptr = nullptr;
    uint32_t type_id = cbpir::CBPIR_NONE;
    uint64_t align = 1;
};

struct PirLoopFrame {
    llvm::BasicBlock* cont_bb = nullptr;
    llvm::BasicBlock* break_bb = nullptr;
    size_t cleanup_depth = 0;
    llvm::Value* break_slot = nullptr;
    uint32_t break_type_id = cbpir::CBPIR_NONE;
};

struct PirCleanupEntry {
    uint32_t defer_block = cbpir::CBPIR_NONE;
    size_t local_depth = 0;
    enum class Kind { DeferBlock, MemPop, CtxPop, BufFree } kind = Kind::DeferBlock;
    llvm::Value* arg0 = nullptr;
    llvm::Value* arg1 = nullptr;
    bool is_errdefer = false;
};

struct PirLocalSlot {
    uint32_t name_sym = cbpir::CBPIR_NONE;
    uint32_t type_id = cbpir::CBPIR_NONE;
    llvm::Value* ptr = nullptr;
    uint64_t align = 1;
};

struct TaggedArg {
    uint32_t tag = 0;
    uint32_t payload = 0;
    uint32_t extra = cbpir::CBPIR_NONE; // for XTAG_BINDING: type_id
};

inline llvm::AtomicOrdering to_llvm_ordering(uint16_t ord) noexcept {
    switch (ord) {
    case cbpir::CBPIR_ORD_MONOTONIC: return llvm::AtomicOrdering::Monotonic;
    case cbpir::CBPIR_ORD_ACQUIRE:   return llvm::AtomicOrdering::Acquire;
    case cbpir::CBPIR_ORD_RELEASE:   return llvm::AtomicOrdering::Release;
    case cbpir::CBPIR_ORD_ACQ_REL:   return llvm::AtomicOrdering::AcquireRelease;
    case cbpir::CBPIR_ORD_SEQ_CST:   return llvm::AtomicOrdering::SequentiallyConsistent;
    default:                         return llvm::AtomicOrdering::SequentiallyConsistent;
    }
}

inline uint16_t unpack_atomic_ord(uint16_t flags) noexcept {
    return static_cast<uint16_t>(
        (flags & cbpir::CBPIR_IF_ATOMIC_ORD_MASK) >> cbpir::CBPIR_IF_ATOMIC_ORD_SHIFT);
}

inline bool starts_with(std::string_view s, std::string_view prefix) noexcept {
    return s.size() >= prefix.size() && s.substr(0, prefix.size()) == prefix;
}

class PirLowerer {
public:
    PirLowerer(const cbpir::CbpirView& view, const PirLowerConfig& config,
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
    llvm::GlobalVariable* create_tls_global(llvm::Type* slot_ty, uint64_t align,
                                            const std::string& cell_name, bool is_imported);
    bool find_tls_place(uint32_t sym, PirPlace& out);
    llvm::Function* emit_vtable_thunk(std::string_view vtable_name, uint32_t fn_id, std::string& err);
    bool lower_all_pods(std::string& err);
    llvm::Function* get_or_declare_export_wrapper(uint32_t fn_id, std::string& err);
    llvm::Function* get_or_emit_c_abi_thunk(uint32_t fn_id, std::string& err);
    llvm::Value* resolve_c_abi_fn_ptr(llvm::Value* v, std::string& err);
    bool emit_export_wrapper(uint32_t fn_id, std::string& err);
    bool emit_entry_wrapper(std::string& err);

    // The splitter marks imported stackless initializers EXTERN because they
    // have no local body. Their definitions still take Kova values by value.
    static bool uses_c_abi(const cbpir::CbpirFuncDecl& f) {
        return (f.flags & (cbpir::CBPIR_FN_EXTERN | cbpir::CBPIR_FN_SL_ENTRY)) ==
               cbpir::CBPIR_FN_EXTERN;
    }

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
        uint32_t orig_type_id = cbpir::CBPIR_NONE;
        bool is_text = false;
        llvm::Type* enum_tag_ty = nullptr;
        std::vector<CAbiPiece> pieces;
    };

    CAbiFamily c_abi_family() const noexcept;
    bool unwrap_transparent_type(uint32_t& tid, llvm::SmallVectorImpl<unsigned>& path, std::string& err);
    bool collect_c_abi_leaves(uint32_t type_id, uint64_t offset,
                              std::vector<CAbiLeaf>& leaves, size_t limit, std::string& err);
    bool classify_c_abi(uint32_t type_id, bool is_ret, int& gpr_left, int& fpr_left,
                        CAbiArg& out, std::string& err);
    llvm::Type* c_abi_ret_llvm_type(const CAbiArg& arg);
    bool build_c_abi_fn_type(const cbpir::CbpirFuncDecl& f, bool include_attrs,
                             llvm::FunctionType*& out_ft, CAbiArg& out_ret,
                             std::vector<CAbiArg>& out_params, std::string& err);
    bool build_c_abi_fn_type(uint32_t ret_tid, const uint32_t* param_tids, uint32_t param_count,
                             llvm::FunctionType*& out_ft, CAbiArg& out_ret,
                             std::vector<CAbiArg>& out_params, std::string& err);
    void apply_c_abi_fn_attrs(llvm::Function* fn, const CAbiArg& ret_abi,
                              const std::vector<CAbiArg>& param_abis);
    bool apply_c_abi_call_attrs(llvm::CallInst* call, uint64_t sret_align,
                                const CAbiArg& ret_abi, const std::vector<CAbiArg>& param_abis,
                                std::string& err);
    bool emit_c_abi_wrapper_body(uint32_t fn_id, llvm::Function* wrapper, const CAbiArg& ret_abi,
                                 const std::vector<CAbiArg>& param_abis, bool guard_ffi_trap,
                                 std::string& err);

    struct FnCtx;
    void apply_runtime_fn_attrs(llvm::Function* fn, llvm::StringRef name);
    bool is_non_poison_scalar_type(uint32_t type_id) const noexcept;
    bool is_mut_slice_type(uint32_t type_id) const noexcept;
    bool is_exclusive_fn(const cbpir::CbpirFuncDecl& f) const noexcept;
    bool expands_mut_slice_params(uint32_t fn_id) const noexcept;
    bool emit_string_address(FnCtx& fctx, const PirVal& str_val, llvm::Value*& out_ptr, std::string& err);
    bool emit_string_view(FnCtx& fctx, const PirVal& str_val, llvm::Value*& out_ptr, std::string& err, llvm::Value* place_ptr = nullptr);
    bool emit_from_cstr(FnCtx& fctx, llvm::Value* cstr_ptr, uint32_t str_tid, PirVal& out, std::string& err);
    bool emit_text_ffi(FnCtx& fctx, std::string_view name, const cbpir::CbpirFuncDecl& cf, const cbpir::CbpirInst& ins, PirVal& out, std::string& err);
    bool emit_math_intrinsic(FnCtx& fctx, std::string_view name, const cbpir::CbpirFuncDecl& cf,
                             const cbpir::CbpirInst& ins, PirVal& out, std::string& err);
    bool emit_foreign_call(FnCtx& fctx, uint32_t callee_id, const cbpir::CbpirInst& ins,
                           bool musttail, PirVal& out, std::string& err);

    llvm::Function* get_runtime_fn(llvm::StringRef name, llvm::Type* ret_ty,
                                   llvm::ArrayRef<llvm::Type*> param_tys,
                                   bool is_vararg = false);
    llvm::CallInst* create_coerced_call(llvm::Function* fn, llvm::ArrayRef<llvm::Value*> args);
    llvm::GlobalVariable* get_c_string_global(std::string_view bytes);
    llvm::Constant* make_kova_text_constant(std::string_view raw_bytes);
    llvm::Value* make_zero_value(uint32_t type_id, std::string& err);
    llvm::Type* width_sym_to_type(uint32_t sym_id, uint32_t fallback_type_id, std::string& err);
    bool parse_tagged_args(uint32_t start, uint32_t word_len, std::vector<TaggedArg>& out, std::string& err);

    void attach_stack_md(llvm::Instruction* inst, llvm::Value* ptr);
    void attach_vtable_load_md(llvm::LoadInst* load);
    void attach_nonnull_if_ref(llvm::LoadInst* load, uint32_t type_id);
    void attach_branch_weights(llvm::Instruction* br, int8_t likelihood);

    // Per-function lowering context
    using PgoRows = std::unordered_map<uint64_t, const uint64_t*>;
    std::unordered_map<uint32_t, PgoRows> sites_;
    std::vector<uint64_t> profile_;
    bool read_profile();
    const uint64_t* site(FnCtx&, uint32_t, unsigned);
    void profile_entry(FnCtx&);
    void profile_start();
    void profile_targets();
    std::unordered_map<uint32_t, llvm::Function*> profile_thunks_;
    void profile_call(FnCtx&, llvm::CallInst*);
    void profile_switch(FnCtx&, uint32_t, llvm::SwitchInst*);
    void increment(FnCtx&, llvm::IRBuilder<>&, llvm::Value*);
    void profile_branch(FnCtx&, uint32_t, llvm::CondBrInst*);
    struct FnCtx {
        llvm::Value *counters = nullptr, *discard = nullptr;
        uint32_t fn_id = cbpir::CBPIR_NONE;
        const cbpir::CbpirPod* pod = nullptr;
        llvm::Function* fn = nullptr;
        llvm::DISubprogram* sp = nullptr;
        uint32_t fn_file_id = 0;
        bool is_raw_ssa = false;
        bool needs_checked_arith = true;
        bool is_dps_sret = false;
        bool is_compact_result = false;
        llvm::Value* dps_out_ptr = nullptr;
        llvm::Value* format_scratch = nullptr;
        llvm::Value* inline_string = nullptr;
        llvm::Value* profile_start = nullptr;
        llvm::Value* cleanup_cancelled = nullptr;
        bool shield_cleanup = false;
        llvm::BasicBlock* entry_bb = nullptr;

        std::vector<llvm::Value*> ssa_vals;
        std::vector<uint32_t> ssa_types;
        std::vector<uint8_t> ssa_void_done;
        std::vector<uint32_t> result_to_inst;
        std::vector<llvm::BasicBlock*> cfg_bbs;
        std::vector<llvm::Value*> param_vals;
        std::vector<uint32_t> param_types;

        struct PendingPhi {
            llvm::PHINode* phi = nullptr;
            uint32_t extra_start = 0;
            uint32_t extra_len = 0;
            uint32_t type_id = cbpir::CBPIR_NONE;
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

    void record_ssa_val(FnCtx& fctx, uint32_t inst_local, bool as_stmt,
                        const PirVal& v, PirVal& out) noexcept {
        out = v;
        if ((!as_stmt && !fctx.is_raw_ssa) || inst_local >= fctx.ssa_vals.size()) return;
        if (v.v) {
            fctx.ssa_vals[inst_local] = v.v;
        } else if (inst_local < fctx.ssa_void_done.size() && types_.is_void(v.type_id)) {
            // Void instructions can have side effects even without an LLVM value.
            fctx.ssa_void_done[inst_local] = 1u;
        } else {
            return;
        }
        fctx.ssa_types[inst_local] = v.type_id;
    }

    static constexpr uint64_t kLargeAggThreshold = 64u;
    bool is_large_agg_type(llvm::Type* ty) const noexcept;
    void emit_store_val(FnCtx& fctx, llvm::Value* val, llvm::Value* dst_ptr, uint64_t dst_align);
    bool rewrite_large_aggregates(std::string& err);

    llvm::Value* create_entry_alloca(FnCtx& fctx, llvm::Type* ty, uint64_t align,
                                     const llvm::Twine& name = "");
    PirPlace alloc_local(FnCtx& fctx, uint32_t type_id, std::string& err, const llvm::Twine& name = "");
    bool bind_local(FnCtx& fctx, uint32_t name_sym, uint32_t type_id, const PirVal& val, std::string& err);
    bool find_local(FnCtx& fctx, uint32_t name_sym, PirPlace& out);
    bool is_block_terminated() const noexcept;
    void emit_finite_backedge(llvm::BasicBlock* head) {
        auto* progress = llvm::MDNode::get(ctx_, llvm::MDString::get(ctx_, "llvm.loop.mustprogress"));
        auto* loop = llvm::MDNode::getDistinct(ctx_, {nullptr, progress});
        loop->replaceOperandWith(0, loop);
        builder_.CreateBr(head)->setMetadata(llvm::LLVMContext::MD_loop, loop);
    }
    void emit_trap_if(FnCtx& fctx, llvm::Value* cond, int32_t kind, std::string_view msg);

    bool lower_pod(uint32_t fn_id, const cbpir::CbpirPod& pod, std::string& err);
    bool lower_structured_block(FnCtx& fctx, uint32_t blk_local, PirVal* out_tail, std::string& err);
    bool lower_stmt_or_expr(FnCtx& fctx, uint32_t inst_local, bool as_stmt, PirVal& out, std::string& err);
    bool lower_expr_op(FnCtx& fctx, const cbpir::CbpirInst& ins, uint32_t inst_local,
                       bool as_stmt, PirVal& out, bool& handled, std::string& err);
    bool lower_agg_op(FnCtx& fctx, const cbpir::CbpirInst& ins, uint32_t inst_local,
                      bool as_stmt, PirVal& out, bool& handled, std::string& err);
    bool lower_control_op(FnCtx& fctx, const cbpir::CbpirInst& ins, uint32_t inst_local,
                          bool as_stmt, PirVal& out, bool& handled, std::string& err);
    bool lower_rt_op(FnCtx& fctx, const cbpir::CbpirInst& ins, uint32_t inst_local,
                     bool as_stmt, PirVal& out, bool& handled, std::string& err);

    bool eval_val(FnCtx& fctx, uint32_t val_or_inst_id, PirVal& out, std::string& err);
    bool eval_place(FnCtx& fctx, uint32_t inst_local, PirPlace& out, std::string& err);
    bool coerce_val(FnCtx& fctx, const PirVal& in, uint32_t dst_type_id, PirVal& out, std::string& err);
    bool emit_cleanups_to(FnCtx& fctx, size_t base_depth, std::string& err,
                          llvm::Value* is_err_ret = nullptr);
    bool emit_return(FnCtx& fctx, const PirVal& val, bool run_cleanups, std::string& err);
    bool emit_cast(FnCtx& fctx, const PirVal& src, uint32_t dst_tid, PirVal& out, std::string& err);
    llvm::Value* arr_to_vec(FnCtx& fctx, llvm::Value* a);
    llvm::Value* vec_to_arr(FnCtx& fctx, llvm::Value* v);
    llvm::Value* emit_simd_op(FnCtx& fctx, unsigned op, llvm::Type* result, llvm::Value* x,
                              llvm::Value* y, llvm::Value* z, bool uns, bool inbounds = false);
    bool emit_binary(FnCtx& fctx, const cbpir::CbpirInst& ins, const PirVal& lhs, const PirVal& rhs,
                     PirVal& out, std::string& err);
    bool emit_equal(FnCtx& fctx, const PirVal& a, const PirVal& b, PirVal& out, std::string& err);
    bool emit_intop(FnCtx& fctx, const cbpir::CbpirInst& ins, const PirVal& a, const PirVal& b,
                    PirVal& out, std::string& err);
    bool emit_atomic(FnCtx& fctx, const cbpir::CbpirInst& ins, PirVal& out, std::string& err);
    bool eval_mut_arg(FnCtx&, uint32_t arg_id, bool wants_ptr_slot, llvm::Value*&, std::string&);
    llvm::Value* abi_arg(FnCtx&, llvm::Value*, llvm::Type*, bool is_signed);
    bool emit_call(FnCtx& fctx, const cbpir::CbpirInst& ins, bool musttail, PirVal& out, std::string& err);
    bool emit_invoke(FnCtx& fctx, const cbpir::CbpirInst& ins, PirVal& out, std::string& err);
    bool emit_dyn_call(FnCtx& fctx, const cbpir::CbpirInst& ins, PirVal& out, std::string& err);
    bool emit_wrap(FnCtx& fctx, uint32_t wrap_kind, uint32_t res_tid, const PirVal& payload,
                   PirVal& out, std::string& err);
    bool emit_arena_alloc(FnCtx& fctx, llvm::Value* mgr_ptr, llvm::Value* size_i64,
                          uint64_t align, llvm::Value*& out_ptr);
    bool emit_string_as_cstr(FnCtx& fctx, const PirVal& str_val, llvm::Value*& out_ptr, std::string& err);
    llvm::Value* load_local_tag(const PirPlace& pl, llvm::Type* ty);
    bool emit_slice_len(FnCtx& fctx, const PirVal& val, PirVal& out, std::string& err);
    bool emit_match(FnCtx& fctx, const cbpir::CbpirInst& ins, bool is_expr, PirVal& out, std::string& err);

    const cbpir::CbpirView& view_;
    const PirLowerConfig& config_;
    llvm::LLVMContext& ctx_;
    llvm::Module& mod_;
    PirTypeCache types_;
    PirDwarfBuilder dwarf_;
    llvm::IRBuilder<> builder_;

    std::vector<llvm::Function*> funcs_;
    std::vector<bool> fn_is_defined_;
    std::vector<std::vector<bool>> fn_borrow_byref_;
    bool is_borrow_byref_param(uint32_t fn_id, uint32_t pi) const {
        const auto& params = fn_borrow_byref_[fn_id];
        return pi < params.size() && params[pi];
    }

    std::vector<bool> fn_is_dps_sret_;
    std::vector<bool> fn_is_compact_res_;
    std::vector<bool> fn_expands_mut_slice_;
    std::vector<bool> fn_requires_raw_ssa_;
    std::unordered_map<uint32_t, llvm::GlobalVariable*> tls_globals_;
    std::unordered_map<uint32_t, PirPlace> tls_by_sym_;
    std::unordered_map<uint32_t, PirPlace> rodata_by_sym_;
    std::unordered_map<uint32_t, llvm::GlobalVariable*> vtable_globals_;
    std::unordered_map<std::string, uint64_t> ctx_slot_ids_;
    std::unordered_map<std::string, uint32_t> private_trait_vtable_; // trait_name -> unique vtable global idx
    std::unordered_map<uint32_t, std::vector<llvm::Function*>> vtable_thunks_;
    std::unordered_map<std::string, llvm::GlobalVariable*> cstr_literals_;
    std::unordered_set<llvm::Function*> large_abi_candidates_;
    bool has_coro_ = false;
    unsigned select_cursor_seq_ = 0;

    // Memory / alias metadata
    llvm::MDNode* md_empty_ = nullptr;
    llvm::MDNode* md_stack_scope_ = nullptr;
    llvm::MDNode* md_vtable_scope_ = nullptr;
    llvm::MDNode* md_tbaa_tag_ = nullptr;
};

} // namespace kova::pir

#endif // KOVA_LLVM_BRIDGE_PIR_LOWER_INTERNAL_H
