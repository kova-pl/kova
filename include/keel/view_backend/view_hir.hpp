#pragma once

#include <cstdint>
#include <limits>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <vector>

namespace keel::view_backend {

inline constexpr std::string_view kViewHirSchema = "keel.view_hir.v1";
inline constexpr uint32_t kNoIndex = std::numeric_limits<uint32_t>::max();
inline constexpr uint32_t kMaxViewDepth = 1024;

enum class PrimitiveKind : uint8_t {
    View = 0, Text = 1, Image = 2, Scroll = 3, VirtualList = 4, Input = 5,
    Canvas = 6, Overlay = 7,
};

enum class DirtyTier : uint8_t {
    DIRTY_COMPOSITE = 0, DIRTY_PAINT = 1, DIRTY_LAYOUT = 2, DIRTY_TREE = 3,
};

enum BoundaryFlags : uint8_t {
    BOUNDARY_RELAYOUT_RIGID = 0x01, BOUNDARY_REPAINT_LAYER = 0x02,
};

enum PlatformMask : uint8_t {
    PLATFORM_MACOS = 0x01, PLATFORM_WINDOWS = 0x02, PLATFORM_LINUX_GTK4 = 0x04,
    PLATFORM_WEB = 0x08, PLATFORM_SIM = 0x10,
};

enum class CodecId : uint16_t {
    Bool = 1, I32 = 2, I64 = 3, U32 = 4, U64 = 5, F32 = 6, F64 = 7,
    GermanString24 = 8, SignalHandle8 = 9, EnumTag32 = 10,
};

enum class CallbackRole : uint8_t {
    EventVoid = 0, PureMemoThunk = 1, PackageHostFn = 2,
    PureChangeValidator = 3, AgentActionEntry = 4,
};

// Stable IDs shared by static props, reactive writes, and style constants.
enum class PropertyId : uint16_t {
    Transform = 0, Opacity = 1, ScrollX = 2, ScrollY = 3,
    Bg = 4, Color = 5, BorderColor = 6, Shadow = 7, Radius = 8,
    Text = 9, Width = 10, Height = 11, MinWidth = 12, MinHeight = 13,
    MaxWidth = 14, MaxHeight = 15, Padding = 16, Margin = 17, Gap = 18,
    Flex = 19, Direction = 20, Align = 21, Justify = 22, Font = 23,
    FontSize = 24, BorderWidth = 25, WhenBranch = 26, Items = 27,
    DynamicChildren = 28, WindowDrag = 29, Backdrop = 30,
};

struct PropertySchema {
    PropertyId property_id;
    std::string_view name;
    DirtyTier dirty_tier;
    CodecId codec_id;
};

[[nodiscard]] std::span<const PropertySchema> property_schemas() noexcept;
[[nodiscard]] const PropertySchema* property_schema(PropertyId id) noexcept;

// The storage width in the target layout. Returns zero for an unknown codec.
[[nodiscard]] uint32_t codec_width(CodecId codec) noexcept;

struct FieldImport {
    uint64_t owner_type_id = 0;
    uint32_t field_id = 0;
    CodecId codec_id = CodecId::Bool;
    uint16_t align = 1;
    uint32_t offset = 0;
    uint32_t width = 1;
    bool operator==(const FieldImport&) const = default;
};

struct CallbackImport {
    uint64_t callback_id = 0;
    uint64_t signature_id = 0;
    CallbackRole role = CallbackRole::EventVoid;
    bool package_callable = false;
    std::string name;
    bool operator==(const CallbackImport&) const = default;
};

// This is the complete cross-package dependency of a parent HIR unit.
struct ChildViewImport {
    uint64_t child_view_id = 0;
    uint64_t bmeta_contract_hash = 0;
    std::string name;
    bool operator==(const ChildViewImport&) const = default;
};

// Scalars carry their exact low bits, including IEEE-754 float bits. Strings
// use text with bits = 0. Signal handles can only originate from the host.
struct Literal {
    CodecId codec_id = CodecId::Bool;
    uint64_t bits = 0;
    std::string text;
    bool operator==(const Literal&) const = default;
};

struct PropertyWrite {
    PropertyId property_id = PropertyId::Text;
    DirtyTier dirty_tier = DirtyTier::DIRTY_LAYOUT;
    Literal value;
    bool operator==(const PropertyWrite&) const = default;
};

struct StyleConstant {
    // Unique properties, ordered by property_id in normalized style constants.
    std::vector<PropertyWrite> props;
    bool operator==(const StyleConstant&) const = default;
};

enum class ExprOp : uint8_t {
    Literal = 0, ReadField = 1, ReadSignal = 2, DispatchThunk = 3,
    Add = 4, Subtract = 5, Multiply = 6, Divide = 7, Equal = 8, Less = 9,
    Not = 10, And = 11, Or = 12, ToString = 13, Concat = 14,
};

struct ExprInstruction {
    ExprOp op = ExprOp::Literal;
    Literal value;               // Literal
    uint32_t import_idx = 0;     // ReadField, ReadSignal, DispatchThunk
    bool operator==(const ExprInstruction&) const = default;
};

struct ReactiveBinding {
    PropertyId property_id = PropertyId::Text;
    DirtyTier dirty_tier = DirtyTier::DIRTY_LAYOUT;
    std::vector<ExprInstruction> expression;
    bool operator==(const ReactiveBinding&) const = default;
};

struct EventBinding {
    uint32_t event_id = 0;
    uint32_t callback_idx = 0;
    bool operator==(const EventBinding&) const = default;
};

struct PlatformBag {
    uint8_t platform_mask = 0;
    std::vector<PropertyWrite> props;
    bool operator==(const PlatformBag&) const = default;
};

enum class ChildKind : uint8_t { Node = 0, When = 1, Each = 2, View = 3 };

struct ChildBinding {
    ChildKind kind = ChildKind::Node;
    uint32_t index = 0; // Node index, template ID (When/Each), or child import index.
    uint32_t else_template = kNoIndex;
    uint32_t structural_slot_id = 0;
    // When consumes Bool. Each consumes a U32 iteration count.
    std::vector<ExprInstruction> expression;
    bool operator==(const ChildBinding&) const = default;
};

struct SourceSpan {
    std::string file;
    uint32_t line = 0;
    uint32_t col = 0;
    uint32_t end_line = 0;
    uint32_t end_col = 0;
    bool operator==(const SourceSpan&) const = default;
};

enum class AgentPolicyKind : uint8_t { Allow = 0, Confirm = 1, Secret = 2, Hidden = 3 };

enum AgentNodeFlags : uint8_t {
    FLAG_CLOSED_DOMAIN = 0x01, FLAG_REVEALS_CHILDREN = 0x02,
    FLAG_SHOWN_PREDICATE = 0x04, FLAG_VIRTUAL_SOURCE = 0x08,
};

enum class AgentValueDomainKind : uint8_t { None, Bool, NumericRange, ClosedItems, Text };
enum class AgentBindingKind : uint8_t { StaticString, Field, Signal };

struct AgentBinding {
    AgentBindingKind kind = AgentBindingKind::StaticString;
    std::string text;
    uint32_t field_idx = kNoIndex;
    bool operator==(const AgentBinding&) const = default;
};

struct AgentNumericRange {
    // IEEE-754 binary64 bits, following the same convention as Literal.
    uint64_t min_bits = 0;
    uint64_t max_bits = 0;
    uint64_t step_bits = 0;
    bool operator==(const AgentNumericRange&) const = default;
};

struct AgentValueDomain {
    AgentValueDomainKind kind = AgentValueDomainKind::None;
    std::optional<AgentNumericRange> numeric_range;
    std::vector<std::string> closed_items;
    bool operator==(const AgentValueDomain&) const = default;
};

struct AgentPolicyDescriptor {
    AgentPolicyKind kind = AgentPolicyKind::Allow;
    std::optional<AgentBinding> confirm_expr;
    bool operator==(const AgentPolicyDescriptor&) const = default;
};

struct AgentCapabilityDescriptor {
    std::string name;
    uint16_t flags = 0; // Reserved in KVW1 v1.1.
    uint16_t policy_idx = 0;
    bool operator==(const AgentCapabilityDescriptor&) const = default;
};

struct AgentActionDescriptor {
    std::string name;
    uint32_t callback_idx = kNoIndex;
    std::vector<CodecId> parameters;
    uint16_t capability_idx = UINT16_MAX;
    uint16_t policy_idx = 0;
    bool operator==(const AgentActionDescriptor&) const = default;
};

struct AgentNodeDescriptor {
    uint32_t template_id = 0;
    uint32_t structural_slot_id = 0;
    std::string component_kind;
    AgentBinding label_expr;
    std::vector<std::string> section_chain;
    uint32_t row_text_slot = kNoIndex;
    AgentValueDomain value_domain;
    AgentPolicyKind policy_kind = AgentPolicyKind::Allow;
    std::optional<AgentBinding> confirm_expr;
    uint8_t agent_flags = 0;
    std::optional<AgentBinding> shown_predicate;
    std::vector<AgentActionDescriptor> actions;
    std::vector<AgentCapabilityDescriptor> capabilities;
    // Policy index zero denotes the node policy. Additional entries are one-based.
    std::vector<AgentPolicyDescriptor> policies;
    std::optional<SourceSpan> source_span;
    bool operator==(const AgentNodeDescriptor&) const = default;
};

struct ViewNode {
    uint32_t structural_slot_id = 0;
    PrimitiveKind primitive = PrimitiveKind::View;
    DirtyTier dirty_tier = DirtyTier::DIRTY_LAYOUT;
    uint8_t boundary_flags = 0;
    uint32_t style_idx = kNoIndex;
    std::vector<PropertyWrite> props;
    std::vector<ReactiveBinding> rx_bindings;
    std::vector<EventBinding> event_bindings;
    std::vector<PlatformBag> platform_bags;
    std::vector<ChildBinding> children;
    SourceSpan source_span;
    bool operator==(const ViewNode&) const = default;
};

struct ViewTemplate {
    uint32_t template_id = 0;
    // Nodes not referenced by another node are roots, in vector order.
    std::vector<ViewNode> nodes;
    bool operator==(const ViewTemplate&) const = default;
};

struct ViewHirUnit {
    std::string schema = std::string(kViewHirSchema);
    uint64_t view_id = 0;
    std::string module;
    std::string fn_name;
    uint32_t target_abi_id = 0;
    uint64_t state_layout_fingerprint = 0;
    std::vector<FieldImport> field_imports;
    std::vector<CallbackImport> callback_imports;
    std::vector<ChildViewImport> child_imports;
    std::vector<StyleConstant> style_constants;
    std::vector<ViewTemplate> templates; // The first template is the entry point.
    std::vector<AgentNodeDescriptor> agent_descriptors;
    bool operator==(const ViewHirUnit&) const = default;
};

// Invalid JSON, schema identifiers, and UTF-8 are reported via std::runtime_error.
[[nodiscard]] ViewHirUnit parse_view_hir_json(std::string_view json);
[[nodiscard]] std::string serialize_view_hir_json(const ViewHirUnit& unit);
[[nodiscard]] std::string compute_view_hir_digest(const ViewHirUnit& unit);

} // namespace keel::view_backend
