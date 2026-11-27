#pragma once

#include "keel/build/manifest.hpp"
#include "keel/build/obs_manifest.hpp"

#include <limits>

// The host driver reaches this adapter through ai_context.hpp. Keep the
// existing lint CLI as the implementation of argument validation and linting.
#define run_lint_cli run_lint_cli_without_profile
#include "../../../src/driver/lint_tool.hpp"
#undef run_lint_cli

namespace keel::driver::detail {

struct ProfileOptions {
    std::string report;
    std::string manifest;
};

inline bool profile_option(std::string_view argument, std::string_view flag) {
    return argument == flag ||
        (argument.size() > flag.size() && argument.starts_with(flag) && argument[flag.size()] == '=');
}

inline bool take_profile_option(std::string_view argument, std::string_view flag,
                                int& i, int argc, char** argv, std::string& path) {
    path.clear();
    if (argument.size() > flag.size()) {
        path = argument.substr(flag.size() + 1);
    } else if (i + 1 < argc && argv[i + 1] && !std::string_view(argv[i + 1]).starts_with("--")) {
        path = argv[++i];
    }
    if (!path.empty()) return true;
    std::cerr << "error: " << flag << " requires a JSON file path\n";
    return false;
}

struct ProfileHint {
    std::string finding_id;
    std::string rule;
    std::string ai_hint;
};

struct AttributedHotSite {
    build::ObsHotSite profile;
    std::string file;
    std::string virtual_file;
    std::uint32_t line;
    std::vector<ProfileHint> hir_hints;

    [[nodiscard]] bool matches_symbol(std::string_view name) const {
        if (profile.symbol == name) return true;
        const auto separator = profile.symbol.find_last_of(".:");
        return separator != std::string::npos && std::string_view(profile.symbol).substr(separator + 1) == name;
    }
};

struct ProfileAttribution {
    std::string build_id;
    std::string manifest_build_id;
    std::string metric;
    std::vector<std::string> missing;
    std::vector<AttributedHotSite> sites;

