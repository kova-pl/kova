#include "keel/build/ephemeral_probe.hpp"
#include "../src/driver/lint_tool.hpp"

#include <cstdlib>
#include <fstream>
#include <iostream>
#include <iterator>

namespace {

using namespace keel::build;
namespace fs = std::filesystem;
using keel::sema::JsonReader;

void require(bool condition, std::string_view message) {
    if (!condition) {
        std::cerr << message << '\n';
        std::exit(1);
    }
}

EphemeralProbeSpec parse(std::string_view text) {
    auto spec = parse_ephemeral_probe(text);
    require(spec.has_value(), "expected a valid probe: " + std::string(text));
    return *spec;
}

constexpr std::string_view snapshot = R"json({
    "symbols":[{"kind":"fn","qualified_name":"pkg.order.settle"}],
    "obs_anchors":[{"site_id":84,"tier":1,"qualified_name":"pkg.order.settle"}],
    "sensitive_types":[
        {"type_name":"pkg.order.Order","sensitive_field_mask":2},
        {"type_name":"pkg.order.Secret","sensitive_field_mask":18446744073709551615,"all_fields_sensitive":true}
    ],
    "diagnostics":[]
})json";

const ProbeCguSymbol settle{
    "pkg.order.settle", "settle$i64", "original-cgu-key", 0,
    {
        {"qty", ProbeScalar::integer, {{"pkg.order.Order", 0}}},
        {"credential", ProbeScalar::integer, {{"pkg.order.Order", 1}}},
        {"status", ProbeScalar::integer, {{"pkg.order.Order", 2}}},
        {"verified", ProbeScalar::boolean, {}},
        {"nested", ProbeScalar::integer, {{"pkg.order.Order", 2}, {"pkg.order.Secret", 0}}},
        {"text", ProbeScalar::unsupported, {}},
        {"type_tag", ProbeScalar::integer, {{"pkg.order.Secret", std::nullopt}}},
        {"derived_secret", ProbeScalar::integer, {}, true},
    },
};

void test_parser() {
    auto spec = parse("at pkg::order::settle when qty > 100 && (!verified || status != -2) "
                      "capture {qty, status} max_hits=16");
    require(spec.target() == "pkg.order.settle", "qualified name");
    require(spec.capture().size() == 2 && spec.capture()[1] == "status", "capture order");
    require(spec.predicate().size() == 10 && spec.predicate().back().op == ProbeOp::logical_and,
            "predicate precedence");
    auto alternate = parse(" at pkg.order::settle when ((qty>0100)&&(!verified||status!=-02)) "
                           "capture{qty,status}max_hits=016 ");
    require(alternate.canonical() == spec.canonical(), "canonical spacing and numbers");
    require(parse(spec.canonical()).canonical() == spec.canonical(), "canonical round trip");
    require(parse("at pkg::f capture {}").max_hits() == 16, "max_hits default");
    require(parse("at pkg::f capture {} max_hits=99999999999999999999999").max_hits() ==
            ephemeral_probe_max_hits, "max_hits cap");
    require(parse("at pkg::f when qty >= -9223372036854775808 capture {qty}").predicate().size() == 3,
            "minimum i64");

    for (std::string_view invalid : {
             "at pkg:: capture {}",
             "at pkg::f when capture {}",
             "at pkg::f when *ptr == 1 capture {}",
             "at pkg::f when x.field == 1 capture {}",
             "at pkg::f when ptr[0] == 1 capture {}",
             "at pkg::f when get_value() == 1 capture {}",
             "at pkg::f when x == \"value\" capture {}",
             "at pkg::f when x + 1 == 2 capture {}",
             "at pkg::f when x < 1 < 2 capture {}",
             "at pkg::f when x == 9223372036854775808 capture {}",
             "at pkg::f when x == 2capture {}",
             "at pkg::f capture {x, x}",
             "at pkg::f capture {ptr->value}",
             "at pkg::f capture {x,}",
             "at pkg::f capture {} max_hits=0",
             "at pkg::f capture {} max_hits=-1",
             "at pkg::f capture {} max_hits=16 extra",
         }) {
        require(!parse_ephemeral_probe(invalid), "unexpected valid input: " + std::string(invalid));
    }
    require(!parse_ephemeral_probe("at pkg::f when " + std::string(100, '!') + "true capture {}"),
            "predicate depth bound");
    std::string large = "at pkg::f when true";
    for (unsigned i = 0; i < 20; ++i) large += " && true";
    require(!parse_ephemeral_probe(large + " capture {}"), "predicate operation bound");
}

