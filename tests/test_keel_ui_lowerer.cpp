#include "../tools/keel_ui/state_snap.hpp"
#include "../tools/keel_ui/ui_check.hpp"
#include "../tools/keel_ui/view_hir_lowerer.hpp"

#include "keel/runtime/rt_kview_vm.h"
#include "keel/ui/sim_window.hpp"
#include "keel/view_backend/html_emitter.hpp"
#include "keel/view_backend/kview_verifier.hpp"

#include <algorithm>
#include <array>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <iterator>
#include <stdexcept>

namespace {

namespace fs = std::filesystem;
using keel::sema::JsonReader;
using keel::ui_tool::LowerResult;
using keel::ui_tool::lower_analysis_file;
using keel::ui_tool::lower_analysis_json;
using namespace keel::view_backend;

constexpr auto kControls = R"json({
  "schema":"keel.analysis.v1","pointer_bytes":8,
  "sources":[{"id":1,"package":"x.ui","from_bundled":true}],
  "functions":[{
    "name":"panel","package":"controls","link_name":"panel",
    "annotations":[{"qualified_name":"x.ui.view"}],
    "span":{"file":"controls.keel","line":3,"col":1},
    "kir_body":[["FN","panel","struct:UiNode"],["RET",["call","Column",["struct","ColumnProps",
      "children=",["SLICE_LITERAL","struct:UiNode",
        ["call","Image",["struct","ImageProps",
          "src=",["call","$impl.Rx.const$str",["str","\"/img?a=1&b=2\""]],
          "alt=",["str","\"A \\\"photo\\\"\""]]],
        ["call","Input",["struct","InputProps",
          "value=",["call","$impl.Rx.const$str",["str","\"Initial\""]],
          "placeholder=",["str","\"Type <here>\""],
          "on_input=",["wrap","some","opt:",["closure:",[["str"]],":",["void"]],
            ["CLOSURE",["closure:",[["str"]],":",["void"]],"changed"]]]]]]]]]
  }],
  "symbols":[
    {"name":"Column","link_name":"Column","package":"x.ui","span":{"source_id":1}},
    {"name":"Image","link_name":"Image","package":"x.ui","span":{"source_id":1}},
    {"name":"Input","link_name":"Input","package":"x.ui","span":{"source_id":1}},
    {"name":"changed","link_name":"changed","package":"controls","pub":true,
     "params":[{"type":"String","type_ref":"str"}],"return_type":"void","return_type_ref":"void"}
  ]
})json";

void check(bool condition, std::string_view message) {
    if (!condition) throw std::runtime_error(std::string(message));
}

void check_lowered(const LowerResult& result) {
    if (result.ok()) return;
    for (const auto& diagnostic : result.diagnostics)
        std::cerr << diagnostic.file << ':' << diagnostic.line << ':' << diagnostic.col << ' '
                  << diagnostic.code << ' ' << diagnostic.message << '\n';
    check(false, "analysis lowering failed");
}

std::string read(const fs::path& path) {
    std::ifstream file(path, std::ios::binary);
    check(bool(file), "could not open " + path.string());
    return {std::istreambuf_iterator<char>(file), {}};
}

std::string render(const ViewHirUnit& unit, const ViewHostRegistry& registry, const SsrDataSource& data) {
    const auto& input = unit.templates.at(0).nodes.at(2);
    const SsrEventBinding input_event{{0, input.structural_slot_id}, 1, 0, "input", {}};
    const auto view = compile_view_hir_to_ssr(unit, {.events = std::span(&input_event, 1), .host_registry = &registry});
    std::array<char, 8192> storage{};
    SsrBuffer out(storage);
    check(render_ssr_stream(view, data, out) == SsrRenderResult::Ok, "could not render controls to HTML");
    return std::string(out.written());
}

