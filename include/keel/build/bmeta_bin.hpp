#pragma once

#include <cstddef>
#include <cstdint>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

namespace keel::build {

// Compact deterministic host `.bmeta` envelope. The binary encoding is a flat
// little-endian layout: a fixed header, the package name, a sorted symbol
// table, a canonical JSON payload, and a trailing BLAKE3-256 checksum over all
// preceding bytes. It never serializes host structs directly, so it is
// endian- and padding-independent and byte-identical across worktrees.
inline constexpr std::string_view kBmetaBinMagic = "KBM2";
inline constexpr uint16_t kBmetaBinVersion = 2;
inline constexpr size_t kBmetaDigestBytes = 32;
inline constexpr size_t kBmetaDigestHexLength = kBmetaDigestBytes * 2;

enum class ExportKind : uint8_t {
    Function = 0,
    Type = 1,
    Trait = 2,
    Alias = 3,
    Const = 4,
    Key = 5,
    Method = 6,
    Impl = 7,
    Unknown = 255,
};

[[nodiscard]] std::string_view export_kind_name(ExportKind kind) noexcept;
[[nodiscard]] ExportKind export_kind_from_name(std::string_view name) noexcept;

// One exported entry in a package's public interface. `symbol_digest` is an
// independent BLAKE3-256 over the downstream-observable contract of this symbol.
// For generic templates and `comptime` functions the body (or the transitive
// private comptime closure supplied by the caller) is folded directly into the
// digest, so a body-only edit invalidates precisely the consumers that used it.
struct ExportedSymbol {
    ExportKind kind = ExportKind::Function;
    std::string name;
    std::string signature;
    std::string symbol_digest;  // 64 lowercase hex characters
    bool is_template = false;
    bool is_comptime = false;
};

// Deterministic per-symbol digest. `body` must carry the full generic body or
// the reachable private comptime closure for `is_template` / `is_comptime`
// symbols; it is ignored for plain runtime functions.
[[nodiscard]] std::string compute_symbol_digest(ExportKind kind, std::string_view name,
                                                std::string_view signature, bool is_template,
                                                bool is_comptime, std::string_view body = {});

[[nodiscard]] ExportedSymbol make_exported_symbol(ExportKind kind, std::string name,
                                                  std::string signature, bool is_template,
                                                  bool is_comptime, std::string_view body = {});

// Positive references (name + digest observed by the consumer) and negative
// lookups (names the consumer probed that did not resolve in the upstream
// package) recorded for one consumer -> one upstream package edge.
struct UsedSymbol {
    std::string name;
    std::string symbol_digest;
};

struct UsedSymbols {
    std::string upstream_package;
    std::vector<UsedSymbol> referenced;
    std::vector<std::string> negative;

    [[nodiscard]] bool empty() const noexcept { return referenced.empty() && negative.empty(); }
    void normalize();  // sort + de-duplicate for deterministic cache records
};

struct HostBmeta {
    std::string pkg_name;
    std::string semantic_fingerprint;  // 64 hex
    std::string link_fingerprint;      // 64 hex
    std::vector<ExportedSymbol> symbols;
    std::string json_payload;  // canonical JSON, preserved byte-for-byte

    [[nodiscard]] const ExportedSymbol* find_symbol(std::string_view name) const;
    void sort_symbols();
};

// semantic_fingerprint covers the exported symbol contracts only, so private
// runtime body edits leave it untouched.
[[nodiscard]] std::string compute_semantic_fingerprint(std::string_view pkg,
                                                       std::vector<ExportedSymbol> symbols);

// link_fingerprint binds the semantic contract to the compiled object/archive
// digest, so it changes whenever a private runtime body changes.
[[nodiscard]] std::string compute_link_fingerprint(std::string_view semantic_fingerprint,
                                                   std::string_view artifact_digest);

// Fills in missing symbol digests, sorts the table, and derives both level
// fingerprints plus the canonical JSON payload.
[[nodiscard]] HostBmeta finalize_bmeta(HostBmeta meta, std::string_view artifact_digest = {});

[[nodiscard]] std::string render_bmeta_json(const HostBmeta& meta);

enum class BmetaEncoding {
    Binary,
    LegacyJson,
};

[[nodiscard]] bool is_bmeta_bin(std::string_view bytes) noexcept;

// Strict binary decoder: rejects bad magic, unknown versions/flags, truncated
// inputs, oversized sections, unsorted or duplicate symbols, and checksum
// mismatches.
[[nodiscard]] bool decode_bmeta_bin(std::string_view bytes, HostBmeta& out, std::string& err);

// Transparent reader for both `KBM2` binaries and the legacy stage-0 JSON
// envelope (`{"version":1,"semantic_fingerprint":...,"summary":...}`).
[[nodiscard]] bool decode_bmeta(std::string_view bytes, HostBmeta& out, BmetaEncoding* encoding,
                                std::string& err);

// Parses either the canonical v2 JSON payload or a legacy stage-0 JSON envelope.
[[nodiscard]] bool parse_bmeta_json(std::string_view json, HostBmeta& out, std::string& err);

// Deterministic binary encoder. Symbols are sorted by name, the JSON payload is
// canonicalized, and the trailing checksum is always recomputed.
[[nodiscard]] bool encode_bmeta_bin(const HostBmeta& meta, std::string& out, std::string& err);
[[nodiscard]] std::string encode_bmeta_bin(const HostBmeta& meta);

enum class EarlyCutoffVerdictKind : uint8_t {
    Level1,  // only link_fingerprint changed -> zero downstream rebuilds
    Level2,  // semantic_fingerprint changed but used symbols are unchanged
    Rebuild,
};

struct EarlyCutoffVerdict {
    EarlyCutoffVerdictKind kind = EarlyCutoffVerdictKind::Rebuild;
    std::string reason;

    [[nodiscard]] bool hit() const noexcept { return kind != EarlyCutoffVerdictKind::Rebuild; }
};

// Sound two-level per-symbol cutoff decision. `used_recorded` must be false
// when the consumer has no durable symbol-usage record, which forces a rebuild.
[[nodiscard]] EarlyCutoffVerdict evaluate_early_cutoff(const HostBmeta& previous,
                                                       const HostBmeta& current,
                                                       const UsedSymbols& used,
                                                       bool used_recorded = true);

}  // namespace keel::build

// Coarse-grained C ABI so Stage-1 can drive the whole codec in one bulk FFI
// call. Every function returns a malloc'd, NUL-terminated buffer (or nullptr on
// failure) and must be released with `keel_host_bmeta_free`. No exception ever
// crosses this boundary.
extern "C" {

const char* keel_host_bmeta_encode_bin(const char* json, size_t json_len, size_t* out_len);
const char* keel_host_bmeta_decode_json(const char* bytes, size_t len, size_t* out_len);
const char* keel_host_bmeta_symbol_digests(const char* bytes, size_t len, size_t* out_len);
void keel_host_bmeta_free(const char* buffer);
int64_t keel_host_bmeta_last_error_code();
const char* keel_host_bmeta_last_error_message();

}