    [[nodiscard]] std::string_view status() const { return missing.empty() ? "ok" : "partial"; }
};

inline std::map<std::string, std::string> profile_source_paths(const std::vector<std::string>& files) {
    std::map<std::string, std::string> result;
    std::map<fs::path, std::string> package_names;
    for (const auto& file : files) {
        const auto root = find_project_root(file);
        if (root.empty()) continue;
        auto [package, inserted] = package_names.try_emplace(root);
        if (inserted) {
            build::Manifest manifest;
            std::string error;
            if (build::parse_keel_mod(read_text_file(root / "keel.mod"), manifest, error))
                package->second = std::move(manifest.name);
        }
        if (package->second.empty()) continue;
        build::PathVirtualizer paths;
        paths.add_mapping(canonical_string(root), build::workspace_virtual_prefix(package->second));
        const auto logical = paths.virtualize(file);
        if (build::obs_detail::virtual_path(logical)) result.emplace(logical, file);
    }
    return result;
}

inline ProfileAttribution load_profile_attribution(const ProfileOptions& options,
                                                    const std::vector<std::string>& files) {
    ProfileAttribution result;
    build::ObsProfileReport report;
    try {
        report = build::ObsProfileReport::from_json(read_text_file(options.report));
    } catch (const std::runtime_error& error) {
        result.missing.push_back("profile report unavailable: " + std::string(error.what()));
        return result;
    }
    result.build_id = report.build_id;
    result.metric = report.metric;

    const auto default_root = files.empty() ? fs::path{} : find_project_root(files.front());
    const auto base = !default_root.empty() ? default_root
        : files.empty() ? fs::path{} : fs::path(files.front()).parent_path();
    const auto manifest_path = options.manifest.empty() ? base / "keel.obs-manifest.json" : fs::path(options.manifest);
    build::ObsManifest manifest;
    try {
        manifest = build::ObsManifest::from_json(read_text_file(manifest_path));
    } catch (const std::runtime_error& error) {
        result.missing.push_back("observation manifest unavailable: " + std::string(error.what()));
        return result;
    }
    result.manifest_build_id = manifest.build_id;
    if (manifest.build_id != report.build_id) {
        result.missing.push_back("build_id mismatch");
        return result;
    }

    const auto sources = profile_source_paths(files);
    if (sources.empty() && !report.hot_sites.empty()) {
        result.missing.push_back("source paths are missing workspace mappings");
        return result;
    }
    std::map<std::uint32_t, const build::ObsSite*> anchors;
    for (const auto& site : manifest.sites) anchors.emplace(site.site_id, &site);
    for (auto& hot : report.hot_sites) {
        const auto anchor = anchors.find(hot.site_id);
        if (anchor == anchors.end() || anchor->second->symbol != hot.symbol) {
            result.missing.push_back("unmapped site_id " + std::to_string(hot.site_id));
            continue;
        }
        const auto& site = *anchor->second;
        if (const auto source = sources.find(site.virtual_file); source != sources.end())
            result.sites.push_back({std::move(hot), source->second, site.virtual_file, site.line, {}});
    }
    return result;
}

inline void merge_profile_hint(ProfileAttribution& attribution, const SourceFileModel& model,
                               int line, std::string_view symbol, ProfileHint hint) {
    if (hint.ai_hint.empty() || symbol.empty()) return;
    const auto* warning_owner = model.enclosing_symbol(line);
    if (!warning_owner) return;
    for (auto& site : attribution.sites) {
        if (site.file == model.path && site.matches_symbol(symbol) &&
            site.line <= static_cast<std::uint32_t>(std::numeric_limits<int>::max()) &&
            model.enclosing_symbol(static_cast<int>(site.line)) == warning_owner) site.hir_hints.push_back(hint);
    }
}

inline void write_profile_json_fields(std::ostream& out, const ProfileAttribution& attribution) {
    using build::obs_detail::quote;
    using build::obs_detail::write_strings;
    out << ",\"status\":" << quote(attribution.status()) << ",\"profile\":{\"build_id\":"
        << quote(attribution.build_id) << ",\"manifest_build_id\":" << quote(attribution.manifest_build_id)
        << ",\"metric\":" << quote(attribution.metric) << ",\"coverage\":{\"missing\":";
    write_strings(out, attribution.missing);
    out << "},\"hot_sites\":[";
    bool first = true;
    for (const auto& site : attribution.sites) {
        if (!first) out << ',';
        first = false;
        const auto& hot = site.profile;
        out << "{\"site_id\":" << hot.site_id << ",\"symbol\":" << quote(hot.symbol)
            << ",\"virtual_file\":" << quote(site.virtual_file) << ",\"line\":" << site.line
            << ",\"cost\":" << hot.cost << ",\"call_path\":";
        write_strings(out, hot.call_path);
        out << ",\"candidate_fix\":" << quote(hot.candidate_fix) << ",\"verify_cmd\":" << quote(hot.verify_cmd)
            << ",\"hir_hints\":[";
        bool first_hint = true;
        for (const auto& hint : site.hir_hints) {
            if (!first_hint) out << ',';
            first_hint = false;
            out << "{\"finding_id\":" << quote(hint.finding_id) << ",\"rule\":" << quote(hint.rule)
                << ",\"ai_hint\":" << quote(hint.ai_hint) << '}';
        }
        out << "]}";
    }
    out << "]}";
}

inline void write_profile_text(std::ostream& out, const ProfileAttribution& attribution) {
    out << "profile [" << attribution.status() << ']';
    if (!attribution.metric.empty()) out << ' ' << attribution.metric;
    if (!attribution.build_id.empty()) out << " (build " << attribution.build_id << ')';
    out << '\n';
    for (const auto& item : attribution.missing) out << "  " << item << '\n';
    for (const auto& site : attribution.sites) {
        const auto& hot = site.profile;
        out << "  " << hot.symbol << " at " << site.virtual_file << ':' << site.line << " (site "
            << hot.site_id << ", " << hot.cost << ' ' << attribution.metric << ")\n";
        if (!hot.call_path.empty()) {
            out << "    call path";
            for (const auto& call : hot.call_path) out << " -> " << call;
            out << '\n';
        }
        for (const auto& hint : site.hir_hints)
            out << "    " << hint.rule << " " << hint.ai_hint << '\n';
        if (!hot.candidate_fix.empty()) out << "    candidate fix " << hot.candidate_fix << '\n';
        if (!hot.verify_cmd.empty()) out << "    verify " << hot.verify_cmd << '\n';
    }
}

class LintOutputCapture {
public:
    explicit LintOutputCapture(std::ostream& stream) : stream_(stream), original_(stream.rdbuf(output_.rdbuf())) {}
    ~LintOutputCapture() { stream_.rdbuf(original_); }
    LintOutputCapture(const LintOutputCapture&) = delete;
    LintOutputCapture& operator=(const LintOutputCapture&) = delete;
    [[nodiscard]] std::string str() const { return output_.str(); }
private:
    std::ostringstream output_;
    std::ostream& stream_;
    std::streambuf* original_;
};

inline void write_profiled_lint_text(std::ostream& out, const sema::Json& report) {
    for (const auto key : {"errors", "warnings"}) {
        for (const auto& item : report.at(key).items()) {
            out << display_path(item.at("file").text()) << ':' << item.at("line").source << ':'
                << item.at("col").source << ": " << item.at("severity").text() << '['
                << item.at("code").text() << "] " << item.at("message").text();
            if (const auto status = item.at("ack_status").text(); !status.empty() && status != "unacked")
                out << " [" << status << "] " << item.at("ack_reason").text();
            out << '\n';
            if (const auto hint = item.at("ai_hint").text(); !hint.empty()) out << "  " << hint << '\n';
        }
    }
    out << "lint: checked " << report.at("checked").source << " target(s), "
        << report.at("error_count").source << " error(s), " << report.at("warning_count").source
        << " warning(s), " << report.at("acked_count").source << " acknowledged\n";
}

}  // namespace keel::driver::detail

