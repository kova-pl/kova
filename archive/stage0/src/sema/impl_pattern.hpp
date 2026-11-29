#pragma once

#include <string>
#include <string_view>
#include <unordered_map>
#include <vector>

namespace keel::sema {

struct ImplPattern {
    std::string constructor;
    std::vector<ImplPattern> arguments;
    bool variable = false;
};

inline ImplPattern parse_impl_pattern(std::string_view text, char side, size_t depth = 0) {
    while (text.starts_with(' ')) text.remove_prefix(1);
    while (text.ends_with(' ')) text.remove_suffix(1);
    if (text.starts_with('$')) return {side + std::string(text), {}, true};
    if (depth >= 128) return {std::string(text), {}};
    for (const std::string_view prefix : {"ref mut", "ref frozen", "ref"}) {
        if (text.starts_with(std::string(prefix) + " "))
            return {std::string(prefix), {parse_impl_pattern(text.substr(prefix.size() + 1), side, depth + 1)}};
    }
    const auto bracket = text.find('[');
    if (bracket == std::string_view::npos || !text.ends_with(']')) return {std::string(text), {}};
    ImplPattern root{std::string(text.substr(0, bracket)), {}};
    size_t argument = bracket + 1;
    int nesting = 0;
    for (size_t i = argument; i < text.size(); ++i) {
        const char ch = text[i];
        if (i == text.size() - 1 || (ch == ',' && nesting == 0)) {
            root.arguments.push_back(parse_impl_pattern(text.substr(argument, i - argument), side, depth + 1));
            argument = i + 1;
        } else if (ch == '[' || ch == '(') {
            ++nesting;
        } else if (ch == ']' || ch == ')') {
            --nesting;
        }
    }
    return root;
}

class ImplUnification {
public:
    bool unify(const ImplPattern& lhs, const ImplPattern& rhs) {
        const auto& left = resolve(lhs);
        const auto& right = resolve(rhs);
        if (left.variable && right.variable && left.constructor == right.constructor) return true;
        if (left.variable) return bind(left, right);
        if (right.variable) return bind(right, left);
        if (left.constructor != right.constructor || left.arguments.size() != right.arguments.size()) return false;
        for (size_t i = 0; i < left.arguments.size(); ++i) {
            if (!unify(left.arguments[i], right.arguments[i])) return false;
        }
        return true;
    }

private:
    std::unordered_map<std::string, const ImplPattern*> bindings_;

    const ImplPattern& resolve(const ImplPattern& pattern) const {
        if (!pattern.variable) return pattern;
        if (auto bound = bindings_.find(pattern.constructor); bound != bindings_.end()) return resolve(*bound->second);
        return pattern;
    }

    bool occurs(std::string_view variable, const ImplPattern& pattern) const {
        const auto& term = resolve(pattern);
        if (term.variable) return term.constructor == variable;
        for (const auto& argument : term.arguments) if (occurs(variable, argument)) return true;
        return false;
    }

    bool bind(const ImplPattern& variable, const ImplPattern& term) {
        if (occurs(variable.constructor, term)) return false;
        bindings_.emplace(variable.constructor, &term);
        return true;
    }
};

inline bool impl_heads_overlap(std::string_view lhs, std::string_view rhs) {
    if (lhs == rhs) return true;
    if (lhs.find('$') == std::string_view::npos && rhs.find('$') == std::string_view::npos) return false;
    const auto left = parse_impl_pattern(lhs, 'L');
    const auto right = parse_impl_pattern(rhs, 'R');
    return ImplUnification{}.unify(left, right);
}

}  // namespace keel::sema
