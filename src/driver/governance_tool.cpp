#include "keel/build/obs_manifest.hpp"
#include "lint_tool.hpp"

#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <list>

namespace keel::driver {
namespace {

namespace fs = std::filesystem;
using common::Json;
using common::JsonReader;

std::string environment(const char* key) {
    const auto* value = std::getenv(key);
    return value ? value : "";
}

std::string load_evidence(const fs::path& path) {
    if (!fs::is_regular_file(path) || fs::file_size(path) > 8 * 1024 * 1024)
        throw std::runtime_error("unreadable governance evidence " + path.string());
    return detail::read_text_file(path);
}

std::string_view snapshot_text(const Json& value) {
    if (const auto* text = std::get_if<std::string>(&value.value)) return *text;
    return value.source;
}

std::optional<std::string_view> optional_snapshot(const Json& value) {
    if (std::holds_alternative<std::monostate>(value.value)) return std::nullopt;
    return snapshot_text(value);
}

struct GitEvidence {
    std::string diff;
    std::vector<build::GovArtifactChange> changes;
    std::list<std::string> snapshots;
    bool clean_without_base = false;
};

void read_git_evidence(GitEvidence& evidence, const fs::path& from, std::string base) {
    const auto origin = detail::run_process("git", {"rev-parse", "--show-toplevel"}, from.string());
    if (origin.status != 0) {
        if (!base.empty()) throw std::runtime_error("governance base requires a Git worktree");
        evidence.clean_without_base = true;
        return;
    }
    const auto root = origin.out.substr(0, origin.out.find_last_not_of("\r\n") + 1);
    std::string id = "HEAD";
    if (!base.empty()) {
        const auto commit = detail::run_process(
            "git", {"rev-parse", "--verify", "--end-of-options", base + "^{commit}"}, root);
        if (commit.status != 0) throw std::runtime_error("cannot resolve governance base " + base);
        const auto base_id = commit.out.substr(0, commit.out.find_last_not_of("\r\n") + 1);
        const auto merge = detail::run_process("git", {"merge-base", base_id, "HEAD"}, root);
        if (merge.status != 0) throw std::runtime_error("cannot compute merge-base for governance base " + base);
        id = merge.out.substr(0, merge.out.find_last_not_of("\r\n") + 1);
    }
    const auto diff = detail::run_process("git", {"diff", "--no-ext-diff", "--binary", id, "--"}, root);
    const auto names = detail::run_process("git", {"diff", "--name-only", "--no-renames", "-z", id, "--"}, root);
    if (diff.status != 0 || names.status != 0) throw std::runtime_error("cannot read the reviewed Git diff");
    evidence.clean_without_base = base.empty() && diff.out.empty();
    evidence.diff = diff.out;
    std::istringstream paths(names.out);
    const auto keep = [&](std::string value) -> std::string_view {
        return evidence.snapshots.emplace_back(std::move(value));
    };
    for (std::string path; std::getline(paths, path, '\0');) {
        const fs::path relative(path);
        const auto name = relative.filename().string();
        if (name != "keel.baseline.json" && name != "keel.bench.baseline.json" &&
            name != "keel.perf-lock.json" && !name.ends_with(".bmeta") && !name.ends_with(".bmeta.json")) continue;
        const auto before = detail::run_process("git", {"show", id + ':' + path}, root);
        build::GovArtifactChange change{path, {}, {}};
        if (before.status == 0) change.before = keep(before.out);
        if (fs::is_regular_file(fs::path(root) / relative)) change.after = keep(load_evidence(fs::path(root) / relative));
        evidence.changes.push_back(std::move(change));
    }
}

}  // namespace

int run_ci_governance_cli(int argc, char** argv, const std::string& compiler) {
    std::string base = environment("KEEL_CI_GOVERNANCE_BASE");
    if (base.empty()) base = environment("GITHUB_BASE_SHA");
    if (base.empty()) {
        const auto ref = environment("GITHUB_BASE_REF");
        if (!ref.empty()) base = "origin/" + ref;
    }
    std::string evidence_path = environment("KEEL_CI_GOVERNANCE_EVIDENCE");
    std::string input;
    bool json = false, ack_all = false;
    try {
        for (int i = 2; i < argc; ++i) {
            const std::string_view arg = argv[i];
            if (arg == "--ci-governance") continue;
            if (arg == "--json" || arg == "--format=json") json = true;
            else if (arg == "--ack-all") ack_all = true;
            else if (arg.starts_with("--governance-base=") && arg.size() > 18) base = arg.substr(18);
            else if (arg.starts_with("--governance-evidence=") && arg.size() > 22) evidence_path = arg.substr(22);
            else if (!arg.starts_with('-') && input.empty()) input = arg;
            else if (arg == "--help") {
                std::cout << "usage: keelc check [file|project] --ci-governance [--governance-base=<ref>] "
                             "[--governance-evidence=<path>] [--json]\n";
                return 0;
            } else throw std::invalid_argument("invalid governance option " + std::string(arg));
        }
        const fs::path entry = input.empty() ? fs::current_path() : fs::absolute(input);
        const auto directory = fs::is_directory(entry) ? entry : entry.parent_path();
        GitEvidence git;
        read_git_evidence(git, directory, base);
        const auto evidence_text = evidence_path.empty() ? "{}" : load_evidence(evidence_path);
        const auto evidence = JsonReader(evidence_text).read();
        for (const auto& item : evidence.at("artifacts").items())
            git.changes.push_back({item.at("path").text(), optional_snapshot(item.at("before")), optional_snapshot(item.at("after"))});
        if (git.diff.empty() && base.empty()) git.diff = evidence.at("diff").text();

        std::list<std::string> identity;
        const auto identity_of = [&](const Json& item, std::string_view key) -> std::string_view {
            return identity.emplace_back(item.at(key).text());
        };
        std::vector<build::TrapHandlerPath> trap_paths;
        for (const auto& item : evidence.at("trap_paths").items()) {
            build::TrapHandlerPath path{identity_of(item, "symbol"), identity_of(item, "decision"), {}, {}};
            if (const auto* held = std::get_if<bool>(&item.at("holding_shared_lock").value)) path.holding_shared_lock = *held;
            for (const auto& field : item.at("preserved_trap_fields").items()) path.preserved_trap_fields.push_back(field.text());
            trap_paths.push_back(std::move(path));
        }
        std::vector<build::GovFixtureEvidence> fixtures;
        for (const auto& item : evidence.at("fixtures").items())
            fixtures.push_back({identity_of(item, "fixture"), snapshot_text(item.at("protected_manifest")),
                                snapshot_text(item.at("observed_manifest"))});

        std::vector<build::GovAck> trusted;
        if (const auto file = environment("KEEL_CI_GOVERNANCE_ACKS"); !file.empty()) {
            const auto trusted_text = load_evidence(file);
            const auto records = JsonReader(trusted_text).read();
            for (const auto& record : records.items()) {
                trusted.push_back({record.at("ack_id").text(), record.at("author").text(), record.at("reason").text(),
                    record.at("scope").text(), record.at("expires_epoch").number<int64_t>().value_or(0),
                    record.at("diff_sha256").text(), record.at("ack_all").flag()});
            }
        }
        auto findings = build::check_ci_governance({git.diff,
            std::chrono::duration_cast<std::chrono::seconds>(std::chrono::system_clock::now().time_since_epoch()).count(),
            git.changes, trap_paths, fixtures, trusted, ack_all});
        if (!input.empty() || fs::is_regular_file(entry / "keel.mod")) {
            const auto report = detail::run_process(compiler, {"check", entry.string(), "--emit-sema-json"});
            if (!report.out.empty()) {
                const auto snapshot = JsonReader(report.out).read();
                for (const auto& issue : snapshot.at("diagnostics").items()) {
                    if (issue.at("severity").text() != "error") continue;
                    findings.push_back({issue.at("code").text(), issue.at("file").text(input), issue.at("message").text()});
                }
            }
            if (report.status != 0 && findings.empty()) throw std::runtime_error("semantic governance check failed\n" + report.err);
        }
        if (git.clean_without_base && git.diff.empty() && findings.empty())
            throw std::runtime_error(
                "governance base is required on a clean checkout; pass --governance-base=<ref> "
                "or set KEEL_CI_GOVERNANCE_BASE");
        if (json) {
            using build::obs_detail::quote;
            std::cout << "{\"ok\":" << (findings.empty() ? "true" : "false") << ",\"findings\":[";
            for (size_t i = 0; i < findings.size(); ++i) {
                const auto& item = findings[i];
                std::cout << (i ? "," : "") << "{\"code\":" << quote(item.code) << ",\"scope\":" << quote(item.scope)
                          << ",\"message\":" << quote(item.message) << '}';
            }
            std::cout << "]}\n";
        } else {
            for (const auto& item : findings)
                std::cerr << item.code << " " << item.scope << ": " << item.message << '\n';
        }
        return findings.empty() ? 0 : 1;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 2;
    }
}

}  // namespace keel::driver
