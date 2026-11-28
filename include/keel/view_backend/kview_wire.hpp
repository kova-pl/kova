#pragma once

#include "keel/view_backend/view_hir.hpp"

#include <array>
#include <cstddef>
#include <optional>
#include <stdexcept>
#include <type_traits>

namespace keel::view_backend {

inline constexpr uint32_t kKviewMagic = 0x3157564b;
inline constexpr uint16_t kKviewMajor = 1;
inline constexpr uint16_t kKviewMinMinor = 0;
inline constexpr uint16_t kKviewMinor = 1;
inline constexpr uint32_t kKviewHeaderSize = 32;
inline constexpr uint32_t kKviewDirectoryEntrySize = 16;
inline constexpr uint32_t kKviewSectionAlignment = 4;
inline constexpr uint32_t kKviewImportSize = 24;
inline constexpr uint32_t kKviewProgramEntrySize = 12;
inline constexpr uint32_t kKviewSourceMapEntrySize = 16;
inline constexpr uint32_t kKviewAgentRecordSize = 32;

enum RequiredFeature : uint32_t {
    FEAT_SSR_SECTION = 1u << 0,
    FEAT_SANDBOX_PKG = 1u << 1,
    FEAT_ED25519_SIGNED = 1u << 2,
    FEAT_EXPR_BYTECODE = 1u << 3,
    FEAT_AGENT_SCHEMA = 1u << 4,
};

// The package envelope owns signature verification. KVW1 has no signature payload.
inline constexpr uint32_t kSupportedKviewFeatures =
    FEAT_SSR_SECTION | FEAT_SANDBOX_PKG | FEAT_EXPR_BYTECODE | FEAT_AGENT_SCHEMA;

enum class SectionTag : uint32_t {
    STRP = 0x50525453, STYL = 0x4c595453, FIMP = 0x504d4946, CIMP = 0x504d4943,
    CHLD = 0x444c4843, PROG = 0x474f5250, HTML = 0x4c4d5448, SMAP = 0x50414d53,
    AGNT = 0x544e4741,
};

struct KviewHeader {
    uint32_t magic;
    uint16_t wire_major;
    uint16_t wire_minor;
    uint32_t required_features;
    uint32_t target_abi_id;
    uint32_t total_byte_len;
    uint64_t state_layout_fingerprint;
    uint16_t section_count;
    uint16_t reserved;
};

struct KviewSection {
    SectionTag tag;
    uint32_t offset;
    uint32_t length;
    uint32_t count;
    std::span<const uint8_t> bytes;
};

// Operands are packed and little-endian. Opcodes are u8. STRP indexes are u32.
// A literal is {codec:u16, reserved:u16=0, bits:u64}. String literals store a
// STRP index in bits. A property literal is {property:u16, tier:u8,
// reserved:u8=0, literal}. Each STYL record is {property_count:u32, properties...}.
// PROG starts with count entries {template_id:u32, offset:u32, length:u32},
// with offsets relative to PROG. Programs follow in entry order, root first.
// HTML is {fragment_count:u32, css_count:u32, fragment_str_idxs[], css_str_idxs[]}.
// SMAP entries are {pc:u32, file_str_idx:u32, line:u32, col:u32}, ordered by
// instruction start pc relative to PROG.
enum class Opcode : uint8_t {
    // {primitive:u8, tier:u8, boundary:u8, structural_slot_id:u32, style_idx:u32}
    OpenNode = 0x01,
    CloseNode = 0x02,
    SetLiteralProperty = 0x03,  // property literal
    SetPlatformProperty = 0x04, // platform_mask:u8, property literal
    WriteProperty = 0x05,       // property:u16, tier:u8, codec:u16, pops value
    BindEvent = 0x06,           // event_id:u32, callback_idx:u32
    // Structural operations carry DIRTY_TREE (u8) and a structural slot (u32).
    When = 0x07,        // tier, slot, then_template:u32, else_template:u32, pops Bool
    Each = 0x08,        // tier, slot, template_id:u32, pops U32 iteration count
    InvokeChild = 0x09, // tier, slot, child_idx:u32
    PushLiteral = 0x10,   // literal
    ReadField = 0x11,     // field_idx:u32, pushes field codec
    ReadSignal = 0x12,    // field_idx:u32, pushes registry-declared signal value codec
    DispatchThunk = 0x13, // callback_idx:u32, uses registry-declared signature
    Add = 0x14, Subtract = 0x15, Multiply = 0x16, Divide = 0x17,
    Equal = 0x18, Less = 0x19,
    Not = 0x1a, And = 0x1b, Or = 0x1c, ToString = 0x1d, Concat = 0x1e,
};

struct KviewHtml {
    // Fragments may include <!--k:slot_id--> anchors.
    std::vector<std::string> fragments;
    std::vector<std::string> atomic_css;
};

struct KviewEncodeOptions {
    uint32_t required_features = 0;
    std::optional<KviewHtml> html;
    bool include_source_map = false;
    bool require_agent_schema = false;
};

[[nodiscard]] constexpr uint32_t target_abi_id(uint8_t ptr_bytes) noexcept {
    return (1u << 16) | ptr_bytes;
}

[[nodiscard]] constexpr bool valid_target_abi_id(uint32_t abi) noexcept {
    return abi == target_abi_id(4) || abi == target_abi_id(8);
}

// Hashes the ABI and full field layout contract in tuple order. Callers may
// pass fields beyond this module's imports so all views share the host layout.
[[nodiscard]] uint64_t compute_state_layout_fingerprint(
    uint32_t abi, std::span<const FieldImport> fields);

// Throws std::runtime_error on invalid structure or an unrepresentable unit.
[[nodiscard]] std::vector<uint8_t> encode_kview_module(
    const ViewHirUnit& unit, const KviewEncodeOptions& options = {});

// Slices borrow their input. Keep the bytes alive and immutable while using
// a cursor, reader, or verified module. Reads throw on truncation.
class KviewCursor {
public:
    explicit KviewCursor(std::span<const uint8_t> bytes) : remaining_(bytes) {}

