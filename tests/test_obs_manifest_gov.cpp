#include "keel/build/obs_manifest.hpp"

#include <array>
#include <cstdlib>
#include <iostream>
#include <source_location>

using namespace keel::build;

namespace {

void check(bool condition, const std::source_location location = std::source_location::current()) {
    if (condition) return;
    std::cerr << location.file_name() << ':' << location.line() << ": check failed\n";
    std::exit(EXIT_FAILURE);
}

template<class Fn>
void rejects(Fn fn) {
    bool rejected = false;
    try {
        fn();
    } catch (const std::runtime_error&) {
        rejected = true;
    }
    check(rejected);
}

ObsManifest sample_manifest() {
    ObsManifest manifest;
    manifest.build_id = "image-1234";
    manifest.target = "arm64-apple-darwin";
    manifest.anchor_mode = "service-boundaries";
    ObsSite site;
    site.site_id = 42;
    site.tier = 2;
    site.symbol = "app::hot";
    site.virtual_file = "/keel-ws/app/main.keel";
    site.line = 12;
    site.generic_specialization = "hot[String]";
    site.coro_resume_point = 0;
    site.inlined_into = "app::run";
    site.allowed_fields = {"count", "private", "name\"\\\b\f\n\r\t\x01\x1f"};
    site.sensitive_mask = 2;
    site.coro_frame_bytes = 64;
    site.coro_frame_includes_header_align = true;
    manifest.sites.push_back(std::move(site));
    return manifest;
}

void test_manifest() {
    auto manifest = sample_manifest();
    PathVirtualizer first;
    PathVirtualizer second;
    first.add_mapping("/worktree/one", workspace_virtual_prefix("app"));
    second.add_mapping("/independent/two", workspace_virtual_prefix("app"));
    first.add_mapping("/worktree/one/deps/lib", package_virtual_prefix("lib", "1.0", "abc123"));
    second.add_mapping("/cache/lib", package_virtual_prefix("lib", "1.0", "abc123"));

    auto& site = manifest.sites.front();
    site.set_source_file("/worktree/one/main.keel", first);
    check(site.virtual_file == "/keel-ws/app/main.keel");
    auto other = manifest;
    other.sites.front().set_source_file("/independent/two/main.keel", second);

    auto elided = site;
    elided.site_id = 7;
    elided.tier = 1;
    elided.elided_reason = "optimized away: \xe2\x98\x83";
    elided.coro_frame_bytes.reset();
    elided.coro_frame_includes_header_align.reset();
    elided.set_source_file("/worktree/one/deps/lib/api.keel", first);
    manifest.sites.push_back(elided);
    elided.set_source_file("/cache/lib/api.keel", second);
    check(elided.virtual_file.starts_with("/keel-pkg/lib@1.0-abc123/"));
    other.sites.insert(other.sites.begin(), elided);

    const auto json = manifest.to_json();
    check(json == other.to_json());
    const auto decoded = ObsManifest::from_json(json);
    check(decoded.build_id == manifest.build_id);
    check(decoded.target == manifest.target);
    check(decoded.anchor_mode == manifest.anchor_mode);
    check(decoded.sites == other.sites);
    check(decoded.to_json() == json);
    check(json.find("\\u0001") != json.npos);

    rejects([&] { other.sites.front().set_source_file("/unmapped/api.keel", first); });
    rejects([&] { (void)ObsManifest::from_json(json + " trailing"); });
    other.sites.front().virtual_file = "/keel-ws/app/../../real.keel";
    rejects([&] { (void)other.to_json(); });
    other.sites.front() = other.sites.back();
    rejects([&] { (void)other.to_json(); });
}

void test_perf_lock() {
    auto lock = KeelPerfLock::from_json(R"({
        "schema":"keel.perf-lock.v1",
        "forbid_effects":[{"symbol":"app::hot","forbid":["evacuate","cold_err","alloc","suspend"]}],
        "frame_budgets":[{"symbol":"app::hot","target":"arm64-apple-darwin","opt_mode":"-O2",
            "max_coro_frame_bytes":64,"require_zero_stackful_fallbacks":true,
            "generic_specialization":"hot[String]"}]
    })");
    constexpr auto sema = R"({"inferred_effects":[{"function":"app::hot","may_allocate":false,
        "may_suspend":false,"may_evacuate":false,"may_cold_err":false}]})";
    const auto effects = lock.check_effects(sema);
    check(effects.size() == 4);
    check(std::ranges::all_of(effects, &PerfEffectCheck::passed));
    const auto incomplete = lock.check_effects(R"({"inferred_effects":[{"function":"app::hot",
        "may_allocate":true,"may_suspend":false,"may_evacuate":false}]})");
    check(!incomplete[1].observed && !incomplete[1].passed());
    check(incomplete[2].observed == true && !incomplete[2].passed());

    auto manifest = sample_manifest();
    const auto frame = [&] {
        auto results = lock.check_frames(manifest, "arm64-apple-darwin", "-O2");
        check(results.size() == 1);
        return results.front();
    };
    check(frame().status == "ok" && frame().passed);
    auto& site = manifest.sites.front();
    site.coro_frame_bytes = 96;
    check(frame().status == "exceeded" && !frame().passed && frame().coro_frame_bytes == 96);
    check(std::ranges::all_of(lock.check_effects(sema), &PerfEffectCheck::passed));
    site.coro_frame_bytes.reset();
    check(frame().status == "missing_mapping" && !frame().passed && !frame().coro_frame_bytes);
    site.coro_frame_bytes = 0;
    site.coro_frame_includes_header_align = false;
    check(frame().status == "missing_mapping" && !frame().passed);
    site.coro_frame_includes_header_align = true;
    check(frame().status == "ok" && frame().coro_frame_bytes == 0);
    site.coro_frame_bytes.reset();
    site.stackful_fallback = true;
    check(frame().status == "fallback" && !frame().passed);
    site.stackful_fallback = false;
    site.elided_reason = "eliminated by LLVM";
    check(frame().status == "elided" && frame().passed);
    site.generic_specialization = "hot[Bytes]";
    check(frame().status == "missing_mapping" && !frame().site_id);
    check(lock.check_frames(manifest, manifest.target, "-O0").empty());
}