void test_resolution() {
    const auto resolve = [](std::string_view text) {
        return resolve_ephemeral_probe(parse(text), snapshot, std::span{&settle, 1});
    };
    require(resolve("at pkg::order::settle when verified && qty < 8 capture {status}").status() ==
            ProbeStatus::ok, "allowed scalar predicate and capture");
    const auto denied = resolve("at pkg::order::settle capture {unknown}").json();
    require(denied == "{\"status\":\"denied\",\"candidates\":[]}", "opaque denial result");
    for (std::string_view field : {"credential", "nested", "type_tag", "derived_secret", "text"}) {
        const std::string prefix = "at pkg::order::settle";
        require(resolve(prefix + " capture {" + std::string(field) + "}").json() == denied,
                "capture must deny protected or non-scalar data");
        require(resolve(prefix + " when false || " + std::string(field) + " == 17 capture {qty}").json() == denied,
                "predicate must deny protected or non-scalar data");
    }
    require(resolve("at pkg::order::settle when qty && verified capture {qty}").status() ==
            ProbeStatus::denied, "boolean operand validation");
    require(resolve("at pkg::order::settle when 4 capture {qty}").status() ==
            ProbeStatus::denied, "boolean result validation");
    require(resolve("at pkg::order::unknown capture {}").status() == ProbeStatus::site_unavailable,
            "unknown target");

    auto spec = parse("at pkg::order::settle capture {qty}");
    auto other = settle;
    other.symbol = "settle$bool";
    std::array symbols{settle, other};
    const auto check_ambiguous = [&](std::span<const ProbeCguSymbol> map) {
        const auto result = resolve_ephemeral_probe(spec, snapshot, map);
        const auto json = result.json();
        const auto doc = JsonReader(json).read();
        require(result.status() == ProbeStatus::ambiguous && doc.at("status").text() == "ambiguous",
                "ambiguous status");
        require(doc.at("candidates").items().size() == 2, "both candidates reported");
        return json;
    };
    const auto in_one_cgu = check_ambiguous(symbols);
    require(in_one_cgu.find("settle$bool") < in_one_cgu.find("settle$i64"), "stable candidate order");
    symbols[1].cgu_key = "another-cgu";
    require(check_ambiguous(symbols).find("another-cgu") != std::string::npos, "cross-CGU ambiguity");
    symbols[1].symbol = settle.symbol;
    check_ambiguous(symbols);

    other.site_id = 84;
    require(resolve_ephemeral_probe(spec, snapshot, std::span{&other, 1}).status() == ProbeStatus::ok,
            "registered anchor lookup");
    other.site_id = 85;
    require(resolve_ephemeral_probe(spec, snapshot, std::span{&other, 1}).status() ==
            ProbeStatus::site_unavailable, "stale anchor");
    require(resolve_ephemeral_probe(spec, R"({"symbols":[]})", std::span{&settle, 1}).status() ==
            ProbeStatus::site_unavailable, "missing privacy metadata fails closed");
}

std::string read(const fs::path& path) {
    std::ifstream stream(path, std::ios::binary);
    require(static_cast<bool>(stream), "cannot read " + path.string());
    return {std::istreambuf_iterator<char>(stream), {}};
}

void write(const fs::path& path, std::string_view content) {
    std::ofstream stream(path, std::ios::binary);
    stream << content;
    stream.close();
    require(static_cast<bool>(stream), "cannot write " + path.string());
}

