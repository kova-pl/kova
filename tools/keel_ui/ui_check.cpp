#include "ui_check.hpp"

#include <set>

namespace keel::ui_tool {
namespace {

using namespace detail;
using view_backend::SourceSpan;

struct Scope {
    std::set<std::string, std::less<>> parameters;
    std::map<std::string, std::string, std::less<>> local_types;
    std::map<std::string, const Json*, std::less<>> values;
};

bool external_place(const Json& place, const Scope& scope, bool projected = false) {
    const auto op = operand(place, 0).text();
    if (op == "var") {
        const auto name = operand(place, 1).text();
        if (scope.parameters.contains(name)) return true;
        const auto local = scope.local_types.find(name);
        if (local == scope.local_types.end()) return true;
        const auto& type = local->second;
        return projected && (type.starts_with("ref:") || type.starts_with("ptr_mut:")
                          || type.starts_with("slice_mut:"));
    }
    if (op == "field" || op == "deref" || op == "SLICE_BYTE" || op == "SLICE_INDEX"
        || op == "ARRAY_INDEX" || op == "index" || op == "REF_ADDR" || op == "PTR_PLACE")
        return external_place(operand(place, 1), scope, true);
    return op == "global" || op == "GLOBAL";
}

class Policy {
public:
    explicit Policy(const Json& document) {
        for (auto table : {"symbols", "functions"}) {
            for (const auto& function : document.at(table).items()) {
                functions_[function.at("link_name").text()] = &function;
                identities_[function.at("qualified_name").text()] = &function;
            }
        }
    }

    void check(const Json& view) {
        const auto* marker = annotation(view, "view", "x.ui.view");
        if (!marker) return;
        span_ = source_span(view.at("span"));
        if (span_.file.empty()) span_ = source_span(marker->at("span"));
        checked_closures_.clear();
        if (const auto* effects = annotation(view, "effects_of"))
            add("E0802", "`@view` requires unconditional `@no_suspend`", source_span(effects->at("span")));
        check_function(view, {}, false);
    }

    std::vector<Diagnostic> diagnostics;

private:
    void add(std::string code, std::string message, SourceSpan span = {}) {
        diagnostics.push_back(diagnostic(std::move(code), std::move(message), span.file.empty() ? span_ : span));
    }

    void subset(std::string operation, SourceSpan span = {}) {
        add("E_UI_VIEW_SUBSET", "`@view` function cannot contain " + operation, std::move(span));
    }

    void check_function(const Json& function, Scope scope, bool closure) {
        const auto& effects = function.at("effects");
        const auto& calls = function.at("calls").items();
        if (effects.at("may_suspend").flag()) {
            bool found = false;
            for (const auto& call : calls) {
                if (!call.at("may_suspend").flag()) continue;
                add("E_UI_SUSPENDING_VIEW", "`@view` function cannot call suspendable function `"
                    + call.at("callee").text("<indirect>") + "`", source_span(call.at("span")));
                found = true;
            }
            if (!found) add("E_UI_SUSPENDING_VIEW", "`@view` function may suspend");
        }
        struct Effect { const char* flag; const char* spans; const char* operation; };
        for (const auto& effect : {
            Effect{"has_while", "while_spans", "a while loop"},
            Effect{"has_unsafe", "unsafe_spans", "an unsafe block"},
            Effect{"has_extern_c", "extern_spans", "a call to an extern C function"},
        }) {
            if (!effects.at(effect.flag).flag()) continue;
            const auto& spans = effects.at(effect.spans).items();
            if (spans.empty()) subset(effect.operation);
            for (const auto& span : spans) subset(effect.operation, source_span(span));
        }

        const auto& body = function.at("kir_body").items();
        const auto& header = operand(function.at("kir_body"), 0).items();
        for (const auto& param : function.at("params").items())
            scope.parameters.insert(param.at("name").text());
        for (size_t i = 3; i < header.size(); ++i) {
            const auto param = header[i].text();
            const auto colon = param.find(':');
            if (colon == std::string::npos) continue;
            const auto name = param.substr(0, colon);
            const auto type = param.substr(colon + 1);
            if (closure) scope.local_types[name] = type;
            else scope.parameters.insert(name);
        }
        for (size_t i = 1; i < body.size(); ++i) visit(body[i], scope);
        for (const auto& call : calls) {
            if (writes_external(call, scope))
                subset("a write to external mutable state", source_span(call.at("span")));
        }
    }