namespace keel::driver {

static inline int run_lint_cli(int argc, char** argv) {
    detail::ProfileOptions options;
    std::vector<char*> forwarded;
    bool ai_hints = false;
    bool json = false;
    bool help = false;
    if (argc < 2) return run_lint_cli_without_profile(argc, argv);
    forwarded.insert(forwarded.end(), argv, argv + 2);
    for (int i = 2; i < argc; ++i) {
        const std::string_view argument = argv[i] ? argv[i] : "";
        if (argument == "--") {
            forwarded.insert(forwarded.end(), argv + i, argv + argc);
            break;
        }
        if (detail::profile_option(argument, "--profile")) {
            if (!detail::take_profile_option(argument, "--profile", i, argc, argv, options.report)) return 2;
        } else if (detail::profile_option(argument, "--obs-manifest")) {
            if (!detail::take_profile_option(argument, "--obs-manifest", i, argc, argv, options.manifest)) return 2;
        } else {
            ai_hints |= argument == "--ai-hints" || argument == "--strict-ai";
            json |= argument == "--format=json" || argument == "--json";
            help |= argument == "--help" || argument == "-h";
            forwarded.push_back(argv[i]);
            if ((argument == "--baseline" || argument == "--ack" || argument == "--reason" ||
                 argument == "--format") && i + 1 < argc) {
                if (argument == "--format") json |= std::string_view(argv[i + 1] ? argv[i + 1] : "") == "json";
                forwarded.push_back(argv[++i]);
            }
        }
    }
    if (options.report.empty() && options.manifest.empty()) return run_lint_cli_without_profile(argc, argv);
    if (options.report.empty() || !ai_hints) {
        std::cerr << "error: profile attribution requires --ai-hints --profile <file>\n";
        return 2;
    }

    char json_flag[] = "--json";
    if (!help) forwarded.insert(forwarded.begin() + 2, json_flag);
    forwarded.push_back(nullptr);
    std::string text;
    int status;
    {
        detail::LintOutputCapture capture(std::cout);
        status = run_lint_cli_without_profile(static_cast<int>(forwarded.size() - 1), forwarded.data());
        text = capture.str();
    }
    if (text.empty() || help || status == 2) {
        std::cout << text;
        return status;
    }

    const auto report = sema::JsonReader(text).read();
    std::vector<std::string> files;
    for (const auto& target : report.at("targets").items()) files.push_back(target.at("path").text());
    auto attribution = detail::load_profile_attribution(options, files);

    std::map<std::string, detail::SourceFileModel> models;
    for (const auto& warning : report.at("warnings").items()) {
        if (warning.at("ack_status").text() != "unacked") continue;
        const auto file = warning.at("file").text();
        if (std::ranges::none_of(attribution.sites, [&](const auto& site) { return site.file == file; })) continue;
        auto [model, inserted] = models.try_emplace(file);
        if (inserted) model->second = detail::load_source_model(file, {});
        detail::merge_profile_hint(attribution, model->second, warning.at("line").number<int>().value_or(0),
            warning.at("symbol").text(), {warning.at("finding_id").text(), warning.at("rule").text(),
                                          warning.at("ai_hint").text()});
    }
    if (json) {
        std::cout << report.source.substr(0, report.source.size() - 1);
        detail::write_profile_json_fields(std::cout, attribution);
        std::cout << "}\n";
    } else {
        detail::write_profiled_lint_text(std::cout, report);
        detail::write_profile_text(std::cout, attribution);
    }
    return status;
}

}  // namespace keel::driver
