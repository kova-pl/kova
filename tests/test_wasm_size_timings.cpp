// Standalone use from the repository root after building keelc and keel_build:
//   lane="$PWD/build/wave-wfix-sprint-c"
//   run="$lane/size-timings-tests"
//   mkdir -p "$run/project" "$run/tmp"
//   cp -R examples/wasm_split_demo/keel.mod examples/wasm_split_demo/src "$run/project/"
//   (cd "$run/project" && export TMPDIR="$run/tmp" KEEL_GLOBAL_CACHE_DIR="$run/cas" KEEL_LOCAL_CACHE_DIR="$run/local" &&
//     "$lane/keelc" build src/main.keel --target=wasm32-unknown-unknown -Oz --wasm-trace --wasm-debug -o "$run/trace.wasm" &&
//     "$lane/keelc" build src/main.keel --target=wasm32-unknown-unknown -Oz --wasm-chunks=layered -o "$run/layered")
//   c++ -std=c++23 -Iinclude tests/test_wasm_size_timings.cpp \
//     "$lane/libkeel_build.a" "$lane/libkeel_frontend.a" "$lane/libkeel_common.a" -o "$run/test_wasm_size_timings"
//   "$run/test_wasm_size_timings"
//   "$run/test_wasm_size_timings" "$run/trace.wasm" "$run/layered"

#include "keel/build/build_timings.hpp"
#include "keel/build/wasm_size.hpp"
#include "keel/sema/json.hpp"

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <initializer_list>
#include <iostream>
#include <iterator>
#include <limits>
#include <random>
#include <source_location>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace {

using namespace keel::build;
using keel::sema::Json;
using keel::sema::JsonReader;
namespace fs = std::filesystem;

constexpr std::string_view empty_wasm{"\0asm\x01\0\0\0", 8};

void check(bool condition, std::string_view message,
           std::source_location where = std::source_location::current()) {
    if (!condition) throw std::runtime_error("line " + std::to_string(where.line()) + ": " + std::string(message));
}

template <class Error = std::runtime_error, class Operation>
void throws(Operation run) {
    try {
        run();
    } catch (const Error&) {
        return;
    }
    throw std::runtime_error("expected exception");
}

class TempDir {
public:
    TempDir() {
        std::random_device random;
        do {
            path = fs::temp_directory_path() / ("keel-wasm-size-test-" + std::to_string(random()));
        } while (!fs::create_directory(path));
    }

    ~TempDir() {
        std::error_code ignored;
        fs::remove_all(path, ignored);
    }

    fs::path path;
};

void write_file(const fs::path& path, std::string_view bytes) {
    std::ofstream file(path, std::ios::binary);
    file.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
    file.close();
    check(bool(file), "cannot write " + path.string());
}

std::string read_file(const fs::path& path) {
    std::ifstream file(path, std::ios::binary);
    check(file.is_open(), "cannot open " + path.string());
    return {std::istreambuf_iterator<char>(file), {}};
}

uint64_t number(const Json& value, std::string_view key) {
    const auto decoded = value.at(key).number<uint64_t>();
    check(decoded.has_value(), "missing or non-integer JSON field " + std::string(key));
    return *decoded;
}

uint64_t total(const auto& counts) {
    uint64_t result = 0;
    for (const auto& [name, bytes] : counts) result += bytes;
    return result;
}

void check_sections(const WasmBinarySizes& module, size_t file_size) {
    auto offset = module.header_bytes;
    for (const auto& section : module.sections) {
        check(section.offset == offset, "section offsets should be contiguous");
        check(section.raw_bytes > section.payload_bytes, "section header must count toward raw bytes");
        offset += section.raw_bytes;
    }
    check(offset == file_size && module.raw_bytes == file_size, "raw sections plus preamble should equal file size");
}

// Independent walk of the real Code section's framing. Each expected body size
// is decoded from its original length prefix, after skipping the previous body.
uint32_t read_length(std::string_view data, size_t& offset) {
    uint32_t value = 0;
    for (unsigned shift = 0; shift <= 28; shift += 7) {
        const auto byte = static_cast<uint8_t>(data.at(offset++));
        value |= uint32_t(byte & 0x7f) << shift;
        if (byte < 0x80) return value;
    }
    throw std::runtime_error("invalid test input LEB128");
}