void check_controls(const LowerResult& result) {
    check_lowered(result);
    check(result.views.size() == 1, "expected one view");
    const auto& unit = result.views.front();
    check(parse_view_hir_json(result.view_hir_jsonl) == unit, "ViewHIR JSON round trip");
    const auto& nodes = unit.templates.at(0).nodes;
    check(nodes.size() == 3 && nodes[1].primitive == PrimitiveKind::Image && nodes[2].primitive == PrimitiveKind::Input,
          "control primitive tags");
    check(std::ranges::any_of(nodes[1].props, [](const PropertyWrite& prop) {
        return prop.property_id == PropertyId::Src && prop.dirty_tier == DirtyTier::DIRTY_PAINT;
    }), "image source property");
    check(nodes[2].event_bindings == std::vector<EventBinding>{{1, 0}}, "input event ID");
    check(unit.callback_imports.size() == 1 && unit.callback_imports[0].role == CallbackRole::EventVoid,
          "input callback role");

    ViewHostRegistry registry;
    registry.target_abi_id = unit.target_abi_id;
    registry.state_layout_fingerprint = unit.state_layout_fingerprint;
    registry.callback_imports.push_back({unit.callback_imports[0], {CodecId::GermanString24}, {}});
    const auto wire = encode_kview_module(unit, {.include_source_map = true});
    const auto verified = verify_kview_module(wire, registry, false);
    check(bool(verified), verified.diagnostic);
    KeelKviewModule module{};
    const auto verify = [](void* context, const uint8_t* bytes, size_t size, bool sandbox) {
        return bool(verify_kview_module({bytes, size}, *static_cast<ViewHostRegistry*>(context), sandbox));
    };
    check(keel_kview_prepare_native(&module, wire.data(), wire.size(), verify, &registry) == KEEL_KVIEW_OK,
          "could not prepare controls from KVW1");
    KeelKviewBinding binding{&module, nullptr, 0, 0};
    KeelKviewHost native_host{};
    native_host.platform_mask = PLATFORM_SIM;
    native_host.context = &registry;
    native_host.resolve_callback = [](void* context, uint64_t id, uint64_t signature,
                                      KeelKviewCallbackRole role, KeelKviewCallback* out) {
        const auto& callback = static_cast<ViewHostRegistry*>(context)->callback_imports.front().import;
        if (id != callback.callback_id || signature != callback.signature_id || role != KEEL_KVIEW_EVENT_VOID)
            return false;
        static constexpr KeelKviewCodec parameters[] = {KEEL_KVIEW_STRING};
        out->parameters = parameters;
        out->parameter_count = std::size(parameters);
        out->invoke = [](void*, KeelKviewLocation, const KeelKviewValue*, size_t, KeelKviewValue*) { return true; };
        return true;
    };
    std::array<std::byte, 8192> arena{};
    KeelKviewFrame frame{};
    check(keel_kview_execute(&binding, &native_host, nullptr, arena.data(), arena.size(), &frame) == KEEL_KVIEW_OK,
          "KVW1 control execution");
    const std::span ops(frame.ops, frame.op_count);
    const auto has_property = [&](PropertyId id, std::string_view value) {
        return std::ranges::any_of(ops, [&](const auto& op) {
            return op.kind == KEEL_KVIEW_SET_PROP && op.property_id == static_cast<uint16_t>(id)
                && std::string_view(op.data.value.text.data, op.data.value.text.length) == value;
        });
    };
    check(has_property(PropertyId::Src, "/img?a=1&b=2"), "KVW1 image source");
    check(has_property(PropertyId::Placeholder, "Type <here>"), "KVW1 input placeholder");

    const auto html = render(unit, registry, {});
    check(html.find("src=\"/img?a=1&amp;b=2\" alt=\"A &quot;photo&quot;\"") != html.npos, "SSR image");
    check(html.find("placeholder=\"Type &lt;here&gt;\" value=\"Initial\"") != html.npos, "SSR input attributes");
    check(html.find("data-keel-on-input=") != html.npos, "SSR input event");

    auto unsafe_url = unit;
    for (auto& prop : unsafe_url.templates[0].nodes[1].props)
        if (prop.property_id == PropertyId::Src) prop.value.text = "javascript:alert(1)";
    const auto sanitized = render(unsafe_url, registry, {});
    check(sanitized.find("src=\"\"") != sanitized.npos, "SSR rejects unsafe image URLs");

    keel::ui::HirHostBindings host;
    bool dispatched = false;
    host.event_ids[static_cast<size_t>(keel::ui::EventKind::Input)] = 1;
    host.dispatch_event = [&](auto&, const CallbackImport& callback, const auto& event) {
        dispatched = true;
        check(callback == unit.callback_imports.front() && event.text == "Edited", "SimWindow input dispatch");
    };
    keel::ui::SimWindow sim({400, 200});
    sim.mount_view_hir(unit, std::move(host));
    const auto image = sim.layout().node(sim.layout().root()).first_child;
    const auto input = sim.layout().node(image).next_sibling;
    check(sim.layout().node(image).primitive == PrimitiveKind::Image, "SimWindow image mounted");
    check(sim.layout().node(input).primitive == PrimitiveKind::Input, "SimWindow input mounted");
    sim.input_text(input, "Edited");
    check(dispatched, "SimWindow routed input event");
}

