#ifndef KEEL_LLVM_BRIDGE_PIR_LOWER_INTERNAL_H
#define KEEL_LLVM_BRIDGE_PIR_LOWER_INTERNAL_H

#include "cbpir_wire.h"
#include "llvm_bridge.h"

#include <llvm/IR/DIBuilder.h>
#include <llvm/IR/DebugInfoMetadata.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/TargetParser/Triple.h>

#include <cstdint>
#include <memory>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace keel::pir {

struct PirLowerConfig {
    uint32_t opt_level = 0;
    uint32_t flags = 0;
    uint32_t sanitizer = KEEL_LLVM_BRIDGE_SANITIZER_NONE;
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
    bool has_shard = false;

    bool flag(uint32_t bit) const noexcept { return (flags & bit) != 0u; }
    bool entry() const noexcept { return flag(KEEL_LLVM_BRIDGE_PIR_FLAG_ENTRY); }
    bool line_tables() const noexcept { return flag(KEEL_LLVM_BRIDGE_PIR_FLAG_LINE_TABLES); }
    bool shared() const noexcept { return flag(KEEL_LLVM_BRIDGE_PIR_FLAG_SHARED); }
    bool export_only() const noexcept { return flag(KEEL_LLVM_BRIDGE_PIR_FLAG_EXPORT_ONLY); }
    bool package_object() const noexcept { return flag(KEEL_LLVM_BRIDGE_PIR_FLAG_PACKAGE_OBJECT); }
    bool coff_exe() const noexcept { return flag(KEEL_LLVM_BRIDGE_PIR_FLAG_COFF_EXE); }
    bool tls_pic() const noexcept { return flag(KEEL_LLVM_BRIDGE_PIR_FLAG_TLS_PIC); }
    bool bench_profile() const noexcept { return flag(KEEL_LLVM_BRIDGE_PIR_FLAG_BENCH_PROFILE); }
    bool legacy_spawn() const noexcept { return flag(KEEL_LLVM_BRIDGE_PIR_FLAG_LEGACY_SPAWN); }
    bool compact_wasm() const noexcept { return flag(KEEL_LLVM_BRIDGE_PIR_FLAG_COMPACT_WASM); }
    bool defines_vtables() const noexcept {
        return !has_shard || flag(KEEL_LLVM_BRIDGE_PIR_FLAG_DEFINES_VTABLES);
    }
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
bool lower_cbpir_to_module(const cbpir::CbpirView& view, const PirLowerConfig& config,
                           llvm::LLVMContext& ctx, llvm::Module& mod, std::string& err);

// Direct LLVM IR stackless coroutine lowering pass over an in-memory llvm::Module.
bool run_pir_stackless_lowering(const cbpir::CbpirView& view, const PirLowerConfig& config,
                                llvm::Module& mod,
                                const std::unordered_set<std::string>& pinned_fns,
                                std::string& err);

} // namespace keel::pir

#endif // KEEL_LLVM_BRIDGE_PIR_LOWER_INTERNAL_H
