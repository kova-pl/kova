#ifndef KEEL_LLVM_THINLTO_UNWIND_INC_INCLUDED
#define KEEL_LLVM_THINLTO_UNWIND_INC_INCLUDED

#include "keel/codegen/llvm_thinlto_unwind.hpp"

#include <array>
#include <cstdint>

#include <llvm/Analysis/ModuleSummaryAnalysis.h>
#include <llvm/Analysis/ProfileSummaryInfo.h>
#include <llvm/Bitcode/BitcodeWriter.h>
#include <llvm/IR/Attributes.h>
#include <llvm/IR/Function.h>
#include <llvm/Object/ObjectFile.h>
#include <llvm/Support/Error.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/TargetParser/Triple.h>

namespace keel::codegen::thinlto {

inline RuntimeLayerKind classify_runtime_source(std::string_view source_filename) noexcept {
    const auto slash = source_filename.find_last_of("/\\");
    const std::string_view base = (slash == std::string_view::npos)
        ? source_filename
        : source_filename.substr(slash + 1);

    if (base == "rt_wasm_core.c" || base == "rt_coro.c" || base == "rt_trap_setjmp.c") {
        return RuntimeLayerKind::FreestandingLibcallBarrier;
    }

    constexpr std::array<std::string_view, 7> kHotKernels = {
        "rt_mem_arena.c",
        "rt_mem_island.c",
        "rt_types_core.c",
        "rt_bytes.c",
        "rt_collections.c",
        "rt_sync.c",
        "rt_stackless.c",
    };
    for (const auto hot : kHotKernels) {
        if (base == hot) {
            return RuntimeLayerKind::HotFatLtoKernel;
        }
    }
    return RuntimeLayerKind::ColdSystemNative;
}

inline bool is_late_libcall_hazard_symbol(std::string_view symbol_name) noexcept {
    if (!symbol_name.empty() && symbol_name.front() == '_') {
        // Handle Mach-O leading underscore if present while preserving `__divti3` etc.
        if (symbol_name.size() > 2 && symbol_name[1] != '_') {
            symbol_name.remove_prefix(1);
        }
    }
    constexpr std::array<std::string_view, 14> kLibcalls = {
        "memcpy", "memmove", "memset", "memcmp", "bcmp", "bzero",
        "__ashlti3", "__ashrti3", "__lshrti3",
        "__divti3", "__udivti3", "__modti3", "__umodti3", "__multi3"
    };
    for (const auto item : kLibcalls) {
        if (symbol_name == item) {
            return true;
        }
    }
    return false;
}

inline bool emit_thinlto_bitcode_with_summary(
    const llvm::Module& mod,
    std::string& out_bitcode_bytes) {
    out_bitcode_bytes.clear();
    llvm::raw_string_ostream os(out_bitcode_bytes);
    llvm::ProfileSummaryInfo psi(mod);
    llvm::ModuleSummaryIndex index = llvm::buildModuleSummaryIndex(mod, nullptr, &psi);
    llvm::WriteBitcodeToFile(
        mod,
        os,
        /*ShouldPreserveUseListOrder=*/false,
        &index,
        /*GenerateHash=*/true);
    os.flush();
    return !out_bitcode_bytes.empty();
}

inline void apply_compact_unwind_ir_policy(
    llvm::Module& mod,
    RuntimeLinkTier tier,
    std::string_view target_triple) {
    const llvm::Triple tt(target_triple);
    const bool is_darwin = tt.isOSDarwin();

    for (llvm::Function& fn : mod) {
        if (fn.isDeclaration()) {
            continue;
        }
        // Keel v1.0 uses explicit lexical cleanup chains rather than C++ Itanium stack unwinding.
        fn.addFnAttr(llvm::Attribute::NoUnwind);

        if (tier == RuntimeLinkTier::CompactRelease) {
            fn.removeFnAttr(llvm::Attribute::UWTable);
            fn.addFnAttr("frame-pointer", "non-leaf");
        } else {
            // StandardObservability tier:
            // - On Darwin/Mach-O: synchronous UWTable produces 4-8B `__compact_unwind` entries without DWARF bloat.
            // - On ELF: emit minimal async unwind tables only for non-leaf functions that may suspend or call out.
            if (is_darwin) {
                fn.addFnAttr(llvm::Attribute::getWithUWTableKind(
                    mod.getContext(), llvm::UWTableKind::Sync));
            } else {
                bool has_call = false;
                for (const auto& bb : fn) {
                    for (const auto& inst : bb) {
                        if (llvm::isa<llvm::CallBase>(&inst)) {
                            has_call = true;
                            break;
                        }
                    }
                    if (has_call) {
                        break;
                    }
                }
                if (has_call || fn.hasFnAttribute("keel.may_suspend")) {
                    fn.addFnAttr(llvm::Attribute::getWithUWTableKind(
                        mod.getContext(), llvm::UWTableKind::Async));
                } else {
                    fn.removeFnAttr(llvm::Attribute::UWTable);
                }
            }
        }
    }
}

inline std::vector<std::string> build_embedded_lld_thinlto_and_unwind_flags(
    LinkObjectFormat format,
    int opt_level,
    RuntimeLinkTier tier,
    std::string_view thinlto_cache_dir,
    bool has_debug_sidecar) {
    std::vector<std::string> flags;
    const bool enable_thinlto = (opt_level >= 2);

    switch (format) {
        case LinkObjectFormat::ELF:
            flags.emplace_back("--gc-sections");
            if (enable_thinlto) {
                flags.emplace_back("-O2");
                flags.emplace_back("--thinlto-jobs=auto");
                if (!thinlto_cache_dir.empty()) {
                    flags.push_back("--thinlto-cache-dir=" + std::string(thinlto_cache_dir));
                }
            }
            if (tier != RuntimeLinkTier::CompactRelease) {
                flags.emplace_back("--eh-frame-hdr");
            }
            if (has_debug_sidecar) {
                flags.emplace_back("--compress-debug-sections=zstd");
            }
            break;

        case LinkObjectFormat::MachO:
            flags.emplace_back("-dead_strip");
            if (enable_thinlto) {
                flags.emplace_back("--thinlto-jobs=auto");
                if (!thinlto_cache_dir.empty()) {
                    flags.push_back("--thinlto-cache-dir=" + std::string(thinlto_cache_dir));
                }
                flags.emplace_back("-deduplicate_strings");
            } else {
                flags.emplace_back("-no_deduplicate");
            }
            break;

        case LinkObjectFormat::COFF:
            flags.emplace_back("/OPT:REF");
            if (enable_thinlto && !thinlto_cache_dir.empty()) {
                flags.push_back("/lldltocache:" + std::string(thinlto_cache_dir));
            }
            break;

        case LinkObjectFormat::Wasm:
            flags.emplace_back("--gc-sections");
            if (enable_thinlto) {
                flags.emplace_back("-O2");
                flags.emplace_back("--thinlto-jobs=auto");
            }
            break;
    }
    return flags;
}

inline SectionBudgetAuditResult audit_compact_binary_section_budget(
    llvm::MemoryBufferRef binary_buffer,
    const CompactBinaryBudget& budget) {
    SectionBudgetAuditResult res{};
    auto obj_or_err = llvm::object::ObjectFile::createObjectFile(binary_buffer);
    if (!obj_or_err) {
        res.diagnostic = llvm::toString(obj_or_err.takeError());
        return res;
    }

    const llvm::object::ObjectFile& obj = *obj_or_err.get();
    for (const llvm::object::SectionRef& sec : obj.sections()) {
        auto name_or_err = sec.getName();
        if (!name_or_err) {
            llvm::consumeError(name_or_err.takeError());
            continue;
        }
        const llvm::StringRef name = *name_or_err;
        const uint64_t sz = sec.getSize();

        if (name == ".eh_frame" || name == ".eh_frame_hdr" || name == "__eh_frame") {
            res.eh_frame_bytes += sz;
        } else if (name == "__compact_unwind" || name == ".gnu_extab") {
            res.compact_unwind_bytes += sz;
        } else if (name == ".bss" || name == "__bss" || sec.isBSS()) {
            res.bss_bytes += sz;
        } else if (sec.isText()) {
            res.text_bytes += sz;
        }
        if (name == ".llvm.lto" || name == "__LLVM,__lto" || name == "__lto") {
            res.has_fat_lto_section = true;
        }
    }

    const uint64_t total_load_est = res.text_bytes + res.bss_bytes + res.eh_frame_bytes + res.compact_unwind_bytes;
    if (res.eh_frame_bytes > budget.max_eh_frame_bytes) {
        res.diagnostic = ".eh_frame exceeds compact budget: " + std::to_string(res.eh_frame_bytes) + " B";
        return res;
    }
    if (res.bss_bytes > budget.max_bss_bytes) {
        res.diagnostic = ".bss exceeds compact budget: " + std::to_string(res.bss_bytes) + " B";
        return res;
    }
    if (total_load_est > budget.max_stripped_total_bytes) {
        res.diagnostic = "estimated load footprint exceeds budget: " + std::to_string(total_load_est) + " B";
        return res;
    }
    res.within_budget = true;
    return res;
}

} // namespace keel::codegen::thinlto

#endif // KEEL_LLVM_THINLTO_UNWIND_INC_INCLUDED