void test_shadow_cache(const fs::path& scratch) {
    auto project = scratch / "project";
    auto cas = scratch / "global-cache" / "cas";
    fs::create_directories(project);
    fs::create_directories(cas);
    const auto source = project / "probe.keel";
    const auto bmeta = project / "probe.bmeta";
    const auto original = cas / settle.cgu_key;
    write(source, "fn main() {}\n");
    write(bmeta, "original-bmeta");
    write(original, "original-object");

    const auto spec = parse("at pkg::order::settle capture {qty}");
    const auto canonical = spec.canonical();
    const auto key = ephemeral_probe_cgu_key(settle.cgu_key, canonical, 1, "llvm-toolchain");
    require(key.size() == 64 && key != blake3_hex(canonical), "domain separated key");
    require(key != ephemeral_probe_cgu_key(settle.cgu_key, canonical, 2, "llvm-toolchain"), "ABI revision");
    require(key != ephemeral_probe_cgu_key(settle.cgu_key, canonical, 1, "other-toolchain"), "toolchain");
    require(key != ephemeral_probe_cgu_key("other-cgu", canonical, 1, "llvm-toolchain"), "original CGU");
    require(key != ephemeral_probe_cgu_key(settle.cgu_key, canonical + " ", 1, "llvm-toolchain"), "probe definition");
    require(ephemeral_probe_cgu_key("ab", "c", 1, "") != ephemeral_probe_cgu_key("a", "bc", 1, ""),
            "length framing");

    auto ready = resolve_ephemeral_probe(spec, snapshot, std::span{&settle, 1});
    const auto plan = plan_ephemeral_probe_shadow(project, ready, 1, "llvm-toolchain");
    require(plan && plan->opt_level == 0 && plan->site().cgu_key == settle.cgu_key, "single-CGU -O0 shadow plan");
    const auto root = project / ".keel-cache" / "ephemeral-probes";
    require(plan->object_path() == root / plan->key() / "shadow.o", "project-local artifact path");
    require(!fs::exists(root), "planning only computes the artifact path");
    require(plan->store_object("shadow-object") && read(plan->object_path()) == "shadow-object",
            "cache publishes a local shadow object");
    require(plan->store_object("recompiled-object") && read(plan->object_path()) == "recompiled-object",
            "retry replaces the complete shadow object");
    require(read(source) == "fn main() {}\n" && blake3_hex(read(bmeta)) == blake3_hex("original-bmeta"),
            "source and bmeta stability");
    require(std::distance(fs::directory_iterator(cas), fs::directory_iterator{}) == 1 &&
            read(original) == "original-object", "shadow leaves the original CAS alone");
    auto denied = resolve_ephemeral_probe(parse("at pkg::order::settle capture {credential}"),
                                          snapshot, std::span{&settle, 1});
    require(!plan_ephemeral_probe_shadow(project, denied, 1, "llvm-toolchain"), "denial cannot create a plan");

    const auto linked_project = scratch / "linked-project";
    fs::create_directories(linked_project);
    std::error_code symlink_error;
    fs::create_directory_symlink(cas, linked_project / ".keel-cache", symlink_error);
    if (!symlink_error) {
        auto linked = plan_ephemeral_probe_shadow(linked_project, ready, 1, "llvm-toolchain");
        require(linked && !linked->store_object("must-stay-local") && !fs::exists(cas / "ephemeral-probes"),
                "shadow cache cannot follow a symlink to the CAS");
    }
}

