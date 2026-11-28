#include "ui_lint.hpp"

#include "ui_fmt.hpp"
#include "keel/obs/agent_stream.hpp"
#include "keel/sema/json.hpp"

#include <algorithm>
#include <iostream>
#include <optional>
#include <set>
#include <tuple>

namespace keel::ui_tool {
namespace fs = std::filesystem;
namespace {

using sema::Json;
using Tokens = std::vector<SourceToken>;
constexpr auto npos = std::string_view::npos;

struct Literal {
    size_t open, close;
    size_t name_index;
    size_t depth;
};

struct Field {
    size_t name, first, end;
};

struct Declaration {
    size_t open, close;
};

struct UiDeclarations {
    std::vector<Declaration> views, props;
    std::set<std::string, std::less<>> suspending;
};

struct Warning {
    std::string_view rule, code;
    std::string message;
    size_t offset, length;
};

size_t skip_group(const Tokens& tokens, size_t i) {
    const auto match = tokens[i].match;
    return match != npos && match > i ? match + 1 : i + 1;
}

UiDeclarations find_declarations(const Tokens& tokens) {
    UiDeclarations result;
    bool view = false, suspending = false;
    for (size_t i = 0; i < tokens.size();) {
        const auto word = tokens[i].text;
        if (word == "@" && i + 1 < tokens.size()) {
            ++i;
            while (i + 2 < tokens.size() && (tokens[i + 1].text == "." || tokens[i + 1].text == "::") &&
                   tokens[i + 2].kind == SourceTokenKind::Word) i += 2;
            view |= tokens[i].text == "view";
            suspending |= tokens[i].text == "may_suspend";
            ++i;
            if (i < tokens.size() && tokens[i].text == "(") i = skip_group(tokens, i);
            continue;
        }
        if (word == "pub" || word == "extern" || tokens[i].kind == SourceTokenKind::Literal) {
            ++i;
            continue;
        }
        if ((word == "fn" || word == "struct") && i + 1 < tokens.size() &&
            tokens[i + 1].kind == SourceTokenKind::Word) {
            const auto name = tokens[i + 1].text;
            if (word == "fn" && suspending) result.suspending.emplace(name);
            auto open = i + 2;
            for (; open < tokens.size(); open = skip_group(tokens, open)) {
                const auto token = tokens[open].text;
                if (token == "{" || token == "}" || token == ";" || token == "@" || token == "pub" ||
                    token == "struct" || token == "fn" || token == "extern") break;
            }
            if (open < tokens.size() && tokens[open].text == "{" && tokens[open].match != npos) {
                const Declaration declaration{open, tokens[open].match};
                if (word == "fn" && view) result.views.push_back(declaration);
                if (word == "struct" && name.ends_with("Props")) result.props.push_back(declaration);
                i = declaration.close + 1;
            } else {
                i = open;
            }
        } else {
            ++i;
        }
        view = suspending = false;
    }
    return result;
}

std::vector<Literal> props_literals(const Tokens& tokens, const Declaration& view) {
    std::vector<Literal> literals;
    std::vector<size_t> enclosing;
    for (auto open = view.open + 1; open < view.close; ++open) {
        const auto& token = tokens[open];
        if (token.text != "{" || token.match == npos) continue;
        auto head = open - 1;
        if (tokens[head].text == "]") {
            const auto bracket = tokens[head].match;
            if (bracket == npos || bracket == 0) continue;
            head = bracket - 1;
        }
        if (head == 0 || tokens[head].kind != SourceTokenKind::Word ||
            !tokens[head].text.ends_with("Props")) continue;
        constexpr std::string_view contexts[] = {"(", "[", ",", "=", ":", "{", "return", "=>"};
        if (std::ranges::find(contexts, tokens[head - 1].text) == std::end(contexts)) continue;
        while (!enclosing.empty() && enclosing.back() < open) enclosing.pop_back();
        literals.push_back({open, token.match, head, enclosing.size() + 1});
        enclosing.push_back(token.match);
    }
    return literals;
}

std::vector<Field> collect_fields(const Tokens& tokens, size_t open, size_t close) {
    std::vector<Field> fields;
    const auto add = [&](size_t first, size_t end) {
        while (first < end && (tokens[first].text == "pub" || tokens[first].text == "mut" ||
               tokens[first].text == "own")) ++first;
        if (first == end || tokens[first].kind != SourceTokenKind::Word) return;
        if (first + 1 < end && tokens[first + 1].text == ":") fields.push_back({first, first + 2, end});
        else fields.push_back({first, first, first + 1});
    };
    auto first = open + 1;
    for (auto i = first; i < close; i = skip_group(tokens, i)) {
        if (tokens[i].text != ",") continue;
        add(first, i);
        first = i + 1;
    }
    add(first, close);
    return fields;
}

size_t find_token(const Tokens& tokens, const Field& field, std::string_view word, bool top_level) {
    for (auto i = field.first; i < field.end; i = top_level ? skip_group(tokens, i) : i + 1) {
        if (tokens[i].text == word) return i;
    }
    return npos;
}

bool keyed_list(std::string_view name) { return name == "EachProps" || name == "VirtualListProps"; }

bool has_key(const Tokens& tokens, const std::vector<Field>& fields) {
    return std::ranges::any_of(fields, [&](const auto& field) { return tokens[field.name].text == "key"; });
}

void add_warning(std::vector<Warning>& warnings, std::string_view rule, std::string_view code,
                 std::string message, const SourceToken& token, size_t length = 0) {
    warnings.push_back({rule, code, std::move(message), token.offset, length ? length : token.text.size()});
}

void lint_handlers(const Tokens& tokens, const std::vector<Field>& fields, std::vector<Warning>& warnings) {
    for (const auto& field : fields) {
        const auto& name = tokens[field.name];
        if (!name.text.starts_with("on_")) continue;
        const auto arrow = find_token(tokens, field, "->", true);
        if (arrow == npos || arrow + 1 >= field.end || tokens[arrow + 1].text == "void") continue;
        add_warning(warnings, "ui-non-void-handler", "W1222",
            "`" + std::string(name.text) + "` returns `" + std::string(tokens[arrow + 1].text) +
            "`; event handlers must return `void`. Move blocking guards into a "
            "reactive `Rx[bool]` property such as `can_pop`.", name);
    }
}

void lint_props(const Tokens& tokens, const Literal& literal, std::vector<Warning>& warnings) {
    const auto& name = tokens[literal.name_index];
    const auto fields = collect_fields(tokens, literal.open, literal.close);
    if (literal.depth > 4) {
        add_warning(warnings, "ui-max-nesting-depth", "W1220",
            "View nesting depth " + std::to_string(literal.depth) +
            " exceeds 4; extract a named private `@view` helper function.", name);
    }
    if (keyed_list(name.text) && !has_key(tokens, fields)) {
        add_warning(warnings, "ui-missing-list-key", "W1223",
            "`" + std::string(name.text) + "` requires a stable `key:` field so "
            "dynamic lists rebuild by identity.", name);
    }
    for (const auto& field : fields) {
        const auto field_name = tokens[field.name].text;
        if (field_name == "children" && !keyed_list(name.text)) {
            for (const auto loop : {"for", "while"}) {
                const auto found = find_token(tokens, field, loop, false);
                if (found == npos) continue;
                add_warning(warnings, "ui-missing-list-key", "W1223",
                    "Loop-built `children` has no stable key; use `Each` or "
                    "`VirtualList` with a `key:` field.", tokens[found]);
                break;
            }
        }
        if (field_name.starts_with("on_")) continue;
        for (const auto compute : {"match", "for", "while"}) {
            const auto found = find_token(tokens, field, compute, true);
            if (found == npos) continue;
            add_warning(warnings, "ui-inline-complex-compute", "W1221",
                "Inline `" + std::string(compute) + "` in a Props field; hoist it to "
                "`let xxx = memo(|| ...)` at the top of the `@view` function.", tokens[found]);
            break;
        }
    }
    lint_handlers(tokens, fields, warnings);
}

void load_effects(const KeelcClient& client, const fs::path& file, const fs::path& analysis, UiDeclarations& ui) {
    if (client.check(file, analysis).status != 0 || !fs::is_regular_file(analysis)) return;
    try {
        const auto bytes = read_file(analysis);
        const auto document = sema::JsonReader(bytes).read();
        if (document.at("schema").text() != "keel.analysis.v1") return;
        for (const auto& fn : document.at("functions").items()) {
            if (fn.at("effects").at("may_suspend").flag()) ui.suspending.insert(fn.at("name").text());
            for (const auto& call : fn.at("calls").items()) {
                if (!call.at("may_suspend").flag()) continue;
                const auto name = call.at("callee").text();
                const auto separator = name.find_last_of(".:");
                ui.suspending.insert(separator == npos ? name : name.substr(separator + 1));
            }
        }
    } catch (const std::runtime_error&) {
        // Untyped or older compiler output still permits lexical checks.
    }
}

std::vector<Warning> lint_source(const KeelcClient& client, const fs::path& file,
                                 const fs::path& analysis, std::string_view source) {
    if (source.find("view") == npos && source.find("Props") == npos) return {};
    const auto scanned = scan_source(source);
    const auto& tokens = scanned.tokens;
    auto declarations = find_declarations(tokens);
    if (!declarations.views.empty()) load_effects(client, file, analysis, declarations);
    std::vector<Warning> warnings;
    for (const auto& props : declarations.props)
        lint_handlers(tokens, collect_fields(tokens, props.open, props.close), warnings);
    for (const auto& view : declarations.views) {
        const auto literals = props_literals(tokens, view);
        for (const auto& literal : literals) lint_props(tokens, literal, warnings);
        for (auto i = view.open + 1; i < view.close; ++i) {
            const auto& token = tokens[i];
            const auto text = token.text;
            const auto next = tokens[i + 1].text;
            if (text == "." && i + 2 < view.close && next == "map" && tokens[i + 2].text == "(") {
                const auto containing = std::find_if(literals.rbegin(), literals.rend(), [&](const auto& literal) {
                    return literal.open < i && i < literal.close;
                });
                if (containing == literals.rend() || !keyed_list(tokens[containing->name_index].text) ||
                    !has_key(tokens, collect_fields(tokens, containing->open, containing->close))) {
                    add_warning(warnings, "ui-missing-list-key", "W1223",
                        "Dynamic `.map(...)` inside `@view` has no stable identity; use "
                        "`Each` or `VirtualList` with a `key:` field.", token, 4);
                }
            }
            const bool known = next == "(" && (text == "sleep" || declarations.suspending.contains(text));
            const bool io = next == "." && (text == "http" || text == "fs" || text == "sql");
            if (known || io || text == "await" || (text == "@" && next == "may_suspend")) {
                add_warning(warnings, "ui-suspending-view", "W1224",
                    "`@view` functions must not suspend or block; move `" + std::string(text) +
                    "` into a non-view task and update the view through a signal.", token);
            }
        }
    }
    std::ranges::stable_sort(warnings, {}, &Warning::offset);
    return warnings;
}

std::string warning_json(const Warning& warning, std::string_view file, const std::vector<size_t>& lines) {
    using obs::JsonValue;
    const auto line = std::upper_bound(lines.begin(), lines.end(), warning.offset);
    const auto line_number = static_cast<size_t>(line - lines.begin());
    const auto col = warning.offset - *(line - 1) + 1;
    return JsonValue::object({
        {"rule", JsonValue::string(std::string(warning.rule))},
        {"code", JsonValue::string(std::string(warning.code))},
        {"message", JsonValue::string(warning.message)}, {"severity", JsonValue::string("warning")},
        {"file", JsonValue::string(std::string(file))},
        {"offset", JsonValue::integer(warning.offset)}, {"length", JsonValue::integer(warning.length)},
        {"line", JsonValue::integer(line_number)}, {"col", JsonValue::integer(col)},
        {"end_line", JsonValue::integer(line_number)}, {"end_col", JsonValue::integer(col + warning.length)},
        {"fixable", JsonValue::boolean(false)}, {"fix_title", JsonValue::string({})},
        {"ack_status", JsonValue::string("unacked")},
    }).serialize();
}

using WarningKey = std::tuple<std::string, std::string, size_t, size_t>;

void print_lint(const Json& diagnostic) {
    const auto file = fs::path(diagnostic.at("file").text());
    const auto relative = file.lexically_relative(fs::current_path());
    const auto shown = !relative.empty() && *relative.begin() != ".." ? relative : file;
    std::cout << shown.generic_string() << ':' << diagnostic.at("line").number<size_t>().value_or(0) << ':'
              << diagnostic.at("col").number<size_t>().value_or(0) << ": "
              << diagnostic.at("severity").text() << '[' << diagnostic.at("code").text() << ']';
    if (const auto rule = diagnostic.at("rule").text(); !rule.empty()) std::cout << ' ' << rule;
    std::cout << ": " << diagnostic.at("message").text() << '\n';
}

} // namespace

int run_lint(const KeelcClient& client, const Arguments& args) {
    constexpr auto usage = "usage: keel-ui lint [file|dir|./...] [--format=json] [--deny-warnings]\n";
    Arguments command{"lint", "--format=json"};
    bool json = false, deny_warnings = false;
    for (size_t i = 0; i < args.size(); ++i) {
        const auto& arg = args[i];
        if (arg == "--help" || arg == "-h") {
            std::cout << usage;
            return 0;
        }
        if (arg == "--format=json" || arg == "--json") json = true;
        else if (arg == "--format" && i + 1 < args.size() && args[i + 1] == "json") {
            json = true;
            ++i;
        } else {
            deny_warnings |= arg == "--deny-warnings";
            command.push_back(arg);
            if (arg == "--") {
                command.insert(command.end(), args.begin() + i + 1, args.end());
                break;
            }
        }
    }
    const auto base = client.run(command);
    std::cerr << base.err;
    Json report;
    try {
        report = sema::JsonReader(base.out).read();
        if (!std::holds_alternative<Json::Object>(report.value) ||
            !std::holds_alternative<Json::Array>(report.at("targets").value) ||
            !std::holds_alternative<Json::Array>(report.at("warnings").value))
            throw std::runtime_error("expected a lint report");
    } catch (const std::runtime_error& error) {
        std::cout << base.out;
        if (base.status == 0) std::cerr << "keel-ui: " << error.what() << '\n';
        return base.status != 0 ? base.status : 2;
    }

    std::set<WarningKey> seen;
    std::vector<std::string> warnings;
    for (const auto& warning : report.at("warnings").items()) {
        warnings.emplace_back(warning.source);
        seen.emplace(warning.at("file").text(), warning.at("code").text(),
                     warning.at("offset").number<size_t>().value_or(npos),
                     warning.at("length").number<size_t>().value_or(0));
    }
    const auto core_count = warnings.size();
    const ScratchDirectory scratch;
    const auto analysis = scratch.path() / "analysis.json";
    for (const auto& target : report.at("targets").items()) {
        const auto file = target.at("path").text();
        const auto source = read_file(file);
        const auto local = lint_source(client, file, analysis, source);
        if (local.empty()) continue;
        std::vector<size_t> lines{0};
        for (size_t i = 0; i < source.size(); ++i) {
            if (source[i] == '\n') lines.push_back(i + 1);
        }
        for (const auto& warning : local) {
            if (seen.emplace(file, std::string(warning.code), warning.offset, warning.length).second)
                warnings.push_back(warning_json(warning, file, lines));
        }
    }

    const auto& errors = report.at("errors").items();
    if (json) {
        const auto& members = std::get<Json::Object>(report.value);
        std::cout << '{';
        bool comma = false;
        for (const auto& [name, value] : members) {
            if (name == "warnings" || name == "warning_count" || name == "clean") continue;
            if (comma) std::cout << ',';
            comma = true;
            std::cout << obs::json_quote(name) << ':' << value.source;
        }
        if (comma) std::cout << ',';
        std::cout << "\"warning_count\":" << warnings.size() << ",\"clean\":"
                  << (warnings.size() == core_count && report.at("clean").flag() ? "true" : "false")
                  << ",\"warnings\":[";
        for (size_t i = 0; i < warnings.size(); ++i) {
            if (i) std::cout << ',';
            std::cout << warnings[i];
        }
        std::cout << "]}\n";
    } else {
        for (const auto& error : errors) print_lint(error);
        for (const auto& warning : warnings) print_lint(sema::JsonReader(warning).read());
        std::cout << "lint: checked " << report.at("targets").items().size() << " target(s), "
                  << errors.size() << " error(s), " << warnings.size() << " warning(s), "
                  << report.at("acked_count").number<size_t>().value_or(0) << " acknowledged\n";
    }
    if (base.status != 0) return base.status;
    return !errors.empty() || (deny_warnings && warnings.size() > core_count) ? 1 : 0;
}

} // namespace keel::ui_tool
