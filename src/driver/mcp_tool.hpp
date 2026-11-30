#pragma once

#include "json_string.hpp"
#include "keel/common/json.hpp"
#include "keel/driver/stage1_bridge.hpp"
#include "keel_repl_dts.hpp"
#include "keel_script_eval.hpp"

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iomanip>
#include <iostream>
#include <map>
#include <memory>
#include <optional>
#include <regex>
#include <set>
#include <sstream>
#include <string>
#include <string_view>
#include <tuple>
#include <utility>
#include <vector>

namespace keel::driver::repl {

namespace fs = std::filesystem;

struct InlineTestBlock {
    std::string name;
    std::string file;
    int start_line = 1;
    int end_line = 1;
    std::size_t start_offset = 0;
    std::size_t end_offset = 0;
    std::string source;
};

struct BatchTestRunnerFn {
    std::function<int(const std::vector<std::string>& files,
                      const std::vector<std::string>& extra_flags,
                      std::string& json_stdout)> run;
};

namespace mcp_detail {

inline std::string fnv1a_hex(std::string_view data) {
    uint64_t hash = 14695981039346656037ULL;
    for (unsigned char b : data) {
        hash ^= static_cast<uint64_t>(b);
        hash *= 1099511628211ULL;
    }
    std::ostringstream oss;
    oss << std::hex << std::setw(16) << std::setfill('0') << hash;
    return oss.str();
}

inline std::vector<std::size_t> compute_line_offsets(std::string_view content) {
    std::vector<std::size_t> offsets{0};
    for (std::size_t i = 0; i < content.size(); ++i) {
        if (content[i] == '\n') offsets.push_back(i + 1);
    }
    return offsets;
}

inline std::vector<std::string> split_lines(std::string_view content) {
    std::vector<std::string> lines;
    std::size_t start = 0;
    for (std::size_t i = 0; i < content.size(); ++i) {
        if (content[i] == '\n') {
            std::size_t len = i - start;
            if (len > 0 && content[start + len - 1] == '\r') --len;
            lines.emplace_back(content.substr(start, len));
            start = i + 1;
        }
    }
    if (start < content.size()) {
        std::size_t len = content.size() - start;
        if (len > 0 && content[start + len - 1] == '\r') --len;
        lines.emplace_back(content.substr(start, len));
    }
    return lines;
}

inline std::string trim_str(std::string_view s) {
    const auto first = s.find_first_not_of(" \t\r\n");
    if (first == std::string_view::npos) return {};
    const auto last = s.find_last_not_of(" \t\r\n");
    return std::string(s.substr(first, last - first + 1));
}

inline std::size_t find_matching_brace(std::string_view content, std::size_t start) {
    int depth = 0;
    bool in_str = false;
    bool escape = false;
    bool in_comment = false;
    for (std::size_t i = start; i < content.size(); ++i) {
        const char ch = content[i];
        if (in_comment) {
            if (ch == '\n') in_comment = false;
            continue;
        }
        if (in_str) {
            if (escape) escape = false;
            else if (ch == '\\') escape = true;
            else if (ch == '"') in_str = false;
            continue;
        }
        if (ch == '/' && i + 1 < content.size() && content[i + 1] == '/') {
            in_comment = true;
            ++i;
            continue;
        }
        if (ch == '"') {
            in_str = true;
            continue;
        }
        if (ch == '{') ++depth;
        else if (ch == '}') {
            --depth;
            if (depth == 0) return i + 1;
        }
    }
    return content.size();
}

inline std::pair<std::size_t, std::size_t> declaration_bounds(std::string_view content, int line, int end_line) {
    const auto offsets = compute_line_offsets(content);
    std::size_t start_idx = line > 0 ? std::min<std::size_t>(static_cast<std::size_t>(line - 1), offsets.size() - 1) : 0;
    while (start_idx > 0) {
        const auto prev_s = offsets[start_idx - 1];
        const auto prev_e = start_idx < offsets.size() ? offsets[start_idx] : content.size();
        const auto prev_trim = trim_str(content.substr(prev_s, prev_e - prev_s));
        if (!prev_trim.empty() && prev_trim.front() == '@') --start_idx;
        else break;
    }
    const auto start_off = offsets[start_idx];
    const auto decl_line_off = offsets[line > 0 ? std::min<std::size_t>(static_cast<std::size_t>(line - 1), offsets.size() - 1) : 0];
    const auto end_line_off = static_cast<std::size_t>(end_line) < offsets.size()
        ? offsets[static_cast<std::size_t>(end_line)]
        : content.size();
    const auto brace = content.find('{', decl_line_off);
    if (brace != std::string_view::npos && brace < end_line_off) {
        return {start_off, std::max(find_matching_brace(content, brace), end_line_off)};
    }
    return {start_off, end_line_off};
}

inline std::vector<InlineTestBlock> scan_inline_tests(const std::string& rel_file, std::string_view content) {
    const auto offsets = compute_line_offsets(content);
    const auto lines = split_lines(content);
    std::vector<InlineTestBlock> blocks;
    for (std::size_t idx = 0; idx < lines.size(); ++idx) {
        const auto t = trim_str(lines[idx]);
        std::size_t test_kw = std::string::npos;
        if (t.starts_with("test \"")) test_kw = 0;
        else if (t.front() == '@') test_kw = t.find("test \"");
        if (test_kw == std::string::npos) continue;
        const auto q1 = t.find('"', test_kw);
        const auto q2 = q1 == std::string::npos ? std::string::npos : t.find('"', q1 + 1);
        if (q1 == std::string::npos || q2 == std::string::npos) continue;
        const auto name = t.substr(q1 + 1, q2 - q1 - 1);
        const auto start_off = offsets[idx];
        const auto brace = content.find('{', start_off);
        if (brace == std::string_view::npos) continue;
        const auto end_off = find_matching_brace(content, brace);
        int end_line = 1;
        for (std::size_t k = 0; k < end_off && k < content.size(); ++k)
            if (content[k] == '\n') ++end_line;
        auto raw_src = std::string(content.substr(start_off, end_off - start_off));
        while (!raw_src.empty() && (raw_src.back() == '\n' || raw_src.back() == '\r' || raw_src.back() == ' '))
            raw_src.pop_back();
        blocks.push_back({name, rel_file, static_cast<int>(idx + 1), end_line, start_off, end_off, std::move(raw_src)});
        if (static_cast<std::size_t>(end_line) > idx + 1) idx = static_cast<std::size_t>(end_line - 1);
    }
    return blocks;
}

inline std::string simple_unified_diff(const std::string& rel_file,
                                       std::string_view before,
                                       std::string_view after) {
    if (before == after) return {};
    const auto b_lines = split_lines(before);
    const auto a_lines = split_lines(after);
    std::size_t prefix = 0;
    while (prefix < b_lines.size() && prefix < a_lines.size() && b_lines[prefix] == a_lines[prefix]) ++prefix;
    std::size_t b_end = b_lines.size();
    std::size_t a_end = a_lines.size();
    while (b_end > prefix && a_end > prefix && b_lines[b_end - 1] == a_lines[a_end - 1]) {
        --b_end;
        --a_end;
    }
    std::ostringstream out;
    out << "--- a/" << rel_file << "\n+++ b/" << rel_file << "\n@@ -" << (prefix + 1) << ","
        << (b_end - prefix) << " +" << (prefix + 1) << "," << (a_end - prefix) << " @@\n";
    for (std::size_t i = prefix; i < b_end; ++i) out << "-" << b_lines[i] << "\n";
    for (std::size_t i = prefix; i < a_end; ++i) out << "+" << a_lines[i] << "\n";
    return out.str();
}

inline void parse_expected_actual(std::string_view message, std::string& expected, std::string& actual) {
    // Extract common Stage-1 patterns: "expected `X`, found `Y`" or "expected X, got Y"
    const auto exp_pos = message.find("expected ");
    if (exp_pos == std::string_view::npos) return;
    auto rest = message.substr(exp_pos + 9);
    for (const auto sep : {", found ", ", got "}) {
        const auto fpos = rest.find(sep);
        if (fpos != std::string_view::npos) {
            expected = trim_str(rest.substr(0, fpos));
            actual = trim_str(rest.substr(fpos + std::string_view(sep).size()));
            if (expected.size() >= 2 && expected.front() == '`' && expected.back() == '`')
                expected = expected.substr(1, expected.size() - 2);
            if (actual.size() >= 2 && actual.front() == '`' && actual.back() == '`')
                actual = actual.substr(1, actual.size() - 2);
            return;
        }
    }
}

inline int edit_distance(std::string_view a, std::string_view b) {
    if (a.size() > 64 || b.size() > 64) return 99;
    std::vector<int> prev(b.size() + 1), cur(b.size() + 1);
    for (std::size_t j = 0; j <= b.size(); ++j) prev[j] = static_cast<int>(j);
    for (std::size_t i = 1; i <= a.size(); ++i) {
        cur[0] = static_cast<int>(i);
        for (std::size_t j = 1; j <= b.size(); ++j) {
            const int cost = a[i - 1] == b[j - 1] ? 0 : 1;
            cur[j] = std::min({prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost});
        }
        std::swap(prev, cur);
    }
    return prev[b.size()];
}

}  // namespace mcp_detail

class McpWorkspaceEngine {
public:
    McpWorkspaceEngine(fs::path workspace, std::string entry_rel, BatchTestRunnerFn test_runner)
        : workspace_(fs::weakly_canonical(fs::absolute(std::move(workspace)))),
          entry_rel_(std::move(entry_rel)),
          test_runner_(std::move(test_runner)) {
        reload_index();
    }

    const fs::path& workspace() const { return workspace_; }
    const std::string& snapshot_id() const { return snapshot_id_; }
    const std::map<std::string, std::string, std::less<>>& files_content() const { return files_content_; }
    const Stage1Snapshot& snapshot() const { return snapshot_; }