void check_real_code(std::string_view bytes, const WasmBinarySizes& module) {
    const auto code = std::ranges::find(module.sections, "code", &WasmSectionSize::name);
    check(code != module.sections.end(), "compiled module should contain code");
    auto position = code->offset + 1;
    check(read_length(bytes, position) == code->payload_bytes, "code payload length differs from original bytes");
    check(read_length(bytes, position) == module.functions.size(), "function count differs from original bytes");
    uint32_t index = module.imported_functions;
    for (const auto& fn : module.functions) {
        const auto body_size = read_length(bytes, position);
        check(fn.index == index++ && fn.body_offset == position && fn.raw_bytes == body_size,
              "function index, byte offset, or body length differs from the original module");
        position += body_size;
    }
    check(position == code->offset + code->raw_bytes, "bodies should cover the code payload");
}

void reject_stale_sidecar(const fs::path& source) {
    const TempDir temp;
    const auto copy = temp.path / source.filename();
    const auto sidecar = fs::path(copy.string() + ".symbols.json");
    fs::copy_file(source, copy);
    fs::copy_file(source.string() + ".symbols.json", sidecar);

    // Custom section with a one-byte payload containing an empty name.
    std::ofstream artifact(copy, std::ios::binary | std::ios::app);
    artifact.write("\x00\x01\x00", 3);
    artifact.close();
    check(bool(artifact), "cannot append empty custom section");

    for (const auto& symbols : {std::optional<fs::path>{}, std::optional{sidecar}}) {
        WasmSizeOptions options;
        options.trace_symbols = symbols;
        bool rejected = false;
        try {
            (void)analyze_wasm_size(copy, options);
        } catch (const std::runtime_error& error) {
            check(std::string_view(error.what()).contains("WASM trace sidecar build_id mismatch"), error.what());
            rejected = true;
        }
        check(rejected, "accepted a stale WASM trace sidecar");
    }
}

void stale_trace_sidecar() {
    constexpr char module[] = "\0asm\x01\0\0\0"
                              "\x01\x04\x01\x60\0\0"        // () -> () type
                              "\x03\x02\x01\0"              // One function
                              "\x07\x10\x01\x0c" "keel_fn_main\0\0"
                              "\x0a\x04\x01\x02\0\x0b";   // Empty function body
    const std::string_view bytes(module, sizeof(module) - 1);
    const TempDir temp;
    const auto wasm = temp.path / "trace.wasm";
    write_file(wasm, bytes);
    WasmTraceSymbols metadata;
    metadata.entry = "app";
    auto& function = metadata.functions.emplace_back();
    function.name = "main";
    function.package = "helper";
    metadata.build_id = metadata.fingerprint(blake3_hex(bytes));
    write_file(wasm.string() + ".symbols.json", metadata.json());

    const auto report = analyze_wasm_size(wasm);
    check(report.chunks.front().package == "app" && report.packages.at("helper") == 2,
          "matching trace sidecar should attribute the chunk and function body");
    reject_stale_sidecar(wasm);
}

void mapped_chunk_layers() {
    const TempDir temp;
    write_file(temp.path / "entry.0123456789abcdef.wasm", empty_wasm);
    write_file(temp.path / "chunk_helpers.0123456789abcdef.wasm", empty_wasm);
    write_file(temp.path / "chunk_tools_preview.0123456789abcdef.wasm", empty_wasm);
    write_file(temp.path / "importmap.json", R"({
        "entry": "keel:app@1",
        "imports": {
            "keel:app@1": "entry.0123456789abcdef.wasm",
            "keel:chunk_helpers@2": "chunk_helpers.0123456789abcdef.wasm",
            "keel:tools.preview@3": "chunk_tools_preview.0123456789abcdef.wasm"
        },
        "preload": {"keel:app@1": ["keel:chunk_helpers@2"]}
    })");

    const auto report = analyze_wasm_size(temp.path);
    const auto expect = [&](std::string_view package, WasmLayer layer, bool initial) {
        const auto chunk = std::ranges::find(report.chunks, package, &WasmSizeChunk::package);
        check(chunk != report.chunks.end(), "missing chunk for " + std::string(package));
        check(chunk->layer == layer && chunk->initial == initial, "wrong layer or startup status for " + std::string(package));
    };
    expect("app", WasmLayer::L2, true);
    expect("chunk_helpers", WasmLayer::L1, true);
    expect("tools.preview", WasmLayer::L2, false);
}