void test_recorder() {
    EphemeralProbeRecorder<2> recorder(4);
    const std::array<std::int64_t, 1> first{11}, second{22}, dropped{33};
    require(recorder.record(1, first) && recorder.record(2, second), "fills local ring");
    require(!recorder.record(3, dropped) && recorder.dropped() == 1, "DROP_NEWEST");
    const auto serialized = recorder.json("id\"quoted", 0, 3);
    const auto doc = JsonReader(serialized).read();
    require(doc.at("schema_version").number<int>() == 1 && doc.at("build_id").text() == "id\"quoted" &&
            doc.at("status").text() == "partial", "RFC envelope identity and status");
    require(doc.at("coverage").at("window").at("end_mono_ns").number<int>() == 3 &&
            doc.at("coverage").at("shard_epochs").items().empty() &&
            doc.at("coverage").at("dropped").number<int>() == 1 &&
            doc.at("coverage").at("missing").items().at(0).text() == "history_gap", "RFC coverage");
    const auto& hits = doc.at("data").at("hits").items();
    require(hits.size() == 2 && hits[0].at("values").items()[0].number<int>() == 11 &&
            hits[1].at("values").items()[0].number<int>() == 22, "drop preserves oldest hits");
    require(recorder.pop()->mono_ns == 1 && recorder.record(4, first), "ring slot reused");
    require(recorder.pop()->mono_ns == 2 && recorder.pop()->mono_ns == 4 && !recorder.pop(), "FIFO after wrap");
    require(recorder.record(5, second) && !recorder.record(6, second) && recorder.dropped() == 1, "max_hits");
}

void test_probe_cli(const fs::path& scratch, const char* compiler, const char* fixture) {
    const auto file = scratch / "live.keel";
    const auto bmeta = scratch / "live.bmeta";
    const auto cas = scratch / "untouched-cas";
    const auto source = read(fixture);
    write(file, source);
    write(bmeta, "original ABI metadata");
    const auto invoke = [&](std::string command, const fs::path& input, std::string spec) {
        return keel::driver::detail::run_process(compiler, {std::move(command), input.string(), "--json",
            "--global-cache-dir=" + cas.string(), "--probe", std::move(spec)}, scratch.string());
    };

    const auto run = invoke("run", file, "at rfc6_p1_sensitive_anchors::observe when count > 10 capture {count} max_hits=1");
    require(run.status == 0, run.out + run.err);
    const auto captured = JsonReader(run.out).read();
    const auto& hits = captured.at("data").at("hits").items();
    require(hits.size() == 1 && hits[0].at("values").items().at(0).number<int>() == 42, "live struct field capture");
    const auto denied = invoke("run", file, "at rfc6_p1_sensitive_anchors::observe capture {credential}");
    require(denied.status != 0 && JsonReader(denied.out).read().at("status").text() == "denied", "live sensitive denial");

    const auto semantic = keel::driver::detail::run_process(compiler,
        {"check", file.string(), "--emit-sema-json"}, scratch.string());
    require(semantic.status == 0, semantic.out + semantic.err);
    const ProbeCguSymbol observed{"rfc6_p1_sensitive_anchors.observe", "observe", "fixture-cgu", 0,
        {{"tag", ProbeScalar::integer, {{"rfc6_p1_sensitive_anchors.RecordState", std::nullopt}}},
         {"count", ProbeScalar::integer, {{"rfc6_p1_sensitive_anchors.Record", 0}}}}};
    for (const auto* text : {"at rfc6_p1_sensitive_anchors::observe capture {tag}",
                             "at rfc6_p1_sensitive_anchors::observe when tag == 1 capture {count}"}) {
        const auto result = resolve_ephemeral_probe(parse(text), semantic.out, std::span{&observed, 1});
        require(result.status() == ProbeStatus::denied, "payload-free sensitive variant exposed its tag");
    }

    const auto test_file = scratch / "live_test.keel";
    write(test_file, R"(package probe_fixture
fn observe(value: i64) -> i64 { return value }
@test("capture function input")
fn capture_function_input() -> void {
    assert_eq(observe(1), 1)
    assert_eq(observe(15), 15)
}
)");
    const auto test = invoke("test", test_file, "at probe_fixture::observe when value > 10 capture {value}");
    require(test.status == 0, test.out + test.err);
    const auto results = JsonReader(test.out).read();
    const auto& test_hits = results.at("data").at("hits").items();
    require(test_hits.size() == 1 && test_hits[0].at("values").items().at(0).number<int>() == 15, "live test capture");
    require(read(file) == source && read(bmeta) == "original ABI metadata" && !fs::exists(cas),
        "probe must leave source, bmeta, and global CAS untouched");
}