void check_legacy_view() {
    std::string legacy = kControls;
    constexpr std::string_view modern = R"("qualified_name":"x.ui.view")";
    legacy.replace(legacy.find(modern), modern.size(), R"("name":"view","qualified_name":"view")");
    constexpr std::string_view provenance = R"(,"from_bundled":true)";
    legacy.erase(legacy.find(provenance), provenance.size());
    check(lower_analysis_json(legacy).views.empty(), "bare identity accepted without confirmed fallback");
    const int64_t bundled[] = {1};
    check_controls(lower_analysis_json(legacy, {.legacy_bundled_sources = std::span(bundled)}));
}

void check_diagnostics() {
    check(!lower_analysis_json("[]").ok(), "invalid schema");
    check(!lower_analysis_json("{").ok(), "invalid JSON");
    const auto result = lower_analysis_json(R"json({
      "schema":"keel.analysis.v1","pointer_bytes":8,
      "functions":[{
        "name":"bad","package":"test","link_name":"bad",
        "annotations":[{"qualified_name":"x.ui.view"},{"qualified_name":"effects_of"}],
        "params":[{"name":"state","type_ref":"i64"}],
        "span":{"file":"bad.keel","line":1,"col":1},
        "effects":{"may_suspend":true,"has_while":true,"has_unsafe":true,"has_extern_c":true,
          "while_spans":[{"file":"bad.keel","line":2,"col":3,"end_line":2,"end_col":11}],
          "unsafe_spans":[{"file":"bad.keel","line":3,"col":4}],
          "extern_spans":[{"file":"bad.keel","line":5,"col":6}]},
        "calls":[{"callee":"test.wait","may_suspend":true,"span":{"file":"bad.keel","line":5,"col":6}}],
        "kir_body":[["FN","bad","void","state:i64"],["SET",["var","state"],["int","1"]]]
      }]
    })json");
    check(result.diagnostics.size() == 6, "expected all six policy diagnostics");
    check(result.diagnostics[0].code == "E0802", "effect polymorphism");
    check(result.diagnostics[1].code == "E_UI_SUSPENDING_VIEW" && result.diagnostics[1].line == 5,
          "suspension call span");
    check(result.diagnostics[2].code == "E_UI_VIEW_SUBSET" && result.diagnostics[2].end_col == 11,
          "while span");
    check(!result.ok() && result.views.empty() && result.view_hir_jsonl.empty(), "policy blocks output");

    const auto state = lower_analysis_json(R"json({
      "schema":"keel.analysis.v1","pointer_bytes":4,
      "structs":[{"qualified_name":"test.InvalidState","type_ref":"struct:InvalidState",
        "annotations":[{"qualified_name":"x.ui.state","span":{"file":"bad.keel","line":1}}],
        "fields":[{"name":"ptr","type":"*mut i64","type_ref":"ptr_mut:i64"}]}]
    })json");
    check(!state.ok() && state.state_catalog.diagnostics.size() == 1, "invalid state layout diagnostic");
    check(state.diagnostics[0].code == "E_UI_STATE_LAYOUT" && state.diagnostics[0].file == "bad.keel",
          "state layout diagnostic location");

    auto overridden = std::string(kControls);
    constexpr std::string_view builder = R"("name":"Image","link_name":"Image","package":"x.ui")";
    const auto offset = overridden.find(builder);
    check(offset != overridden.npos, "override fixture");
    overridden.replace(offset, builder.size(), R"("name":"Image","link_name":"Image","package":"test")");
    const auto override = lower_analysis_json(overridden);
    check(!override.ok() && override.diagnostics[0].message.starts_with("overridden UI builder"), "override rejected");

    const auto ignored_state = lower_analysis_json(R"json({
      "schema":"keel.analysis.v1","pointer_bytes":8,
      "structs":[{"qualified_name":"test.Ignored","is_generic":true,
        "annotations":[{"qualified_name":"x.ui.state"}]}]
    })json", {.emit_state_schemas = false});
    check(ignored_state.ok() && ignored_state.state_catalog.catalog_jsonl.empty(), "state option");

    const auto bad_default = lower_analysis_json(R"json({
      "schema":"keel.analysis.v1","pointer_bytes":8,
      "structs":[
        {"qualified_name":"x.ui.SignalHandle","type_ref":"struct:SignalHandle"},
        {"qualified_name":"test.Store","type_ref":"struct:Store","annotations":[{"qualified_name":"x.ui.state"}],
         "fields":[{"name":"signal","type_ref":"struct:SignalHandle","has_default":true,
                    "default_value":["struct","SignalHandle","idx=",["int","1"],"generation=",["int","0"]]}]}
      ]
    })json");
    check(!bad_default.ok() && bad_default.diagnostics.at(0).code == "E_UI_STATE_DEFAULT", "signal default diagnostic");

    const auto ctx = JsonReader(R"json({
      "functions":[{
        "annotations":[{"qualified_name":"x.ui.view"}],
        "calls":[{"callee":"x.ui.WriteCtx.peek_i64","link_name":"$method.WriteCtx.peek_i64"},
          {"callee":"x.ui.WriteCtx.set_i64","link_name":"$method.WriteCtx.set_i64.$place",
           "span":{"file":"write.keel","line":2,"col":4}}]
      }]
    })json").read();
    const auto writes = keel::ui_tool::check_ui_policy(ctx);
    check(writes.size() == 1 && writes.front().code == "E_UI_VIEW_SUBSET" && writes.front().line == 2,
          "WriteCtx write diagnosed at the call");
}