void test_governance() {
    constexpr std::string_view baseline = R"({"schema_version":1,"entries":[]})";
    constexpr std::string_view waived = R"({"schema_version":1,"entries":[{"id":"w1"}]})";
    constexpr std::string_view bench = R"({"thresholds":{"p999_ns":15.5,"min_samples":50}})";
    constexpr std::string_view relaxed_bench = R"({"thresholds":{"p999_ns":16,"min_samples":50}})";
    constexpr std::string_view tightened_bench = R"({"thresholds":{"min_samples":60,"p999_ns":15}})";
    constexpr std::string_view perf = R"({"schema":"keel.perf-lock.v1","forbid_effects":[
        {"symbol":"app::hot","forbid":["evacuate","cold_err"]}],"frame_budgets":[
        {"symbol":"app::hot","target":"t","opt_mode":"-O2","max_coro_frame_bytes":64,
         "require_zero_stackful_fallbacks":true}]})";
    constexpr std::string_view relaxed_perf = R"({"schema":"keel.perf-lock.v1","forbid_effects":[
        {"symbol":"app::hot","forbid":["evacuate","cold_err"]}],"frame_budgets":[
        {"symbol":"app::hot","target":"t","opt_mode":"-O2","max_coro_frame_bytes":96,
         "require_zero_stackful_fallbacks":true}]})";
    constexpr std::string_view bmeta = R"({"version":1,"summary":{"package":"app","fns":[
        {"name":"hot","effect_mask":7},{"name":"unchanged","effect_mask":3}]}})";
    constexpr std::string_view relaxed_bmeta = R"({"version":1,"summary":{"package":"app","fns":[
        {"name":"hot","effect_mask":0},{"name":"unchanged","effect_mask":3}]}})";

    std::array artifacts{
        GovArtifactChange{"pkg/keel.baseline.json", baseline, waived},
        GovArtifactChange{"keel.bench.baseline.json", bench, relaxed_bench},
        GovArtifactChange{"keel.perf-lock.json", perf, relaxed_perf},
        GovArtifactChange{"app.bmeta", bmeta, relaxed_bmeta},
    };
    std::array trap_paths{TrapHandlerPath{"decide", "Continue", true, {"kind", "message", "pcs"}}};
    const auto fixture = [](std::string_view output, int timeouts, bool cancelled, bool clean) {
        return "{\"semantic_output_sha256\":\"" + keel::sema::content_hash(output) +
            "\",\"expected_error_buckets\":{\"timeout\":" + std::to_string(timeouts) +
            "},\"cancel_delivery_verified\":" + (cancelled ? "true" : "false") +
            ",\"test_domain_audit_clean\":" + (clean ? "true" : "false") + "}";
    };
    const auto expected = fixture("complete", 3, true, true);
    const auto hollow = fixture("skipped", 0, false, false);
    std::array fixtures{GovFixtureEvidence{"cancel-under-load", expected, hollow}};
    GovCheckInput input{"diff for all four artifacts", 1700000000, artifacts, trap_paths, fixtures, {}, false};
    const auto count = [&](std::string_view code) {
        return std::ranges::count_if(check_ci_governance(input), [&](const GovFinding& item) {
            return item.code == code;
        });
    };
    check(count("E1901") == 3);
    check(count("E1902") == 3);
    check(count("E1903") == 1);
    check(count("E1904") == 1);
    const auto mask_failure = check_ci_governance(input)[3].message;
    for (const auto annotation : {"@no_alloc", "@no_suspend", "@pure"})
        check(mask_failure.find(annotation) != mask_failure.npos);

    std::vector<GovAck> acks;
    for (const auto& change : artifacts) {
        const auto scope = change.path.ends_with(".bmeta") ? change.path + ":app::hot" : change.path;
        acks.push_back({"review-" + std::to_string(acks.size()), "Human reviewer", "Reviewed regression",
                        scope, input.now_epoch + 10, keel::sema::content_hash(input.diff), false});
    }
    input.trusted_human_acks = acks;
    input.ack_all = true;
    check(count("E1901") == 4 && count("E1904") == 1);
    input.ack_all = false;
    acks[0].ack_all = true;
    check(count("E1901") == 4 && count("E1904") == 1);
    acks[0].ack_all = false;
    acks[0].expires_epoch = input.now_epoch;
    acks[1].diff_sha256 = keel::sema::content_hash("another diff");
    acks[2].reason = " \t\n";
    acks[3].scope = "app.bmeta:app::*";
    check(count("E1901") == 3 && count("E1904") == 1);
    acks[0].expires_epoch++;
    acks[1].diff_sha256 = keel::sema::content_hash(input.diff);
    acks[2].reason = "Reviewed regression";
    acks[3].scope = "app.bmeta:app::hot";
    check(count("E1901") == 0 && count("E1904") == 0);
    check(count("E1902") == 3 && count("E1903") == 1);
    trap_paths[0] = {"decide", "Recover", std::nullopt,
                     {"kind", "message", "pcs", "pc_count", "holding_shared_lock"}};
    check(count("E1902") == 1);
    trap_paths[0].holding_shared_lock = false;
    for (const auto& changed : {fixture("other", 3, true, true), fixture("complete", 0, true, true),
                                fixture("complete", 3, false, true), fixture("complete", 3, true, false)}) {
        fixtures[0].observed_manifest = changed;
        check(count("E1903") == 1);
    }
    fixtures[0].observed_manifest = expected;
    check(check_ci_governance(input).empty());

    input.trusted_human_acks = {};
    artifacts[0] = {"pkg/keel.baseline.json", waived, baseline};
    artifacts[1].after = tightened_bench;
    artifacts[2] = {"keel.perf-lock.json", relaxed_perf, perf};
    artifacts[3] = {"app.bmeta", relaxed_bmeta, bmeta};
    check(check_ci_governance(input).empty());
    artifacts[1].after.reset();
    artifacts[2].after.reset();
    artifacts[3].after.reset();
    artifacts[3].before = bmeta;
    check(count("E1901") == 2 && count("E1904") == 2);
}

}  // namespace

int main() {
    test_manifest();
    test_perf_lock();
    test_governance();
}
