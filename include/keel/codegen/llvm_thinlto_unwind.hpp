#pragma once

#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

#include <llvm/IR/Module.h>
#include <llvm/Support/MemoryBufferRef.h>

namespace keel::codegen::thinlto {

enum class RuntimeLinkTier : uint8_t {
    StandardObservability = 0, // `libkeel_rt.a`: Mach-O `__compact_unwind` / minimal ELF non-leaf async unwind
    CompactRelease = 1         // `libkeel_rt_compact.a`: 0 B `.eh_frame` + `frame-pointer=non-leaf`
};

enum class RuntimeLayerKind : uint8_t {
    HotFatLtoKernel = 0,          // `-O3 -flto=thin -ffat-lto-objects`
    ColdSystemNative = 1,         // Pure native `.o` (`-O2 -ffunction-sections -fdata-sections`)
    FreestandingLibcallBarrier = 2 // `-fno-builtin`, never placed in `.llvm.lto` (US LLVM 2025 libc LTO rule)
};

enum class LinkObjectFormat : uint8_t {
    ELF = 0,
    MachO = 1,
    COFF = 2,
    Wasm = 3
};

struct CompactBinaryBudget {
    uint64_t max_eh_frame_bytes = 0;
    uint64_t max_bss_bytes = 16 * 1024;
    uint64_t max_stripped_total_bytes = 49152; // 3 x 16 KiB Mach-O pages (<= 45 KiB on Linux x86_64)
};

struct SectionBudgetAuditResult {
    bool within_budget = false;
    uint64_t eh_frame_bytes = 0;
    uint64_t compact_unwind_bytes = 0;
    uint64_t bss_bytes = 0;
    uint64_t text_bytes = 0;
    bool has_fat_lto_section = false;
    std::string diagnostic{};
};

// Classifies `src/runtime/*.c` translation units per RFC-0014 §6.1 & §6.2.
[[nodiscard]] RuntimeLayerKind classify_runtime_source(std::string_view source_filename) noexcept;

// Detects symbols that LLVM SelectionDAG/GlobalISel may synthesize as late libcalls after ThinLTO
// dead-stripping (`memcpy`, `memset`, `memmove`, `memcmp`, `__divti3`, etc., RFC-0014 §6.2).
[[nodiscard]] bool is_late_libcall_hazard_symbol(std::string_view symbol_name) noexcept;

// Emits ThinLTO-ready LLVM 23 bitcode containing `ModuleSummaryIndex` + `ModuleHash` when `opt_level >= 2`.
[[nodiscard]] bool emit_thinlto_bitcode_with_summary(
    const llvm::Module& mod,
    std::string& out_bitcode_bytes);

// Applies RFC-0014 §6.3 zero-exception unwind table & frame-pointer policy to all defined functions.
void apply_compact_unwind_ir_policy(
    llvm::Module& mod,
    RuntimeLinkTier tier,
    std::string_view target_triple);

// Builds Embedded LLD flags for cross-C-ABI ThinLTO cache, dead-stripping, string deduplication,
// and unwind-header suppression.
[[nodiscard]] std::vector<std::string> build_embedded_lld_thinlto_and_unwind_flags(
    LinkObjectFormat format,
    int opt_level,
    RuntimeLinkTier tier,
    std::string_view thinlto_cache_dir,
    bool has_debug_sidecar = false);

// Inspects an object or linked binary via `llvm::object::ObjectFile` against RFC-0014 §8.2 section budgets.
[[nodiscard]] SectionBudgetAuditResult audit_compact_binary_section_budget(
    llvm::MemoryBufferRef binary_buffer,
    const CompactBinaryBudget& budget = {});

} // namespace keel::codegen::thinlto