void check_reactive_controls(const LowerResult& result) {
    check_lowered(result);
    const auto& unit = result.views.at(0);
    const auto& nodes = unit.templates.at(0).nodes;
    check(unit.field_imports.size() == 2 && unit.field_imports[0].offset == 0 && unit.field_imports[1].offset == 8,
          "reactive control field layouts");
    const auto check_binding = [](const ViewNode& node, PropertyId id, uint32_t index) {
        const auto& binding = node.rx_bindings.at(0);
        check(binding.property_id == id && binding.expression.size() == 1
            && binding.expression[0] == ExprInstruction{ExprOp::ReadSignal, {}, index}, "control signal binding");
    };
    check_binding(nodes.at(1), PropertyId::Src, 0);
    check_binding(nodes.at(2), PropertyId::Text, 1);

    ViewHostRegistry registry;
    registry.target_abi_id = unit.target_abi_id;
    registry.state_layout_fingerprint = unit.state_layout_fingerprint;
    registry.field_imports = unit.field_imports;
    registry.callback_imports.push_back({unit.callback_imports.at(0), {CodecId::GermanString24}, {}});
    for (const auto& field : unit.field_imports)
        registry.signal_value_codecs[{field.owner_type_id, field.field_id}] = CodecId::GermanString24;
    check(bool(verify_kview_module(encode_kview_module(unit), registry, false)), "reactive controls KVW1");

    constexpr std::array<uint64_t, 2> handles{1, 2};
    SsrDataSource data{.state = std::as_bytes(std::span(handles))};
    data.read_signal = [](void*, uint64_t handle, const SsrRowScope*, SsrValue& out) noexcept {
        out = {CodecId::GermanString24, 0, handle == 1 ? "/signal?a=1&b=2" : "Signal & value"};
        return handle == 1 || handle == 2;
    };
    const auto html = render(unit, registry, data);
    check(html.find("src=\"/signal?a=1&amp;b=2\"") != html.npos, "reactive SSR image URL");
    check(html.find("value=\"Signal &amp; value\"") != html.npos, "reactive SSR input value");

    keel::ui::SimWindow sim({400, 200});
    const auto image_signal = sim.create_signal({CodecId::GermanString24, 0, "/image"});
    const auto input_signal = sim.create_signal({CodecId::GermanString24, 0, "Signal"});
    keel::ui::HirHostBindings host;
    host.resolve_signal = [&](const FieldImport& field) { return field.field_id == 0 ? image_signal : input_signal; };
    host.dispatch_event = [](auto&, const auto&, const auto&) {};
    host.event_ids[static_cast<size_t>(keel::ui::EventKind::Input)] = 1;
    sim.mount_view_hir(unit, std::move(host));
    sim.set_signal(image_signal, {CodecId::GermanString24, 0, "/updated"});
    sim.set_signal(input_signal, {CodecId::GermanString24, 0, "Updated"});
    (void)sim.commit();
    check(sim.layout().node(sim.layout().root()).first_child != keel::ui::kNoNode, "reactive controls mounted");
}