// The optional inputs are emitted by two Stage-1 semantic checks and by
// Stage-0/Stage-1 bmeta checks of rfc6_p1_sensitive_anchors.keel.
void test_stage1_snapshot(const char* const* paths) {
    auto json = read(paths[0]);
    require(json == read(paths[1]), "repeated Stage-1 snapshots must be byte-identical");
    require(read(paths[2]) == read(paths[3]), "Stage-0 and Stage-1 bmeta must be byte-identical");
    const auto doc = JsonReader(json).read();
    require(doc.at("diagnostics").items().empty(), "fixture diagnostics");
    const std::string_view pkg = "rfc6_p1_sensitive_anchors";
    std::vector<std::pair<std::string, int>> anchors;
    std::vector<std::uint32_t> ids;
    for (const auto& anchor : doc.at("obs_anchors").items()) {
        const auto id = anchor.at("site_id").number<std::uint32_t>();
        require(id && *id != 0 && std::ranges::find(ids, *id) == ids.end(), "unique site ID");
        ids.push_back(*id);
        const auto name = anchor.at("qualified_name").text();
        if (name.starts_with(std::string(pkg) + ".")) {
            require(!name.ends_with(".ordinary"), "ordinary public function is not an anchor");
            anchors.emplace_back(anchor.at("kind").text(), anchor.at("tier").number<int>().value());
        }
    }
    std::ranges::sort(anchors);
    require(anchors == decltype(anchors){{"obs.event", 1}, {"observable", 1}, {"service_boundary", 2},
                                        {"with", 2}, {"with", 2}}, "fixture anchor tiers");

    const ProbeCguSymbol observed{
        std::string(pkg) + ".observe", "observe", "fixture-cgu", 0,
        {{"count", ProbeScalar::integer, {{std::string(pkg) + ".Record", 0}}},
         {"credential", ProbeScalar::integer, {{std::string(pkg) + ".Record", 1}}}},
    };
    auto good = parse("at rfc6_p1_sensitive_anchors::observe when count > 1 capture {count}");
    auto bad = parse("at rfc6_p1_sensitive_anchors::observe when credential > 1 capture {count}");
    require(resolve_ephemeral_probe(good, json, std::span{&observed, 1}).status() == ProbeStatus::ok &&
            resolve_ephemeral_probe(bad, json, std::span{&observed, 1}).status() == ProbeStatus::denied,
            "Stage-1 mask controls probe admission");
    const auto& evacuation = doc.at("evacuate_sites").items();
    require(evacuation.size() == 2 && evacuation[0].at("kind").text() == "arena" &&
            evacuation[0].at("copies_buffers").flag() && !evacuation[1].at("copies_buffers").flag(),
            "lowered copying and scalar evacuation metadata");
}

} // namespace

int main(int argc, char** argv) {
    require(argc == 2 || argc == 4 || argc == 6,
            "usage: test_ephemeral_probe scratch_dir [compiler fixture | sema.json repeat.sema.json stage0.bmeta stage1.bmeta]");
    const auto scratch = fs::absolute(argv[1]) / std::to_string(std::chrono::steady_clock::now().time_since_epoch().count());
    require(fs::create_directories(scratch), "could not reserve probe test directory");
    struct Cleanup {
        fs::path path;
        ~Cleanup() { std::error_code ignored; fs::remove_all(path, ignored); }
    } cleanup{scratch};
    test_parser();
    test_resolution();
    test_shadow_cache(scratch);
    test_recorder();
    if (argc == 4) test_probe_cli(scratch, argv[2], argv[3]);
    if (argc == 6) test_stage1_snapshot(argv + 2);
    std::cout << "Ephemeral probe checks passed\n";
}