void external_chunk_urls() {
    const TempDir temp;
    write_file(temp.path / "entry.wasm", empty_wasm);
    const auto import_map = temp.path / "importmap.json";
    for (const auto url : {"/assets/base/runtime.wasm", "../assets/base/runtime.wasm",
                           "nested/../../assets/base/runtime.wasm", "//example.org/runtime.wasm",
                           "https://example.org/runtime.wasm", "git+ssh://example.org/runtime.wasm",
                           "data:application/wasm;base64,AGFzbQEAAAA="}) {
        write_file(import_map, std::string(R"({
            "entry": "keel:app@1",
            "imports": {
                "keel:app@1": "nested/../entry.wasm",
                "keel:keel_rt_core@2": ")") + url + R"("
            },
            "preload": {"keel:app@1": ["keel:keel_rt_core@2"]}
        })");
        WasmSizeOptions options;
        options.measure_gzip = [](std::span<const uint8_t> bytes) { return bytes.size() + 23; };
        const auto report = analyze_wasm_size(temp.path, options);
        check(report.external_urls == std::vector<std::string>{url}, "expected an external chunk for " + std::string(url));
        check(report.chunks.size() == 1 && report.chunks.front().logical_id == "keel:app@1" &&
              report.raw_bytes == empty_wasm.size() && report.initial_raw_bytes == empty_wasm.size(),
              "should measure the local entry for " + std::string(url));
        check(!report.gzip_bytes && report.chunks.front().gzip_bytes == empty_wasm.size() + 23,
              "should retain local gzip and omit its aggregate for " + std::string(url));
    }
}

void real_trace_module(const fs::path& wasm_path) {
    const auto bytes = read_file(wasm_path);
    const auto module = parse_wasm_binary_sizes(bytes);
    check_sections(module, fs::file_size(wasm_path));
    check_real_code(bytes, module);
    check(module.imported_functions >= 1, "traced module should import the recorder hook");
    check(std::ranges::any_of(module.exports, [](const auto& item) {
        return item.name == "keel_wasm_trace_reset" && item.kind == 0;
    }), "trace reset function was not exported");
    const auto main_export = std::ranges::find(module.exports, "keel_fn_main", &WasmBinaryExport::name);
    check(main_export != module.exports.end() && main_export->kind == 0, "missing exported Keel entry");
    check(module.function_names.at(main_export->index) == "keel_fn_main", "entry name missing from name section");
    check(std::ranges::any_of(module.functions, [](const auto& fn) {
        return fn.name == "keel_fn_open_editor" && fn.raw_bytes > 0;
    }), "internal editor function name missing from the compiled module");

    constexpr size_t top_n = 5;
    const auto report = analyze_wasm_size(wasm_path, {.top_n = top_n, .trace_symbols = {}, .measure_gzip = {}});
    check(report.raw_bytes == bytes.size() && report.initial_raw_bytes == bytes.size(), "invalid trace module totals");
    check(total(report.sections) == report.raw_bytes && total(report.layers) == report.raw_bytes &&
          total(report.packages) == report.raw_bytes, "trace module totals do not reconcile");
    check(report.layers.at("L2") == bytes.size(), "standalone module should be attributed to the app layer");
    check(report.packages.at("split_demo") > 0 && report.packages.at("editor") > 0 &&
          report.packages.at("exporter") > 0 && report.packages.at("<unattributed>") > 0,
          "trace metadata should attribute measured function bodies to their packages");

    auto functions = module.functions;
    std::ranges::stable_sort(functions, std::greater{}, &WasmFunctionSize::raw_bytes);
    check(report.largest_functions.size() == top_n, "top-N cap was ignored");
    for (size_t i = 0; i < top_n; ++i) {
        const auto& ranked = report.largest_functions[i];
        check(ranked.index == functions[i].index && ranked.raw_bytes == functions[i].raw_bytes &&
              ranked.name == functions[i].name, "top function has the wrong name, size, or rank");
    }

    const auto json = report.to_json();
    check(json == analyze_wasm_size(wasm_path, {.top_n = top_n, .trace_symbols = {}, .measure_gzip = {}}).to_json(),
          "size JSON should be deterministic");
    const auto parsed = JsonReader(json).read();
    check(parsed.at("schema").text() == "keel.wasm-size.v1", "wrong size schema");
    check(number(parsed, "raw_bytes") == bytes.size(), "JSON file size changed");
    check(number(parsed.at("sections"), "header") == 8, "JSON preamble size changed");
    check(!parsed.at("gzip_bytes").number<uint64_t>(), "gzip should be unmeasured by default");
    const auto& largest = parsed.at("largest_functions").items();
    check(largest.size() == top_n && largest.front().at("name").text() == functions.front().name &&
          number(largest.front(), "raw_bytes") == functions.front().raw_bytes, "JSON function sizes changed");
    const auto human = report.to_human();
    for (const auto label : {"Section", "Layer", "Package", "Largest functions"})
        check(human.contains(label), "human size report is missing a table");
    WasmSizeOptions options;
    options.top_n = 0;
    options.trace_symbols = wasm_path.string() + ".symbols.json";
    check(analyze_wasm_size(wasm_path, options).largest_functions.empty(), "top_n zero should omit functions");
    reject_stale_sidecar(wasm_path);
}

