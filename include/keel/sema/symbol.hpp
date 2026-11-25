#pragma once

#include "keel/sema/annotation.hpp"
#include "keel/common/source.hpp"
#include "keel/sema/type.hpp"

#include <optional>
#include <string>
#include <string_view>
#include <unordered_map>
#include <vector>

namespace keel::sema {

struct VarSymbol {
    std::string name;
    SemTypeId type = kInvalidType;
    bool is_mut = false;
    Span span{};
    size_t scope_depth = 0;
    size_t ref_scope = 0;
    size_t lint_binding = 0;
};

struct FnSymbol {
    std::string name;
    std::vector<std::string> param_names;
    std::vector<SemTypeId> param_types;
    SemTypeId ret_type = kInvalidType;
    bool is_builtin = false;
    bool is_pub = true;
    std::string defining_pkg;
    Span span{};
    uint8_t effects = 0;
    bool is_extern = false;
    std::string extern_abi;
    std::vector<bool> param_moves;
    bool from_metadata = false;
    std::vector<bool> param_mut{};
    LifecycleAnnotations lifecycle{};
};

class SymbolTable {
public:
    SymbolTable() { push_scope(); }

    void push_scope() { var_scopes_.emplace_back(); }
    void pop_scope() {
        if (var_scopes_.size() > 1) var_scopes_.pop_back();
    }

    [[nodiscard]] size_t scope_depth() const noexcept { return var_scopes_.size() - 1; }

    void define_var(VarSymbol sym) {
        sym.scope_depth = scope_depth();
        var_scopes_.back()[sym.name] = std::move(sym);
    }

    [[nodiscard]] const VarSymbol* lookup_var(std::string_view name) const noexcept {
        for (auto it = var_scopes_.rbegin(); it != var_scopes_.rend(); ++it) {
            if (auto f = it->find(std::string(name)); f != it->end()) {
                return &f->second;
            }
        }
        return nullptr;
    }

    [[nodiscard]] bool has_suspended_borrow(const TypePool& types) const {
        return std::ranges::any_of(var_scopes_, [&](const auto& scope) {
            return std::ranges::any_of(scope, [&](const auto& entry) {
                const auto& binding = entry.second;
                return binding.ref_scope || types.contains_view(binding.type) ||
                       (binding.is_mut && types.contains_ref(binding.type));
            });
        });
    }

    void set_ref_scope(std::string_view name, size_t depth) {
        for (auto it = var_scopes_.rbegin(); it != var_scopes_.rend(); ++it) {
            if (auto found = it->find(std::string(name)); found != it->end()) {
                found->second.ref_scope = depth;
                return;
            }
        }
    }

    void define_fn(FnSymbol sym) {
        fns_[sym.name] = std::move(sym);
    }

    [[nodiscard]] const FnSymbol* lookup_fn(std::string_view name) const noexcept {
        if (auto f = fns_.find(std::string(name)); f != fns_.end()) {
            return &f->second;
        }
        return nullptr;
    }

    void define_type(std::string name, SemTypeId id) {
        named_types_[std::move(name)] = id;
    }

    [[nodiscard]] std::optional<SemTypeId> lookup_type(std::string_view name) const noexcept {
        if (auto f = named_types_.find(std::string(name)); f != named_types_.end()) {
            return f->second;
        }
        return std::nullopt;
    }

    [[nodiscard]] const std::unordered_map<std::string, FnSymbol>& all_fns() const noexcept { return fns_; }
    [[nodiscard]] const std::unordered_map<std::string, SemTypeId>& all_types() const noexcept {
        return named_types_;
    }

private:
    std::vector<std::unordered_map<std::string, VarSymbol>> var_scopes_;
    std::unordered_map<std::string, FnSymbol> fns_;
    std::unordered_map<std::string, SemTypeId> named_types_;
};

}  // namespace keel::sema