    void reload_index() {
        files_content_.clear();
        tests_by_file_.clear();
        tests_by_name_.clear();
        const auto src_dir = workspace_ / "src";
        if (fs::is_directory(src_dir)) {
            std::vector<fs::path> paths;
            for (const auto& entry : fs::recursive_directory_iterator(src_dir)) {
                if (entry.is_regular_file() && entry.path().extension() == ".keel") {
                    const auto stem = entry.path().filename().string();
                    if (!stem.starts_with("_keel_batch_test_")) paths.push_back(entry.path());
                }
            }
            std::ranges::sort(paths);
            for (const auto& p : paths) {
                const auto rel = fs::relative(p, workspace_).generic_string();
                std::ifstream in(p, std::ios::binary);
                std::string content((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
                auto blocks = mcp_detail::scan_inline_tests(rel, content);
                for (const auto& b : blocks) {
                    tests_by_name_[b.name] = b;
                    tests_by_name_["test:\"" + b.name + "\""] = b;
                }
                tests_by_file_[rel] = std::move(blocks);
                files_content_[rel] = std::move(content);
            }
        }
        std::string concat;
        for (const auto& [rel, text] : files_content_) {
            concat += rel;
            concat.push_back('\0');
            concat += text;
            concat.push_back('\0');
        }
        snapshot_id_ = mcp_detail::fnv1a_hex(concat);

        const auto entry_abs = (workspace_ / entry_rel_).generic_string();
        auto analyzed = analyze_with_stage1_shared(entry_abs, nullptr, true);
        if (!analyzed) {
            throw std::runtime_error("Stage-1 in-process analyzer unavailable for `" + entry_abs + "`");
        }
        snapshot_ = *analyzed;
        rebuild_lookup_tables();
    }

    std::string normalize_rel_file(std::string_view raw) const {
        if (raw.empty()) return {};
        std::string text(raw);
        std::ranges::replace(text, '\\', '/');
        if (text.find("/std/") != std::string::npos || text.starts_with("std/")) return {};
        const auto ws_prefix = workspace_.generic_string() + "/";
        if (text.starts_with(ws_prefix)) {
            auto rel = text.substr(ws_prefix.size());
            if (files_content_.contains(rel)) return rel;
        }
        if (files_content_.contains(text)) return text;
        const auto base = fs::path(text).filename().generic_string();
        const auto src_cand = "src/" + base;
        if (files_content_.contains(src_cand)) return src_cand;
        if (files_content_.contains(base)) return base;
        return {};
    }

    static bool contains_typed_hole(std::string_view code) {
        for (std::size_t i = 0; i + 1 < code.size(); ++i) {
            if (code[i] == '?' &&
                (std::isalpha(static_cast<unsigned char>(code[i + 1])) || code[i + 1] == '_')) {
                return true;
            }
        }
        return false;
    }

    std::string format_code(const std::string& rel_file, const std::string& code) const {
        if (has_stage1_formatter()) {
            auto res = format_with_stage1(rel_file, code + "\n");
            if (res.ok && !res.output.empty()) {
                auto out = std::move(res.output);
                while (!out.empty() && (out.back() == '\n' || out.back() == '\r')) out.pop_back();
                return out;
            }
        }
        auto out = code;
        while (!out.empty() && (out.back() == '\n' || out.back() == '\r')) out.pop_back();
        return out;
    }

    KsValue stats_ks() const {
        const auto cs = stage1_workspace_cache_stats();
        return KsValue::object({
            {"snapshotId", KsValue::string(snapshot_id_)},
            {"fileCount", KsValue::integer(static_cast<int64_t>(files_content_.size()))},
            {"symbolCount", KsValue::integer(static_cast<int64_t>(top_symbols_.size()))},
            {"sharedCache", KsValue::object({
                {"memoryHits", KsValue::integer(static_cast<int64_t>(cs.memory_hits))},
                {"sharedDiskHits", KsValue::integer(static_cast<int64_t>(cs.shared_disk_hits))},
                {"misses", KsValue::integer(static_cast<int64_t>(cs.misses))},
                {"lastFingerprint", KsValue::string(cs.last_fingerprint)},
            })},
        });
    }

    const Stage1Symbol& resolve_symbol(std::string_view query) const {
        const std::string q(query);
        if (const auto it = by_qualified_.find(q); it != by_qualified_.end()) return *it->second;
        std::string norm = q;
        std::ranges::replace(norm, '/', '.');
        if (const auto it = by_qualified_.find(norm); it != by_qualified_.end()) return *it->second;
        std::vector<const Stage1Symbol*> matches;
        for (const auto* sym : top_symbols_) {
            if (sym->name == q || sym->qualified_name.ends_with("." + norm) ||
                (!sym->owner.empty() && (sym->owner + "." + sym->name).ends_with(norm))) {
                matches.push_back(sym);
            }
        }
        if (matches.empty()) {
            for (const auto* sym : member_symbols_) {
                if (sym->name == q || sym->qualified_name.ends_with("." + norm) ||
                    (!sym->owner.empty() && (sym->owner + "." + sym->name) == norm) ||
                    (!sym->owner.empty() && (sym->owner + "." + sym->name).ends_with("." + norm))) {
                    matches.push_back(sym);
                }
            }
        }
        if (matches.size() == 1) return *matches.front();
        if (matches.empty()) throw ReplTransactionError("symbol not found: `" + q + "`");
        std::string cands;
        for (std::size_t i = 0; i < std::min<std::size_t>(5, matches.size()); ++i) {
            if (i > 0) cands += ", ";
            cands += matches[i]->qualified_name;
        }
        throw ReplTransactionError("ambiguous symbol `" + q + "`; candidates: " + cands);
    }

    const InlineTestBlock* find_test_block(std::string_view name) const {
        if (const auto it = tests_by_name_.find(name); it != tests_by_name_.end()) return &it->second;
        return nullptr;
    }

    std::string symbol_source(const Stage1Symbol& sym) const {
        const auto it = files_content_.find(sym.file);
        if (it == files_content_.end()) return {};
        const auto [s, e] = mcp_detail::declaration_bounds(it->second, sym.line, sym.end_line);
        auto slice = it->second.substr(s, e - s);
        while (!slice.empty() && (slice.back() == '\n' || slice.back() == '\r' || slice.back() == ' '))
            slice.pop_back();
        return slice;
    }

    std::set<std::string> transitive_callees(const std::string& qname, int max_hops = 6) const {
        std::set<std::string> visited;
        std::set<std::string> frontier{qname};
        for (int hop = 0; hop < max_hops && !frontier.empty(); ++hop) {
            std::set<std::string> next;
            for (const auto& cur : frontier) {
                if (const auto it = direct_calls_.find(cur); it != direct_calls_.end()) {
                    for (const auto& callee : it->second) {
                        if (callee != qname && visited.insert(callee).second) next.insert(callee);
                    }
                }
            }
            frontier = std::move(next);
        }
        return visited;
    }

    KsValue summarize_symbol_ks(const Stage1Symbol& sym) const {
        const auto& qname = sym.qualified_name;
        const Stage1Effects* eff = nullptr;
        if (const auto it = effects_by_fn_.find(qname); it != effects_by_fn_.end()) eff = &it->second;

        std::set<std::string> direct_reads;
        if (const auto it = context_reads_.find(qname); it != context_reads_.end()) direct_reads = it->second;
        std::set<std::string> trans_reads = direct_reads;
        std::set<std::string> binds;
        if (const auto it = context_binds_.find(qname); it != context_binds_.end()) binds = it->second;

        const auto callees = transitive_callees(qname);
        for (const auto& c : callees) {
            std::set<std::string> c_binds;
            if (const auto bit = context_binds_.find(c); bit != context_binds_.end()) c_binds = bit->second;
            if (const auto rit = context_reads_.find(c); rit != context_reads_.end()) {
                for (const auto& slot : rit->second) {
                    if (!binds.contains(slot) && !c_binds.contains(slot)) trans_reads.insert(slot);
                }
            }
        }

        const auto own_src = symbol_source(sym);
        bool has_orelse = own_src.find("context.get(") != std::string::npos &&
                          own_src.find("orelse") != std::string::npos;
        if (!has_orelse) {
            for (const auto& c : callees) {
                if (const auto sit = by_qualified_.find(c); sit != by_qualified_.end()) {
                    const auto cs = symbol_source(*sit->second);
                    if (cs.find("context.get(") != std::string::npos && cs.find("orelse") != std::string::npos) {
                        has_orelse = true;
                        break;
                    }
                }
            }
        }

        KsArray decl_eff;
        for (const auto& e : sym.effects) decl_eff.push_back(KsValue::string(e));
        KsArray d_reads, t_reads;
        for (const auto& s : direct_reads) d_reads.push_back(KsValue::string(s));
        for (const auto& s : trans_reads) t_reads.push_back(KsValue::string(s));

        KsObject inferred;
        inferred["maySuspend"] = KsValue::boolean(eff ? eff->may_suspend : false);
        inferred["allocates"] = KsValue::boolean(eff ? eff->may_allocate : false);
        inferred["hasSideEffects"] = KsValue::boolean(eff ? eff->has_side_effects : false);
        inferred["evacuates"] = KsValue::boolean(eff ? eff->evacuates : false);
        inferred["contextReads"] = KsValue::array(std::move(d_reads));
        inferred["transitiveContextReads"] = KsValue::array(std::move(t_reads));
        inferred["hasOrelseFallback"] = KsValue::boolean(has_orelse);

        KsObject out;
        out["name"] = KsValue::string(sym.name);
        out["qualifiedName"] = KsValue::string(qname);
        out["kind"] = KsValue::string(sym.kind);
        out["file"] = KsValue::string(sym.file);
        out["line"] = KsValue::integer(sym.line);
        out["endLine"] = KsValue::integer(sym.end_line);
        out["signature"] = KsValue::string(sym.signature);
        out["declaredEffects"] = KsValue::array(std::move(decl_eff));
        out["inferred"] = KsValue::object(std::move(inferred));
        return KsValue::object(std::move(out));
    }

    // ── In-Process SourceOverlay Differential Gate (< 2 ms warm/small, zero disk I/O) ──

    std::pair<KsValue, std::optional<Stage1Snapshot>> check_overlay_in_memory(
        const std::map<std::string, std::string, std::less<>>& rel_overlays,
        const std::vector<std::string>& touched_symbols,
        bool full_snapshot = false) const {
        const auto started = std::chrono::steady_clock::now();
        SourceOverlay abs_overlay;
        for (const auto& [rel, content] : rel_overlays) {
            abs_overlay.emplace((workspace_ / rel).generic_string(), content);
        }

        std::set<std::tuple<std::string, std::string, int, std::string>> baseline;
        for (const auto& d : snapshot_.diagnostics) {
            baseline.emplace(d.code, normalize_rel_file(d.file), d.line, d.message);
        }

        const auto entry_abs = (workspace_ / entry_rel_).generic_string();
        std::vector<Stage1Diagnostic> raw_diags;
        std::optional<Stage1Snapshot> full_snap;
        if (full_snapshot) {
            if (auto shared_snap = analyze_with_stage1_shared(entry_abs, &abs_overlay, false)) {
                full_snap = *shared_snap;
                raw_diags = full_snap->diagnostics;
            }
        } else {
            auto chk = check_with_stage1(entry_abs, &abs_overlay, false, false);
            if (chk) raw_diags = std::move(chk->diagnostics);
        }

        KsArray new_diags;
        bool has_any_error = false;
        for (const auto& d : raw_diags) {
            if (d.severity == "error") has_any_error = true;
            auto norm_f = normalize_rel_file(d.file);
            if (norm_f.empty()) norm_f = d.file;
            if (baseline.contains({d.code, norm_f, d.line, d.message})) continue;
            KsObject item;
            item["code"] = KsValue::string(d.code);
            item["severity"] = KsValue::string(d.severity);
            item["file"] = KsValue::string(norm_f);
            item["line"] = KsValue::integer(d.line);
            item["col"] = KsValue::integer(d.col);
            item["message"] = KsValue::string(d.message);
            std::string exp_t, act_t;
            mcp_detail::parse_expected_actual(d.message, exp_t, act_t);
            if (!exp_t.empty()) item["expectedType"] = KsValue::string(exp_t);
            if (!act_t.empty()) item["actualType"] = KsValue::string(act_t);
            if (!d.hint.empty()) item["hint"] = KsValue::string(d.hint);
            new_diags.push_back(KsValue::object(std::move(item)));
        }

        const double wall_ms = std::chrono::duration<double, std::milli>(
            std::chrono::steady_clock::now() - started).count();

        KsArray t_files, t_syms;
        for (const auto& [rel, _] : rel_overlays) t_files.push_back(KsValue::string(rel));
        for (const auto& s : touched_symbols) t_syms.push_back(KsValue::string(s));

        KsObject report;
        report["ok"] = KsValue::boolean(new_diags.empty() && (!has_any_error || !baseline.empty()));
        report["snapshotId"] = KsValue::string(snapshot_id_);
        report["touchedFiles"] = KsValue::array(std::move(t_files));
        report["touchedSymbols"] = KsValue::array(std::move(t_syms));
        report["newDiagnostics"] = KsValue::array(std::move(new_diags));
        report["preExistingCount"] = KsValue::integer(static_cast<int64_t>(baseline.size()));
        report["checkWallMs"] = KsValue::number(std::round(wall_ms * 100.0) / 100.0);
        return {KsValue::object(std::move(report)), std::move(full_snap)};
    }

    // ── Facade 1: k.info(...) ──

    std::string describe_contract(const std::vector<std::string>& targets) const {
        if (targets.empty()) return std::string(kTier0Overview);
        const std::string dts(kKeelReplDts);
        auto find_decl = [&](const std::string& name) -> std::string {
            const std::string iface_pat = "export interface " + name + " {";
            if (const auto pos = dts.find(iface_pat); pos != std::string::npos) {
                const auto end = dts.find("\n}", pos);
                if (end != std::string::npos) return dts.substr(pos, end - pos + 2);
            }
            const std::string type_pat = "export type " + name + " =";
            if (const auto pos = dts.find(type_pat); pos != std::string::npos) {
                const auto end = dts.find(';', pos);
                if (end != std::string::npos) return dts.substr(pos, end - pos + 1);
            }
            return {};
        };

        std::vector<std::string> sections;
        std::set<std::string> seen;
        for (const auto& target : targets) {
            if (auto decl = find_decl(target); !decl.empty() && seen.insert(target).second) {
                sections.push_back(std::move(decl));
                continue;
            }
            const std::string fac_pat = "readonly " + target + ": {";
            if (const auto pos = dts.find(fac_pat); pos != std::string::npos) {
                const auto end = dts.find("};", pos);
                if (end != std::string::npos) {
                    const auto block = dts.substr(pos, end - pos + 2);
                    sections.push_back(block);
                    std::regex cap_re("\\b([A-Z][A-Za-z0-9_]+)\\b");
                    for (std::sregex_iterator it(block.begin(), block.end(), cap_re), end_it; it != end_it; ++it) {
                        const auto ref_t = (*it)[1].str();
                        if (seen.insert(ref_t).second) {
                            if (auto sub = find_decl(ref_t); !sub.empty()) sections.push_back(std::move(sub));
                        }
                    }
                    continue;
                }
            }
            sections.push_back("// Unknown info target `" + target + "`; call k.info() for Tier 0 index.");
        }
        std::string joined;
        for (std::size_t i = 0; i < sections.size(); ++i) {
            if (i > 0) joined += "\n\n";
            joined += sections[i];
        }
        return joined;
    }

    // ── Facade 2: k.sym.{outline, slice, search, pkgGraph, doc} ──

    KsValue sym_outline(std::string_view scope, bool pub_only) const {
        KsArray out;
        for (const auto* sym : top_symbols_) {
            if (pub_only && !sym->is_pub && sym->kind != "impl") continue;
            if (!scope.empty() && sym->file.find(scope) == std::string::npos &&
                !sym->qualified_name.starts_with(scope)) {
                continue;
            }
            out.push_back(summarize_symbol_ks(*sym));
        }
        return KsValue::array(std::move(out));
    }

    KsValue sym_slice(std::string_view query, int hops) const {
        const auto& target = resolve_symbol(query);
        const auto& file_text = files_content_.at(target.file);
        const auto [start, end] = mcp_detail::declaration_bounds(file_text, target.line, target.end_line);

        KsArray ref_types;
        std::set<std::string> seen_types;
        for (const auto& ref : user_refs_) {
            if (ref.file != target.file) continue;
            if (ref.offset < static_cast<int64_t>(start) || ref.offset > static_cast<int64_t>(end)) continue;
            if (ref.target_kind == "struct" || ref.target_kind == "enum" || ref.target_kind == "trait") {
                for (const auto* cand : top_symbols_) {
                    if (cand->name == ref.target_name &&
                        (cand->kind == "struct" || cand->kind == "enum" || cand->kind == "trait")) {
                        if (cand->qualified_name != target.qualified_name &&
                            seen_types.insert(cand->qualified_name).second) {
                            ref_types.push_back(KsValue::object({
                                {"qualifiedName", KsValue::string(cand->qualified_name)},
                                {"file", KsValue::string(cand->file)},
                                {"definition", KsValue::string(symbol_source(*cand))},
                            }));
                        }
                    }
                }
            }
        }

        std::set<std::string> callees_set;
        if (hops <= 1) {
            if (const auto it = direct_calls_.find(target.qualified_name); it != direct_calls_.end())
                callees_set = it->second;
        } else {
            callees_set = transitive_callees(target.qualified_name, hops);
        }
        KsArray direct_callees;
        for (const auto& c : callees_set) {
            if (const auto it = by_qualified_.find(c); it != by_qualified_.end())
                direct_callees.push_back(summarize_symbol_ks(*it->second));
        }

        KsArray inline_tests;
        if (const auto it = tests_by_file_.find(target.file); it != tests_by_file_.end()) {
            for (const auto& tb : it->second) {
                if (tb.source.find(target.name) != std::string::npos) {
                    inline_tests.push_back(KsValue::object({
                        {"name", KsValue::string(tb.name)},
                        {"file", KsValue::string(tb.file)},
                        {"line", KsValue::integer(tb.start_line)},
                        {"source", KsValue::string(tb.source)},
                    }));
                }
            }
        }

        return KsValue::object({
            {"target", summarize_symbol_ks(target)},
            {"body", KsValue::string(symbol_source(target))},
            {"referencedTypes", KsValue::array(std::move(ref_types))},
            {"directCallees", KsValue::array(std::move(direct_callees))},
            {"inlineTests", KsValue::array(std::move(inline_tests))},
        });
    }

    KsValue sym_search(std::string_view query, const KsObject& filter) const {
        const auto kind_f = filter.contains("kind") ? filter.at("kind").as_string() : "";
        const auto ret_f = filter.contains("returnType") ? filter.at("returnType").as_string() : "";
        const auto param_f = filter.contains("paramType") ? filter.at("paramType").as_string() : "";
        const auto eff_f = filter.contains("effect") ? filter.at("effect").as_string() : "";
        const auto ann_f = filter.contains("annotation") ? filter.at("annotation").as_string() : "";
        const bool pub_only = filter.contains("pubOnly") && filter.at("pubOnly").truthy();
        const auto pkg_f = filter.contains("package") ? filter.at("package").as_string() : "";

        KsArray out;
        for (const auto* sym : top_symbols_) {
            if (pub_only && !sym->is_pub) continue;
            if (!kind_f.empty() && sym->kind != kind_f) continue;
            if (!pkg_f.empty() && !sym->qualified_name.starts_with(pkg_f)) continue;
            if (!query.empty() && sym->qualified_name.find(query) == std::string::npos &&
                sym->signature.find(query) == std::string::npos) {
                continue;
            }
            if (!ret_f.empty()) {
                const auto arrow = sym->signature.find("->");
                if (arrow == std::string::npos || sym->signature.substr(arrow + 2).find(ret_f) == std::string::npos)
                    continue;
            }
            if (!param_f.empty()) {
                const auto lp = sym->signature.find('(');
                const auto rp = sym->signature.find(')');
                if (lp == std::string::npos || rp == std::string::npos ||
                    sym->signature.substr(lp, rp - lp).find(param_f) == std::string::npos) {
                    continue;
                }
            }
            if (!eff_f.empty()) {
                bool has_e = std::ranges::find(sym->effects, eff_f) != sym->effects.end();
                if (!has_e) continue;
            }
            if (!ann_f.empty()) {
                const auto src = symbol_source(*sym);
                if (src.find(ann_f) == std::string::npos) continue;
            }
            out.push_back(summarize_symbol_ks(*sym));
        }
        return KsValue::array(std::move(out));
    }

    KsValue sym_pkg_graph(std::string_view pkg_filter) const {
        std::map<std::string, std::set<std::string>, std::less<>> imported_by;
        for (const auto& f : snapshot_.files) {
            const auto rel = normalize_rel_file(f.path);
            if (rel.empty()) continue;
            for (const auto& imp : f.import_names) {
                imported_by[imp].insert(f.package);
            }
        }
        KsArray out;
        for (const auto& f : snapshot_.files) {
            const auto rel = normalize_rel_file(f.path);
            if (rel.empty()) continue;
            if (!pkg_filter.empty() && f.package.find(pkg_filter) == std::string::npos &&
                rel.find(pkg_filter) == std::string::npos) {
                continue;
            }
            KsArray imps, rev_imps;
            for (const auto& i : f.import_names) imps.push_back(KsValue::string(i));
            const auto stem = fs::path(rel).stem().generic_string();
            if (const auto it = imported_by.find(stem); it != imported_by.end()) {
                for (const auto& caller_pkg : it->second) rev_imps.push_back(KsValue::string(caller_pkg));
            }
            int64_t sym_count = 0;
            std::string sig_concat;
            for (const auto* s : top_symbols_) {
                if (s->file == rel) {
                    ++sym_count;
                    if (s->is_pub) sig_concat += s->signature + ";";
                }
            }
            out.push_back(KsValue::object({
                {"package", KsValue::string(f.package)},
                {"file", KsValue::string(rel)},
                {"imports", KsValue::array(std::move(imps))},
                {"importedBy", KsValue::array(std::move(rev_imps))},
                {"symbolCount", KsValue::integer(sym_count)},
                {"surfaceDigest", KsValue::string(mcp_detail::fnv1a_hex(sig_concat))},
            }));
        }
        return KsValue::array(std::move(out));
    }

    KsValue sym_doc(std::string_view query) const {
        const auto& sym = resolve_symbol(query);
        std::string mod_doc;
        for (const auto& f : snapshot_.files) {
            if (normalize_rel_file(f.path) == sym.file) {
                mod_doc = f.module_doc;
                break;
            }
        }
        KsArray tests;
        if (const auto it = tests_by_file_.find(sym.file); it != tests_by_file_.end()) {
            for (const auto& tb : it->second) {
                if (tb.source.find(sym.name) != std::string::npos) {
                    tests.push_back(KsValue::object({
                        {"name", KsValue::string(tb.name)},
                        {"line", KsValue::integer(tb.start_line)},
                        {"source", KsValue::string(tb.source)},
                    }));
                }
            }
        }
        return KsValue::object({
            {"qualifiedName", KsValue::string(sym.qualified_name)},
            {"signature", KsValue::string(sym.signature)},
            {"moduleDoc", KsValue::string(mod_doc)},
            {"symbolDoc", KsValue::string(sym.doc)},
            {"deprecated", KsValue::string(sym.deprecated)},
            {"inlineTests", KsValue::array(std::move(tests))},
        });
    }

    // ── Facade 3: k.hir.{refs, impls, callGraph, contextChain, errorFlow, islandFlow, fieldImpact, purityAudit} ──

    KsValue hir_refs(std::string_view target_q, const std::set<std::string>& allowed_access) const {
        const Stage1Symbol* sym_ptr = nullptr;
        std::string variant_filter;
        try {
            sym_ptr = &resolve_symbol(target_q);
        } catch (const ReplTransactionError&) {
            const auto dot = target_q.rfind('.');
            if (dot != std::string_view::npos) {
                const auto& parent = resolve_symbol(target_q.substr(0, dot));
                if (parent.kind == "enum") {
                    sym_ptr = &parent;
                    variant_filter = std::string(target_q.substr(dot + 1));
                } else {
                    throw;
                }
            } else {
                throw;
            }
        }
        const auto& sym = *sym_ptr;
        std::set<int64_t> owned_field_offsets;
        if (sym.kind == "struct") {
            for (const auto* m : member_symbols_) {
                if (m->file == sym.file && m->owner == sym.name && m->kind == "field" && m->offset >= 0) {
                    owned_field_offsets.insert(m->offset);
                }
            }
        }
        const std::string target_label = variant_filter.empty()
            ? sym.qualified_name
            : (sym.qualified_name + "." + variant_filter);

        std::set<std::tuple<std::string, int, std::string>> seen;
        KsArray results;
        for (const auto& ref : user_refs_) {
            bool matches = false;
            if (!variant_filter.empty()) {
                matches = (ref.target_kind == "variant" && ref.type == sym.name && ref.target_name == variant_filter);
            } else if (sym.kind == "field") {
                matches = (ref.target_file == sym.file && ref.target_name == sym.name &&
                           (sym.offset <= 0 || ref.target_offset <= 0 || ref.target_offset == sym.offset));
            } else if (sym.kind == "struct") {
                matches = (ref.target_file == sym.file && ref.target_name == sym.name) ||
                          (ref.target_file == sym.file && ref.target_kind == "field" &&
                           owned_field_offsets.contains(ref.target_offset) && ref.access_kind == "mutate");
            } else {
                matches = (ref.target_file == sym.file && ref.target_name == sym.name) ||
                          (sym.kind == "enum" && ref.type == sym.name) ||
                          (sym.kind == "fn" && ref.name == sym.name && ref.target_kind == "fn");
            }
            if (!matches) continue;
            const std::string access = ref.access_kind.empty() ? "read" : ref.access_kind;
            if (!allowed_access.empty() && !allowed_access.contains(access)) continue;
            if (!seen.emplace(ref.file, ref.line, access).second) continue;

            std::string snippet;
            if (const auto fit = files_content_.find(ref.file); fit != files_content_.end()) {
                const auto lines = mcp_detail::split_lines(fit->second);
                if (ref.line >= 1 && static_cast<std::size_t>(ref.line) <= lines.size())
                    snippet = mcp_detail::trim_str(lines[static_cast<std::size_t>(ref.line - 1)]);
            }
            const std::string enc = !ref.enclosing_symbol.empty() ? normalize_enclosing(ref) : enclosing_by_line(ref.file, ref.line);
            results.push_back(KsValue::object({
                {"target", KsValue::string(target_label)},
                {"access", KsValue::string(access)},
                {"file", KsValue::string(ref.file)},
                {"line", KsValue::integer(ref.line)},
                {"col", KsValue::integer(ref.col)},
                {"enclosingSymbol", KsValue::string(enc)},
                {"snippet", KsValue::string(snippet)},
            }));
        }
        return KsValue::array(std::move(results));
    }

    KsValue hir_impls(std::string_view trait_or_type) const {
        std::string short_n(trait_or_type);
        if (const auto dot = short_n.rfind('.'); dot != std::string::npos) short_n = short_n.substr(dot + 1);
        KsArray bindings;
        for (const auto* sym : top_symbols_) {
            if (sym->kind != "impl") continue;
            const auto for_pos = sym->name.find(" for ");
            if (for_pos == std::string::npos) continue;
            const auto trait_part = mcp_detail::trim_str(sym->name.substr(0, for_pos));
            const auto type_part = mcp_detail::trim_str(sym->name.substr(for_pos + 5));
            if (short_n != trait_part && short_n != type_part &&
                sym->qualified_name.find(trait_or_type) == std::string::npos) {
                continue;
            }
            KsArray methods;
            for (const auto* m : top_symbols_) {
                if (m->file == sym->file && m->owner == sym->name && m->kind == "fn") {
                    bool susp = false;
                    if (const auto eit = effects_by_fn_.find(m->qualified_name); eit != effects_by_fn_.end())
                        susp = eit->second.may_suspend;
                    methods.push_back(KsValue::object({
                        {"name", KsValue::string(m->name)},
                        {"qualifiedName", KsValue::string(m->qualified_name)},
                        {"signature", KsValue::string(m->signature)},
                        {"line", KsValue::integer(m->line)},
                        {"maySuspend", KsValue::boolean(susp)},
                    }));
                }
            }
            bindings.push_back(KsValue::object({
                {"traitName", KsValue::string(trait_part)},
                {"forType", KsValue::string(type_part)},
                {"qualifiedImpl", KsValue::string(sym->qualified_name)},
                {"file", KsValue::string(sym->file)},
                {"line", KsValue::integer(sym->line)},
                {"endLine", KsValue::integer(sym->end_line)},
                {"methods", KsValue::array(std::move(methods))},
            }));
        }
        return KsValue::array(std::move(bindings));
    }

    KsValue hir_call_graph(std::string_view query, std::string_view dir, int depth) const {
        const auto& root = resolve_symbol(query);
        const std::string direction = dir.empty() ? "callees" : std::string(dir);
        std::set<std::string> reachable;
        KsArray edges_out;
        std::set<std::tuple<std::string, std::string, int>> seen_edges;

        auto walk = [&](const auto& adj, bool forward) {
            std::set<std::string> frontier{root.qualified_name};
            for (int d = 0; d < depth && !frontier.empty(); ++d) {
                std::set<std::string> next;
                for (const auto& cur : frontier) {
                    if (const auto it = adj.find(cur); it != adj.end()) {
                        for (const auto& peer : it->second) {
                            reachable.insert(peer);
                            next.insert(peer);
                            const auto& caller = forward ? cur : peer;
                            const auto& callee = forward ? peer : cur;
                            if (seen_edges.emplace(caller, callee, d + 1).second) {
                                edges_out.push_back(KsValue::object({
                                    {"caller", KsValue::string(caller)},
                                    {"callee", KsValue::string(callee)},
                                    {"kind", KsValue::string("direct")},
                                    {"line", KsValue::integer(call_line(caller, callee))},
                                }));
                            }
                        }
                    }
                }
                frontier = std::move(next);
            }
        };

        if (direction == "callees" || direction == "both") walk(direct_calls_, true);
        if (direction == "callers" || direction == "both") walk(reverse_calls_, false);

        KsArray reach_arr;
        for (const auto& r : reachable) reach_arr.push_back(KsValue::string(r));
        return KsValue::object({
            {"root", KsValue::string(root.qualified_name)},
            {"direction", KsValue::string(direction)},
            {"depth", KsValue::integer(depth)},
            {"edges", KsValue::array(std::move(edges_out))},
            {"reachable", KsValue::array(std::move(reach_arr))},
        });
    }

    KsValue hir_context_chain(std::string_view query) const {
        const auto& sym = resolve_symbol(query);
        const auto& qname = sym.qualified_name;
        KsArray d_reads, d_binds, chains;
        if (const auto it = context_reads_.find(qname); it != context_reads_.end())
            for (const auto& s : it->second) d_reads.push_back(KsValue::string(s));
        if (const auto it = context_binds_.find(qname); it != context_binds_.end())
            for (const auto& s : it->second) d_binds.push_back(KsValue::string(s));

        // BFS from qname to find shortest call chain to every context-reading function.
        std::vector<std::vector<std::string>> queue{{qname}};
        std::set<std::string> visited{qname};
        for (std::size_t qi = 0; qi < queue.size(); ++qi) {
            const auto path = queue[qi];
            const auto& tail = path.back();
            if (const auto rit = context_reads_.find(tail); rit != context_reads_.end()) {
                for (const auto& slot : rit->second) {
                    bool bound = false;
                    for (std::size_t pi = 0; pi + 1 < path.size(); ++pi) {
                        if (const auto bit = context_binds_.find(path[pi]);
                            bit != context_binds_.end() && bit->second.contains(slot)) {
                            bound = true;
                            break;
                        }
                    }
                    bool orelse = false;
                    if (const auto sit = by_qualified_.find(tail); sit != by_qualified_.end()) {
                        const auto src = symbol_source(*sit->second);
                        orelse = src.find("context.get(") != std::string::npos && src.find("orelse") != std::string::npos;
                    }
                    KsArray chain_arr;
                    for (const auto& node : path) chain_arr.push_back(KsValue::string(node));
                    chains.push_back(KsValue::object({
                        {"slot", KsValue::string(slot)},
                        {"chain", KsValue::array(std::move(chain_arr))},
                        {"hasOrelseFallback", KsValue::boolean(orelse)},
                        {"boundAlongPath", KsValue::boolean(bound)},
                    }));
                }
            }
            if (path.size() <= 6) {
                if (const auto cit = direct_calls_.find(tail); cit != direct_calls_.end()) {
                    for (const auto& nxt : cit->second) {
                        if (visited.insert(nxt).second) {
                            auto next_path = path;
                            next_path.push_back(nxt);
                            queue.push_back(std::move(next_path));
                        }
                    }
                }
            }
        }

        return KsValue::object({
            {"symbol", KsValue::string(qname)},
            {"directReads", KsValue::array(std::move(d_reads))},
            {"directBinds", KsValue::array(std::move(d_binds))},
            {"transitiveChains", KsValue::array(std::move(chains))},
        });
    }

    KsValue hir_error_flow(std::string_view query) const {
        const auto& sym = resolve_symbol(query);
        std::string ret_type;
        if (const auto arrow = sym.signature.find("->"); arrow != std::string::npos)
            ret_type = mcp_detail::trim_str(sym.signature.substr(arrow + 2));

        KsArray try_sites, catch_sites, orelse_sites, err_origins;
        const auto& file_text = files_content_.at(sym.file);
        const auto lines = mcp_detail::split_lines(file_text);
        const int end_l = std::min<int>(sym.end_line, static_cast<int>(lines.size()));
        for (int ln = std::max(1, sym.line); ln <= end_l; ++ln) {
            const auto text = mcp_detail::trim_str(lines[static_cast<std::size_t>(ln - 1)]);
            if (text.starts_with("//")) continue;
            auto site = [&]() {
                return KsValue::object({{"line", KsValue::integer(ln)}, {"snippet", KsValue::string(text)}});
            };
            if (text.find("try ") != std::string::npos || text.starts_with("try(")) try_sites.push_back(site());
            if (text.find(" catch ") != std::string::npos || text.starts_with("catch ")) catch_sites.push_back(site());
            if (text.find(" orelse ") != std::string::npos) orelse_sites.push_back(site());
            if (text.find("Err(") != std::string::npos) err_origins.push_back(site());
        }
        return KsValue::object({
            {"symbol", KsValue::string(sym.qualified_name)},
            {"returnType", KsValue::string(ret_type)},
            {"returnsResult", KsValue::boolean(ret_type.starts_with("Result["))},
            {"trySites", KsValue::array(std::move(try_sites))},
            {"catchSites", KsValue::array(std::move(catch_sites))},
            {"orelseSites", KsValue::array(std::move(orelse_sites))},
            {"errOrigins", KsValue::array(std::move(err_origins))},
        });
    }

    KsValue hir_island_flow(std::string_view query) const {
        const auto& sym = resolve_symbol(query);
        const auto& qname = sym.qualified_name;
        bool evac = false;
        KsArray allocs;
        if (const auto it = effects_by_fn_.find(qname); it != effects_by_fn_.end()) {
            evac = it->second.evacuates;
            for (const auto& a : it->second.allocations) {
                allocs.push_back(KsValue::object({
                    {"line", KsValue::integer(a.line)},
                    {"kind", KsValue::string(a.kind)},
                    {"inLoop", KsValue::boolean(a.in_loop)},
                    {"managed", KsValue::boolean(a.managed)},
                }));
            }
        }
        KsArray nodes, edges;
        for (const auto& n : active_mgr_graph().nodes) {
            if (n.function == qname || n.function.ends_with("." + sym.name)) {
                nodes.push_back(KsValue::object({
                    {"id", KsValue::string(n.id)},
                    {"kind", KsValue::string(n.kind)},
                    {"name", KsValue::string(n.name)},
                }));
            }
        }
        for (const auto& e : active_mgr_graph().edges) {
            if (e.function == qname || e.function.ends_with("." + sym.name)) {
                edges.push_back(KsValue::object({
                    {"from", KsValue::string(e.from)},
                    {"to", KsValue::string(e.to)},
                    {"kind", KsValue::string(e.kind)},
                    {"field", KsValue::string(e.field)},
                }));
            }
        }
        return KsValue::object({
            {"symbol", KsValue::string(qname)},
            {"evacuates", KsValue::boolean(evac)},
            {"allocations", KsValue::array(std::move(allocs))},
            {"managerNodes", KsValue::array(std::move(nodes))},
            {"managerEdges", KsValue::array(std::move(edges))},
            {"evacuateSites", KsValue::array({})},
        });
    }

    KsValue hir_field_impact(std::string_view type_q, std::string_view member) const {
        const auto& sym = resolve_symbol(type_q);
        KsArray direct_sites;
        std::set<std::string> frontier;
        std::set<std::string> impacted_tests;

        int64_t member_offset = -1;
        if (!member.empty()) {
            if (const auto mit = by_qualified_.find(sym.qualified_name + "." + std::string(member));
                mit != by_qualified_.end()) {
                member_offset = mit->second->offset;
            }
        }
        for (const auto& ref : user_refs_) {
            bool match_member = false;
            if (member.empty()) {
                match_member = (ref.target_file == sym.file && ref.target_name == sym.name);
            } else if (sym.kind == "enum") {
                match_member = (ref.target_kind == "variant" && ref.type == sym.name && ref.target_name == member);
            } else {
                match_member = (ref.target_file == sym.file && ref.name == member && ref.target_kind == "field" &&
                                (member_offset <= 0 || ref.target_offset <= 0 || ref.target_offset == member_offset));
            }
            if (!match_member) continue;
            const std::string enc = !ref.enclosing_symbol.empty() ? normalize_enclosing(ref)
                                                                  : enclosing_by_line(ref.file, ref.line);
            std::string snippet;
            if (const auto fit = files_content_.find(ref.file); fit != files_content_.end()) {
                const auto lines = mcp_detail::split_lines(fit->second);
                if (ref.line >= 1 && static_cast<std::size_t>(ref.line) <= lines.size())
                    snippet = mcp_detail::trim_str(lines[static_cast<std::size_t>(ref.line - 1)]);
            }
            direct_sites.push_back(KsValue::object({
                {"target", KsValue::string(member.empty() ? sym.qualified_name : sym.qualified_name + "." + std::string(member))},
                {"access", KsValue::string(ref.access_kind.empty() ? "read" : ref.access_kind)},
                {"file", KsValue::string(ref.file)},
                {"line", KsValue::integer(ref.line)},
                {"col", KsValue::integer(ref.col)},
                {"enclosingSymbol", KsValue::string(enc)},
                {"snippet", KsValue::string(snippet)},
            }));
            if (enc.starts_with("test:")) impacted_tests.insert(enc);
            else if (by_qualified_.contains(enc)) frontier.insert(enc);
        }

        std::set<std::string> impacted_fns = frontier;
        std::vector<std::string> work(frontier.begin(), frontier.end());
        for (std::size_t i = 0; i < work.size(); ++i) {
            if (const auto it = reverse_calls_.find(work[i]); it != reverse_calls_.end()) {
                for (const auto& caller : it->second) {
                    if (impacted_fns.insert(caller).second) work.push_back(caller);
                }
            }
        }
        for (const auto& fn : impacted_fns) {
            const auto short_fn = fn.substr(fn.rfind('.') + 1);
            for (const auto& [file, blocks] : tests_by_file_) {
                for (const auto& tb : blocks) {
                    if (tb.source.find(short_fn) != std::string::npos)
                        impacted_tests.insert(file + ":" + tb.name);
                }
            }
        }

        KsArray fn_arr, test_arr;
        for (const auto& f : impacted_fns) fn_arr.push_back(KsValue::string(f));
        for (const auto& t : impacted_tests) test_arr.push_back(KsValue::string(t));
        return KsValue::object({
            {"targetType", KsValue::string(sym.qualified_name)},
            {"member", KsValue::string(std::string(member))},
            {"directSites", KsValue::array(std::move(direct_sites))},
            {"impactedFunctions", KsValue::array(std::move(fn_arr))},
            {"impactedTests", KsValue::array(std::move(test_arr))},
        });
    }

    KsValue hir_purity_audit(std::string_view query) const {
        const auto& sym = resolve_symbol(query);
        const auto& qname = sym.qualified_name;
        KsArray blockers;
        bool can_pure = true;
        bool can_no_alloc = true;
        bool can_no_suspend = true;

        std::vector<std::string> scope_fns{qname};
        for (const auto& c : transitive_callees(qname)) scope_fns.push_back(c);

        for (const auto& fn : scope_fns) {
            if (const auto it = effects_by_fn_.find(fn); it != effects_by_fn_.end()) {
                if (it->second.has_side_effects) {
                    can_pure = false;
                    blockers.push_back(KsValue::object({
                        {"reason", KsValue::string("side_effect")},
                        {"sourceSymbol", KsValue::string(fn)},
                        {"detail", KsValue::string("performs I/O, FFI, or external mutation")},
                    }));
                }
                if (it->second.may_allocate) {
                    can_no_alloc = false;
                    blockers.push_back(KsValue::object({
                        {"reason", KsValue::string("allocation")},
                        {"sourceSymbol", KsValue::string(fn)},
                        {"detail", KsValue::string("allocates heap/arena memory")},
                    }));
                }
                if (it->second.may_suspend) {
                    can_no_suspend = false;
                    can_pure = false;
                    blockers.push_back(KsValue::object({
                        {"reason", KsValue::string("suspension")},
                        {"sourceSymbol", KsValue::string(fn)},
                        {"detail", KsValue::string("may suspend fiber/coroutine")},
                    }));
                }
            }
            if (const auto cit = context_reads_.find(fn); cit != context_reads_.end() && !cit->second.empty()) {
                can_pure = false;
                blockers.push_back(KsValue::object({
                    {"reason", KsValue::string("context_read")},
                    {"sourceSymbol", KsValue::string(fn)},
                    {"detail", KsValue::string("reads ambient context slot `" + *cit->second.begin() + "`")},
                }));
            }
        }

        return KsValue::object({
            {"symbol", KsValue::string(qname)},
            {"canBePure", KsValue::boolean(can_pure)},
            {"canBeNoAlloc", KsValue::boolean(can_no_alloc)},
            {"canBeNoSuspend", KsValue::boolean(can_no_suspend)},
            {"blockers", KsValue::array(std::move(blockers))},
        });
    }

    // ── Facade 4: k.diag.{workspace, hole, suggestFix, explain} ──

    KsValue diag_workspace(std::string_view severity) const {
        KsArray out;
        for (const auto& d : snapshot_.diagnostics) {
            if (!severity.empty() && d.severity != severity) continue;
            std::string exp_t, act_t;
            mcp_detail::parse_expected_actual(d.message, exp_t, act_t);
            KsObject item{
                {"code", KsValue::string(d.code)},
                {"severity", KsValue::string(d.severity)},
                {"file", KsValue::string(normalize_rel_file(d.file))},
                {"line", KsValue::integer(d.line)},
                {"col", KsValue::integer(d.col)},
                {"message", KsValue::string(d.message)},
            };
            if (!exp_t.empty()) item["expectedType"] = KsValue::string(exp_t);
            if (!act_t.empty()) item["actualType"] = KsValue::string(act_t);
            out.push_back(KsValue::object(std::move(item)));
        }
        for (const auto& l : snapshot_.lints) {
            if (!severity.empty() && l.severity != severity) continue;
            const auto rel = normalize_rel_file(l.file);
            if (rel.empty()) continue;
            out.push_back(KsValue::object({
                {"code", KsValue::string(l.code)},
                {"severity", KsValue::string(l.severity)},
                {"file", KsValue::string(rel)},
                {"line", KsValue::integer(l.line)},
                {"col", KsValue::integer(l.col)},
                {"message", KsValue::string(l.message)},
                {"hint", KsValue::string(l.fix_title)},
            }));
        }
        return KsValue::array(std::move(out));
    }

    KsValue build_hole_report(const Stage1Symbol& sym, const Stage1TypedHole& h) const {
        KsArray locals;
        for (const auto& b : h.in_scope) {
            locals.push_back(KsValue::object({
                {"name", KsValue::string(b.expr)},
                {"expr", KsValue::string(b.expr)},
                {"type", KsValue::string(b.type)},
                {"isMut", KsValue::boolean(b.is_mut)},
                {"compatible", KsValue::boolean(b.compatible)},
            }));
        }
        KsArray req_eff;
        bool need_pure = false;
        bool need_no_alloc = false;
        bool need_no_suspend = false;
        for (const auto& eff : h.required_effects) {
            req_eff.push_back(KsValue::string(eff));
            if (eff == "pure") need_pure = true;
            if (eff == "no_alloc") need_no_alloc = true;
            if (eff == "no_suspend") need_no_suspend = true;
        }

        KsArray candidates;
        if (!h.expected_type.empty()) {
            auto bare_exp = h.expected_type.substr(0, h.expected_type.find('['));
            const auto last_dot = bare_exp.rfind('.');
            if (last_dot != std::string::npos) bare_exp = bare_exp.substr(last_dot + 1);
            for (const auto* cand : top_symbols_) {
                if (cand->kind == "struct" || cand->kind == "enum") {
                    if (cand->name == bare_exp) {
                        candidates.push_back(KsValue::object({
                            {"qualifiedName", KsValue::string(cand->qualified_name)},
                            {"kind", KsValue::string(cand->kind)},
                            {"signature", KsValue::string(cand->signature)},
                        }));
                    }
                } else if (cand->kind == "fn") {
                    if (need_pure && std::ranges::find(cand->effects, "pure") == cand->effects.end()) {
                        if (const auto eit = effects_by_fn_.find(cand->qualified_name);
                            eit != effects_by_fn_.end() &&
                            (eit->second.has_side_effects || eit->second.may_allocate || eit->second.may_suspend)) {
                            continue;
                        }
                    }
                    if (need_no_alloc) {
                        if (const auto eit = effects_by_fn_.find(cand->qualified_name);
                            eit != effects_by_fn_.end() && eit->second.may_allocate) {
                            continue;
                        }
                    }
                    if (need_no_suspend) {
                        if (const auto eit = effects_by_fn_.find(cand->qualified_name);
                            eit != effects_by_fn_.end() && eit->second.may_suspend) {
                            continue;
                        }
                    }
                    const auto arrow = cand->signature.find("->");
                    if (arrow != std::string::npos &&
                        cand->signature.substr(arrow + 2).find(bare_exp) != std::string::npos) {
                        candidates.push_back(KsValue::object({
                            {"qualifiedName", KsValue::string(cand->qualified_name)},
                            {"kind", KsValue::string("fn")},
                            {"signature", KsValue::string(cand->signature)},
                        }));
                    }
                }
            }
        }

        return KsValue::object({
            {"symbol", KsValue::string(sym.qualified_name)},
            {"holeName", KsValue::string(h.name)},
            {"line", KsValue::integer(h.line)},
            {"col", KsValue::integer(h.col)},
            {"expectedType", KsValue::string(h.expected_type)},
            {"requiredEffects", KsValue::array(std::move(req_eff))},
            {"localsInScope", KsValue::array(std::move(locals))},
            {"matchingCandidates", KsValue::array(std::move(candidates))},
        });
    }

    KsValue diag_hole(const std::map<std::string, std::string, std::less<>>* tx_overlays,
                      std::string_view symbol_q,
                      std::string_view hole_marker) const {
        const std::map<std::string, std::string, std::less<>> overlays =
            tx_overlays ? *tx_overlays : std::map<std::string, std::string, std::less<>>{};

        // Run single-pass native Stage-1 `Expr::Hole` analysis first so newly inserted symbols in `tx` resolve too!
        auto [_, snap_opt] = check_overlay_in_memory(overlays, {std::string(symbol_q)}, true);
        const Stage1Snapshot& active_snap = snap_opt ? *snap_opt : snapshot_;

        Stage1Symbol resolved_sym;
        bool found_sym = false;
        const std::string q(symbol_q);
        std::string norm_q = q;
        std::ranges::replace(norm_q, '/', '.');
        for (const auto& s : active_snap.symbols) {
            if (s.kind == "local" || s.kind == "param") continue;
            if (s.qualified_name == norm_q || s.name == q || s.qualified_name.ends_with("." + norm_q)) {
                resolved_sym = s;
                const auto rel_f = normalize_rel_file(s.file);
                if (!rel_f.empty()) resolved_sym.file = rel_f;
                found_sym = true;
                if (s.qualified_name == norm_q) break;
            }
        }
        if (!found_sym) {
            resolved_sym = resolve_symbol(symbol_q);
        }
        const auto& sym = resolved_sym;

        std::vector<const Stage1TypedHole*> symbol_holes;
        for (const auto& h : active_snap.typed_holes) {
            const auto rel = normalize_rel_file(h.file);
            if (h.enclosing_symbol == sym.qualified_name ||
                h.enclosing_symbol.ends_with("." + sym.name) ||
                (rel == sym.file && h.line >= sym.line && (sym.end_line == 0 || h.line <= sym.end_line + 10))) {
                symbol_holes.push_back(&h);
            }
        }
        if (symbol_holes.empty()) {
            const std::string want = hole_marker.empty() ? "?hole" : std::string(hole_marker);
            throw ReplTransactionError("typed hole `" + want + "` not found in `" + sym.qualified_name + "`");
        }

        const Stage1TypedHole* chosen = nullptr;
        if (hole_marker.empty() || hole_marker == "*") {
            chosen = symbol_holes.front();
        } else {
            for (const auto* h : symbol_holes) {
                if (h->name == hole_marker) {
                    chosen = h;
                    break;
                }
            }
            if (!chosen) {
                throw ReplTransactionError(
                    "typed hole `" + std::string(hole_marker) + "` not found in `" + sym.qualified_name + "`");
            }
        }

        KsArray all_holes_ks;
        for (const auto* h : symbol_holes) {
            all_holes_ks.push_back(build_hole_report(sym, *h));
        }
        auto primary = build_hole_report(sym, *chosen).as_object();
        primary["allHoles"] = KsValue::array(std::move(all_holes_ks));
        return KsValue::object(std::move(primary));
    }

    KsValue diag_suggest_fix(std::string_view code_or_rule, std::string_view file_filter, int line_filter) const {
        KsArray out;
        for (const auto& l : snapshot_.lints) {
            const auto rel = normalize_rel_file(l.file);
            if (rel.empty()) continue;
            if (!code_or_rule.empty() && l.code != code_or_rule && l.rule != code_or_rule) continue;
            if (!file_filter.empty() && rel.find(file_filter) == std::string::npos) continue;
            if (line_filter > 0 && l.line != line_filter) continue;
            if (!l.fix_title.empty()) {
                out.push_back(KsValue::object({
                    {"code", KsValue::string(l.code)},
                    {"title", KsValue::string(l.fix_title)},
                    {"file", KsValue::string(rel)},
                    {"startOffset", KsValue::integer(l.fix_start)},
                    {"endOffset", KsValue::integer(l.fix_end)},
                    {"replacement", KsValue::string(l.fix_replacement)},
                }));
            }
        }
        // Also suggest edit-distance symbol matches on E0201 undefined identifier diagnostics.
        for (const auto& d : snapshot_.diagnostics) {
            if (!code_or_rule.empty() && d.code != code_or_rule) continue;
            const auto rel = normalize_rel_file(d.file);
            if (!file_filter.empty() && rel.find(file_filter) == std::string::npos) continue;
            if (line_filter > 0 && d.line != line_filter) continue;
            const auto q1 = d.message.find('`');
            const auto q2 = q1 == std::string::npos ? std::string::npos : d.message.find('`', q1 + 1);
            if (q1 != std::string::npos && q2 != std::string::npos) {
                const auto missing_id = d.message.substr(q1 + 1, q2 - q1 - 1);
                for (const auto* s : top_symbols_) {
                    if (mcp_detail::edit_distance(missing_id, s->name) <= 3) {
                        out.push_back(KsValue::object({
                            {"code", KsValue::string(d.code)},
                            {"title", KsValue::string("Replace with `" + s->qualified_name + "`")},
                            {"file", KsValue::string(rel)},
                            {"startOffset", KsValue::integer(d.offset)},
                            {"endOffset", KsValue::integer(d.offset + d.length)},
                            {"replacement", KsValue::string(s->name)},
                        }));
                    }
                }
            }
        }
        return KsValue::array(std::move(out));
    }

    // ── Facade 7: k.verify.{testAffected, updateSnapshots, allocProfile, simDeterminism} ──

    KsValue verify_test_affected(const std::vector<std::string>& symbols) const {
        std::vector<std::string> all_test_files;
        for (const auto& [rel, blocks] : tests_by_file_) {
            if (!blocks.empty()) all_test_files.push_back(rel);
        }

        std::vector<std::string> selected_files;
        if (symbols.empty()) {
            selected_files = all_test_files;
        } else {
            std::set<std::string> impacted_qnames;
            std::set<std::string> impacted_short;
            std::set<std::string> impacted_files;
            std::vector<std::string> frontier;

            for (const auto& raw : symbols) {
                if (files_content_.contains(raw)) {
                    impacted_files.insert(raw);
                    continue;
                }
                if (const auto* tb = find_test_block(raw)) {
                    impacted_files.insert(tb->file);
                    continue;
                }
                try {
                    const auto& sym = resolve_symbol(raw);
                    frontier.push_back(sym.qualified_name);
                    impacted_short.insert(sym.name);
                    impacted_files.insert(sym.file);
                } catch (const ReplTransactionError&) {
                    const auto dot = raw.rfind('.');
                    impacted_short.insert(dot == std::string::npos ? raw : raw.substr(dot + 1));
                }
            }
            for (std::size_t i = 0; i < frontier.size(); ++i) {
                const auto cur = frontier[i];
                if (!impacted_qnames.insert(cur).second) continue;
                if (const auto sit = by_qualified_.find(cur); sit != by_qualified_.end()) {
                    impacted_short.insert(sit->second->name);
                    impacted_files.insert(sit->second->file);
                }
                if (const auto rit = reverse_calls_.find(cur); rit != reverse_calls_.end()) {
                    for (const auto& caller : rit->second) {
                        if (!impacted_qnames.contains(caller)) frontier.push_back(caller);
                    }
                }
            }
            for (const auto& ref : user_refs_) {
                if (impacted_short.contains(ref.target_name) || impacted_short.contains(ref.name) ||
                    impacted_short.contains(ref.type)) {
                    impacted_files.insert(ref.file);
                }
            }
            for (const auto& f : all_test_files) {
                if (impacted_files.contains(f)) selected_files.push_back(f);
            }
        }

        KsArray sel_files_ks, sel_tests_ks;
        std::vector<std::string> abs_files;
        for (const auto& rel : selected_files) {
            sel_files_ks.push_back(KsValue::string(rel));
            abs_files.push_back((workspace_ / rel).generic_string());
            for (const auto& tb : tests_by_file_.at(rel)) {
                sel_tests_ks.push_back(KsValue::string(rel + ":" + tb.name));
            }
        }
        const int64_t skipped = static_cast<int64_t>(all_test_files.size() - selected_files.size());
        if (abs_files.empty()) {
            return KsValue::object({
                {"ok", KsValue::boolean(true)},
                {"selectedFiles", KsValue::array(std::move(sel_files_ks))},
                {"selectedTests", KsValue::array(std::move(sel_tests_ks))},
                {"skippedFiles", KsValue::integer(skipped)},
                {"passedCount", KsValue::integer(0)},
                {"wallMs", KsValue::number(0.0)},
                {"output", KsValue::string("")},
            });
        }

        const auto started = std::chrono::steady_clock::now();
        std::string json_out;
        const int rc = test_runner_.run(abs_files, {}, json_out);
        const double wall_ms = std::chrono::duration<double, std::milli>(
            std::chrono::steady_clock::now() - started).count();

        bool ok = (rc == 0);
        std::string out_text;
        int64_t pass_count = 0;
        try {
            const auto lines = mcp_detail::split_lines(json_out);
            for (auto it = lines.rbegin(); it != lines.rend(); ++it) {
                if (!it->empty() && it->front() == '{') {
                    const auto parsed = sema::JsonReader(*it).read();
                    out_text = parsed.at("data").at("output").text();
                    ok = parsed.at("status").text() == "ok" &&
                         parsed.at("data").at("exit_code").number<int>().value_or(1) == 0;
                    break;
                }
            }
        } catch (...) {
            out_text = json_out;
        }
        std::size_t pos = 0;
        while ((pos = out_text.find("[PASS]", pos)) != std::string::npos) {
            ++pass_count;
            pos += 6;
        }

        return KsValue::object({
            {"ok", KsValue::boolean(ok)},
            {"selectedFiles", KsValue::array(std::move(sel_files_ks))},
            {"selectedTests", KsValue::array(std::move(sel_tests_ks))},
            {"skippedFiles", KsValue::integer(skipped)},
            {"passedCount", KsValue::integer(pass_count)},
            {"wallMs", KsValue::number(std::round(wall_ms * 100.0) / 100.0)},
            {"output", KsValue::string(mcp_detail::trim_str(out_text))},
        });
    }

    struct SnapshotCallSite {
        std::size_t pos;
        std::size_t len;
        std::string prefix;
        std::string expr;
        std::string suffix;
    };

    static std::vector<SnapshotCallSite> scan_snapshot_call_sites(std::string_view src) {
        std::vector<SnapshotCallSite> sites;
        const auto is_id_char = [](char ch) {
            return std::isalnum(static_cast<unsigned char>(ch)) || ch == '_';
        };
        std::size_t i = 0;
        while (i < src.size()) {
            // Skip line comments and string literals outside calls.
            if (i + 1 < src.size() && src[i] == '/' && src[i + 1] == '/') {
                while (i < src.size() && src[i] != '\n') ++i;
                continue;
            }
            if (src[i] == '"') {
                ++i;
                while (i < src.size() && src[i] != '"') {
                    if (src[i] == '\\' && i + 1 < src.size()) ++i;
                    ++i;
                }
                if (i < src.size()) ++i;
                continue;
            }
            bool is_inspect = false;
            bool is_assert_eq = false;
            std::size_t kw_len = 0;
            if ((i == 0 || !is_id_char(src[i - 1])) && src.substr(i).starts_with("inspect") &&
                (i + 7 >= src.size() || !is_id_char(src[i + 7]))) {
                is_inspect = true;
                kw_len = 7;
            } else if ((i == 0 || !is_id_char(src[i - 1])) && src.substr(i).starts_with("assert_eq") &&
                       (i + 9 >= src.size() || !is_id_char(src[i + 9]))) {
                is_assert_eq = true;
                kw_len = 9;
            }
            if (!is_inspect && !is_assert_eq) {
                ++i;
                continue;
            }
            std::size_t p = i + kw_len;
            while (p < src.size() && (src[p] == ' ' || src[p] == '\t')) ++p;
            if (p >= src.size() || src[p] != '(') {
                i += kw_len;
                continue;
            }
            const std::size_t lparen = p;
            ++p;
            // Scan first argument expression with balanced (), [], {}, and string literals.
            const std::size_t arg1_start = p;
            int depth = 0;
            std::size_t comma_pos = std::string_view::npos;
            while (p < src.size()) {
                const char c = src[p];
                if (c == '"') {
                    ++p;
                    while (p < src.size() && src[p] != '"') {
                        if (src[p] == '\\' && p + 1 < src.size()) ++p;
                        ++p;
                    }
                    if (p < src.size()) ++p;
                    continue;
                }
                if (c == '(' || c == '[' || c == '{') ++depth;
                else if (c == ')' || c == ']' || c == '}') {
                    if (depth == 0) break;
                    --depth;
                } else if (c == ',' && depth == 0) {
                    comma_pos = p;
                    break;
                }
                ++p;
            }
            if (comma_pos == std::string_view::npos) {
                i = lparen + 1;
                continue;
            }
            const std::string expr_str = mcp_detail::trim_str(src.substr(arg1_start, comma_pos - arg1_start));
            std::size_t q_search = comma_pos + 1;
            while (q_search < src.size() && (src[q_search] == ' ' || src[q_search] == '\t' || src[q_search] == '\n' || src[q_search] == '\r')) ++q_search;
            // Optional `content:` label on `inspect(val, content: "...")`
            if (is_inspect && src.substr(q_search).starts_with("content")) {
                std::size_t after_lbl = q_search + 7;
                while (after_lbl < src.size() && (src[after_lbl] == ' ' || src[after_lbl] == '\t')) ++after_lbl;
                if (after_lbl < src.size() && src[after_lbl] == ':') {
                    q_search = after_lbl + 1;
                    while (q_search < src.size() && (src[q_search] == ' ' || src[q_search] == '\t' || src[q_search] == '\n' || src[q_search] == '\r')) ++q_search;
                }
            }
            if (q_search >= src.size() || src[q_search] != '"') {
                i = comma_pos + 1;
                continue;
            }
            const std::size_t str_open = q_search;
            std::size_t str_close = str_open + 1;
            while (str_close < src.size() && src[str_close] != '"') {
                if (src[str_close] == '\\' && str_close + 1 < src.size()) ++str_close;
                ++str_close;
            }
            if (str_close >= src.size()) break;
            std::size_t rparen = str_close + 1;
            while (rparen < src.size() && (src[rparen] == ' ' || src[rparen] == '\t' || src[rparen] == '\n' || src[rparen] == '\r')) ++rparen;
            if (rparen < src.size() && src[rparen] == ',') {
                ++rparen;
                while (rparen < src.size() && (src[rparen] == ' ' || src[rparen] == '\t' || src[rparen] == '\n' || src[rparen] == '\r')) ++rparen;
            }
            if (rparen >= src.size() || src[rparen] != ')') {
                i = str_close + 1;
                continue;
            }
            std::size_t site_end = rparen + 1;
            if (is_assert_eq) {
                std::size_t cmt = site_end;
                while (cmt < src.size() && (src[cmt] == ' ' || src[cmt] == '\t')) ++cmt;
                if (cmt + 2 > src.size() || src.substr(cmt, 2) != "//") {
                    i = site_end;
                    continue;
                }
                std::size_t eol = cmt;
                while (eol < src.size() && src[eol] != '\n' && src[eol] != '\r') ++eol;
                if (src.substr(cmt, eol - cmt).find("@snapshot") == std::string_view::npos) {
                    i = eol;
                    continue;
                }
                site_end = eol;
            }
            sites.push_back({
                i,
                site_end - i,
                std::string(src.substr(i, str_open - i)),
                expr_str,
                std::string(src.substr(str_close + 1, site_end - (str_close + 1))),
            });
            i = site_end;
        }
        return sites;
    }

    KsValue verify_update_snapshots(const std::vector<std::string>& symbols) {
        std::vector<std::string> target_files;
        if (symbols.empty()) {
            for (const auto& [rel, blocks] : tests_by_file_)
                if (!blocks.empty()) target_files.push_back(rel);
        } else {
            for (const auto& s : symbols) {
                const auto norm = normalize_rel_file(s);
                if (!norm.empty()) target_files.push_back(norm);
                else {
                    try { target_files.push_back(resolve_symbol(s).file); } catch (...) {}
                }
            }
        }
        std::ranges::sort(target_files);
        target_files.erase(std::unique(target_files.begin(), target_files.end()), target_files.end());

        int64_t updated_count = 0;
        KsArray updated_files_ks;
        std::string combined_diff;

        for (const auto& rel : target_files) {
            if (!files_content_.contains(rel)) continue;
            const std::string orig = files_content_.at(rel);
            std::string modified = orig;
            const auto sites = scan_snapshot_call_sites(orig);
            if (sites.empty()) continue;

            // Emit temporary `__keel_inspect_fmt` probes so ANY `Debug` ADT, Result/Option/Tuple, scalar, or String is captured identically!
            std::string probe_src = orig;
            for (std::size_t idx = sites.size(); idx > 0; --idx) {
                const auto& site = sites[idx - 1];
                const std::string marker = "__KEEL_SNAP_" + std::to_string(idx - 1) + "__:";
                const std::string probe_stmt = "println(\"" + marker + "\" ++ __keel_inspect_fmt(" + site.expr + "))";
                probe_src.replace(site.pos, site.len, probe_stmt);
            }
            const auto abs_file = workspace_ / rel;
            {
                std::ofstream out(abs_file, std::ios::binary);
                out << probe_src;
            }
            std::string json_out;
            (void)test_runner_.run({abs_file.generic_string()}, {}, json_out);
            // Restore original immediately before applying clean replacements.
            {
                std::ofstream out(abs_file, std::ios::binary);
                out << orig;
            }

            std::string captured_stdout;
            try {
                const auto lines = mcp_detail::split_lines(json_out);
                for (auto it = lines.rbegin(); it != lines.rend(); ++it) {
                    if (!it->empty() && it->front() == '{') {
                        captured_stdout = sema::JsonReader(*it).read().at("data").at("output").text();
                        break;
                    }
                }
            } catch (...) {}

            std::map<std::size_t, std::string> actual_by_idx;
            for (const auto& ln : mcp_detail::split_lines(captured_stdout)) {
                if (ln.starts_with("__KEEL_SNAP_")) {
                    const auto colon = ln.find("__:");
                    if (colon != std::string::npos) {
                        const auto idx = static_cast<std::size_t>(std::stoul(ln.substr(12, colon - 12)));
                        actual_by_idx[idx] = ln.substr(colon + 3);
                    }
                }
            }

            for (std::size_t idx = sites.size(); idx > 0; --idx) {
                const auto it = actual_by_idx.find(idx - 1);
                if (it == actual_by_idx.end()) continue;
                const auto& site = sites[idx - 1];
                const std::string replacement = site.prefix + json_string(it->second) + site.suffix;
                if (modified.substr(site.pos, site.len) != replacement) {
                    modified.replace(site.pos, site.len, replacement);
                    ++updated_count;
                }
            }
            if (modified != orig) {
                const auto tmp = abs_file.string() + ".snap_tmp";
                {
                    std::ofstream out(tmp, std::ios::binary);
                    out << modified;
                }
                fs::rename(tmp, abs_file);
                combined_diff += mcp_detail::simple_unified_diff(rel, orig, modified);
                updated_files_ks.push_back(KsValue::string(rel));
            }
        }
        if (updated_count > 0) reload_index();
        const auto post_test = verify_test_affected(target_files);
        return KsValue::object({
            {"updatedCount", KsValue::integer(updated_count)},
            {"updatedFiles", KsValue::array(std::move(updated_files_ks))},
            {"diff", KsValue::string(combined_diff)},
            {"testsOk", KsValue::boolean(post_test.prop("ok").truthy())},
        });
    }

    std::string resolve_test_target_abs(std::string_view test_or_file) const {
        if (const auto* tb = find_test_block(test_or_file)) {
            return (workspace_ / tb->file).generic_string();
        }
        const auto rel = normalize_rel_file(test_or_file);
        if (!rel.empty()) return (workspace_ / rel).generic_string();
        try {
            return (workspace_ / resolve_symbol(test_or_file).file).generic_string();
        } catch (...) {
            return (workspace_ / std::string(test_or_file)).generic_string();
        }
    }

    KsValue verify_alloc_profile(std::string_view test_file, std::string_view category) const {
        const auto abs_f = resolve_test_target_abs(test_file);
        const std::string cat = category.empty() ? "all" : std::string(category);
        std::string json_out;
        const int rc = test_runner_.run({abs_f}, {"--track-alloc=" + cat}, json_out);
        int64_t ev_count = 0;
        std::string out_txt;
        try {
            const auto lines = mcp_detail::split_lines(json_out);
            for (auto it = lines.rbegin(); it != lines.rend(); ++it) {
                if (!it->empty() && it->front() == '{') {
                    const auto parsed = sema::JsonReader(*it).read();
                    ev_count = static_cast<int64_t>(parsed.at("data").at("evidence").items().size());
                    out_txt = parsed.at("data").at("output").text();
                    break;
                }
            }
        } catch (...) {}
        return KsValue::object({
            {"ok", KsValue::boolean(rc == 0)},
            {"exitCode", KsValue::integer(rc)},
            {"evidenceCount", KsValue::integer(ev_count)},
            {"output", KsValue::string(mcp_detail::trim_str(out_txt))},
        });
    }

    KsValue verify_sim_determinism(std::string_view test_file, const std::vector<int64_t>& seeds) const {
        const auto abs_f = resolve_test_target_abs(test_file);
        const std::vector<int64_t> run_seeds = seeds.empty() ? std::vector<int64_t>{1, 2, 3} : seeds;
        KsArray seeds_ks, digests_ks;
        std::set<std::string> unique_digests;
        bool all_ok = true;
        for (const int64_t seed : run_seeds) {
            std::string json_out;
            const int rc = test_runner_.run({abs_f}, {"--sim", "--seed=" + std::to_string(seed)}, json_out);
            if (rc != 0) all_ok = false;
            std::string out_txt;
            try {
                const auto lines = mcp_detail::split_lines(json_out);
                for (auto it = lines.rbegin(); it != lines.rend(); ++it) {
                    if (!it->empty() && it->front() == '{') {
                        out_txt = sema::JsonReader(*it).read().at("data").at("output").text();
                        break;
                    }
                }
            } catch (...) {}
            const auto dig = mcp_detail::fnv1a_hex(out_txt);
            unique_digests.insert(dig);
            seeds_ks.push_back(KsValue::integer(seed));
            digests_ks.push_back(KsValue::string(dig));
        }
        return KsValue::object({
            {"deterministic", KsValue::boolean(all_ok && unique_digests.size() <= 1)},
            {"seedsChecked", KsValue::array(std::move(seeds_ks))},
            {"digests", KsValue::array(std::move(digests_ks))},
        });
    }

    const std::vector<Stage1Reference>& user_refs() const { return user_refs_; }
    const std::vector<const Stage1Symbol*>& top_symbols() const { return top_symbols_; }

private:
    fs::path workspace_;
    std::string entry_rel_;
    BatchTestRunnerFn test_runner_;
    std::string snapshot_id_;
    std::map<std::string, std::string, std::less<>> files_content_;
    std::map<std::string, std::vector<InlineTestBlock>, std::less<>> tests_by_file_;
    std::map<std::string, InlineTestBlock, std::less<>> tests_by_name_;
    Stage1Snapshot snapshot_;

    std::vector<Stage1Symbol> normalized_symbols_;
    std::vector<const Stage1Symbol*> top_symbols_;
    std::vector<const Stage1Symbol*> member_symbols_;
    std::map<std::string, const Stage1Symbol*, std::less<>> by_qualified_;
    std::vector<Stage1Reference> user_refs_;
    std::map<std::string, Stage1Effects, std::less<>> effects_by_fn_;
    std::map<std::string, std::set<std::string>, std::less<>> direct_calls_;
    std::map<std::string, std::set<std::string>, std::less<>> reverse_calls_;
    std::map<std::pair<std::string, std::string>, int> call_lines_;
    std::map<std::string, std::set<std::string>, std::less<>> context_reads_;
    std::map<std::string, std::set<std::string>, std::less<>> context_binds_;

    // Error-tolerant retained body facts across temporary broken workspace states.
    std::map<std::string, Stage1Effects, std::less<>> last_good_effects_;
    std::map<std::string, std::set<std::string>, std::less<>> last_good_calls_;
    std::map<std::string, std::set<std::string>, std::less<>> last_good_rev_calls_;
    std::map<std::string, std::set<std::string>, std::less<>> last_good_ctx_reads_;
    std::map<std::string, std::set<std::string>, std::less<>> last_good_ctx_binds_;

    const Stage1ManagerGraph& active_mgr_graph() const {
        return snapshot_.has_body_facts ? snapshot_.mgr_graph : snapshot_.partial_mgr_graph;
    }

    int call_line(const std::string& caller, const std::string& callee) const {
        if (const auto it = call_lines_.find({caller, callee}); it != call_lines_.end()) return it->second;
        return 0;
    }

    std::string normalize_enclosing(const Stage1Reference& ref) const {
        if (ref.enclosing_symbol.starts_with("test:")) return ref.enclosing_symbol;
        if (by_qualified_.contains(ref.enclosing_symbol)) return ref.enclosing_symbol;
        const auto norm = normalize_rel_file(ref.enclosing_symbol);
        return norm.empty() ? ref.enclosing_symbol : norm;
    }

    std::string enclosing_by_line(const std::string& rel_file, int line) const {
        const Stage1Symbol* best = nullptr;
        for (const auto* s : top_symbols_) {
            if (s->file == rel_file && s->line <= line && line <= s->end_line) {
                if (!best || s->line >= best->line) best = s;
            }
        }
        if (best) return best->qualified_name;
        if (const auto it = tests_by_file_.find(rel_file); it != tests_by_file_.end()) {
            for (const auto& tb : it->second) {
                if (tb.start_line <= line && line <= tb.end_line) return "test:\"" + tb.name + "\"";
            }
        }
        return rel_file;
    }

    void rebuild_lookup_tables() {
        normalized_symbols_.clear();
        top_symbols_.clear();
        member_symbols_.clear();
        by_qualified_.clear();
        user_refs_.clear();
        effects_by_fn_.clear();
        direct_calls_.clear();
        reverse_calls_.clear();
        call_lines_.clear();
        context_reads_.clear();
        context_binds_.clear();

        for (const auto& s : snapshot_.symbols) {
            const auto norm = normalize_rel_file(s.file);
            if (norm.empty()) continue;
            auto copy = s;
            copy.file = norm;
            normalized_symbols_.push_back(std::move(copy));
        }
        for (const auto& s : normalized_symbols_) {
            if (s.kind == "fn" || s.kind == "struct" || s.kind == "enum" ||
                s.kind == "trait" || s.kind == "impl" || s.kind == "const" || s.kind == "type") {
                top_symbols_.push_back(&s);
                by_qualified_[s.qualified_name] = &s;
            } else if (s.kind == "field" || s.kind == "variant") {
                member_symbols_.push_back(&s);
                by_qualified_.try_emplace(s.qualified_name, &s);
            }
        }

        const auto& active_calls = snapshot_.has_body_facts ? snapshot_.call_graph : snapshot_.partial_call_graph;
        const auto& active_ctx = snapshot_.has_body_facts ? snapshot_.context_uses : snapshot_.partial_context_uses;
        const auto& active_eff = snapshot_.has_body_facts ? snapshot_.inferred_effects : snapshot_.partial_inferred_effects;

        for (const auto& e : active_eff) effects_by_fn_[e.function] = e;
        for (const auto& c : active_calls) {
            if (c.caller.empty() || c.callee.empty() || c.caller.starts_with("$") || c.caller.ends_with(".$mut"))
                continue;
            direct_calls_[c.caller].insert(c.callee);
            reverse_calls_[c.callee].insert(c.caller);
            call_lines_[{c.caller, c.callee}] = c.line;
        }
        for (const auto& u : active_ctx) {
            if (u.function.empty() || u.function.ends_with(".$mut")) continue;
            if (u.operation == "read") context_reads_[u.function].insert(u.slot);
            else if (u.operation == "bind") context_binds_[u.function].insert(u.slot);
        }

        if (snapshot_.has_body_facts) {
            last_good_effects_ = effects_by_fn_;
            last_good_calls_ = direct_calls_;
            last_good_rev_calls_ = reverse_calls_;
            last_good_ctx_reads_ = context_reads_;
            last_good_ctx_binds_ = context_binds_;
        } else {
            // Backfill any unpopulated functions from last-known-good HIR cache.
            for (const auto& [k, v] : last_good_effects_) effects_by_fn_.try_emplace(k, v);
            for (const auto& [k, v] : last_good_calls_) direct_calls_.try_emplace(k, v);
            for (const auto& [k, v] : last_good_rev_calls_) reverse_calls_.try_emplace(k, v);
            for (const auto& [k, v] : last_good_ctx_reads_) context_reads_.try_emplace(k, v);
            for (const auto& [k, v] : last_good_ctx_binds_) context_binds_.try_emplace(k, v);
        }

        for (const auto& r : snapshot_.references) {
            const auto norm = normalize_rel_file(r.file);
            if (norm.empty()) continue;
            auto copy = r;
            copy.file = norm;
            const auto tnorm = normalize_rel_file(r.target_file);
            if (!tnorm.empty()) copy.target_file = tnorm;
            user_refs_.push_back(std::move(copy));
        }
    }
};

// ── Host Object Wrappers for `OverlayTx` & the 7 `k.*` Facades ──────────────

class OverlayTxHost final : public KsHostObject, public std::enable_shared_from_this<OverlayTxHost> {
public:
    OverlayTxHost(McpWorkspaceEngine& engine, std::string label)
        : engine_(engine),
          label_(label.empty() ? "tx-" + engine.snapshot_id().substr(0, 8) : std::move(label)),
          base_snapshot_(engine.snapshot_id()) {}

    std::string type_name() const override { return "OverlayTx"; }

    std::string describe_json() const override {
        return "{\"tx\":" + json_string(label_) + ",\"diffBytes\":" + std::to_string(diff_str().size()) + "}";
    }

    const std::map<std::string, std::string, std::less<>>& overlays() const { return overlays_; }

    std::string current_file(const std::string& rel) const {
        if (const auto it = overlays_.find(rel); it != overlays_.end()) return it->second;
        return engine_.files_content().at(rel);
    }

    void stage_raw_file(const std::string& rel, std::string content, const std::string& sym_hint = {}) {
        ensure_open();
        overlays_[rel] = std::move(content);
        if (!sym_hint.empty()) record_symbol(sym_hint);
        last_check_.reset();
    }

    void patch_impl(std::string_view sym_or_test, std::string_view old_s, std::string_view new_s) {
        ensure_open();
        std::string rel_file;
        std::string cur;
        std::size_t start = 0;
        std::size_t end = 0;
        std::string label;
        try {
            const auto& sym = engine_.resolve_symbol(sym_or_test);
            rel_file = sym.file;
            cur = current_file(rel_file);
            std::tie(start, end) = locate_symbol_in_buffer(sym, cur);
            label = sym.qualified_name;
        } catch (const ReplTransactionError&) {
            const auto* tb = engine_.find_test_block(sym_or_test);
            if (!tb) throw;
            rel_file = tb->file;
            cur = current_file(rel_file);
            bool found = false;
            for (const auto& b : mcp_detail::scan_inline_tests(rel_file, cur)) {
                if (b.name == tb->name) {
                    start = b.start_offset;
                    end = b.end_offset;
                    found = true;
                    break;
                }
            }
            if (!found) throw ReplTransactionError("inline test not found in overlay: `" + tb->name + "`");
            label = "test:\"" + tb->name + "\"";
        }

        const std::string region = cur.substr(start, end - start);
        std::size_t count = 0;
        std::size_t match_pos = 0;
        for (std::size_t p = 0; !old_s.empty() && (p = region.find(old_s, p)) != std::string::npos; p += old_s.size()) {
            match_pos = p;
            ++count;
        }
        if (count == 0) throw ReplTransactionError("patch snippet not found inside `" + label + "`");
        if (count > 1) throw ReplTransactionError("patch snippet matched multiple times inside `" + label + "`");

        std::string updated = region;
        updated.replace(match_pos, old_s.size(), new_s);
        const std::string formatted = engine_.format_code(rel_file, updated);
        std::string tail = cur.substr(end);
        while (!tail.empty() && tail.front() == '\n') tail.erase(tail.begin());
        overlays_[rel_file] = cur.substr(0, start) + formatted + "\n" + (tail.empty() ? "" : "\n" + tail);
        record_symbol(label);
        last_check_.reset();
    }

    void replace_impl(std::string_view sym_q, std::string_view full_code) {
        ensure_open();
        const auto& sym = engine_.resolve_symbol(sym_q);
        const auto cur = current_file(sym.file);
        const auto [start, end] = locate_symbol_in_buffer(sym, cur);
        const auto formatted = engine_.format_code(sym.file, mcp_detail::trim_str(full_code));
        std::string tail = cur.substr(end);
        while (!tail.empty() && tail.front() == '\n') tail.erase(tail.begin());
        overlays_[sym.file] = cur.substr(0, start) + formatted + "\n" + (tail.empty() ? "" : "\n" + tail);
        record_symbol(sym.qualified_name);
        last_check_.reset();
    }

    void insert_after_impl(std::string_view anchor_q, std::string_view new_decl) {
        ensure_open();
        const auto& sym = engine_.resolve_symbol(anchor_q);
        const auto cur = current_file(sym.file);
        const auto [_, end] = locate_symbol_in_buffer(sym, cur);
        const auto formatted = engine_.format_code(sym.file, mcp_detail::trim_str(new_decl));
        std::string tail = cur.substr(end);
        while (!tail.empty() && tail.front() == '\n') tail.erase(tail.begin());
        overlays_[sym.file] = cur.substr(0, end) + "\n\n" + formatted + "\n" + (tail.empty() ? "" : "\n" + tail);
        record_symbol(sym.qualified_name);
        last_check_.reset();
    }

    void delete_symbol_impl(std::string_view sym_q) {
        ensure_open();
        const auto& sym = engine_.resolve_symbol(sym_q);
        const auto cur = current_file(sym.file);
        const auto [start, end] = locate_symbol_in_buffer(sym, cur);
        std::string tail = cur.substr(end);
        while (!tail.empty() && tail.front() == '\n') tail.erase(tail.begin());
        overlays_[sym.file] = cur.substr(0, start) + tail;
        record_symbol(sym.qualified_name);
        last_check_.reset();
    }

    void manage_imports_impl(std::string_view file_q, const std::vector<std::string>& add,
                             const std::vector<std::string>& remove) {
        ensure_open();
        auto rel = engine_.normalize_rel_file(file_q);
        if (rel.empty()) rel = std::string(file_q);
        if (!engine_.files_content().contains(rel) && !overlays_.contains(rel)) {
            throw ReplTransactionError("file not found for manageImports: `" + rel + "`");
        }
        const auto cur = current_file(rel);
        auto lines = mcp_detail::split_lines(cur);
        std::set<std::string> rem_set(remove.begin(), remove.end());
        std::set<std::string> existing;
        std::size_t insert_line = 0;

        std::vector<std::string> kept;
        for (std::size_t i = 0; i < lines.size(); ++i) {
            const auto t = mcp_detail::trim_str(lines[i]);
            if (t.starts_with("package ")) {
                kept.push_back(lines[i]);
                insert_line = kept.size();
                continue;
            }
            if (t.starts_with("import ")) {
                const auto imp_pkg = mcp_detail::trim_str(t.substr(7));
                if (rem_set.contains(imp_pkg)) continue;
                existing.insert(imp_pkg);
                kept.push_back(lines[i]);
                insert_line = kept.size();
                continue;
            }
            kept.push_back(lines[i]);
        }

        std::vector<std::string> to_insert;
        for (const auto& a : add) {
            if (!a.empty() && !existing.contains(a) && !rem_set.contains(a)) {
                existing.insert(a);
                to_insert.push_back("import " + a);
            }
        }
        if (!to_insert.empty()) {
            kept.insert(kept.begin() + static_cast<std::ptrdiff_t>(insert_line), to_insert.begin(), to_insert.end());
        }
        std::string rebuilt;
        for (const auto& ln : kept) rebuilt += ln + "\n";
        overlays_[rel] = engine_.format_code(rel, rebuilt) + "\n";
        record_symbol(rel);
        last_check_.reset();
    }

    KsValue check_impl() {
        ensure_open();
        auto [rep, _] = engine_.check_overlay_in_memory(overlays_, touched_symbols_, false);
        last_check_ = rep;
        return rep;
    }

    KsValue commit_impl(bool run_affected_tests) {
        ensure_open();
        KsValue report = last_check_ ? *last_check_ : check_impl();
        if (!report.prop("ok").truthy()) {
            return KsValue::object({
                {"committed", KsValue::boolean(false)},
                {"snapshotId", KsValue::string(engine_.snapshot_id())},
                {"writtenFiles", KsValue::array({})},
                {"check", report},
            });
        }
        KsArray written;
        std::vector<std::string> written_vec;
        for (const auto& [rel, content] : overlays_) {
            const auto target = engine_.workspace() / rel;
            fs::create_directories(target.parent_path());
            const auto tmp = target.string() + ".tx_tmp";
            {
                std::ofstream out(tmp, std::ios::binary);
                out << content;
            }
            fs::rename(tmp, target);
            written.push_back(KsValue::string(rel));
            written_vec.push_back(rel);
        }
        closed_ = true;
        engine_.reload_index();
        KsObject res{
            {"committed", KsValue::boolean(true)},
            {"snapshotId", KsValue::string(engine_.snapshot_id())},
            {"writtenFiles", KsValue::array(std::move(written))},
            {"check", report},
        };
        if (run_affected_tests) {
            auto seeds = touched_symbols_;
            seeds.insert(seeds.end(), written_vec.begin(), written_vec.end());
            res["tests"] = engine_.verify_test_affected(seeds);
        }
        return KsValue::object(std::move(res));
    }

    std::string diff_str() const {
        std::string out;
        for (const auto& [rel, after] : overlays_) {
            const std::string before = engine_.files_content().contains(rel) ? engine_.files_content().at(rel) : "";
            out += mcp_detail::simple_unified_diff(rel, before, after);
        }
        return out;
    }

    KsValue get_property(std::string_view prop) override {
        if (prop == "label") return KsValue::string(label_);
        return KsValue::undefined();
    }

    KsValue invoke_method(std::string_view method, const std::vector<KsValue>& args) override {
        if (method == "patch" && args.size() >= 3) {
            patch_impl(args[0].as_string(), args[1].as_string(), args[2].as_string());
            return KsValue::host(shared_from_this());
        }
        if (method == "replace" && args.size() >= 2) {
            replace_impl(args[0].as_string(), args[1].as_string());
            return KsValue::host(shared_from_this());
        }
        if (method == "insertAfter" && args.size() >= 2) {
            insert_after_impl(args[0].as_string(), args[1].as_string());
            return KsValue::host(shared_from_this());
        }
        if (method == "deleteSymbol" && !args.empty()) {
            delete_symbol_impl(args[0].as_string());
            return KsValue::host(shared_from_this());
        }
        if (method == "manageImports" && args.size() >= 2) {
            std::vector<std::string> add, rem;
            const auto& opts = args[1].as_object();
            if (const auto it = opts.find("add"); it != opts.end())
                for (const auto& x : it->second.as_array()) add.push_back(x.as_string());
            if (const auto it = opts.find("remove"); it != opts.end())
                for (const auto& x : it->second.as_array()) rem.push_back(x.as_string());
            manage_imports_impl(args[0].as_string(), add, rem);
            return KsValue::host(shared_from_this());
        }
        if (method == "diff") return KsValue::string(diff_str());
        if (method == "check") return check_impl();
        if (method == "commit") {
            bool run_tests = false;
            if (!args.empty()) {
                if (args[0].is_bool()) run_tests = std::get<bool>(args[0].data);
                else if (args[0].is_object()) run_tests = args[0].prop("runAffectedTests").truthy();
            }
            return commit_impl(run_tests);
        }
        if (method == "rollback") {
            overlays_.clear();
            touched_symbols_.clear();
            closed_ = true;
            return KsValue::undefined();
        }
        throw ReplSandboxError("unknown OverlayTx method `" + std::string(method) + "`");
    }

private:
    McpWorkspaceEngine& engine_;
    std::string label_;
    std::string base_snapshot_;
    std::map<std::string, std::string, std::less<>> overlays_;
    std::vector<std::string> touched_symbols_;
    std::optional<KsValue> last_check_;
    bool closed_ = false;

    void ensure_open() const {
        if (closed_) throw ReplTransactionError("transaction `" + label_ + "` is already closed");
        if (engine_.snapshot_id() != base_snapshot_)
            throw ReplTransactionError("workspace snapshot advanced; begin a fresh transaction");
    }

    void record_symbol(const std::string& qname) {
        if (std::ranges::find(touched_symbols_, qname) == touched_symbols_.end())
            touched_symbols_.push_back(qname);
    }

    std::pair<std::size_t, std::size_t> locate_symbol_in_buffer(const Stage1Symbol& sym,
                                                                 const std::string& buffer) const {
        const auto& orig = engine_.files_content().at(sym.file);
        const auto [os, oe] = mcp_detail::declaration_bounds(orig, sym.line, sym.end_line);
        const auto orig_slice = orig.substr(os, oe - os);
        if (const auto pos = buffer.find(orig_slice); pos != std::string::npos) {
            return {pos, pos + orig_slice.size()};
        }
        const std::string anchor = sym.kind + " " + sym.name;
        if (const auto pos = buffer.find(anchor); pos != std::string::npos) {
            int decl_line = 1;
            for (std::size_t i = 0; i < pos; ++i) {
                if (buffer[i] == '\n') ++decl_line;
            }
            const auto [line_start, _] = mcp_detail::declaration_bounds(buffer, decl_line, decl_line);
            const auto brace = buffer.find('{', pos);
            if (brace != std::string::npos) return {line_start, mcp_detail::find_matching_brace(buffer, brace)};
        }
        return mcp_detail::declaration_bounds(buffer, sym.line, sym.end_line);
    }
};

// ── Facade 6: Compiler-Grade Refactorings (`k.refactor.*`) ──────────────────

class RefactorFacadeHost final : public KsHostObject {
public:
    explicit RefactorFacadeHost(McpWorkspaceEngine& engine) : engine_(engine) {}
    std::string type_name() const override { return "RefactorFacade"; }

    KsValue invoke_method(std::string_view method, const std::vector<KsValue>& args) override {
        if (method == "rename" && args.size() >= 3) {
            auto& tx = expect_tx(args[0]);
            return KsValue::integer(rename_impl(tx, args[1].as_string(), args[2].as_string()));
        }
        if (method == "updateSignature" && args.size() >= 3) {
            auto& tx = expect_tx(args[0]);
            return update_signature_impl(tx, args[1].as_string(), args[2].as_object());
        }
        if (method == "addEnumVariant" && args.size() >= 3) {
            auto& tx = expect_tx(args[0]);
            return add_enum_variant_impl(tx, args[1].as_string(), args[2].as_string());
        }
        if (method == "extractFn" && args.size() >= 3) {
            auto& tx = expect_tx(args[0]);
            return extract_fn_impl(tx, args[1].as_string(), args[2].as_object());
        }
        if (method == "moveSymbol" && args.size() >= 3) {
            auto& tx = expect_tx(args[0]);
            return move_symbol_impl(tx, args[1].as_string(), args[2].as_string());
        }
        throw ReplSandboxError("unknown k.refactor method `" + std::string(method) + "`");
    }

private:
    McpWorkspaceEngine& engine_;

    static OverlayTxHost& expect_tx(const KsValue& v) {
        if (const auto* h = std::get_if<std::shared_ptr<KsHostObject>>(&v.data)) {
            if (auto* tx = dynamic_cast<OverlayTxHost*>(h->get())) return *tx;
        }
        throw ReplTransactionError("expected an active OverlayTx as first argument");
    }

    int64_t rename_impl(OverlayTxHost& tx, std::string_view target_q, const std::string& new_name) {
        if (new_name.empty() || !(std::isalpha(static_cast<unsigned char>(new_name[0])) || new_name[0] == '_'))
            throw ReplTransactionError("invalid identifier `" + new_name + "`");
        const auto& sym = engine_.resolve_symbol(target_q);
        std::map<std::string, std::set<std::pair<std::size_t, std::size_t>>, std::less<>> spans_by_file;
        spans_by_file[sym.file].emplace(static_cast<std::size_t>(sym.offset),
                                        static_cast<std::size_t>(sym.offset + sym.length));
        for (const auto& r : engine_.user_refs()) {
            if (r.target_file == sym.file && r.target_offset == sym.offset) {
                spans_by_file[r.file].emplace(static_cast<std::size_t>(r.offset),
                                              static_cast<std::size_t>(r.offset + r.length));
            }
        }
        int64_t total = 0;
        for (const auto& [rel, spans] : spans_by_file) {
            std::string buf = tx.current_file(rel);
            for (auto it = spans.rbegin(); it != spans.rend(); ++it) {
                buf.replace(it->first, it->second - it->first, new_name);
                ++total;
            }
            tx.stage_raw_file(rel, std::move(buf), sym.qualified_name);
        }
        return total;
    }

    KsValue update_signature_impl(OverlayTxHost& tx, std::string_view fn_or_trait_method, const KsObject& spec) {
        const auto add_p = spec.contains("addParam") ? spec.at("addParam").as_object() : KsObject{};
        const std::string p_name = add_p.contains("name") ? add_p.at("name").as_string() : "";
        const std::string p_type = add_p.contains("type") ? add_p.at("type").as_string() : "";
        const std::string p_def = add_p.contains("defaultArg") ? add_p.at("defaultArg").as_string() : "?hole";
        const std::string new_ret = spec.contains("newReturnType") ? spec.at("newReturnType").as_string() : "";

        const auto& sym = engine_.resolve_symbol(fn_or_trait_method);
        std::vector<const Stage1Symbol*> decls{&sym};
        if (!sym.owner.empty()) {
            for (const auto& imp : engine_.hir_impls(sym.owner).as_array()) {
                for (const auto& m : imp.prop("methods").as_array()) {
                    if (m.prop("name").as_string() == sym.name) {
                        decls.push_back(&engine_.resolve_symbol(m.prop("qualifiedName").as_string()));
                    }
                }
            }
        }

        struct TextSpanEdit {
            std::size_t start;
            std::size_t len;
            std::string replacement;
            bool is_decl;
        };
        std::map<std::string, std::vector<TextSpanEdit>, std::less<>> edits_by_file;
        std::map<std::string, std::string, std::less<>> sym_hint_by_file;

        int64_t updated_decls = 0;
        for (const auto* d : decls) {
            const std::string& cur = tx.current_file(d->file);
            const std::string needle_head = "fn " + d->name + "(";
            std::size_t search_from = 0;
            const auto offsets = mcp_detail::compute_line_offsets(cur);
            if (d->line > 0 && static_cast<std::size_t>(d->line - 1) < offsets.size())
                search_from = offsets[static_cast<std::size_t>(d->line - 1)];
            const auto fn_pos = cur.find(needle_head, search_from);
            if (fn_pos != std::string::npos) {
                bool changed = false;
                const auto rp = cur.find(')', fn_pos + needle_head.size());
                if (rp != std::string::npos && !p_name.empty() && !p_type.empty()) {
                    const auto inside = mcp_detail::trim_str(
                        cur.substr(fn_pos + needle_head.size(), rp - (fn_pos + needle_head.size())));
                    const std::string param_decl = (inside.empty() ? "" : ", ") + p_name + ": " + p_type;
                    edits_by_file[d->file].push_back({rp, 0, param_decl, true});
                    changed = true;
                }
                if (rp != std::string::npos && !new_ret.empty()) {
                    const auto line_end = cur.find('\n', rp);
                    const auto brace = cur.find('{', rp);
                    const auto header_end = std::min(line_end == std::string::npos ? cur.size() : line_end,
                                                     brace == std::string::npos ? cur.size() : brace);
                    const auto arrow = cur.find("->", rp);
                    if (arrow != std::string::npos && arrow < header_end) {
                        const bool has_brace_same_line =
                            brace != std::string::npos && brace < (line_end == std::string::npos ? cur.size() : line_end);
                        edits_by_file[d->file].push_back(
                            {arrow, header_end - arrow, "-> " + new_ret + (has_brace_same_line ? " " : ""), true});
                        changed = true;
                    }
                }
                if (changed) {
                    sym_hint_by_file[d->file] = d->qualified_name;
                    ++updated_decls;
                }
            }
        }

        int64_t updated_calls = 0;
        if (!p_name.empty()) {
            std::set<std::pair<std::string, std::size_t>> seen_close_parens;
            for (const auto& r : engine_.user_refs()) {
                if (r.name == sym.name && r.target_kind == "fn") {
                    const std::string& src = tx.current_file(r.file);
                    const auto lp = src.find('(', static_cast<std::size_t>(r.offset));
                    if (lp != std::string::npos && lp <= static_cast<std::size_t>(r.offset + r.length + 2)) {
                        int depth = 1;
                        std::size_t rp = lp + 1;
                        for (; rp < src.size() && depth > 0; ++rp) {
                            if (src[rp] == '(') ++depth;
                            else if (src[rp] == ')') --depth;
                        }
                        if (depth == 0) {
                            const auto close_idx = rp - 1;
                            if (seen_close_parens.emplace(r.file, close_idx).second) {
                                const bool empty_args = mcp_detail::trim_str(src.substr(lp + 1, close_idx - lp - 1)).empty();
                                edits_by_file[r.file].push_back({close_idx, 0, (empty_args ? "" : ", ") + p_def, false});
                                sym_hint_by_file.try_emplace(r.file, sym.qualified_name);
                                ++updated_calls;
                            }
                        }
                    }
                }
            }
        }

        for (auto& [rel, edits] : edits_by_file) {
            std::ranges::sort(edits, [](const TextSpanEdit& a, const TextSpanEdit& b) { return a.start > b.start; });
            std::string cur = tx.current_file(rel);
            for (const auto& e : edits) {
                cur.replace(e.start, e.len, e.replacement);
            }
            tx.stage_raw_file(rel, engine_.format_code(rel, cur) + "\n", sym_hint_by_file[rel]);
        }

        return KsValue::object({
            {"updatedDecls", KsValue::integer(updated_decls)},
            {"updatedCalls", KsValue::integer(updated_calls)},
        });
    }

    KsValue add_enum_variant_impl(OverlayTxHost& tx, std::string_view enum_q, std::string_view variant_decl) {
        const auto& sym = engine_.resolve_symbol(enum_q);
        const auto wildcards = engine_.hir_refs(enum_q, {"wildcard_match"});
        std::string cur = tx.current_file(sym.file);
        const auto [start, end] = mcp_detail::declaration_bounds(cur, sym.line, sym.end_line);
        const auto rbrace = cur.rfind('}', end - 1);
        if (rbrace == std::string::npos || rbrace < start)
            throw ReplTransactionError("malformed enum body in `" + sym.qualified_name + "`");
        const auto clean_var = mcp_detail::trim_str(variant_decl);
        cur.insert(rbrace, "    " + clean_var + (clean_var.ends_with(",") ? "\n" : ",\n"));
        tx.stage_raw_file(sym.file, engine_.format_code(sym.file, cur) + "\n", sym.qualified_name);

        const auto chk = tx.check_impl();
        KsArray exhaustive_sites;
        for (const auto& d : chk.prop("newDiagnostics").as_array()) {
            const auto rel = d.prop("file").as_string();
            const int ln = static_cast<int>(d.prop("line").as_int());
            std::string enc = rel;
            for (const auto* s : engine_.top_symbols()) {
                if (s->file == rel && s->line <= ln && ln <= s->end_line) {
                    enc = s->qualified_name;
                    break;
                }
            }
            exhaustive_sites.push_back(KsValue::object({
                {"file", KsValue::string(rel)},
                {"line", KsValue::integer(ln)},
                {"enclosingSymbol", KsValue::string(enc)},
                {"message", KsValue::string(d.prop("message").as_string())},
            }));
        }

        return KsValue::object({
            {"enumSymbol", KsValue::string(sym.qualified_name)},
            {"addedVariant", KsValue::string(clean_var)},
            {"exhaustiveSitesToFill", KsValue::array(std::move(exhaustive_sites))},
            {"wildcardHazards", wildcards},
        });
    }

    KsValue extract_fn_impl(OverlayTxHost& tx, std::string_view sym_q, const KsObject& opts) {
        const auto& sym = engine_.resolve_symbol(sym_q);
        std::string snippet = opts.contains("snippet") ? opts.at("snippet").as_string() : "";
        const auto new_name = opts.contains("newName") ? opts.at("newName").as_string() : "";
        if (snippet.empty() && opts.contains("startLine") && opts.contains("endLine")) {
            const auto lines = mcp_detail::split_lines(tx.current_file(sym.file));
            const int s_ln = std::max(1, static_cast<int>(opts.at("startLine").as_int(1)));
            const int e_ln = std::min(static_cast<int>(lines.size()), static_cast<int>(opts.at("endLine").as_int(s_ln)));
            for (int ln = s_ln; ln <= e_ln; ++ln) {
                if (!snippet.empty()) snippet += "\n";
                snippet += lines[static_cast<std::size_t>(ln - 1)];
            }
            snippet = mcp_detail::trim_str(snippet);
        }
        if (snippet.empty() || new_name.empty())
            throw ReplTransactionError("extractFn requires `{ snippet, newName }`");

        // Infer free parameters from Stage-1 `local` / `param` symbols inside `sym` mentioned in `snippet`.
        std::vector<std::pair<std::string, std::string>> params;
        std::set<std::string> seen_p;
        for (const auto& s : engine_.snapshot().symbols) {
            if (engine_.normalize_rel_file(s.file) != sym.file) continue;
            if ((s.kind == "param" || s.kind == "local") &&
                (s.owner == sym.name || s.owner.ends_with("." + sym.name))) {
                std::regex word_re("\\b" + s.name + "\\b");
                if (std::regex_search(snippet, word_re) && seen_p.insert(s.name).second) {
                    // Skip if declared inside `snippet` itself (`let <name>`).
                    if (snippet.find("let " + s.name + " ") == std::string::npos &&
                        snippet.find("let mut " + s.name + " ") == std::string::npos) {
                        params.emplace_back(s.name, s.type.empty() ? "i64" : s.type);
                    }
                }
            }
        }
        std::string ret_type = "i64";
        if (const auto arrow = sym.signature.find("->"); arrow != std::string::npos)
            ret_type = mcp_detail::trim_str(sym.signature.substr(arrow + 2));

        std::string param_decl, call_args;
        for (std::size_t i = 0; i < params.size(); ++i) {
            if (i > 0) {
                param_decl += ", ";
                call_args += ", ";
            }
            param_decl += params[i].first + ": " + params[i].second;
            call_args += params[i].first;
        }
        std::string effect_annots;
        for (const auto& eff : sym.effects) {
            if (eff == "pure" || eff == "no_alloc" || eff == "no_suspend") {
                effect_annots += "@" + eff + "\n";
            }
        }
        const std::string sig = "pub fn " + new_name + "(" + param_decl + ") -> " + ret_type;
        const std::string body_expr = snippet.starts_with("return ") ? snippet : "return " + snippet;
        const std::string helper_decl = effect_annots + sig + " {\n    " + body_expr + "\n}";
        const std::string replacement = (snippet.starts_with("return ") ? "return " : "") + new_name + "(" + call_args + ")";

        tx.patch_impl(sym.qualified_name, snippet, replacement);
        tx.insert_after_impl(sym.qualified_name, helper_decl);
        return KsValue::object({
            {"newSymbol", KsValue::string(new_name)},
            {"signature", KsValue::string(sig)},
        });
    }

    KsValue move_symbol_impl(OverlayTxHost& tx, std::string_view sym_q, std::string_view dest_file_raw) {
        const auto& sym = engine_.resolve_symbol(sym_q);
        auto dest_rel = engine_.normalize_rel_file(dest_file_raw);
        if (dest_rel.empty()) dest_rel = std::string(dest_file_raw);
        const std::string decl_code = engine_.symbol_source(sym);
        const std::string dest_stem = fs::path(dest_rel).stem().generic_string();

        // Append declaration to dest_rel, remove from sym.file, and wire `import <dest_stem>` into callers!
        std::string dest_cur = tx.current_file(dest_rel);
        dest_cur = engine_.format_code(dest_rel, dest_cur + "\n\n" + decl_code) + "\n";
        tx.stage_raw_file(dest_rel, std::move(dest_cur), sym.qualified_name);
        tx.delete_symbol_impl(sym.qualified_name);

        std::set<std::string> caller_files{sym.file};
        for (const auto& r : engine_.user_refs()) {
            if (r.target_file == sym.file && r.target_name == sym.name && r.file != dest_rel)
                caller_files.insert(r.file);
        }
        KsArray updated_files{KsValue::string(dest_rel)};
        for (const auto& cf : caller_files) {
            if (cf == dest_rel) continue;
            tx.manage_imports_impl(cf, {dest_stem}, {});
            updated_files.push_back(KsValue::string(cf));
        }
        return KsValue::object({
            {"movedSymbol", KsValue::string(sym.name)},
            {"updatedFiles", KsValue::array(std::move(updated_files))},
        });
    }
};

// ── Remaining Thin Host Facades (`sym`, `hir`, `diag`, `tx`, `verify`, root `k`) ──

class SymFacadeHost final : public KsHostObject {
public:
    explicit SymFacadeHost(McpWorkspaceEngine& engine) : engine_(engine) {}
    std::string type_name() const override { return "SymFacade"; }

    KsValue invoke_method(std::string_view method, const std::vector<KsValue>& args) override {
        if (method == "outline") {
            const std::string scope = args.empty() ? "" : args[0].as_string();
            bool pub_only = false;
            if (args.size() >= 2) {
                pub_only = args[1].is_bool() ? std::get<bool>(args[1].data) : args[1].prop("pubOnly").truthy();
            }
            return engine_.sym_outline(scope, pub_only);
        }
        if (method == "slice" && !args.empty()) {
            const int hops = args.size() >= 2 ? static_cast<int>(args[1].as_int(1)) : 1;
            return engine_.sym_slice(args[0].as_string(), hops);
        }
        if (method == "search" && !args.empty()) {
            const KsObject filter = args.size() >= 2 ? args[1].as_object() : KsObject{};
            return engine_.sym_search(args[0].as_string(), filter);
        }
        if (method == "pkgGraph") {
            return engine_.sym_pkg_graph(args.empty() ? "" : args[0].as_string());
        }
        if (method == "doc" && !args.empty()) return engine_.sym_doc(args[0].as_string());
        throw ReplSandboxError("unknown k.sym method `" + std::string(method) + "`");
    }

private:
    McpWorkspaceEngine& engine_;
};

class HirFacadeHost final : public KsHostObject {
public:
    explicit HirFacadeHost(McpWorkspaceEngine& engine) : engine_(engine) {}
    std::string type_name() const override { return "HirFacade"; }

    KsValue invoke_method(std::string_view method, const std::vector<KsValue>& args) override {
        if (method == "refs" && !args.empty()) {
            std::set<std::string> allowed;
            if (args.size() >= 2) {
                if (args[1].is_string() && !args[1].as_string().empty()) {
                    allowed.insert(args[1].as_string());
                } else if (args[1].is_array()) {
                    for (const auto& x : args[1].as_array()) allowed.insert(x.as_string());
                } else if (args[1].is_object()) {
                    const auto acc = args[1].prop("access");
                    const auto knd = args[1].prop("kind");
                    if (acc.is_array()) {
                        for (const auto& x : acc.as_array()) allowed.insert(x.as_string());
                    } else if (acc.is_string() && !acc.as_string().empty()) {
                        allowed.insert(acc.as_string());
                    }
                    if (knd.is_array()) {
                        for (const auto& x : knd.as_array()) allowed.insert(x.as_string());
                    } else if (knd.is_string() && !knd.as_string().empty()) {
                        allowed.insert(knd.as_string());
                    }
                }
            }
            return engine_.hir_refs(args[0].as_string(), allowed);
        }
        if (method == "impls" && !args.empty()) return engine_.hir_impls(args[0].as_string());
        if (method == "callGraph" && !args.empty()) {
            const std::string dir = args.size() >= 2 ? args[1].as_string("callees") : "callees";
            const int depth = args.size() >= 3 ? static_cast<int>(args[2].as_int(2)) : 2;
            return engine_.hir_call_graph(args[0].as_string(), dir, depth);
        }
        if (method == "contextChain" && !args.empty()) return engine_.hir_context_chain(args[0].as_string());
        if (method == "errorFlow" && !args.empty()) return engine_.hir_error_flow(args[0].as_string());
        if (method == "islandFlow" && !args.empty()) return engine_.hir_island_flow(args[0].as_string());
        if (method == "fieldImpact" && !args.empty()) {
            const std::string member = args.size() >= 2 ? args[1].as_string() : "";
            return engine_.hir_field_impact(args[0].as_string(), member);
        }
        if (method == "purityAudit" && !args.empty()) return engine_.hir_purity_audit(args[0].as_string());
        throw ReplSandboxError("unknown k.hir method `" + std::string(method) + "`");
    }

private:
    McpWorkspaceEngine& engine_;
};

class DiagFacadeHost final : public KsHostObject {
public:
    explicit DiagFacadeHost(McpWorkspaceEngine& engine) : engine_(engine) {}
    std::string type_name() const override { return "DiagFacade"; }

    KsValue invoke_method(std::string_view method, const std::vector<KsValue>& args) override {
        if (method == "workspace") {
            return engine_.diag_workspace(args.empty() ? "" : args[0].as_string());
        }
        if (method == "hole" && args.size() >= 2) {
            const std::map<std::string, std::string, std::less<>>* ov = nullptr;
            if (const auto* h = std::get_if<std::shared_ptr<KsHostObject>>(&args[0].data)) {
                if (const auto* tx = dynamic_cast<OverlayTxHost*>(h->get())) ov = &tx->overlays();
            }
            const std::string marker = args.size() >= 3 ? args[2].as_string("?hole") : "?hole";
            return engine_.diag_hole(ov, args[1].as_string(), marker);
        }
        if (method == "suggestFix") {
            const std::string code = args.empty() ? "" : args[0].as_string();
            const std::string file = args.size() >= 2 ? args[1].as_string() : "";
            const int line = args.size() >= 3 ? static_cast<int>(args[2].as_int(0)) : 0;
            return engine_.diag_suggest_fix(code, file, line);
        }
        if (method == "explain" && !args.empty()) {
            const auto doc = explain_diag_code(args[0].as_string());
            return KsValue::object({
                {"code", KsValue::string(args[0].as_string())},
                {"category", KsValue::string(doc.category)},
                {"summary", KsValue::string(doc.summary)},
                {"remediation", KsValue::string(doc.remediation)},
            });
        }
        throw ReplSandboxError("unknown k.diag method `" + std::string(method) + "`");
    }

private:
    McpWorkspaceEngine& engine_;
};

class TxFacadeHost final : public KsHostObject {
public:
    explicit TxFacadeHost(McpWorkspaceEngine& engine) : engine_(engine) {}
    std::string type_name() const override { return "TxFacade"; }

    KsValue invoke_method(std::string_view method, const std::vector<KsValue>& args) override {
        if (method == "begin") {
            const std::string label = args.empty() ? "" : args[0].as_string();
            return KsValue::host(std::make_shared<OverlayTxHost>(engine_, label));
        }
        throw ReplSandboxError("unknown k.tx method `" + std::string(method) + "`");
    }

private:
    McpWorkspaceEngine& engine_;
};

class VerifyFacadeHost final : public KsHostObject {
public:
    explicit VerifyFacadeHost(McpWorkspaceEngine& engine) : engine_(engine) {}
    std::string type_name() const override { return "VerifyFacade"; }

    KsValue invoke_method(std::string_view method, const std::vector<KsValue>& args) override {
        if (method == "testAffected" || method == "test_affected") {
            std::vector<std::string> syms;
            if (!args.empty() && args[0].is_array()) {
                for (const auto& s : args[0].as_array()) syms.push_back(s.as_string());
            }
            return engine_.verify_test_affected(syms);
        }
        if (method == "updateSnapshots" || method == "update_snapshots") {
            std::vector<std::string> syms;
            if (!args.empty() && args[0].is_array()) {
                for (const auto& s : args[0].as_array()) syms.push_back(s.as_string());
            }
            return engine_.verify_update_snapshots(syms);
        }
        if (method == "allocProfile" && !args.empty()) {
            const std::string cat = args.size() >= 2 ? args[1].as_string("all") : "all";
            return engine_.verify_alloc_profile(args[0].as_string(), cat);
        }
        if (method == "simDeterminism" && !args.empty()) {
            std::vector<int64_t> seeds;
            if (args.size() >= 2 && args[1].is_array()) {
                for (const auto& s : args[1].as_array()) seeds.push_back(s.as_int(1));
            }
            return engine_.verify_sim_determinism(args[0].as_string(), seeds);
        }
        throw ReplSandboxError("unknown k.verify method `" + std::string(method) + "`");
    }

private:
    McpWorkspaceEngine& engine_;
};

class RootKHost final : public KsHostObject {
public:
    explicit RootKHost(McpWorkspaceEngine& engine)
        : engine_(engine),
          sym_(KsValue::host(std::make_shared<SymFacadeHost>(engine))),
          hir_(KsValue::host(std::make_shared<HirFacadeHost>(engine))),
          diag_(KsValue::host(std::make_shared<DiagFacadeHost>(engine))),
          tx_(KsValue::host(std::make_shared<TxFacadeHost>(engine))),
          refactor_(KsValue::host(std::make_shared<RefactorFacadeHost>(engine))),
          verify_(KsValue::host(std::make_shared<VerifyFacadeHost>(engine))) {}

    void bind_session(KeelScriptSession* session) { session_ = session; }

    std::string type_name() const override { return "KeelRootFacade"; }

    KsValue get_property(std::string_view prop) override {
        if (prop == "sym") return sym_;
        if (prop == "hir") return hir_;
        if (prop == "diag") return diag_;
        if (prop == "tx") return tx_;
        if (prop == "refactor") return refactor_;
        if (prop == "verify") return verify_;
        return KsValue::undefined();
    }

    KsValue invoke_method(std::string_view method, const std::vector<KsValue>& args) override {
        if (method == "info") {
            std::vector<std::string> targets;
            for (const auto& a : args) targets.push_back(a.as_string());
            return KsValue::string(engine_.describe_contract(targets));
        }
        if (method == "vars") {
            KsArray vars;
            if (session_) {
                for (const auto& name : session_->user_variable_names()) vars.push_back(KsValue::string(name));
            }
            return KsValue::array(std::move(vars));
        }
        if (method == "clear") {
            if (session_) session_->clear_variable(args.empty() ? "" : args[0].as_string());
            return KsValue::undefined();
        }
        if (method == "stats") {
            return engine_.stats_ks();
        }
        if (method == "help") {
            return KsValue::string(help_recipe(args.empty() ? "" : args[0].as_string()));
        }
        throw ReplSandboxError("unknown root `k` method `" + std::string(method) + "`");
    }

private:
    McpWorkspaceEngine& engine_;
    KeelScriptSession* session_ = nullptr;
    KsValue sym_;
    KsValue hir_;
    KsValue diag_;
    KsValue tx_;
    KsValue refactor_;
    KsValue verify_;
};

// ── Standard MCP JSON-RPC 2.0 Server (`keelc mcp`) ──────────────────────────

class McpReplServer {
public:
    McpReplServer(std::istream& in, std::ostream& out, fs::path workspace, std::string entry_rel,
                  BatchTestRunnerFn test_runner, bool force_line_json = false)
        : in_(in),
          out_(out),
          engine_(std::move(workspace), std::move(entry_rel), std::move(test_runner)),
          root_host_(std::make_shared<RootKHost>(engine_)),
          session_(root_host_),
          line_json_(force_line_json) {
        root_host_->bind_session(&session_);
    }

    std::string eval_once(std::string_view code,
                          std::optional<int64_t> fuel = std::nullopt,
                          std::optional<std::size_t> max_chars = std::nullopt) {
        return session_.eval_cell(code, fuel, max_chars);
    }

    int run() {
        while (auto payload = read_message()) {
            if (mcp_detail::trim_str(*payload).empty()) continue;
            sema::Json msg;
            try {
                msg = sema::JsonReader(*payload).read();
            } catch (const std::exception& err) {
                send_error("null", -32700, err.what());
                continue;
            }
            if (handle_message(msg)) break;
        }
        return 0;
    }

private:
    std::istream& in_;
    std::ostream& out_;
    McpWorkspaceEngine engine_;
    std::shared_ptr<RootKHost> root_host_;
    KeelScriptSession session_;
    bool line_json_ = false;
    bool framing_locked_ = false;

    std::optional<std::string> read_message() {
        while (in_.good()) {
            const int peeked = in_.peek();
            if (peeked == std::char_traits<char>::eof()) return std::nullopt;
            if (peeked == '\r' || peeked == '\n' || peeked == ' ' || peeked == '\t') {
                in_.get();
                continue;
            }
            if (!framing_locked_) {
                if (peeked == '{') line_json_ = true;
                framing_locked_ = true;
            }
            if (line_json_) {
                std::string line;
                if (!std::getline(in_, line)) return std::nullopt;
                return line;
            }
            // Content-Length HTTP header framing.
            std::size_t content_len = 0;
            bool got_len = false;
            std::string header;
            while (std::getline(in_, header)) {
                if (!header.empty() && header.back() == '\r') header.pop_back();
                if (header.empty()) break;
                if (header.starts_with("Content-Length:") || header.starts_with("content-length:")) {
                    content_len = static_cast<std::size_t>(std::stoull(mcp_detail::trim_str(header.substr(15))));
                    got_len = true;
                }
            }
            if (!got_len) return std::nullopt;
            std::string body(content_len, '\0');
            if (!in_.read(body.data(), static_cast<std::streamsize>(content_len))) return std::nullopt;
            return body;
        }
        return std::nullopt;
    }

    void write_frame(std::string_view json) {
        if (line_json_) {
            out_ << json << '\n' << std::flush;
        } else {
            out_ << "Content-Length: " << json.size() << "\r\n\r\n" << json << std::flush;
        }
    }

    void send_result(std::string_view id_raw, std::string_view result_json) {
        std::string msg = "{\"jsonrpc\":\"2.0\",\"id\":" + std::string(id_raw) +
                          ",\"result\":" + std::string(result_json) + "}";
        write_frame(msg);
    }

    void send_error(std::string_view id_raw, int code, std::string_view message) {
        std::string msg = "{\"jsonrpc\":\"2.0\",\"id\":" + std::string(id_raw) +
                          ",\"error\":{\"code\":" + std::to_string(code) +
                          ",\"message\":" + json_string(message) + "}}";
        write_frame(msg);
    }

    bool handle_message(const sema::Json& msg) {
        const auto method = msg.at("method").text();
        const auto id_src = msg.at("id").source;
        const bool is_notification = id_src.empty();

        if (method == "notifications/initialized" || method == "initialized") {
            return false;
        }
        if (method == "exit") return true;
        if (method == "shutdown") {
            if (!is_notification) send_result(id_src, "null");
            return true;
        }
        if (method == "ping") {
            if (!is_notification) send_result(id_src, "{}");
            return false;
        }
        if (method == "initialize") {
            const std::string res =
                "{\"protocolVersion\":\"2025-03-26\","
                "\"capabilities\":{\"tools\":{\"listChanged\":false}},"
                "\"serverInfo\":{\"name\":\"keelc-mcp\",\"version\":\"0.2.0\"}}";
            send_result(id_src.empty() ? "null" : id_src, res);
            return false;
        }
        if (method == "tools/list") {
            const std::string desc =
                "Execute TypeScript/JS expressions against the persistent Stage-1 Keel semantic workspace (`k`).\n" +
                std::string(kTier0Overview);
            const std::string res =
                "{\"tools\":[{\"name\":\"keel_repl\",\"description\":" + json_string(desc) +
                ",\"inputSchema\":{\"type\":\"object\",\"properties\":{"
                "\"code\":{\"type\":\"string\",\"description\":\"TypeScript/JS REPL cell using global `k`\"},"
                "\"fuel\":{\"type\":\"integer\",\"description\":\"Optional deterministic step budget\"},"
                "\"max_chars\":{\"type\":\"integer\",\"description\":\"Optional output character cap\"}"
                "},\"required\":[\"code\"]}}]}";
            send_result(id_src.empty() ? "null" : id_src, res);
            return false;
        }
        if (method == "tools/call") {
            const auto& params = msg.at("params");
            const auto tool_name = params.at("name").text();
            if (tool_name != "keel_repl") {
                send_error(id_src.empty() ? "null" : id_src, -32602, "Unknown tool `" + tool_name + "`");
                return false;
            }
            const auto& args = params.at("arguments");
            const auto code = args.at("code").text();
            const auto fuel = args.at("fuel").number<int64_t>();
            const auto max_c = args.at("max_chars").number<std::size_t>();
            try {
                const auto text_out = session_.eval_cell(code, fuel, max_c);
                const std::string res =
                    "{\"content\":[{\"type\":\"text\",\"text\":" + json_string(text_out) + "}],\"isError\":false}";
                send_result(id_src.empty() ? "null" : id_src, res);
            } catch (const std::exception& err) {
                const std::string res =
                    "{\"content\":[{\"type\":\"text\",\"text\":" + json_string(err.what()) + "}],\"isError\":true}";
                send_result(id_src.empty() ? "null" : id_src, res);
            }
            return false;
        }
        if (!is_notification) {
            send_error(id_src, -32601, "Method not found: " + method);
        }
        return false;
    }
};

}  // namespace keel::driver::repl