void real_layered_modules(const fs::path& directory) {
    // Exact size of one gzip member using stored DEFLATE blocks. An
    // application may plug in a compressor with a different size policy.
    const auto stored_gzip = [](std::span<const uint8_t> bytes) {
        const auto blocks = std::max<uint64_t>(1, (bytes.size() + 65534u) / 65535u);
        return 18u + 5u * blocks + bytes.size();
    };
    WasmSizeOptions options;
    options.measure_gzip = stored_gzip;
    const auto map_path = directory / "importmap.json";
    const auto report = analyze_wasm_size(directory, options);
    check(report.to_json() == analyze_wasm_size(map_path, options).to_json(),
          "directory and direct import map analysis should agree");

    const auto map_text = read_file(map_path);
    const auto map = JsonReader(map_text).read();
    const auto entry = map.at("entry").text();
    check(entry.starts_with("keel:split_demo@"), "expected the demo entry in the layered import map");
    uint64_t expected_startup = fs::file_size(directory / map.at("imports").at(entry).text());
    for (const auto& dependency : map.at("preload").at(entry).items()) {
        expected_startup += fs::file_size(directory / map.at("imports").at(dependency.text()).text());
    }
    check(expected_startup == report.initial_raw_bytes, "incorrect layered startup closure");

    uint64_t raw = 0, gzip = 0;
    for (const auto& chunk : report.chunks) {
        const auto path = directory / chunk.path;
        const auto bytes = read_file(path);
        const auto module = parse_wasm_binary_sizes(bytes);
        check_sections(module, fs::file_size(path));
        check(module.dylink_memory.has_value() && chunk.sections.contains("custom:dylink.0"),
              "layered artifact did not decode dylink.0");
        check(chunk.raw_bytes == bytes.size() && total(chunk.sections) == bytes.size(), "chunk size does not reconcile");
        check(chunk.gzip_bytes == stored_gzip({reinterpret_cast<const uint8_t*>(bytes.data()), bytes.size()}),
              "gzip callback size and input do not match the artifact");
        raw += chunk.raw_bytes;
        gzip += *chunk.gzip_bytes;
    }
    check(report.raw_bytes == raw && report.gzip_bytes == gzip && raw > 0, "layered artifact sums differ");
    check(total(report.sections) == raw && total(report.layers) == raw && total(report.packages) == raw,
          "layered section, layer, and package totals do not reconcile");
    for (const auto layer : {"L0", "L0Std", "L1", "L2"}) check(report.layers.at(layer) > 0, "missing WASM layer");
    for (const auto package : {"split_demo", "editor", "exporter"})
        check(report.packages.at(package) > 0, "missing demo package");
}

