#pragma once

#include "keel/build/lint_tool.hpp"
#include "keel/driver/baseline.hpp"
#include "keel/driver/stage1_bridge.hpp"

#include <algorithm>
#include <cctype>
#include <cstdint>
#include <filesystem>
#include <iostream>
#include <map>
#include <optional>
#include <set>
#include <sstream>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace keel::driver {

namespace ai_context_detail {

namespace fs = std::filesystem;
using detail::SourceFileModel;
using detail::SourceSymbol;

struct AllocationSite {
    int line = 0;
    std::string kind;
};

inline void collect_annotations(std::string_view text, std::vector<std::string>& out,
                                std::set<std::string>& seen) {
    for (std::size_t i = 0; i < text.size(); ++i) {
        if (text[i] != '@') continue;
        std::size_t cursor = i + 1;
        while (cursor < text.size() &&
               (std::isalnum(static_cast<unsigned char>(text[cursor])) ||
                text[cursor] == '_')) {
            ++cursor;
        }
        if (cursor == i + 1) continue;
        auto annotation = "@" + std::string(text.substr(i + 1, cursor - i - 1));
        if (seen.insert(annotation).second) out.push_back(std::move(annotation));
        i = cursor - 1;
    }
}

inline std::vector<std::string> symbol_annotations(const SourceFileModel& model,
                                                   const SourceSymbol& symbol) {
    std::vector<std::string> annotations;
    std::set<std::string> seen;
    collect_annotations(model.line_text(symbol.start_line), annotations, seen);
    for (int line = symbol.start_line - 1; line >= 1; --line) {
        const auto text = detail::trim_copy(model.line_text(line));
        if (text.empty()) break;
        if (text.front() != '@') break;
        collect_annotations(model.line_text(line), annotations, seen);
    }
    return annotations;
}

inline std::string symbol_signature(const SourceFileModel& model,
                                    const SourceSymbol& symbol) {
    if (symbol.body_first_token >= model.tokens.size()) return {};
    const auto open = model.tokens[symbol.body_first_token].offset;
    if (open <= symbol.start_offset || symbol.start_offset >= model.content.size()) return {};
    const auto text = model.content.substr(symbol.start_offset,
                                          std::min(open, model.content.size()) - symbol.start_offset);
    return baseline_detail::collapse_whitespace(text);
}

inline bool call_keyword(std::string_view name) {
    static const std::set<std::string> keywords{
        "if", "while", "for", "match", "with", "return", "catch", "orelse",
        "try", "defer", "when", "switch", "fn", "new", "comptime", "struct",
        "enum", "trait", "impl", "pub", "mut", "move", "dyn",
    };
    return keywords.contains(std::string(name));
}

inline std::vector<std::string> symbol_calls(const SourceFileModel& model,
                                             const SourceSymbol& symbol) {
    std::set<std::string> calls;
    const auto begin = std::min(symbol.body_first_token + 1, model.tokens.size());
    const auto end = std::min(symbol.body_last_token, model.tokens.size());
    for (std::size_t i = begin; i + 1 < end; ++i) {
        const auto& token = model.tokens[i];
        if (token.kind != detail::SourceToken::Kind::Identifier) continue;
        if (model.tokens[i + 1].text != "(") continue;
        if (!call_keyword(token.text)) {
            std::string name = token.text;
            if (i >= begin + 2 && model.tokens[i - 1].text == "." &&
                model.tokens[i - 2].kind == detail::SourceToken::Kind::Identifier) {
                name = model.tokens[i - 2].text + "." + name;
            }
            calls.insert(std::move(name));
        }
    }
    for (std::size_t i = begin; i < end; ++i) {
        if (const auto allocation = detail::collection_allocation_at(model, i, end)) {
            calls.insert(*allocation);
        }
    }
    return {calls.begin(), calls.end()};
}

inline std::vector<std::string> context_slots(const SourceFileModel& model,
                                              const SourceSymbol& symbol) {
    std::vector<std::string> slots;
    std::set<std::string> seen;
    const auto begin = std::min(symbol.body_first_token + 1, model.tokens.size());
    const auto end = std::min(symbol.body_last_token, model.tokens.size());
    for (std::size_t i = begin; i < end; ++i) {
        const auto& token = model.tokens[i];
        if (token.text == "context" && i + 2 < end &&
            model.tokens[i + 1].text == "." &&
            model.tokens[i + 2].kind == detail::SourceToken::Kind::Identifier) {
            auto slot = "context." + model.tokens[i + 2].text;
            if (model.tokens[i + 2].text == "get" && i + 4 < end &&
                model.tokens[i + 3].text == "(" &&
                model.tokens[i + 4].kind == detail::SourceToken::Kind::Identifier) {
                slot = "context." + model.tokens[i + 4].text;
            }
            if (seen.insert(slot).second) slots.push_back(std::move(slot));
        } else if (token.text == "with" && i + 1 < end &&
                   model.tokens[i + 1].text == "(") {
            const auto open = i + 1;
            int depth = 0;
            std::size_t close = open;
            for (; close < end; ++close) {
                if (model.tokens[close].text == "(") ++depth;
                else if (model.tokens[close].text == ")" && --depth == 0) break;
            }
            if (close >= end) continue;
            const auto start_offset = model.tokens[open].offset + 1;
            const auto end_offset = model.tokens[close].offset;
            if (end_offset <= start_offset) continue;
            const auto raw = model.content.substr(start_offset, end_offset - start_offset);
            auto slot = "with(" + baseline_detail::collapse_whitespace(raw) + ")";
            if (seen.insert(slot).second) slots.push_back(std::move(slot));
        }
    }
    return slots;
}

inline std::vector<AllocationSite> allocation_sites(const SourceFileModel& model,
                                                    const SourceSymbol& symbol) {
    std::vector<AllocationSite> sites;
    std::set<std::pair<int, std::string>> seen;
    const auto begin = std::min(symbol.body_first_token + 1, model.tokens.size());
    const auto end = std::min(symbol.body_last_token, model.tokens.size());
    const auto add = [&](int line, std::string kind) {
        if (seen.emplace(line, kind).second) sites.push_back({line, std::move(kind)});
    };
    for (std::size_t i = begin; i < end; ++i) {
        const auto& token = model.tokens[i];
        if (token.text == "new") {
            if (i > begin && model.tokens[i - 1].text == ".") continue;
            add(token.line, "new");
        } else if (token.text == "++") {
            add(token.line, "++");
        } else if (const auto allocation =
                       detail::collection_allocation_at(model, i, end)) {
            add(token.line, *allocation);
        }
    }
    return sites;
}

inline std::size_t declaration_name_offset(const SourceFileModel& model,
                                           const SourceSymbol& symbol) {
    for (std::size_t i = symbol.first_token; i < model.tokens.size(); ++i) {
        if (model.tokens[i].kind == detail::SourceToken::Kind::Identifier &&
            model.tokens[i].text == symbol.name) {
            return model.tokens[i].offset;
        }
        if (i > symbol.body_first_token) break;
    }
    return symbol.start_offset;
}

inline std::map<std::string, std::set<std::string>> caller_map(
    const SourceFileModel& model) {
    std::map<std::string, std::set<std::string>> callers;
    std::map<std::string, std::size_t> declarations;
    for (const auto& symbol : model.symbols) {
        declarations[symbol.name] = declaration_name_offset(model, symbol);
    }
    for (const auto& symbol : model.symbols) {
        const auto declared = declarations[symbol.name];
        for (const auto& token : model.tokens) {
            if (token.kind != detail::SourceToken::Kind::Identifier ||
                token.text != symbol.name || token.offset == declared) {
                continue;
            }
            const auto* enclosing = model.enclosing_symbol(token.line);
            if (!enclosing || enclosing->name == symbol.name) continue;
            callers[symbol.name].insert(enclosing->name);
        }
    }
    return callers;
}

inline std::string joined_imports(const std::vector<std::string>& imports) {
    std::string out;
    for (const auto& item : imports) {
        if (!out.empty()) out += ", ";
        out += item;
    }
    return out;
}

inline std::vector<std::string> parse_source_imports(const SourceFileModel& model) {
    std::vector<std::string> imports;
    for (const auto& line : model.lines) {
        const auto text = detail::trim_copy(line);
        if (!text.starts_with("import ")) continue;
        auto rest = text.substr(7);
        const auto stop = rest.find_first_of(" \t{;");
        if (stop != std::string::npos) rest.resize(stop);
        while (!rest.empty() && rest.back() == '.') rest.pop_back();
        if (!rest.empty()) imports.push_back(std::move(rest));
    }
    return imports;
}

inline std::string parse_source_package(const SourceFileModel& model) {
    for (const auto& line : model.lines) {
        const auto text = detail::trim_copy(line);
        if (!text.starts_with("package ")) continue;
        return detail::trim_copy(text.substr(8));
    }
    return {};
}

struct InspectSymbol {
    std::string name;
    std::string qualified_name;
    std::string kind;
    std::string signature;
    int line = 0;
    std::uint64_t bytes = 0;
    std::vector<std::string> annotations;
    std::set<std::string> calls;
    std::set<std::string> callers;
    std::set<std::string> slots;
    std::vector<AllocationSite> allocations;
};

inline std::vector<InspectSymbol> semantic_symbols(const Stage1Snapshot& snapshot,
                                                  const SourceFileModel& model) {
    std::vector<InspectSymbol> result;
    const auto in_file = [&](const std::string& path) {
        return detail::resolve_reported_path(model.path, path) == model.path;
    };
    std::map<std::string, std::string, std::less<>> names;
    std::map<std::string, std::vector<const Stage1Symbol*>, std::less<>> functions;
    for (const auto& symbol : snapshot.symbols) {
        if (in_file(symbol.file)) names.emplace(symbol.qualified_name, symbol.name);
        if (symbol.kind == "fn")
            functions[detail::resolve_reported_path(model.path, symbol.file)].push_back(&symbol);
    }
    const auto display = [&](const std::string& name) {
        const auto found = names.find(name);
        return found == names.end() ? name : found->second;
    };
    for (const auto& declaration : snapshot.symbols) {
        if (!in_file(declaration.file) || declaration.kind == "param" ||
            declaration.kind == "local" || declaration.kind == "field" ||
            declaration.kind == "variant") continue;
        InspectSymbol symbol;
        symbol.name = declaration.name;
        symbol.qualified_name = declaration.qualified_name;
        symbol.kind = declaration.kind;
        symbol.signature = declaration.signature;
        symbol.line = declaration.line;
        if (symbol.kind == "struct") symbol.bytes = detail::estimate_struct_bytes(model, symbol.name);
        for (const auto& effect : declaration.effects) symbol.annotations.push_back("@" + effect);
        for (const auto& call : snapshot.call_graph) {
            if (call.caller == symbol.qualified_name) symbol.calls.insert(display(call.callee));
            if (call.callee == symbol.qualified_name) symbol.callers.insert(display(call.caller));
        }
        if (symbol.kind != "fn") {
            for (const auto& reference : snapshot.references) {
                if (reference.target_file.empty() || reference.target_offset != declaration.offset ||
                    !in_file(reference.target_file)) continue;
                const auto found = functions.find(detail::resolve_reported_path(model.path, reference.file));
                if (found == functions.end()) continue;
                const Stage1Symbol* owner = nullptr;
                for (const auto* candidate : found->second) {
                    if (candidate->line > reference.line || reference.line > candidate->end_line) continue;
                    if (!owner || candidate->offset > owner->offset) owner = candidate;
                }
                if (owner) symbol.callers.insert(display(owner->qualified_name));
            }
        }
        for (const auto& use : snapshot.context_uses) {
            if (use.function != symbol.qualified_name) continue;
            if (use.operation == "read") {
                symbol.slots.insert("context." + use.slot);
            } else {
                auto manager = use.manager;
                if (use.slot == "mem" && manager.ends_with(".handle")) manager.resize(manager.size() - 7);
                symbol.slots.insert("with(" + use.slot + (manager.empty() ? "" : ": " + manager) + ")");
            }
        }
        for (const auto& facts : snapshot.inferred_effects) {
            if (facts.function != symbol.qualified_name) continue;
            for (const auto& allocation : facts.allocations)
                symbol.allocations.push_back({allocation.line, allocation.kind});
        }
        result.push_back(std::move(symbol));
    }
    return result;
}

inline std::vector<InspectSymbol> bootstrap_symbols(const SourceFileModel& model) {
    const auto callers = caller_map(model);
    std::vector<InspectSymbol> result;
    for (const auto& source : model.symbols) {
        InspectSymbol symbol;
        symbol.name = source.name;
        symbol.qualified_name = source.name;
        symbol.kind = source.kind;
        symbol.signature = symbol_signature(model, source);
        symbol.line = source.start_line;
        if (source.kind == "struct") symbol.bytes = detail::estimate_struct_bytes(model, source.name);
        symbol.annotations = symbol_annotations(model, source);
        const auto calls = symbol_calls(model, source);
        symbol.calls.insert(calls.begin(), calls.end());
        if (const auto found = callers.find(source.name); found != callers.end()) symbol.callers = found->second;
        const auto slots = context_slots(model, source);
        symbol.slots.insert(slots.begin(), slots.end());
        symbol.allocations = allocation_sites(model, source);
        result.push_back(std::move(symbol));
    }
    return result;
}

inline void write_string_array(std::ostream& out,
                               const std::vector<std::string>& values) {
    out << '[';
    for (std::size_t i = 0; i < values.size(); ++i) {
        if (i != 0) out << ',';
        out << detail::json_string(values[i]);
    }
    out << ']';
}

}  // namespace ai_context_detail