void check_comparison(std::string_view expected, std::string_view actual) {
    if (expected == actual) return;
    const auto mismatch = std::mismatch(expected.begin(), expected.end(), actual.begin(), actual.end());
    const auto offset = static_cast<size_t>(mismatch.first - expected.begin());
    std::cerr << "At byte " << offset << "\nexpected " << expected.substr(offset, 120)
              << "\nactual   " << actual.substr(offset, 120) << '\n';
    check(false, "ViewHIR JSONL differs from oracle");
}

// Each analysis export is named <manifest case>.json. The manifest determines
// which captures contain oracle output, including state catalogs without views.
void check_oracle(const fs::path& baseline, const fs::path& analysis) {
    const auto manifest_bytes = read(baseline / "manifest.json");
    const auto manifest = JsonReader(manifest_bytes).read();
    size_t checked = 0;
    for (const auto& entry : manifest.at("cases").items()) {
        const auto& capture = entry.at("primary").at("view_hir");
        if (capture.at("bytes").number<size_t>().value_or(0) == 0) continue;
        const auto name = entry.at("case").text();
        const auto expected = read(baseline / capture.at("relative_path").text());
        const auto exported = read(analysis / (name + ".json"));
        const auto actual = lower_analysis_json(exported);
        std::cerr << "Comparing " << name << '\n';
        check_lowered(actual);
        check_comparison(expected, actual.view_hir_jsonl);
        ++checked;
    }
    check(checked > 0, "no non-empty oracle fixtures");
    std::cout << "Matched " << checked << " ViewHIR/state fixtures byte-for-byte\n";
}

} // namespace

int main(int argc, char** argv) {
    try {
        check_controls(lower_analysis_json(kControls));
        check_legacy_view();
        check_diagnostics();
        const std::string_view mode = argc > 1 ? argv[1] : "";
        if (argc == 4 && mode == "--oracle") check_oracle(argv[2], argv[3]);
        else if (argc == 4 && mode == "--compare") {
            const auto actual = lower_analysis_file(argv[2]);
            check_lowered(actual);
            check_comparison(read(argv[3]), actual.view_hir_jsonl);
        } else if (argc == 3 && mode == "--controls") check_controls(lower_analysis_file(argv[2]));
        else if (argc == 3 && mode == "--reactive-controls") check_reactive_controls(lower_analysis_file(argv[2]));
        else check(argc == 1, "usage: test_keel_ui_lowerer [--oracle BASELINE ANALYSIS_DIR | "
            "--compare ANALYSIS GOLDEN | --controls ANALYSIS | --reactive-controls ANALYSIS]");
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