void section_edge_cases() {
    std::vector<uint8_t> bytes{0, 'a', 's', 'm', 1, 0, 0, 0};
    const auto section = [&](uint8_t id, std::initializer_list<uint8_t> payload) {
        check(payload.size() < 128, "test payload needs a longer prefix");
        bytes.push_back(id);
        bytes.push_back(static_cast<uint8_t>(payload.size()));
        bytes.insert(bytes.end(), payload);
    };
    section(0, {8, 'd','y','l','i','n','k','.','0', 1,4, 2,1,0,0, 2,5, 1,3,'d','e','p'});
    section(1, {1, 0x60,0,0});
    section(2, {1, 1,'m',1,'i', 0,0});
    section(3, {2, 0,0});
    section(4, {1, 0x70,0,2});
    section(5, {1, 0,1});
    section(6, {1, 0x7f,0, 0x41,0x0b,0x0b});   // The constant's immediate also equals end.
    section(7, {1, 4,'s','h','o','w', 0,2});
    section(8, {1});
    section(9, {1, 0,0x41,0,0x0b, 2,0,1});
    section(12, {2});
    section(10, {2, 0x82,0, 0,0x0b, 5, 0,0x41,0x0b,0x1a,0x0b});
    section(11, {2, 0,0x41,0,0x0b, 2,0xab,0xcd, 1,1,0xef});
    section(0, {4,'n','a','m','e', 1,8, 1,1,5,'b','o','o','t','!'});
    const auto module = parse_wasm_binary_sizes(bytes);
    check_sections(module, bytes.size());
    check_real_code(std::string_view(reinterpret_cast<const char*>(bytes.data()), bytes.size()), module);
    check(module.dylink_needed == std::vector<std::string>{"dep"} &&
          module.dylink_memory->memory_size == 2 && module.start_function == 1, "dylink or start data was lost");
    check(module.functions[0].name == "boot!" && module.functions[0].raw_bytes == 2 &&
          module.functions[1].name == "show" && module.functions[1].raw_bytes == 5,
          "padded body lengths or function name fallback decoded incorrectly");

    auto invalid = bytes;
    invalid[4] = 2;
    throws([&] { (void)parse_wasm_binary_sizes(invalid); });
    invalid = bytes;
    invalid.back() = 0xff;
    throws([&] { (void)parse_wasm_binary_sizes(invalid); });
    invalid.pop_back();
    throws([&] { (void)parse_wasm_binary_sizes(invalid); });
    invalid.resize(8);
    invalid.insert(invalid.end(), {1, 0x80,0x80,0x80,0x80,0x10});
    throws([&] { (void)parse_wasm_binary_sizes(invalid); });
}

