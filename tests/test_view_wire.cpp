#include "keel/view_backend/kview_verifier.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <source_location>
#include <tuple>

using namespace keel::view_backend;

namespace {

using Bytes = std::vector<uint8_t>;
using enum CodecId;
using enum DirtyTier;
using enum PropertyId;

void check(bool condition, std::string_view message = "check failed",
           const std::source_location location = std::source_location::current()) {
    if (condition) return;
    std::cerr << location.file_name() << ':' << location.line() << ": " << message << '\n';
    std::exit(EXIT_FAILURE);
}

void accepts(std::span<const uint8_t> bytes, const ViewHostRegistry& registry, bool sandbox = false,
             const std::source_location location = std::source_location::current()) {
    const auto result = verify_kview_module(bytes, registry, sandbox);
    check(bool(result), result.diagnostic, location);
}

void rejects(std::span<const uint8_t> bytes, const ViewHostRegistry& registry,
             std::string_view message, bool sandbox = false,
             const std::source_location location = std::source_location::current()) {
    const auto result = verify_kview_module(bytes, registry, sandbox);
    check(!result, "invalid module was accepted", location);
    check(result.diagnostic.find(message) != std::string::npos, result.diagnostic, location);
}

template<class Function>
void throws(Function function, const std::source_location location = std::source_location::current()) {
    try {
        function();
    } catch (const std::runtime_error&) {
        return;
    }
    check(false, "expected a validation error", location);
}

ViewNode node(uint32_t slot, PrimitiveKind primitive = PrimitiveKind::View) {
    ViewNode result;
    result.structural_slot_id = slot;
    result.primitive = primitive;
    return result;
}

ChildBinding child_node(uint32_t index) {
    ChildBinding child;
    child.index = index;
    return child;
}

ExprInstruction op(ExprOp opcode, uint32_t index = 0) {
    return {opcode, {}, index};
}

ExprInstruction constant(CodecId codec, uint64_t bits = 0, std::string text = {}) {
    return {ExprOp::Literal, {codec, bits, std::move(text)}, 0};
}

void patch32(Bytes& bytes, size_t offset, uint32_t value) {
    for (size_t i = 0; i < 4; ++i) bytes.at(offset + i) = static_cast<uint8_t>(value >> (8 * i));
}

KviewSection section(std::span<const uint8_t> bytes, SectionTag tag) {
    return KviewModuleView::read(bytes).section(tag).value();
}

size_t directory_entry(std::span<const uint8_t> bytes, SectionTag tag) {
    const auto module = KviewModuleView::read(bytes);
    KviewCursor directory(bytes.subspan(kKviewHeaderSize));
    for (size_t i = 0; i < module.header().section_count; ++i) {
        const auto entry_tag = directory.read<uint32_t>();
        if (entry_tag == static_cast<uint32_t>(tag))
            return kKviewHeaderSize + i * kKviewDirectoryEntrySize;
        (void)directory.take(12);
    }
    check(false, "missing section directory entry");
    return 0;
}

std::vector<std::string_view> strings(std::span<const uint8_t> bytes) {
    auto pool = section(bytes, SectionTag::STRP);
    KviewCursor cursor(pool.bytes);
    std::vector<std::string_view> result;
    for (uint32_t i = 0; i < pool.count; ++i) result.push_back(cursor.read_string());
    check(cursor.remaining() == 0);
    return result;
}

struct Fixture {
    ViewHirUnit unit;
    ViewHostRegistry registry;
};

Fixture fixture() {
    Fixture sample;
    auto& hir = sample.unit;
    hir.view_id = UINT64_MAX;
    hir.module = "ui.订单";
    hir.fn_name = "panel\"\\\n";
    hir.target_abi_id = target_abi_id(8);
    hir.field_imports = {
        {900, 1, I64, 8, 16, 8},
        {900, 2, SignalHandle8, 8, 24, 8},
        {900, 3, Bool, 1, 32, 1},
        {900, 4, U32, 4, 36, 4}, // Unused but still subject to import authority.
    };
    hir.state_layout_fingerprint = compute_state_layout_fingerprint(hir.target_abi_id, hir.field_imports);
    hir.callback_imports = {
        {100, 101, CallbackRole::EventVoid, true, "on_click"},
        {200, 201, CallbackRole::PureMemoThunk, true, "format"},
        {300, 301, CallbackRole::PackageHostFn, true, "host_predicate"},
    };
    hir.child_imports = {{400, UINT64_C(0xaabbccdd11223344), "pkg::child"}};
    hir.style_constants = {{
        {{Transform, DIRTY_COMPOSITE, {GermanString24, 0, "translate(0, 0)"}},
         {Bg, DIRTY_PAINT, {U32, 0x223344ff, {}}}}
    }};

    auto root = node(10);
    root.style_idx = 0;
    root.boundary_flags = BOUNDARY_RELAYOUT_RIGID | BOUNDARY_REPAINT_LAYER;
    root.source_span = {"ui/panel.keel", 12, 4, 98, 5};
    root.props = {{Width, DIRTY_LAYOUT, {F32, std::bit_cast<uint32_t>(300.0f), {}}}};
    root.platform_bags = {{PLATFORM_MACOS, {{Backdrop, DIRTY_PAINT, {EnumTag32, 1, {}}}}}};
    root.children = {child_node(1), child_node(2), child_node(3), child_node(4),
        {ChildKind::When, 204, 205, 50, {op(ExprOp::ReadField, 2), op(ExprOp::DispatchThunk, 2)}},
        {ChildKind::Each, 206, kNoIndex, 51, {op(ExprOp::ReadSignal, 1)}},
        {ChildKind::View, 0, kNoIndex, 52, {}}};

    auto title = node(11, PrimitiveKind::Text);
    title.source_span = {"ui/panel.keel", 14, 6, 20, 7};
    title.event_bindings = {{7, 0}};
    title.rx_bindings = {{Text, DIRTY_LAYOUT, {
        constant(GermanString24, 0, "总额💳 "), op(ExprOp::ReadField, 0),
        constant(I64, 100), op(ExprOp::Divide), op(ExprOp::DispatchThunk, 1),
        op(ExprOp::ToString), op(ExprOp::Concat),
    }}};
    auto image = node(12, PrimitiveKind::Image);
    image.props = {{Opacity, DIRTY_COMPOSITE, {F32, std::bit_cast<uint32_t>(1.0f), {}}}};

    hir.templates = {
        {203, {root, title, image, node(13, PrimitiveKind::Scroll), node(14, PrimitiveKind::VirtualList)}},
        {204, {node(15, PrimitiveKind::Input)}},
        {205, {node(16, PrimitiveKind::Canvas)}},
        {206, {node(17, PrimitiveKind::Overlay)}},
    };

    auto& registry = sample.registry;
    registry.target_abi_id = hir.target_abi_id;
    registry.state_layout_fingerprint = hir.state_layout_fingerprint;
    registry.field_imports = hir.field_imports;
    registry.callback_imports = {
        {hir.callback_imports[0], {}, std::nullopt},
        {hir.callback_imports[1], {I64}, GermanString24},
        {hir.callback_imports[2], {Bool}, Bool},
    };
    registry.child_imports = hir.child_imports;
    registry.signal_value_codecs.emplace(std::pair{900, 2}, U32);
    return sample;
}

void test_round_trip() {
    const auto sample = fixture();
    const auto& hir = sample.unit;
    const auto json = serialize_view_hir_json(hir);
    check(json.starts_with("{\"schema\":\"keel.view_hir.v1\",\"view_id\":18446744073709551615"));
    const auto parsed = parse_view_hir_json("\t\n " + json + "\r");
    check(parsed == hir);
    check(serialize_view_hir_json(parsed) == json);
    check(compute_view_hir_digest(parsed) == compute_view_hir_digest(hir));
    auto escaped = json;
    escaped.replace(escaped.find("💳"), std::string_view("💳").size(), "\\uD83D\\uDCB3");
    check(parse_view_hir_json(escaped) == hir);

    const auto desktop = encode_kview_module(parsed);
    const auto result = verify_kview_module(desktop, sample.registry, true);
    check(bool(result), result.diagnostic);
    const auto& module = *result.module;
    check(std::ranges::equal(std::span(desktop).first<8>(),
                            std::array<uint8_t, 8>{'K', 'V', 'W', '1', 1, 0, 0, 0}));
    check(module.header().target_abi_id == 0x00010008);
    check(module.header().state_layout_fingerprint == hir.state_layout_fingerprint);
    check(module.header().state_layout_fingerprint == UINT64_C(0x61e767957682c4c1));
    check(module.header().total_byte_len == desktop.size());
    check(module.header().section_count == 6);
    check(module.header().required_features == FEAT_EXPR_BYTECODE);
    check(!module.section(SectionTag::HTML) && !module.section(SectionTag::SMAP));
    check(module.section(SectionTag::STRP)->bytes.data() ==
          desktop.data() + module.section(SectionTag::STRP)->offset);
    check(encode_kview_module(hir) == desktop);

    auto pool = strings(desktop);
    const auto styles = *module.section(SectionTag::STYL);
    check(styles.count == 1);
    KviewCursor style(styles.bytes);
    check(style.read<uint32_t>() == 2);
    check(style.read<uint16_t>() == static_cast<uint16_t>(Transform));
    check(style.read<uint8_t>() == static_cast<uint8_t>(DIRTY_COMPOSITE));
    check(style.read<uint8_t>() == 0);
    check(style.read<uint16_t>() == static_cast<uint16_t>(GermanString24));
    check(style.read<uint16_t>() == 0);
    check(pool.at(style.read<uint64_t>()) == "translate(0, 0)");

    const auto fields = *module.section(SectionTag::FIMP);
    check(fields.count == hir.field_imports.size());
    KviewCursor field_cursor(fields.bytes);
    for (const auto& field : hir.field_imports) check(read_kview_field(field_cursor) == field);
    check(field_cursor.remaining() == 0);
    check(std::ranges::equal(fields.bytes.first<24>(), std::array<uint8_t, 24>{
        0x84, 0x03, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 3, 0, 8, 0, 16, 0, 0, 0, 8, 0, 0, 0}));

    const auto callbacks = *module.section(SectionTag::CIMP);
    check(callbacks.count == hir.callback_imports.size());
    KviewCursor callback_cursor(callbacks.bytes);
    for (const auto& expected : hir.callback_imports) {
        const auto seen = read_kview_callback(callback_cursor);
        check(seen.callback_id == expected.callback_id && seen.signature_id == expected.signature_id &&
              seen.role == expected.role && seen.package_callable == expected.package_callable &&
              pool.at(seen.name_str_idx) == expected.name);
    }
    check(callback_cursor.remaining() == 0);

    const auto children = *module.section(SectionTag::CHLD);
    KviewCursor child_cursor(children.bytes);
    const auto child = read_kview_child(child_cursor);
    check(child.child_view_id == hir.child_imports[0].child_view_id &&
          child.bmeta_contract_hash == hir.child_imports[0].bmeta_contract_hash &&
          pool.at(child.name_str_idx) == hir.child_imports[0].name);
    check(child_cursor.remaining() == 0);

    const auto programs = *module.section(SectionTag::PROG);
    check(programs.count == hir.templates.size());
    for (uint32_t i = 0; i < programs.count; ++i) {
        const auto entry = read_kview_program(programs, i);
        check(entry.template_id == hir.templates[i].template_id);
        KviewCursor cursor(entry.bytes);
        const auto& first = hir.templates[i].nodes.front();
        check(cursor.read<uint8_t>() == static_cast<uint8_t>(Opcode::OpenNode));
        check(cursor.read<uint8_t>() == static_cast<uint8_t>(first.primitive));
        check(cursor.read<uint8_t>() == static_cast<uint8_t>(first.dirty_tier));
        check(cursor.read<uint8_t>() == first.boundary_flags);
        check(cursor.read<uint32_t>() == first.structural_slot_id);
        check(cursor.read<uint32_t>() == first.style_idx);
        check(entry.bytes.data() == programs.bytes.data() + entry.offset);
    }

    KviewEncodeOptions options;
    options.required_features = FEAT_SANDBOX_PKG;
    options.html = KviewHtml{{"<main>订单<!--k:50--></main>"}, {".k_c4a9{display:flex}"}};
    options.include_source_map = true;
    const auto combined = encode_kview_module(parsed, options);
    accepts(combined, sample.registry);
    const auto combined_view = KviewModuleView::read(combined);
    check(combined_view.header().section_count == 8);
    check(combined_view.header().required_features ==
          (FEAT_SSR_SECTION | FEAT_SANDBOX_PKG | FEAT_EXPR_BYTECODE));
    pool = strings(combined);
    const auto html = section(combined, SectionTag::HTML);
    check(html.count == 2);
    KviewCursor html_cursor(html.bytes);
    check(html_cursor.read<uint32_t>() == 1 && html_cursor.read<uint32_t>() == 1);
    check(pool.at(html_cursor.read<uint32_t>()) == options.html->fragments.front());
    check(pool.at(html_cursor.read<uint32_t>()) == options.html->atomic_css.front());
    check(html_cursor.remaining() == 0);

    const auto map = section(combined, SectionTag::SMAP);
    check(map.count == 2);
    KviewCursor maps(map.bytes);
    check(maps.read<uint32_t>() == read_kview_program(section(combined, SectionTag::PROG), 0).offset);
    const auto& source = hir.templates.front().nodes.front().source_span;
    check(pool.at(maps.read<uint32_t>()) == source.file);
    check(maps.read<uint32_t>() == source.line && maps.read<uint32_t>() == source.col);

    auto unaligned = Bytes{0};
    unaligned.insert(unaligned.end(), combined.begin(), combined.end());
    accepts(std::span(unaligned).subspan(1), sample.registry);
}

void test_agent_hir_json() {
    auto sample = fixture();
    const auto original = serialize_view_hir_json(sample.unit);
    check(original.find("\"agent_descriptors\"") == std::string::npos);
    auto& descriptor = sample.unit.agent_descriptors.emplace_back();
    descriptor.template_id = 203;
    descriptor.structural_slot_id = 10;
    descriptor.component_kind = "select";
    descriptor.label_expr = {AgentBindingKind::Signal, {}, 1};
    descriptor.section_chain = {"通知设置", "邮件"};
    descriptor.value_domain = {AgentValueDomainKind::ClosedItems, std::nullopt, {"yes", "no"}};
    descriptor.policy_kind = AgentPolicyKind::Confirm;
    descriptor.confirm_expr = AgentBinding{AgentBindingKind::StaticString, "Change preference?"};
    descriptor.capabilities = {{"preferences.write"}};
    descriptor.actions = {{"select", 3, {GermanString24}, 0, 0}};
    descriptor.source_span = SourceSpan{"/keel-ws/ui/panel.keel", 1, 2, 3, 4};
    const auto json = serialize_view_hir_json(sample.unit);
    check(parse_view_hir_json(json) == sample.unit);
    check(serialize_view_hir_json(parse_view_hir_json(json)) == json);
    sample.unit.agent_descriptors.clear();
    check(serialize_view_hir_json(sample.unit) == original);
}

Fixture agent_fixture() {
    auto sample = fixture();
    auto& hir = sample.unit;
    hir.field_imports.push_back({900, 5, GermanString24, 8, 40, 24});
    hir.field_imports.push_back({900, 6, SignalHandle8, 8, 64, 8});
    hir.state_layout_fingerprint = compute_state_layout_fingerprint(hir.target_abi_id, hir.field_imports);
    sample.registry.field_imports = hir.field_imports;
    sample.registry.state_layout_fingerprint = hir.state_layout_fingerprint;
    sample.registry.signal_value_codecs.emplace(std::pair{900, 6}, GermanString24);
    hir.callback_imports.push_back({401, 402, CallbackRole::AgentActionEntry, true, "set_item"});
    sample.registry.callback_imports.push_back({hir.callback_imports.back(), {GermanString24, Bool}, Bool});
    hir.callback_imports.push_back({501, 502, CallbackRole::PureChangeValidator, true, "validate"});
    sample.registry.callback_imports.push_back({hir.callback_imports.back(), {Bool}, Bool});

    auto& select = hir.agent_descriptors.emplace_back();
    select.template_id = 203;
    select.structural_slot_id = 10;
    select.component_kind = "select";
    select.label_expr = {AgentBindingKind::Signal, {}, 5};
    select.section_chain = {"通知设置", "邮件"};
    select.row_text_slot = 11;
    select.policy_kind = AgentPolicyKind::Confirm;
    select.confirm_expr = AgentBinding{AgentBindingKind::Field, {}, 4};
    select.agent_flags = FLAG_CLOSED_DOMAIN | FLAG_REVEALS_CHILDREN | FLAG_SHOWN_PREDICATE;
    select.shown_predicate = AgentBinding{AgentBindingKind::Field, {}, 2};
    select.value_domain = {AgentValueDomainKind::ClosedItems, std::nullopt, {"select", "off"}};
    select.policies = {{AgentPolicyKind::Confirm, AgentBinding{AgentBindingKind::StaticString, "Apply?"}}};
    select.capabilities = {{"preferences.write", 0, 1}};
    select.actions = {{"select", 3, {GermanString24, Bool}, 0, 1},
                      {"reset", 3, {GermanString24, Bool}, UINT16_MAX, 0}};
    select.source_span = SourceSpan{"/keel-ws/ui/panel.keel", 12, 4, 98, 5};

    auto& range = hir.agent_descriptors.emplace_back();
    range.template_id = 203;
    range.structural_slot_id = 11;
    range.component_kind = "slider";
    range.label_expr.text = "Volume";
    range.value_domain = {AgentValueDomainKind::NumericRange,
        AgentNumericRange{std::bit_cast<uint64_t>(0.0), std::bit_cast<uint64_t>(1.0),
                          std::bit_cast<uint64_t>(0.125)}, {}};

    for (const auto& [id, slot, policy, domain] : {
             std::tuple{203u, 51u, AgentPolicyKind::Hidden, AgentValueDomainKind::None},
             std::tuple{204u, 15u, AgentPolicyKind::Secret, AgentValueDomainKind::Text},
             std::tuple{205u, 16u, AgentPolicyKind::Allow, AgentValueDomainKind::Bool}}) {
        auto& node_desc = hir.agent_descriptors.emplace_back();
        node_desc.template_id = id;
        node_desc.structural_slot_id = slot;
        node_desc.component_kind = "input";
        node_desc.policy_kind = policy;
        node_desc.value_domain.kind = domain;
    }
    hir.agent_descriptors[2].agent_flags = FLAG_VIRTUAL_SOURCE;
    return sample;
}

// Simulate a v1.0 consumer whose directory parser tolerates newer minors and
// skips unfamiliar optional tags. Its feature mask is still the v1.0 mask.
std::span<const uint8_t> legacy_programs(std::span<const uint8_t> bytes) {
    KviewCursor header(bytes);
    if (header.read<uint32_t>() != kKviewMagic || header.read<uint16_t>() != 1) return {};
    (void)header.read<uint16_t>();
    constexpr uint32_t supported = FEAT_SSR_SECTION | FEAT_SANDBOX_PKG | FEAT_EXPR_BYTECODE;
    if (header.read<uint32_t>() & ~supported) return {};
    (void)header.take(16);
    const auto count = header.read<uint16_t>();
    (void)header.read<uint16_t>();
    std::span<const uint8_t> programs;
    for (uint16_t i = 0; i < count; ++i) {
        const auto tag = static_cast<SectionTag>(header.read<uint32_t>());
        const auto offset = header.read<uint32_t>();
        const auto size = header.read<uint32_t>();
        (void)header.read<uint32_t>();
        check(offset <= bytes.size() && size <= bytes.size() - offset);
        if (tag == SectionTag::PROG) programs = bytes.subspan(offset, size);
    }
    return programs;
}

void test_agent_round_trip() {
    const auto sample = agent_fixture();
    KviewEncodeOptions options;
    options.include_source_map = true;
    options.html = KviewHtml{{"hello"}, {}};
    const auto bytes = encode_kview_module(sample.unit, options);
    const auto verified = verify_kview_module(bytes, sample.registry, true);
    check(bool(verified), verified.diagnostic);
    const auto& module = *verified.module;
    check(module.header().wire_minor == 1 && module.header().section_count == 9);
    check((module.header().required_features & FEAT_AGENT_SCHEMA) == 0);
    const auto agnt = *module.section(SectionTag::AGNT);
    check(agnt.count == sample.unit.agent_descriptors.size());
    const auto pool = strings(bytes);
    KviewAgentReader reader(agnt);
    const auto select = reader.read();
    check(select.record.template_id == 203 && select.record.structural_slot_id == 10);
    check(select.record.section_list_idx == kKviewAgentRecordSize * agnt.count);
    check(select.record.row_slot_id == 11 && select.record.action_count == 2);
    check(select.record.policy_and_flags >> 8 ==
          (FLAG_CLOSED_DOMAIN | FLAG_REVEALS_CHILDREN | FLAG_SHOWN_PREDICATE));
    check(pool.at(select.record.kind_str_idx) == "select");
    const auto label = read_kview_agent_binding(select.record.label_prog_or_str);
    check(label.kind == AgentBindingKind::Signal && label.index == 5);
    const auto confirm = read_kview_agent_binding(select.policy.confirm_ref);
    check(select.policy.kind == AgentPolicyKind::Confirm &&
          confirm.kind == AgentBindingKind::Field && confirm.index == 4);
    const auto shown = read_kview_agent_binding(select.shown_ref);
    check(shown.kind == AgentBindingKind::Field && shown.index == 2);
    check(select.section_chain.size() == 2 && pool.at(select.section_chain[0]) == "通知设置" &&
          pool.at(select.section_chain[1]) == "邮件");
    check(select.domain == AgentValueDomainKind::ClosedItems && select.closed_items.size() == 2);
    check(select.closed_items[0] == select.record.kind_str_idx && pool.at(select.closed_items[1]) == "off");
    check(select.policies.size() == 1 && select.policies[0].kind == AgentPolicyKind::Confirm &&
          pool.at(read_kview_agent_binding(select.policies[0].confirm_ref).index) == "Apply?");
    check(select.capabilities.size() == 1 && select.capabilities[0].policy_idx == 1 &&
          pool.at(select.capabilities[0].name_str_idx) == "preferences.write");
    check(select.actions[0].name_str_idx == select.record.kind_str_idx &&
          select.actions[0].callback_idx == 3 && select.actions[0].parameters == std::vector{GermanString24, Bool});
    check(select.actions[0].capability_idx == 0 && select.actions[0].policy_idx == 1 &&
          select.actions[1].capability_idx == UINT16_MAX && select.actions[1].policy_idx == 0);
    check(pool.at(select.source_span.file_str_idx) == "/keel-ws/ui/panel.keel" &&
          select.source_span.line == 12 && select.source_span.col == 4 &&
          select.source_span.end_line == 98 && select.source_span.end_col == 5);
    const auto range = reader.read();
    check(range.domain == AgentValueDomainKind::NumericRange &&
          range.numeric_range == sample.unit.agent_descriptors[1].value_domain.numeric_range);
    check(pool.at(read_kview_agent_binding(range.record.label_prog_or_str).index) == "Volume");
    check(range.policy.kind == AgentPolicyKind::Allow && range.policy.confirm_ref == kNoIndex);
    for (size_t i = 2; i < sample.unit.agent_descriptors.size(); ++i) {
        const auto node_desc = reader.read();
        check(node_desc.policy.kind == sample.unit.agent_descriptors[i].policy_kind);
        check(node_desc.domain == sample.unit.agent_descriptors[i].value_domain.kind);
    }
    reader.finish();

    const auto old = fixture();
    const auto v10 = encode_kview_module(old.unit);
    check(KviewModuleView::read(v10).header().wire_minor == 0);
    accepts(v10, old.registry);
    check(std::ranges::equal(legacy_programs(bytes), module.section(SectionTag::PROG)->bytes));
    auto v11 = old.unit;
    v11.agent_descriptors.push_back(sample.unit.agent_descriptors[1]);
    const auto optional = encode_kview_module(v11);
    accepts(optional, old.registry);
    check(std::ranges::equal(legacy_programs(v10), legacy_programs(optional)));
    for (const auto tag : {SectionTag::PROG, SectionTag::CIMP})
        check(std::ranges::equal(section(v10, tag).bytes, section(optional, tag).bytes));
    const auto no_source_map = encode_kview_module(sample.unit);
    KviewAgentReader stripped(section(no_source_map, SectionTag::AGNT));
    check(stripped.read().source_span.file_str_idx == kNoIndex);
    options.require_agent_schema = true;
    const auto required = encode_kview_module(sample.unit, options);
    check(KviewModuleView::read(required).header().required_features & FEAT_AGENT_SCHEMA);
    check(legacy_programs(required).empty());
    accepts(required, sample.registry, true);
    throws([&] { (void)encode_kview_module(old.unit, options); });

    auto unfamiliar = optional;
    patch32(unfamiliar, directory_entry(optional, SectionTag::AGNT), 0x12345678);
    accepts(unfamiliar, old.registry);
}

void test_agent_validation() {
    auto sample = agent_fixture();
    const auto bytes = encode_kview_module(sample.unit);
    const auto agnt = section(bytes, SectionTag::AGNT);
    const auto entry = directory_entry(bytes, SectionTag::AGNT);
    KviewAgentReader reader(agnt);
    const auto first = reader.read().record;
    const size_t record = agnt.offset;
    const size_t list = record + first.section_list_idx;
    const size_t policy = list + 12;
    const size_t capability = record + first.action_table_offset - 8;
    const size_t action = record + first.action_table_offset;
    const auto& registry = sample.registry;
    const auto check_word = [&](size_t offset, uint32_t value, std::string_view diagnostic) {
        auto bad = bytes;
        patch32(bad, offset, value);
        rejects(bad, registry, diagnostic);
    };
    const auto check_byte = [&](size_t offset, uint8_t value, std::string_view diagnostic) {
        auto bad = bytes;
        bad.at(offset) = value;
        rejects(bad, registry, diagnostic);
    };
    check_byte(6, 0, "requires wire version 1.1");
    check_word(entry + 12, UINT32_MAX, "AGNT record count");
    check_word(record, UINT32_MAX, "unknown KVW1 AGNT template");
    check_word(record + 4, 15, "unknown KVW1 AGNT template or structural slot");
    check_word(record + kKviewAgentRecordSize + 4, 10, "duplicate KVW1 AGNT descriptor");
    check_word(record + 8, UINT32_MAX, "AGNT string index");
    check_word(record + 12, 0x3fffffff, "binding string index");
    check_word(record + 12, 0x40000000, "binding codec mismatch");
    check_word(record + 12, 0xbfffffff, "binding field index");
    check_word(record + 12, 0xc0000000, "binding kind");
    check_word(record + 16, UINT32_MAX, "section list offset");
    check_word(record + 20, 12, "AGNT row slot");
    check_byte(record + 24, 4, "policy kind");
    check_byte(record + 25, 0x80, "node flags");
    check_byte(record + 25, 0, "shown binding and flag disagree");
    check_word(record + 28, UINT32_MAX, "action table offset");
    check_word(list, UINT32_MAX, "truncated KVW1 AGNT table");
    check_word(list + 4, UINT32_MAX, "AGNT string index");
    check_word(policy, kNoIndex, "confirm binding disagree");
    check_word(policy, 0x40000002, "binding codec mismatch");
    check_word(policy + 4, 0x40000004, "binding codec mismatch");
    check_byte(policy + 8, 0xff, "value domain");
    check_byte(policy + 9, 1, "domain reserved bits");
    check_word(capability, UINT32_MAX, "AGNT string index");
    check_byte(capability + 4, 1, "capability flags");
    check_byte(capability + 6, 2, "capability policy index");
    check_word(action, UINT32_MAX, "AGNT string index");
    check_word(action + 4, UINT32_MAX, "AGNT callback index");
    check_word(action + 4, 2, "unauthorized KVW1 AGNT action role");
    check_word(action + 4, 4, "unauthorized KVW1 AGNT action role");
    check_byte(action + 8, 1, "action capability index");
    check_byte(action + 10, 2, "action policy index");
    check_byte(action + 14, 1, "action reserved bits");
    check_byte(action + 16, static_cast<uint8_t>(I64), "action parameter codecs mismatch");

    auto bad = bytes;
    bad.push_back(0);
    patch32(bad, 16, static_cast<uint32_t>(bad.size()));
    patch32(bad, entry + 8, agnt.length + 1);
    rejects(bad, registry, "trailing bytes");
    for (uint32_t length = 0; length < agnt.length; ++length) {
        bad = bytes;
        bad.resize(agnt.offset + length);
        patch32(bad, 16, static_cast<uint32_t>(bad.size()));
        patch32(bad, entry + 8, length);
        rejects(bad, registry, "");
    }
    auto no_agent_authority = registry;
    no_agent_authority.callback_imports[3].import.package_callable = false;
    rejects(bytes, no_agent_authority, "private to the host", true);
    no_agent_authority.callback_imports.erase(no_agent_authority.callback_imports.begin() + 3);
    rejects(bytes, no_agent_authority, "unauthorized KVW1 callback import");
    const auto base = fixture();
    bad = encode_kview_module(base.unit);
    patch32(bad, 8, FEAT_EXPR_BYTECODE | FEAT_AGENT_SCHEMA);
    rejects(bad, base.registry, "required KVW1 AGNT section is missing");
    auto& hir = sample.unit;
    hir.templates[0].nodes[1].rx_bindings[0].expression = {
        constant(GermanString24), constant(Bool), op(ExprOp::DispatchThunk, 3), op(ExprOp::ToString),
    };
    rejects(encode_kview_module(hir), registry, "agent callback dispatched as a thunk");
    hir.agent_descriptors.clear();
    hir.templates[0].nodes[1].rx_bindings.clear();
    const auto roles_only = encode_kview_module(hir);
    check(KviewModuleView::read(roles_only).header().wire_minor == 1);
    accepts(roles_only, registry);
    bad = roles_only;
    bad[6] = 0;
    rejects(bad, registry, "invalid KVW1 callback role");
}

void test_json_and_digests() {
    check(compute_view_hir_digest(ViewHirUnit{}) ==
          "a632333d94b52a32ec8a00334ba95cf7772bf6023cd78445697e69707cb27462");
    const auto sample = fixture();
    const auto& parent = sample.unit;
    ViewHirUnit child;
    child.module = "pkg";
    child.fn_name = "child";
    child.view_id = parent.child_imports.front().child_view_id;
    child.target_abi_id = parent.target_abi_id;
    child.state_layout_fingerprint = parent.state_layout_fingerprint;
    child.templates = {{1, {node(1, PrimitiveKind::Text)}}};
    const auto export_contract = parent.child_imports.front();
    auto make_parent = [&](const ChildViewImport& import) {
        auto unit = parent;
        unit.child_imports.front() = import;
        return unit;
    };
    const auto first_parent = make_parent(export_contract);
    const auto first_child_digest = compute_view_hir_digest(child);
    child.templates.front().nodes.front().props.push_back(
        {Text, DIRTY_LAYOUT, {GermanString24, 0, "new child body"}});
    check(first_child_digest != compute_view_hir_digest(child));
    auto second_parent = make_parent({child.view_id, export_contract.bmeta_contract_hash, export_contract.name});
    check(compute_view_hir_digest(first_parent) == compute_view_hir_digest(second_parent));
    check(encode_kview_module(first_parent) == encode_kview_module(second_parent));
    ++second_parent.child_imports.front().bmeta_contract_hash;
    check(compute_view_hir_digest(first_parent) != compute_view_hir_digest(second_parent));

    const auto json = serialize_view_hir_json(parent);
    throws([&] { (void)parse_view_hir_json(json + " trailing"); });
    throws([&] { (void)parse_view_hir_json("{\"schema\":\"keel.view_hir.v1\"}"); });
    throws([&] { (void)parse_view_hir_json("{\"schema\":\"a\"," + json.substr(1)); });
    throws([&] { (void)parse_view_hir_json("{\"child_body\":{}," + json.substr(1)); });
    auto wrong_schema = json;
    wrong_schema[wrong_schema.find(kViewHirSchema) + kViewHirSchema.size() - 1] = '2';
    throws([&] { (void)parse_view_hir_json(wrong_schema); });
    auto overflow = json;
    overflow.replace(overflow.find("18446744073709551615"), 20, "18446744073709551616");
    throws([&] { (void)parse_view_hir_json(overflow); });
    auto invalid_utf8 = parent;
    invalid_utf8.module = "\xed\xa0\x80";
    throws([&] { (void)serialize_view_hir_json(invalid_utf8); });

    auto fields = parent.field_imports;
    std::ranges::reverse(fields);
    check(compute_state_layout_fingerprint(parent.target_abi_id, fields) == parent.state_layout_fingerprint);
    check(compute_state_layout_fingerprint(target_abi_id(4), fields) != parent.state_layout_fingerprint);
    fields.front().offset += 4;
    check(compute_state_layout_fingerprint(parent.target_abi_id, fields) != parent.state_layout_fingerprint);
}

void test_header_and_directory() {
    const auto sample = fixture();
    const auto original = encode_kview_module(sample.unit);
    const auto& registry = sample.registry;
    for (size_t length = 0; length < kKviewHeaderSize; ++length)
        rejects(std::span(original).first(length), registry, "truncated");

    auto bad = original;
    bad[0] = 'X';
    rejects(bad, registry, "magic");
    bad = original;
    bad[4] = 2;
    rejects(bad, registry, "version");
    bad = original;
    bad[6] = 2;
    rejects(bad, registry, "version");
    bad = original;
    bad[31] = 1;
    rejects(bad, registry, "reserved bits");
    bad = original;
    patch32(bad, 8, FEAT_EXPR_BYTECODE | (1u << 31));
    rejects(bad, registry, "required features");
    patch32(bad, 8, FEAT_EXPR_BYTECODE | FEAT_ED25519_SIGNED);
    rejects(bad, registry, "required features");
    patch32(bad, 8, FEAT_EXPR_BYTECODE | FEAT_SSR_SECTION);
    rejects(bad, registry, "HTML feature");
    patch32(bad, 8, 0);
    rejects(bad, registry, "expression feature");
    bad = original;
    bad.pop_back();
    rejects(bad, registry, "total length");
    bad.resize(kKviewHeaderSize + 4);
    patch32(bad, 16, static_cast<uint32_t>(bad.size()));
    rejects(bad, registry, "truncated KVW1 directory");

    const auto entry = directory_entry(original, SectionTag::STYL);
    bad = original;
    patch32(bad, entry, static_cast<uint32_t>(SectionTag::STRP));
    rejects(bad, registry, "duplicate KVW1 section");
    bad = original;
    patch32(bad, entry, 0xdeadbeef);
    rejects(bad, registry, "missing KVW1 section");
    bad = original;
    patch32(bad, entry + 4, section(original, SectionTag::STRP).offset);
    rejects(bad, registry, "overlapping");
    patch32(bad, entry + 4, UINT32_MAX - 3);
    rejects(bad, registry, "out-of-bounds");
    patch32(bad, entry + 4, kKviewHeaderSize);
    rejects(bad, registry, "out-of-bounds");
    patch32(bad, entry + 4, section(original, SectionTag::STYL).offset + 1);
    rejects(bad, registry, "misaligned");
    bad = original;
    patch32(bad, entry + 8, UINT32_MAX);
    rejects(bad, registry, "out-of-bounds");

    const auto strp = section(original, SectionTag::STRP);
    const std::array<std::string_view, 7> invalid{
        "\x80", "\xc0\xaf", "\xe0\x80\x80", "\xed\xa0\x80", "\xf0\x80\x80\x80",
        "\xf4\x90\x80\x80", "\xf5\x80\x80\x80",
    };
    for (const auto bytes : invalid) {
        bad = original;
        bad[strp.offset + 4] = 0;
        std::ranges::copy(bytes, bad.begin() + strp.offset + 5);
        rejects(bad, registry, "invalid UTF-8");
    }
    bad = original;
    const auto first_length = strings(original).front().size();
    bad[strp.offset + 4 + first_length - 1] = 0xe2;
    rejects(bad, registry, "invalid UTF-8");
    patch32(bad, strp.offset, UINT32_MAX);
    rejects(bad, registry, "truncated KVW1 record");
}

void test_authority() {
    const auto sample = fixture();
    const auto original = encode_kview_module(sample.unit);
    const auto& registry = sample.registry;

    auto bad = original;
    patch32(bad, 12, target_abi_id(4));
    rejects(bad, registry, "target ABI mismatch");
    patch32(bad, 12, target_abi_id(8) | (1u << 8));
    rejects(bad, registry, "invalid KVW1 target ABI");
    bad = original;
    bad[20] ^= 1;
    rejects(bad, registry, "layout fingerprint mismatch");

    auto hir = sample.unit;
    hir.field_imports.back().offset += 4;
    const auto forged = encode_kview_module(hir);
    check(KviewModuleView::read(forged).header().state_layout_fingerprint == registry.state_layout_fingerprint);
    rejects(forged, registry, "unauthorized KVW1 field import");

    hir = sample.unit;
    hir.field_imports.front().align = 4;
    rejects(encode_kview_module(hir), registry, "unauthorized KVW1 field import");
    hir.field_imports.front().width = 4;
    rejects(encode_kview_module(hir), registry, "invalid KVW1 field layout");
    hir = sample.unit;
    hir.field_imports.front().codec_id = U64;
    rejects(encode_kview_module(hir), registry, "unauthorized KVW1 field import");
    hir = sample.unit;
    hir.field_imports.back().owner_type_id++;
    rejects(encode_kview_module(hir), registry, "unauthorized KVW1 field import");
    hir = sample.unit;
    hir.field_imports.back().field_id++;
    rejects(encode_kview_module(hir), registry, "unauthorized KVW1 field import");

    auto private_host = registry;
    private_host.callback_imports.front().import.package_callable = false;
    check(private_host.callback_imports.front().import.signature_id == sample.unit.callback_imports.front().signature_id);
    accepts(original, private_host);
    rejects(original, private_host, "private to the host", true);
    KviewEncodeOptions sandbox_options;
    sandbox_options.required_features = FEAT_SANDBOX_PKG;
    rejects(encode_kview_module(sample.unit, sandbox_options), private_host, "private to the host");
    hir = sample.unit;
    hir.templates.front().nodes[1].event_bindings.clear();
    rejects(encode_kview_module(hir), private_host, "private to the host", true);

    hir = sample.unit;
    hir.callback_imports.front().package_callable = false;
    accepts(encode_kview_module(hir), registry);
    rejects(encode_kview_module(hir), registry, "private to the host", true);
    rejects(encode_kview_module(hir, sandbox_options), registry, "private to the host");
    hir.callback_imports.front().signature_id++;
    rejects(encode_kview_module(hir), registry, "unauthorized KVW1 callback import");
    hir = sample.unit;
    hir.callback_imports.front().role = CallbackRole::PureMemoThunk;
    rejects(encode_kview_module(hir), registry, "unauthorized KVW1 callback import");
    hir = sample.unit;
    hir.callback_imports.front().callback_id++;
    rejects(encode_kview_module(hir), registry, "unauthorized KVW1 callback import");

    hir = sample.unit;
    hir.child_imports.front().bmeta_contract_hash++;
    rejects(encode_kview_module(hir), registry, "unauthorized KVW1 child view import");
    bad = original;
    bad[section(original, SectionTag::CIMP).offset + 17] = 2;
    rejects(bad, registry, "callback flags");
    bad = original;
    bad[section(original, SectionTag::CHLD).offset + 20] = 1;
    rejects(bad, registry, "child reserved bits");
    bad = original;
    patch32(bad, directory_entry(original, SectionTag::FIMP) + 12, 0);
    rejects(bad, registry, "record count or length");
    bad = original;
    patch32(bad, section(original, SectionTag::CIMP).offset + 20, UINT32_MAX);
    rejects(bad, registry, "callback name index");
    bad = original;
    patch32(bad, section(original, SectionTag::CHLD).offset + 16, UINT32_MAX);
    rejects(bad, registry, "child name index");
    auto missing_signal_type = registry;
    missing_signal_type.signal_value_codecs.clear();
    rejects(original, missing_signal_type, "lacks a host value codec");
}

void test_bytecode_validation() {
    const auto sample = fixture();
    const auto& registry = sample.registry;
    const auto rejects_hir = [&](const ViewHirUnit& hir, std::string_view message) {
        rejects(encode_kview_module(hir), registry, message);
    };

    auto hir = sample.unit;
    auto root = [&]() -> ViewNode& { return hir.templates.front().nodes.front(); };
    auto title = [&]() -> ViewNode& { return hir.templates.front().nodes[1]; };
    auto expr = [&]() -> std::vector<ExprInstruction>& { return title().rx_bindings.front().expression; };

    title().rx_bindings.front().dirty_tier = DIRTY_COMPOSITE;
    rejects_hir(hir, "property dirty tier");
    hir = sample.unit;
    root().props.front().dirty_tier = DIRTY_PAINT;
    rejects_hir(hir, "property dirty tier");
    hir = sample.unit;
    root().platform_bags.front().props.front().dirty_tier = DIRTY_LAYOUT;
    rejects_hir(hir, "property dirty tier");
    hir = sample.unit;
    root().platform_bags.front().platform_mask = 0x80;
    rejects_hir(hir, "platform mask");
    hir = sample.unit;
    hir.style_constants.front().props.front().dirty_tier = DIRTY_LAYOUT;
    rejects_hir(hir, "property dirty tier");
    hir = sample.unit;
    root().props.front().value = {I32, 300, {}};
    rejects_hir(hir, "codec violates schema");
    hir = sample.unit;
    root().style_idx = 1;
    rejects_hir(hir, "style index");
    hir = sample.unit;
    expr() = {op(ExprOp::Concat)};
    rejects_hir(hir, "stack underflow");
    expr() = {constant(GermanString24), constant(GermanString24)};
    rejects_hir(hir, "unbalanced");
    expr() = {constant(GermanString24), constant(I64), op(ExprOp::Concat)};
    rejects_hir(hir, "expression type mismatch");
    expr() = std::vector<ExprInstruction>(kMaxViewDepth + 1, constant(Bool));
    rejects_hir(hir, "expression stack limit");
    expr() = {op(ExprOp::ReadField, UINT32_MAX)};
    rejects_hir(hir, "field index");
    expr() = {op(ExprOp::ReadSignal, 0)};
    rejects_hir(hir, "signal read");
    expr() = {op(ExprOp::DispatchThunk, 0)};
    rejects_hir(hir, "event callback dispatched");
    expr() = {constant(U64), op(ExprOp::DispatchThunk, 1)};
    rejects_hir(hir, "expression type mismatch");
    hir = sample.unit;
    title().event_bindings.front().callback_idx = 1;
    rejects_hir(hir, "non-event");
    title().event_bindings.front().callback_idx = UINT32_MAX;
    rejects_hir(hir, "callback index");
    hir = sample.unit;
    root().children[4].index = 9999;
    rejects_hir(hir, "unknown KVW1 child template");
    hir = sample.unit;
    root().children[4].index = hir.templates.front().template_id;
    rejects_hir(hir, "cycle");
    hir = sample.unit;
    root().children.back().index = 1;
    rejects_hir(hir, "child view index");
    hir = sample.unit;
    title().structural_slot_id = root().structural_slot_id;
    rejects_hir(hir, "duplicate KVW1 structural slot");
    hir = sample.unit;
    root().children.push_back(child_node(0));
    throws([&] { (void)encode_kview_module(hir); });

    KviewEncodeOptions options;
    options.html = KviewHtml{{"hello"}, {}};
    options.include_source_map = true;
    const auto original = encode_kview_module(sample.unit, options);
    const auto programs = section(original, SectionTag::PROG);
    const auto program = read_kview_program(programs, 0);
    const auto start = programs.offset + program.offset;
    auto bytes = original;
    bytes[start + 1] = 8;
    rejects(bytes, registry, "primitive");
    bytes = original;
    bytes[start + 3] = 0xff;
    rejects(bytes, registry, "boundary flags");
    bytes = original;
    bytes[start + 12] = 0xff;
    rejects(bytes, registry, "unknown KVW1 opcode");
    bytes = original;
    patch32(bytes, section(original, SectionTag::STYL).offset + 12, UINT32_MAX);
    rejects(bytes, registry, "string literal index");
    bytes = original;
    bytes[start + program.bytes.size() - 1] = static_cast<uint8_t>(Opcode::OpenNode);
    rejects(bytes, registry, "truncated KVW1 record");
    bytes = original;
    bytes[start + program.bytes.size() - 1] = static_cast<uint8_t>(Opcode::ToString);
    rejects(bytes, registry, "stack underflow");
    bytes = original;
    patch32(bytes, programs.offset + 4, program.offset - 1);
    rejects(bytes, registry, "out-of-bounds KVW1 program");
    bytes = original;
    patch32(bytes, section(original, SectionTag::HTML).offset + 8, UINT32_MAX);
    rejects(bytes, registry, "HTML string index");
    bytes = original;
    patch32(bytes, section(original, SectionTag::SMAP).offset, program.offset + 1);
    rejects(bytes, registry, "instruction boundary");
    bytes = original;
    patch32(bytes, section(original, SectionTag::SMAP).offset + 4, UINT32_MAX);
    rejects(bytes, registry, "source map file index");
}

void test_depth() {
    const auto sample = fixture();
    auto hir = ViewHirUnit{};
    hir.target_abi_id = sample.registry.target_abi_id;
    hir.state_layout_fingerprint = sample.registry.state_layout_fingerprint;
    hir.templates = {{0, {}}};
    auto& nodes = hir.templates.front().nodes;
    for (uint32_t i = 0; i < kMaxViewDepth; ++i) {
        nodes.push_back(node(i));
        if (i > 0) nodes[i - 1].children.push_back(child_node(i));
    }
    const auto desktop = encode_kview_module(hir);
    accepts(desktop, sample.registry);
    check(KviewModuleView::read(desktop).header().required_features == 0);
    nodes.back().children.push_back(child_node(kMaxViewDepth));
    nodes.push_back(node(kMaxViewDepth));
    rejects(encode_kview_module(hir), sample.registry, "nesting depth exceeds 1024");

    hir.templates.clear();
    for (uint32_t i = 0; i < kMaxViewDepth; ++i) {
        auto item = node(0);
        if (i + 1 < kMaxViewDepth)
            item.children = {{ChildKind::Each, i + 1, kNoIndex, 1, {constant(U32, 1)}}};
        hir.templates.push_back({i, {item}});
    }
    accepts(encode_kview_module(hir), sample.registry);
    hir.templates.back().nodes.front().children =
        {{ChildKind::Each, kMaxViewDepth, kNoIndex, 1, {constant(U32, 1)}}};
    hir.templates.push_back({kMaxViewDepth, {node(0)}});
    rejects(encode_kview_module(hir), sample.registry, "nesting depth exceeds 1024");
}

void test_stage1_round_trip(const char* path) {
    std::ifstream input(path);
    check(input.is_open(), "could not open emitted ViewHIR");
    size_t count = 0;
    std::string line;
    while (std::getline(input, line)) {
        const auto unit = parse_view_hir_json(line);
        check(parse_view_hir_json(serialize_view_hir_json(unit)) == unit);
        const auto bytes = encode_kview_module(unit);
        if (unit.field_imports.empty() && unit.callback_imports.empty()) {
            ViewHostRegistry registry;
            registry.target_abi_id = unit.target_abi_id;
            registry.state_layout_fingerprint = unit.state_layout_fingerprint;
            registry.child_imports = unit.child_imports;
            accepts(bytes, registry);
        }
        ++count;
    }
    check(count > 0 && input.eof(), "expected emitted ViewHIR records");
}

} // namespace

int main(int argc, char** argv) {
    if (argc == 3 && std::string_view(argv[1]) == "--round-trip") {
        test_stage1_round_trip(argv[2]);
        return EXIT_SUCCESS;
    }
    check(argc == 1, "expected --round-trip <file>");
    test_round_trip();
    test_agent_hir_json();
    test_agent_round_trip();
    test_agent_validation();
    test_json_and_digests();
    test_header_and_directory();
    test_authority();
    test_bytecode_validation();
    test_depth();
    std::cout << "PASS: all ViewHIR and KVW1 wire tests\n";
}