    template<class T>
    [[nodiscard]] T read() {
        static_assert(std::is_unsigned_v<T> && !std::is_same_v<T, bool> && sizeof(T) <= 8);
        const auto bytes = take(sizeof(T));
        uint64_t value = 0;
        for (size_t i = 0; i < bytes.size(); ++i)
            value |= uint64_t{bytes[i]} << (8 * i);
        return static_cast<T>(value);
    }

    [[nodiscard]] std::span<const uint8_t> take(size_t length);
    [[nodiscard]] std::string_view read_string();
    [[nodiscard]] size_t remaining() const noexcept { return remaining_.size(); }

private:
    std::span<const uint8_t> remaining_;
};

class KviewModuleView {
public:
    // Validates envelope and directory. Use verify_kview_module for authority
    // and payload validation before handing a module to a host.
    [[nodiscard]] static KviewModuleView read(std::span<const uint8_t> bytes);
    [[nodiscard]] const KviewHeader& header() const noexcept { return header_; }
    [[nodiscard]] std::optional<KviewSection> section(SectionTag tag) const noexcept;

private:
    KviewModuleView() = default;
    KviewHeader header_{};
    std::array<KviewSection, 9> sections_{};
};

struct KviewProgram {
    uint32_t template_id;
    uint32_t offset;
    std::span<const uint8_t> bytes;
};

[[nodiscard]] KviewProgram read_kview_program(const KviewSection& section, uint32_t index);

// Record decoders check truncation and reserved bits. The verifier checks
// codec, role, pool and host authority constraints.
struct KviewCallbackRecord {
    uint64_t callback_id;
    uint64_t signature_id;
    CallbackRole role;
    bool package_callable;
    uint32_t name_str_idx;
};

struct KviewChildRecord {
    uint64_t child_view_id;
    uint64_t bmeta_contract_hash;
    uint32_t name_str_idx;
};

[[nodiscard]] FieldImport read_kview_field(KviewCursor& cursor);
[[nodiscard]] KviewCallbackRecord read_kview_callback(KviewCursor& cursor);
[[nodiscard]] KviewChildRecord read_kview_child(KviewCursor& cursor);

// AGNT starts with count fixed records, followed by one packed block per
// record, in record order. The two offsets are relative to AGNT. Each block:
//   section_list_idx -> {count:u32, STRP indices:u32[count]}
//   {confirm:u32, shown:u32, domain:u8, reserved:u8, capabilities:u16,
//    policies:u16, reserved:u16, file:u32, line:u32, col:u32, end_line:u32, end_col:u32}
//   domain payload (NumericRange: 3 binary64s, ClosedItems: counted STRP list)
//   extra policies {kind:u8, reserved:u8, reserved:u16, confirm:u32}[]
//   capabilities {name:u32, flags:u16, policy_idx:u16}[]
//   action_table_offset -> {name:u32, callback:u32, capability_idx:u16,
//       policy_idx:u16, parameter_count:u16, reserved:u16, codecs:u16[]}[]
// Reserved fields are zero. Binding refs pack the kind in bits 31:30 and a
// STRP or FIMP index in bits 29:0. kNoIndex denotes absent optional bindings,
// row text or source file. Absent source positions are zero. Policy index 0
// denotes the node policy, extra policies are one-based. Capabilities are
// zero-based with UINT16_MAX as the absent capability. There is no padding.
struct KviewAgentRecord {
    uint32_t template_id;
    uint32_t structural_slot_id;
    uint32_t kind_str_idx;
    uint32_t label_prog_or_str;
    uint32_t section_list_idx;
    uint32_t row_slot_id;
    uint16_t policy_and_flags; // Policy kind in low byte, agent flags in high byte.
    uint16_t action_count;
    uint32_t action_table_offset;
};

struct KviewAgentBinding {
    AgentBindingKind kind;
    uint32_t index;
};

struct KviewAgentPolicy {
    AgentPolicyKind kind;
    uint32_t confirm_ref;
};

struct KviewAgentCapability {
    uint32_t name_str_idx;
    uint16_t flags;
    uint16_t policy_idx;
};

struct KviewAgentAction {
    uint32_t name_str_idx;
    uint32_t callback_idx;
    uint16_t capability_idx;
    uint16_t policy_idx;
    std::vector<CodecId> parameters;
};

struct KviewAgentSourceSpan {
    uint32_t file_str_idx;
    uint32_t line, col, end_line, end_col;
};

struct KviewAgentNode {
    KviewAgentRecord record;
    std::vector<uint32_t> section_chain;
    KviewAgentPolicy policy;
    uint32_t shown_ref;
    AgentValueDomainKind domain;
    std::optional<AgentNumericRange> numeric_range;
    std::vector<uint32_t> closed_items;
    KviewAgentSourceSpan source_span;
    std::vector<KviewAgentPolicy> policies;
    std::vector<KviewAgentCapability> capabilities;
    std::vector<KviewAgentAction> actions;
};

[[nodiscard]] KviewAgentRecord read_kview_agent_record(KviewCursor& cursor);
[[nodiscard]] KviewAgentBinding read_kview_agent_binding(uint32_t ref);

// Validates table boundaries and framing as each node is decoded. The
// verifier additionally checks all referenced indices and contracts.
class KviewAgentReader {
public:
    explicit KviewAgentReader(const KviewSection& section);
    [[nodiscard]] KviewAgentNode read();
    void finish() const;

private:
    size_t length_;
    KviewCursor records_;
    KviewCursor body_;
};

} // namespace keel::view_backend