inline int run_inspect_ai_context_cli(int argc, char** argv) {
    using namespace ai_context_detail;

    std::string file;
    std::string symbol_filter;
    detail::ProfileOptions profile_options;
    bool json = false;
    bool help = false;
    for (int i = 3; i < argc; ++i) {
        const std::string_view argument = argv[i] ? argv[i] : "";
        if (argument == "--symbol" && i + 1 < argc) {
            symbol_filter = argv[++i] ? argv[i] : "";
        } else if (argument.starts_with("--symbol=")) {
            symbol_filter = std::string(argument.substr(9));
        } else if (detail::profile_option(argument, "--with-profile")) {
            if (!detail::take_profile_option(argument, "--with-profile", i, argc, argv,
                                             profile_options.report)) return 2;
        } else if (detail::profile_option(argument, "--obs-manifest")) {
            if (!detail::take_profile_option(argument, "--obs-manifest", i, argc, argv,
                                             profile_options.manifest)) return 2;
        } else if (argument == "--format=json" || argument == "--json") {
            json = true;
        } else if (argument == "--format" && i + 1 < argc) {
            const std::string_view value = argv[++i] ? argv[i] : "";
            if (value == "json") {
                json = true;
            } else if (value != "text") {
                std::cerr << "error: unsupported ai-context format `" << value << "`\n";
                return 2;
            }
        } else if (argument == "--help" || argument == "-h") {
            help = true;
        } else if (!argument.empty() && argument.front() == '-' && argument != "--") {
            std::cerr << "error: unknown ai-context option `" << argument << "`\n";
            return 2;
        } else if (file.empty()) {
            file = std::string(argument);
        } else {
            std::cerr << "error: inspect ai-context accepts exactly one source file\n";
            return 2;
        }
    }
    if (help) {
        std::cout << "Usage: keelc inspect ai-context <file.keel> [--symbol <name>] "
                     "[--format=json] [--with-profile <file> [--obs-manifest <file>]]\n";
        return 0;
    }
    if (!profile_options.manifest.empty() && profile_options.report.empty()) {
        std::cerr << "error: --obs-manifest requires --with-profile <file>\n";
        return 2;
    }
    if (file.empty()) {
        std::cerr << "error: inspect ai-context requires a .keel source file\n";
        return 2;
    }
    std::error_code error;
    if (!fs::is_regular_file(file, error)) {
        std::cerr << "error: cannot read source file `" << file << "`\n";
        return 2;
    }

    const auto canonical_file = detail::canonical_string(file);
    const auto project_root = detail::find_project_root(canonical_file);
    const auto root_text = project_root.empty() ? std::string{} : project_root.generic_string();
    const auto relative_file = detail::source_relative_path(canonical_file, root_text);
    const auto model = detail::load_source_model(canonical_file, relative_file);

    std::string compiler;
    if (argc > 0 && argv[0]) {
        const std::string executable = argv[0];
        if (has_stage1_analyzer() || detail::is_keel_compiler(executable)) compiler = executable;
    }

    const auto snapshot = detail::analyze_snapshot_for_lint(
        canonical_file, compiler, detail::blank_allow_annotations(model.content));
    if (!snapshot && has_stage1_analyzer()) {
        std::cerr << "error: Stage-1 analysis did not return a semantic snapshot\n";
        return 1;
    }
    const bool semantic = snapshot && (snapshot->schema_version >= 2 || !snapshot->body_json_fields.empty());
    std::string package;
    std::vector<std::string> imports;
    if (semantic) {
        for (const auto& primary : snapshot->files) {
            if (detail::resolve_reported_path(canonical_file, primary.path) != canonical_file) continue;
            package = primary.package;
            imports = primary.import_names;
            break;
        }
    } else {
        package = parse_source_package(model);
        imports = parse_source_imports(model);
    }

    auto report = detail::lint_targets({canonical_file}, compiler, root_text, true,
                                      snapshot ? &*snapshot : nullptr);
    BaselineLedger ledger;
    if (!project_root.empty()) {
        const auto baseline_path =
            baseline_path_for_project(project_root, {canonical_file});
        std::string baseline_error;
        if (fs::is_regular_file(baseline_path, error)) {
            (void)read_baseline(baseline_path, ledger, baseline_error);
        }
    }
    detail::apply_baseline_statuses(report, ledger);

    auto selected = semantic ? semantic_symbols(*snapshot, model) : bootstrap_symbols(model);
    if (!symbol_filter.empty()) {
        std::erase_if(selected, [&](const InspectSymbol& symbol) {
            return symbol.name != symbol_filter && symbol.qualified_name != symbol_filter;
        });
    }

    std::optional<detail::ProfileAttribution> attribution;
    if (!profile_options.report.empty()) {
        attribution = detail::load_profile_attribution(profile_options, {canonical_file});
        if (!symbol_filter.empty()) {
            std::erase_if(attribution->sites, [&](const detail::AttributedHotSite& site) {
                return std::ranges::none_of(selected, [&](const InspectSymbol& symbol) {
                    return semantic ? symbol.qualified_name == site.profile.symbol
                                    : site.matches_symbol(symbol.name);
                });
            });
        }
    }

    std::vector<std::string> optimization_opportunities;
    std::vector<std::string> tail_latency_risks;
    for (const auto& warning : report.warnings) {
        if (warning.info.stale || warning.info.ack_status != "unacked") continue;
        if (attribution && warning.lint.file == model.path) {
            detail::merge_profile_hint(*attribution, model, warning.lint.line, warning.info.symbol,
                {warning.info.finding_id, warning.lint.rule, warning.info.ai_hint});
        }
        const auto label = warning.info.symbol.empty() ? std::string("<file>")
                                                       : warning.info.symbol;
        if (warning.info.category == "ai_optimization") {
            optimization_opportunities.push_back(
                label + ": " + warning.info.suggested_annotation + " (" +
                warning.lint.rule + ")");
        } else if (warning.info.category == "tail_latency") {
            tail_latency_risks.push_back(
                label + ": " + warning.lint.rule + " at line " +
                std::to_string(warning.lint.line));
        }
    }
    std::vector<std::string> module_boundaries;
    if (imports.empty()) {
        module_boundaries.push_back("package " + package + " has no cross-package imports");
    } else {
        for (const auto& import : imports) {
            module_boundaries.push_back("package " + package + " depends on " + import);
        }
    }

    if (!json) {
        std::cout << "file: " << detail::display_path(canonical_file) << '\n';
        std::cout << "package: " << (package.empty() ? "<unknown>" : package) << '\n';
        std::cout << "imports: " << (imports.empty() ? "(none)" : joined_imports(imports)) << '\n';
        std::cout << "symbols (" << selected.size() << "):\n";
        for (const auto& symbol : selected) {
            std::cout << "  " << symbol.kind << ' ' << symbol.name << " @ line " << symbol.line;
            if (!symbol.annotations.empty()) std::cout << " [" << joined_imports(symbol.annotations) << ']';
            if (symbol.kind == "struct") std::cout << " estimated_bytes=" << symbol.bytes;
            std::cout << '\n';
            if (!symbol.calls.empty())
                std::cout << "    calls: " << joined_imports({symbol.calls.begin(), symbol.calls.end()}) << '\n';
            if (!symbol.slots.empty())
                std::cout << "    context: " << joined_imports({symbol.slots.begin(), symbol.slots.end()}) << '\n';
            if (!symbol.allocations.empty()) {
                std::cout << "    allocation_sites:";
                for (const auto& site : symbol.allocations)
                    std::cout << " line " << site.line << ' ' << site.kind;
                std::cout << '\n';
            }
            if (semantic) for (const auto& node : snapshot->mgr_graph.nodes) {
                if (node.function == symbol.qualified_name && node.kind != "function")
                    std::cout << "    " << node.kind << ": " << node.name << '\n';
            }
        }
        std::size_t unacked = 0;
        for (const auto& warning : report.warnings) {
            if (!warning.info.stale && warning.info.ack_status == "unacked") ++unacked;
        }
        std::cout << "findings: " << unacked << " unacked, " << report.acked_count
                  << " acked\n";
        for (const auto& warning : report.warnings) {
            if (warning.info.stale || warning.info.ack_status != "unacked") continue;
            std::cout << "  " << warning.lint.rule << " [" << warning.info.category << "] "
                      << warning.info.symbol << ':' << warning.lint.line << " "
                      << warning.lint.message << '\n';
            if (!warning.info.ai_hint.empty())
                std::cout << "    hint: " << warning.info.ai_hint << '\n';
            if (!warning.info.ack_command.empty())
                std::cout << "    ack: " << warning.info.ack_command << '\n';
        }
        std::cout << "summary:\n";
        std::cout << "  optimization_opportunities: " << optimization_opportunities.size()
                  << '\n';
        for (const auto& item : optimization_opportunities)
            std::cout << "    - " << item << '\n';
        std::cout << "  module_boundaries:\n";
        for (const auto& item : module_boundaries) std::cout << "    - " << item << '\n';
        std::cout << "  tail_latency_risks:\n";
        for (const auto& item : tail_latency_risks) std::cout << "    - " << item << '\n';
        if (attribution) detail::write_profile_text(std::cout, *attribution);
        return 0;
    }

    std::ostringstream out;
    out << "{\"schema_version\":1,\"command\":\"inspect.ai-context\",\"file\":"
        << detail::json_string(detail::display_path(canonical_file))
        << ",\"package\":" << detail::json_string(package)
        << ",\"imports\":";
    write_string_array(out, imports);
    out << ",\"symbols\":[";
    for (std::size_t index = 0; index < selected.size(); ++index) {
        if (index != 0) out << ',';
        const auto& symbol = selected[index];
        out << "{\"name\":" << detail::json_string(symbol.name)
            << ",\"qualified_name\":" << detail::json_string(symbol.qualified_name)
            << ",\"kind\":" << detail::json_string(symbol.kind)
            << ",\"signature\":" << detail::json_string(symbol.signature)
            << ",\"line\":" << symbol.line
            << ",\"annotations\":";
        write_string_array(out, symbol.annotations);
        out << ",\"estimated_bytes\":" << symbol.bytes;
        out << ",\"context_slots_touched\":";
        write_string_array(out, {symbol.slots.begin(), symbol.slots.end()});
        out << ",\"calls\":";
        write_string_array(out, {symbol.calls.begin(), symbol.calls.end()});
        out << ",\"callers\":";
        write_string_array(out, {symbol.callers.begin(), symbol.callers.end()});
        out << ",\"allocation_sites\":[";
        for (std::size_t site_index = 0; site_index < symbol.allocations.size(); ++site_index) {
            if (site_index != 0) out << ',';
            const auto& site = symbol.allocations[site_index];
            out << "{\"line\":" << site.line
                << ",\"kind\":" << detail::json_string(site.kind) << '}';
        }
        out << "]}";
    }
    out << "],\"findings\":[";
    bool first_finding = true;
    for (const auto& warning : report.warnings) {
        if (warning.info.stale || warning.info.ack_status != "unacked") continue;
        if (!first_finding) out << ',';
        first_finding = false;
        out << detail::lint_json(warning.lint, warning.lint.file, &warning.info);
    }
    out << "],\"acked_findings_count\":" << report.acked_count
        << ",\"summary\":{\"optimization_opportunities\":";
    write_string_array(out, optimization_opportunities);
    out << ",\"module_boundaries\":";
    write_string_array(out, module_boundaries);
    out << ",\"tail_latency_risks\":";
    write_string_array(out, tail_latency_risks);
    out << '}';
    if (semantic) out << snapshot->body_json_fields;
    if (attribution) detail::write_profile_json_fields(out, *attribution);
    out << '}';
    std::cout << out.str() << '\n';
    return 0;
}

}  // namespace keel::driver
