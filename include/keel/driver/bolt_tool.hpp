#pragma once

#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

#include "keel/build/registry.hpp"

namespace keel::driver::bolt {

struct BoltOptimizeOptions {
    std::string llvm_bolt_binary = "llvm-bolt-23";
    std::string input_exe_path;
    std::string output_exe_path;
    std::string fdata_profile_path;
    bool arm_spe_prefetch_injection = false; // 2026 EuroLLVM AArch64 SPE data prefetching
    bool aarch64_pac_bti_hardened = false;   // 2026 EuroLLVM CFI/PAC/BTI hardened binary support
};

struct ObsSymbolAddressSpan {
    std::string symbol;
    uint64_t start_pc = 0;
    uint64_t end_pc = 0;
    bool is_cold_split_fragment = false;
};

struct BoltAddressTranslationEntry {
    std::string symbol;
    uint64_t pre_bolt_start_pc = 0;
    uint64_t post_bolt_hot_start_pc = 0;
    uint64_t post_bolt_hot_end_pc = 0;
    uint64_t post_bolt_cold_start_pc = 0;
    uint64_t post_bolt_cold_end_pc = 0;
};

struct RemappedObsManifestSummary {
    std::string updated_build_id;
    std::vector<ObsSymbolAddressSpan> updated_spans{};
};

// Appends `--emit-relocs` on Linux ELF (`x86_64` / `aarch64`) when `--bolt-ready` is enabled (RFC-0016 §6.4.1).
inline bool append_bolt_ready_lld_flags(
    std::string_view target_triple,
    bool bolt_ready,
    std::vector<std::string>& out_lld_flags) {
    if (!bolt_ready) {
        return false;
    }
    const bool is_linux_elf = target_triple.find("linux") != std::string_view::npos;
    const bool supported_arch = target_triple.starts_with("x86_64") ||
                                target_triple.starts_with("aarch64");
    if (!is_linux_elf || !supported_arch) {
        return false;
    }
    out_lld_flags.emplace_back("--emit-relocs");
    return true;
}

// Builds `keelc optimize bolt` command line driving `llvm-bolt-23` (RFC-0016 §6.4.2).
[[nodiscard]] inline std::vector<std::string> build_llvm_bolt_23_command(
    const BoltOptimizeOptions& opts) {
    std::vector<std::string> cmd = {
        opts.llvm_bolt_binary,
        opts.input_exe_path,
        "-o",
        opts.output_exe_path,
        "-data=" + opts.fdata_profile_path,
        "-reorder-blocks=ext-tsp",
        "-reorder-functions=cdsort",
        "-split-functions",
        "-split-all-cold",
        "-split-eh",
        "-dyno-stats",
        "-update-debug-sections"
    };
    if (opts.arm_spe_prefetch_injection) {
        cmd.emplace_back("-inject-prefetch");
    }
    return cmd;
}

// Synchronizes `ObsManifest` Sidecar physical PC ranges & `build_id` after `llvm-bolt` layout rewrite,
// ensuring Crash Packet v2 decodes both `.text.hot` and `.text.cold` split fragments 100% accurately.
[[nodiscard]] inline RemappedObsManifestSummary remap_obs_manifest_after_bolt(
    std::string_view pre_bolt_build_id,
    const std::vector<ObsSymbolAddressSpan>& pre_spans,
    const std::vector<BoltAddressTranslationEntry>& translations) {
    RemappedObsManifestSummary out{};
    std::string id_seed = "BOLT|" + std::string(pre_bolt_build_id);

    for (const auto& orig : pre_spans) {
        bool translated = false;
        for (const auto& tr : translations) {
            if (tr.symbol == orig.symbol && tr.pre_bolt_start_pc == orig.start_pc) {
                out.updated_spans.push_back({
                    orig.symbol,
                    tr.post_bolt_hot_start_pc,
                    tr.post_bolt_hot_end_pc,
                    /*is_cold_split_fragment=*/false
                });
                id_seed += "|" + orig.symbol + ":" + std::to_string(tr.post_bolt_hot_start_pc);
                if (tr.post_bolt_cold_end_pc > tr.post_bolt_cold_start_pc) {
                    out.updated_spans.push_back({
                        orig.symbol,
                        tr.post_bolt_cold_start_pc,
                        tr.post_bolt_cold_end_pc,
                        /*is_cold_split_fragment=*/true
                    });
                    id_seed += ":cold:" + std::to_string(tr.post_bolt_cold_start_pc);
                }
                translated = true;
                break;
            }
        }
        if (!translated) {
            out.updated_spans.push_back(orig);
        }
    }

    out.updated_build_id = build::blake3_hex(id_seed).substr(0, 40);
    return out;
}

} // namespace keel::driver::bolt
