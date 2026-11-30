#pragma once

#include <cstdint>
#include <filesystem>
#include <optional>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include "keel/runtime/rt_types.h"

#include <llvm/IR/DIBuilder.h>
#include <llvm/IR/DebugInfoMetadata.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/GlobalVariable.h>
#include <llvm/IR/Module.h>

namespace keel::codegen::tv_lldb {

struct Alive2SnapshotPair {
    std::filesystem::path before_ll_path;
    std::filesystem::path after_ll_path;
    std::vector<std::string> alive_tv_command;
};

// Dumps standalone single-function LLVM 23 IR before/after custom passes for `alive-tv` refinement checking
// (RFC-0017 §6.2: `--smt-to=10000 --tv-unroll=3`).
[[nodiscard]] std::optional<Alive2SnapshotPair> dump_alive2_pass_snapshot(
    const std::filesystem::path& dump_dir,
    std::string_view pass_name,
    const llvm::Function& fn_state,
    std::string_view pre_pass_ir_text);

[[nodiscard]] std::string capture_single_function_ir(const llvm::Function& fn);

// Upstream LLDB Formatter Bytecode v2 binary record descriptor (RFC-0017 §6.3.1).
struct LldbFormatterRecord {
    std::string type_selector;
    bool is_regex = false;
    std::vector<uint8_t> summary_bytecode{};
};

// Builds the zero-Python `.lldbformatters` v2 section payload covering Keel `String` (24B German SSO),
// `Slice`, `Option` (incl. `OPT_REF`), `Result`, and `SlotMap`.
[[nodiscard]] std::vector<uint8_t> build_keel_lldb_formatters_v2_blob();

// Embeds the `.lldbformatters` (ELF) / `__DATA_CONST,__lldbformatters` (Mach-O) section into `mod`
// and appends it to `@llvm.compiler.used` so strip-free debug/sidecar builds retain it automatically.
llvm::GlobalVariable* emit_lldb_formatters_section_global(
    llvm::Module& mod,
    std::string_view target_triple);

// Deterministic O(1) preview evaluator matching the `.lldbformatters` bytecode semantics on real
// 24-byte `keel_str_t` (`include/keel/runtime/rt_types.h`), `Option`, `Result`, and `SlotMap` slots.
[[nodiscard]] std::string format_keel_german_string_preview(const keel_str_t& str, size_t max_chars = 64);

[[nodiscard]] std::string format_keel_option_ref_preview(uintptr_t raw_ptr_word, std::string_view inner_preview);

[[nodiscard]] std::string format_keel_result_preview(
    uint64_t discriminant_tag,
    std::string_view ok_preview,
    int32_t err_code,
    std::string_view err_msg);

[[nodiscard]] std::string format_keel_slotmap_entry_preview(
    uint32_t slot_index,
    uint32_t generation,
    bool occupied,
    std::string_view value_preview);

// Emits LLDB DIL-friendly DWARF 5 `DW_TAG_variant_part` composite metadata for Keel `Result[T, E]` / `Option[T]`
// (RFC-0017 §6.3.2) and virtualizes Split DWARF `.dwo` paths across checkouts.
llvm::DICompositeType* create_dil_friendly_result_dwarf_type(
    llvm::DIBuilder& dib,
    llvm::DIScope* scope,
    llvm::DIFile* file,
    unsigned line_no,
    std::string_view type_name,
    llvm::DIType* ok_payload_type,
    llvm::DIType* err_payload_type,
    uint64_t total_size_bits,
    uint32_t align_bits);

[[nodiscard]] std::string virtualize_split_dwarf_dwo_path(
    const std::filesystem::path& workspace_root,
    const std::filesystem::path& raw_dwo_path);

} // namespace keel::codegen::tv_lldb