    bool writes_external(const Json& call, const Scope& scope) const {
        const auto identity = call.at("callee").text();
        const auto link = call.at("link_name").text();
        if (identity.starts_with("x.ui.WriteCtx.") && link.ends_with(".$place")) return true;
        auto found = identities_.find(identity);
        if (found == identities_.end()) return false;
        const auto& term = call.at("term");
        const auto& params = found->second->at("params").items();
        for (size_t i = 0; i < params.size(); ++i) {
            const auto type = params[i].at("type").text();
            if ((type.starts_with("ref mut ") || type.starts_with("mut "))
                && (type.ends_with("WriteCtx") || external_place(operand(term, i + 2), scope, true)))
                return true;
        }
        return link.ends_with(".$place") && external_place(operand(term, 2), scope, true);
    }

    void check_closure(const Json& term, const Scope& scope) {
        const auto op = operand(term, 0).text();
        if (op == "var") {
            const auto it = scope.values.find(operand(term, 1).text());
            if (it != scope.values.end() && it->second != &term
                && operand(*it->second, 0).text() != "var")
                check_closure(*it->second, scope);
            return;
        }
        if (op != "CLOSURE" && op != "FN_ADDR") return;
        for (size_t i = 2; i < term.items().size(); ++i) {
            const auto target = operand(term, i).text();
            if (!target.starts_with("$closure.")) continue;
            const auto function = functions_.find(target);
            if (function != functions_.end() && checked_closures_.insert(target).second)
                check_function(*function->second, scope, true);
            return;
        }
    }

    void visit(const Json& term, Scope& scope) {
        const auto op = operand(term, 0).text();
        if (op == "CLOSURE" || op == "FN_ADDR") return;
        if ((op == "set" || op == "SET") && external_place(operand(term, 1), scope))
            subset("a write to external mutable state");
        if ((op == "update" || op == "UPDATE") && external_place(operand(term, 2), scope))
            subset("a write to external mutable state");
        if (op == "call") {
            const auto link = operand(term, 1).text();
            if (link.starts_with("$impl.Rx.bind$")) check_closure(operand(term, 4), scope);
            if (link == "memo" || link.ends_with(".memo")) check_closure(operand(term, 2), scope);
        }
        if (op == "struct" || op == "struct_spread") {
            const auto type = operand(term, 1).text();
            for (size_t i = op == "struct" ? 2 : 3; i + 1 < term.items().size(); i += 2) {
                const auto field = operand(term, i).text();
                if ((type == "WhenProps" && (field == "then_view=" || field == "else_view="))
                    || (type.starts_with("EachProps") && field == "render=")
                    || (type.starts_with("VirtualListProps") && field == "render_row="))
                    check_closure(operand(term, i + 1), scope);
            }
        }
        for (const auto& child : term.items()) visit(child, scope);
        if (op == "LET" || op == "let") {
            const auto name = operand(term, 1).text();
            scope.local_types[name] = operand(term, 2).text();
            scope.values[name] = &operand(term, 3);
        }
    }

    SourceSpan span_;
    std::set<std::string, std::less<>> checked_closures_;
    std::map<std::string, const Json*, std::less<>> functions_, identities_;
};

} // namespace

std::vector<Diagnostic> check_ui_policy(const sema::Json& analysis_doc) {
    Policy policy(analysis_doc);
    for (const auto& function : analysis_doc.at("functions").items()) policy.check(function);
    return std::move(policy.diagnostics);
}

} // namespace keel::ui_tool