void timings_formats() {
    const std::array phases{
        BuildPhase::Parse, BuildPhase::Sema, BuildPhase::Hir, BuildPhase::IrLower,
        BuildPhase::KirDeserialize, BuildPhase::LlvmLower, BuildPhase::LlvmCodegen, BuildPhase::LldLink,
    };
    constexpr std::array<std::string_view, 8> names{
        "parse", "sema", "hir", "ir_lower", "kir_deserialize", "llvm_lower", "llvm_codegen", "lld_link",
    };
    const std::string escaped_name = "CGU \"editor\"\nsecond line\\tail";
    BuildTimingsReport report;
    const auto start = report.now_us();
    check(report.now_us() >= start, "report clock regressed");
    report.record_span(BuildPhase::LlvmCodegen, "CGU main", 60, 110, 2);
    report.record_span(BuildPhase::LlvmCodegen, escaped_name, 60, 110, 3);
    report.record_span(BuildPhase::Parse, "src/main.keel", 0, 12);
    report.record_span(BuildPhase::Parse, "src/editor.keel", 2, 10, 2);
    for (size_t i = 0; i < phases.size(); ++i) report.record_phase(phases[i], i + 1);
    report.record_cgus(1, 0);
    report.record_cgus(1, 1);
    check(report.total_wall_us() == 170, "wall time should cover every span");
    throws<std::invalid_argument>([&] { report.finish_at(169); });
    report.finish_at(200);

    const auto json = report.to_json();
    const auto decoded = JsonReader(json).read();
    check(decoded.at("schema").text() == "keel.build-timings.v1", "wrong timings schema");
    constexpr std::array<uint64_t, 8> totals{23, 2, 3, 4, 5, 6, 227, 8};
    for (size_t i = 0; i < phases.size(); ++i)
        check(report.phase_us(phases[i]) == totals[i] &&
              number(decoded, std::string(names[i]) + "_us") == totals[i], "wrong phase aggregate");
    check(number(decoded, "total_wall_us") == 200 && number(decoded, "cgu_total") == 3 &&
          number(decoded, "cgu_hits") == 2 && number(decoded, "cgu_misses") == 1, "wrong wall or cache counts");
    check(std::abs(decoded.at("cache_hit_pct").number<double>().value() - 200.0 / 3.0) < 1e-9,
          "wrong hit percentage");
    const auto& spans = decoded.at("spans").items();
    check(spans.size() == 4 && spans.back().at("name").text() == escaped_name, "span ordering or escaping differs");

    BuildTimingsReport restored;
    restored.record_cgus(number(decoded, "cgu_hits"), number(decoded, "cgu_misses"));
    for (const auto& span : spans) {
        const auto phase = std::ranges::find(names, span.at("cat").text());
        check(phase != names.end(), "unknown timing category");
        restored.record_span(phases[phase - names.begin()], span.at("name").text(),
                            number(span, "ts_us"), number(span, "dur_us"),
                            static_cast<uint32_t>(number(span, "thread_id")));
    }
    for (size_t i = 0; i < phases.size(); ++i) restored.record_phase(phases[i], totals[i] - restored.phase_us(phases[i]));
    restored.finish_at(number(decoded, "total_wall_us"));
    check(json == restored.to_json(), "timings JSON did not round-trip");

    const auto human = report.to_human();
    std::istringstream table(human);
    std::string line;
    std::getline(table, line);
    check(line.contains("Compiler phase") && line.contains("Time (us)"), "missing table headings");
    for (size_t i = 0; i < phases.size(); ++i) {
        std::getline(table, line);
        std::istringstream row(line);
        std::string label;
        uint64_t time = 0;
        check(bool(row >> label >> time) && label == names[i] && time == totals[i], "wrong human phase total");
    }
    check(human.contains("Total wall") && human.contains("2/3 hits") && human.contains("66.7% hit"),
          "human summary did not print wall or cache metrics");

    const auto trace = report.to_chrome_trace_json();
    const auto chrome = JsonReader(trace).read();
    const auto& events = chrome.at("traceEvents").items();
    check(events.size() == spans.size() + 1 && events.front().at("cat").text() == "build" &&
          number(events.front(), "ts") == 0 && number(events.front(), "dur") == 200,
          "missing or incorrect wall-time event");
    check(trace == restored.to_chrome_trace_json(), "Chrome trace changed after restoring the report");
    for (size_t i = 1; i < events.size(); ++i) {
        const auto& event = events[i];
        const auto& span = spans[i - 1];
        check(event.at("ph").text() == "X" && number(event, "pid") == 1 &&
              number(event, "tid") == number(span, "thread_id") &&
              event.at("name").text() == span.at("name").text() && event.at("cat").text() == span.at("cat").text() &&
              number(event, "ts") == number(span, "ts_us") && number(event, "dur") == number(span, "dur_us") &&
              number(event, "ts") + number(event, "dur") <= number(events.front(), "dur"),
              "Chrome event did not preserve the span");
    }

    BuildTimingsReport empty;
    check(empty.cgu_total() == 0 && empty.cache_hit_pct() == 0.0 && empty.spans().empty(), "wrong defaults");
    throws<std::overflow_error>([&] { empty.record_cgus(std::numeric_limits<uint64_t>::max(), 1); });
    throws<std::overflow_error>([&] {
        empty.record_span(BuildPhase::Parse, "overflow", std::numeric_limits<uint64_t>::max(), 1);
    });
    check(empty.cgu_total() == 0 && empty.spans().empty(), "overflow left partial state");
    empty.finish();
    check(empty.total_wall_us() <= empty.now_us(), "wall clock should use the timing origin");
}

}  // namespace

int main(int argc, char** argv) {
    if (argc != 1 && argc != 3) {
        std::cerr << "Usage: test_wasm_size_timings [<trace.wasm> <layered-directory>]\n";
        return 2;
    }
    unsigned passed = 0, count = 0;
    const auto run = [&](std::string_view name, const auto& test) {
        ++count;
        try {
            test();
            ++passed;
            std::cout << "PASS " << name << '\n';
        } catch (const std::exception& error) {
            std::cerr << "FAIL " << name << ": " << error.what() << '\n';
        }
    };
    run("section framing, name fallback, and malformed input", section_edge_cases);
    run("build timings JSON, table, and Chrome trace round-trip", timings_formats);
    run("matching and stale WASM trace sidecars", stale_trace_sidecar);
    run("mapped eager and lazy WASM chunk layers", mapped_chunk_layers);
    run("external WASM chunk URLs and local size totals", external_chunk_urls);
    if (argc == 3) {
        run("real traced WebAssembly and size reports", [&] { real_trace_module(argv[1]); });
        run("real layered WebAssembly and import map", [&] { real_layered_modules(argv[2]); });
    }
    std::cout << passed << '/' << count << " passed\n";
    return passed == count ? 0 : 1;
}
