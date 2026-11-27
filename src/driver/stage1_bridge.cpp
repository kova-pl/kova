#include "keel/driver/stage1_bridge.hpp"

#include "keel/sema/json.hpp"
#include "keel/sema/bmeta.hpp"
#include "keel/codegen/llvm_backend.hpp"
#include "keel/ir/analysis.hpp"

#include <algorithm>
#include <atomic>
#include <map>
#include <set>
#include <tuple>
#include <filesystem>
#include <string_view>
#include <unordered_map>

namespace {

namespace fs = std::filesystem;
using keel::sema::Json;
using keel::sema::JsonReader;

std::atomic<keel_stage1_analyze_fn> stage1_analyzer{nullptr};

// The Stage-1 subset cannot spell a C function-pointer type, so the generated
// analyzer is also reachable through the symbol it emits for the capture-free
// `stage1_analyze_snapshot` function. Keep the weak reference optional: the
// private bootstrap and standalone tool tests must not gain a fake analyzer.
#if defined(__GNUC__) || defined(__clang__)
extern "C" __attribute__((weak))
const char* keel_fn_stage1_analyze_snapshot(const char*, int64_t, int64_t) {
    return nullptr;
}

extern "C" __attribute__((weak)) int64_t keel_fn_stage1_analyzer_available() {
    return 0;
}

extern "C" __attribute__((weak))
const char* keel_fn_stage1_format_source(const char*, const char*) {
    return nullptr;
}

extern "C" __attribute__((weak)) int64_t keel_fn_stage1_format_available() {
    return 0;
}
#endif

keel_stage1_analyze_fn linked_analyzer() {
#if defined(__GNUC__) || defined(__clang__)
    return &keel_fn_stage1_analyze_snapshot;
#else
    return nullptr;
#endif
}

keel_stage1_analyze_fn effective_analyzer() {
    if (const auto registered = stage1_analyzer.load(std::memory_order_acquire)) return registered;
    return linked_analyzer();
}

struct OverlayView {
    std::unordered_map<std::string, std::string> files;

    explicit OverlayView(const keel::driver::ModuleLoader::Overlay& source) {
        files.reserve(source.size());
        for (const auto& [path, text] : source) files.emplace(normalize(path), text);
    }

    static std::string normalize(std::string_view path) {
        if (path.empty()) return {};
        std::error_code error;
        fs::path value(path);
        auto absolute = fs::absolute(value, error);
        if (error) absolute = value;
        auto canonical = fs::weakly_canonical(absolute, error);
        if (error) canonical = absolute.lexically_normal();
        return canonical.generic_string();
    }

    [[nodiscard]] const std::string* find(std::string_view path) const {
        if (path.empty()) return nullptr;
        const auto found = files.find(normalize(path));
        return found == files.end() ? nullptr : &found->second;
    }
};

OverlayView* overlay(int64_t handle) {
    return reinterpret_cast<OverlayView*>(static_cast<uintptr_t>(handle));
}

int64_t integer(const Json& value, std::string_view key, int64_t fallback = 0) {
    return value.at(key).number<int64_t>().value_or(fallback);
}

bool boolean(const Json& value, std::string_view key, bool fallback = false) {
    const auto& field = value.at(key);
    if (std::holds_alternative<bool>(field.value)) return field.flag();
    return fallback;
}

std::vector<std::string> strings(const Json& value, std::string_view key) {
    std::vector<std::string> result;
    for (const auto& item : value.at(key).items()) result.push_back(item.text());
    return result;
}

using namespace keel::ir;

std::string json_quote(std::string_view value) {
    constexpr char hex[] = "0123456789abcdef";
    std::string out = "\"";
    for (const unsigned char ch : value) {
        if (ch < 32) {
            out += "\\u00";
            out += hex[ch >> 4];
            out += hex[ch & 15];
        } else {
            if (ch == '"' || ch == '\\') out += '\\';
            out += static_cast<char>(ch);
        }
    }
    return out + '"';
}

class JsonRecords {
public:
    void add(std::string value) {
        if (!records_.empty()) records_ += ',';
        records_ += value;
    }

    std::string array() const { return "[" + records_ + "]"; }

private:
    std::string records_;
};

const char* json_bool(bool value) { return value ? "true" : "false"; }

struct BodyFacts {
    bool allocates = false;
    bool suspends = false;
    bool impure = false;
    bool evacuates = false;
    bool may_cold_err = false;
    std::set<std::string> dependencies;
    JsonRecords allocations;

    bool merge(const BodyFacts& source) {
        const auto before = std::tuple{allocates, suspends, impure, evacuates, may_cold_err};
        allocates |= source.allocates;
        suspends |= source.suspends;
        impure |= source.impure;
        evacuates |= source.evacuates;
        may_cold_err |= source.may_cold_err;
        return before != std::tuple{allocates, suspends, impure, evacuates, may_cold_err};
    }
};

bool baseline_output(std::string_view name) {
    return name == "println" || name == "print_str" || name == "print_i64" ||
        name == "print_bool" || name == "print_f64";
}

class SnapshotBody {
public:
    SnapshotBody(const IrModule& module, const keel::codegen::KirSourceLocationTable& locations,
                 const Json& functions, const Json& keys)
        : module_(module), locations_(locations) {
        for (const auto& function : functions.items())
            declarations_.emplace(function.at("link").text(), &function);
        for (const auto& key : keys.items())
            slots_.emplace(key.at("id").text(), key.at("name").text());
    }

    std::string render() {
        for (const auto& function : module_.functions) {
            if (function.is_extern) continue;
            function_ = function.name;
            scopes_.clear();
            facts_.try_emplace(function_);
            const auto* declaration = lookup(function_);
            facts_.at(function_).suspends = declaration && boolean(*declaration, "suspends");
            facts_.at(function_).evacuates = declaration && boolean(*declaration, "evacuates");
            line_ = declaration ? static_cast<int>(integer(*declaration, "line")) : 0;
            const auto location = locations_.functions.find(function_);
            for (size_t i = 0; i < function.body.size(); ++i) {
                if (location != locations_.functions.end() && i < location->second.instructions.size()) {
                    if (const auto line = location->second.instructions[i].line) line_ = static_cast<int>(line);
                }
                stmt(*function.body[i]);
            }
        }
        bool changed;
        do {
            changed = false;
            for (auto& [_, facts] : facts_) {
                for (const auto& dependency : facts.dependencies) {
                    if (const auto found = facts_.find(dependency); found != facts_.end())
                        changed |= facts.merge(found->second);
                }
            }
        } while (changed);
        JsonRecords effects;
        for (const auto& [name, facts] : facts_) {
            effects.add("{\"function\":" + json_quote(display(name)) +
                ",\"may_allocate\":" + json_bool(facts.allocates) +
                ",\"may_suspend\":" + json_bool(facts.suspends) +
                ",\"has_side_effects\":" + json_bool(facts.impure) +
                ",\"may_evacuate\":" + json_bool(facts.evacuates) +
                ",\"may_cold_err\":" + json_bool(facts.may_cold_err) +
                ",\"allocations\":" + facts.allocations.array() + "}");
        }

        keel::DiagEngine diagnostics;
        const auto managers = TirAnalyzer(diagnostics).analyze(module_).mgr_graph;
        std::set<std::string> roles;
        for (const auto& hold : managers.edges) {
            roles.insert(hold.holder_role);
            roles.insert(hold.target_role);
            edge("manager:" + hold.holder_role, "manager:" + hold.target_role,
                 display(hold.fn_name), hold.is_unknown ? "unknown" : "may-hold", hold.field_name);
        }
        for (const auto& role : roles) node("manager:" + role, "", "manager", role);
        return ",\"body_facts_available\":true,\"call_graph\":" + calls_.array() +
            ",\"context_uses\":" + context_.array() + ",\"mgr_graph\":{\"nodes\":" +
            nodes_.array() + ",\"edges\":" + edges_.array() +
            "},\"inferred_effects\":" + effects.array();
    }

private:
    const Json* lookup(std::string_view name) const {
        if (name.ends_with(".$place")) name.remove_suffix(7);
        const auto found = declarations_.find(name);
        return found == declarations_.end() ? nullptr : found->second;
    }

    std::string display(std::string_view name) const {
        if (const auto* declaration = lookup(name)) return declaration->at("name").text();
        return std::string(name);
    }

    std::string slot_name(uint64_t id) const {
        static constexpr std::string_view builtin[] = {
            "ctx", "io", "clock", "rng", "fs", "net", "deadline", "budget", "trace", "mem", "task", "err"
        };
        if (id < std::size(builtin)) return std::string(builtin[id]);
        const auto key = std::to_string(id);
        const auto found = slots_.find(key);
        return found == slots_.end() ? key : found->second;
    }

    std::string operand(const IrExprPtr& value) const {
        if (!value) return {};
        if (const auto* var = std::get_if<IrVar>(&value->kind)) {
            auto name = var->name;
            const auto suffix = name.find_first_of("$.");
            if (suffix != std::string::npos && suffix > 0) name.resize(suffix);
            return name;
        }
        if (const auto* field = std::get_if<IrField>(&value->kind))
            return operand(field->base) + "." + field->field;
        if (const auto* cast = std::get_if<IrCast>(&value->kind)) return operand(cast->expr);
        if (const auto* addr = std::get_if<IrFnAddr>(&value->kind)) return display(addr->target);
        return keel::sema::spell_type(*module_.types, value->type);
    }

    void use(std::string_view slot, std::string_view operation, std::string_view manager = {}) {
        const auto record = "{\"function\":" + json_quote(display(function_)) +
            ",\"slot\":" + json_quote(slot) + ",\"operation\":" + json_quote(operation) +
            ",\"manager\":" + json_quote(manager) + "}";
        if (seen_context_.insert(record).second) context_.add(record);
        if (operation == "read") facts_.at(function_).impure = true;
    }

    void call(std::string_view target, std::string_view kind, bool follows = true) {
        const auto record = "{\"caller\":" + json_quote(display(function_)) +
            ",\"callee\":" + json_quote(display(target)) + ",\"kind\":" + json_quote(kind) +
            ",\"line\":" + std::to_string(line_) + "}";
        if (seen_calls_.insert(record).second) calls_.add(record);
        if (!follows) return;
        auto& facts = facts_.at(function_);
        if (definitions_.contains(target)) {
            facts.dependencies.emplace(target);
            return;
        }
        if (target == "keel_cold_err_new" || target == "keel_cold_err_from_report" ||
            target == "keel_cold_err_context" || target == "keel_cold_err_with_field") {
            facts.may_cold_err = true;
        } else if (target == "keel_bytes_evacuate") {
            facts.evacuates = true;
        } else {
            static constexpr std::string_view known_runtime[] = {
                "keel_cold_err_code", "keel_cold_err_message", "keel_cold_err_root_code",
                "keel_cold_err_root_message", "keel_cold_err_depth", "keel_cold_err_has_code",
                "keel_cold_err_format_chain", "keel_cold_err_free", "keel_cold_err_live_count",
                "malloc", "calloc", "realloc", "keel_arena_create", "keel_arena_alloc",
                "keel_mem_alloc", "keel_mem_current", "keel_str_concat", "keel_trap",
            };
            if (!baseline_output(target) && std::ranges::find(known_runtime, target) == std::end(known_runtime))
                mark_opaque_effects();
        }
    }

    void node(std::string_view id, std::string_view function, std::string_view kind, std::string_view name) {
        if (!seen_nodes_.emplace(id).second) return;
        nodes_.add("{\"id\":" + json_quote(id) + ",\"function\":" + json_quote(function) +
            ",\"kind\":" + json_quote(kind) + ",\"name\":" + json_quote(name) + "}");
    }

    void edge(std::string_view from, std::string_view to, std::string_view function,
              std::string_view kind, std::string_view field = {}) {
        edges_.add("{\"from\":" + json_quote(from) + ",\"to\":" + json_quote(to) +
            ",\"function\":" + json_quote(function) + ",\"kind\":" + json_quote(kind) +
            ",\"field\":" + json_quote(field) + "}");
    }

    std::string boundary(std::string_view kind, std::string_view name) {
        const auto function = display(function_);
        const auto root = "fn:" + function;
        const auto id = root + ":scope:" + std::to_string(next_scope_++);
        node(root, function, "function", function);
        node(id, function, kind, name);
        edge(scopes_.empty() ? root : scopes_.back(), id, function, "contains");
        return id;
    }

    void allocation(std::string_view kind, bool managed) {
        auto& facts = facts_.at(function_);
        facts.allocates = true;
        facts.allocations.add("{\"kind\":" + json_quote(kind) + ",\"line\":" + std::to_string(line_) +
            ",\"in_loop\":" + json_bool(loop_depth_ != 0) +
            ",\"managed\":" + json_bool(managed || mem_depth_ != 0) + "}");
    }

    void guarantees(const std::vector<std::string>& effects) {
        auto& facts = facts_.at(function_);
        facts.allocates |= std::ranges::find(effects, "no_alloc") == effects.end();
        facts.suspends |= std::ranges::find(effects, "no_suspend") == effects.end();
        facts.impure |= std::ranges::find(effects, "pure") == effects.end();
    }

    void mark_opaque_effects() {
        // The function-type contract cannot rule out either effect.
        auto& facts = facts_.at(function_);
        facts.evacuates = true;
        facts.may_cold_err = true;
    }

    void indirect(const IrExprPtr& target) {
        if (!target) return;
        const IrExpr* callable = target.get();
        if (const auto* closure = std::get_if<IrCall>(&callable->kind);
            closure && closure->callee == "$kir.closure.make" && !closure->args.empty()) {
            callable = closure->args.front().get();
        }
        if (const auto* address = std::get_if<IrFnAddr>(&callable->kind)) {
            call(address->target, "indirect");
            return;
        }
        call(operand(target), "indirect", false);
        mark_opaque_effects();
        const auto* signature = module_.types->function(callable->type);
        auto& facts = facts_.at(function_);
        facts.allocates |= !signature || !(signature->effects & keel::NoAlloc);
        facts.suspends |= !signature || !(signature->effects & keel::NoSuspend);
        facts.impure |= !signature || !(signature->effects & keel::Pure);
    }

    void direct(const IrCall& value) {
        const auto& name = value.callee;
        // The KIR reader represents managed closure construction and dispatch
        // as typed intrinsics. Only invocation contributes a call edge.
        if (name == "$kir.closure.make") return;
        if (name == "$kir.closure.invoke" && !value.args.empty()) {
            indirect(value.args.front());
            return;
        }
        if (name.starts_with("$kir.")) {
            if (name == "$kir.storage.alloc") allocation("new", false);
            if (name == "$kir.storage.store" || name == "$kir.array.set" || name == "$kir.assert")
                facts_.at(function_).impure = true;
            return;
        }
        const auto* declaration = lookup(name);
        call(name, declaration && boolean(*declaration, "method") ? "method" : "direct");
        if (!definitions_.contains(name)) {
            // Baseline runtime builtins have no source declaration.
            if (baseline_output(name)) {
                facts_.at(function_).impure = true;
            } else if (declaration) {
                guarantees(strings(*declaration, "effects"));
            } else {
                guarantees({});
            }
        }
        if (name == "malloc" || name == "calloc" || name == "realloc" ||
            name == "keel_arena_create" || name == "keel_arena_alloc" || name == "keel_mem_alloc")
            allocation(name, name == "keel_arena_alloc" || name == "keel_mem_alloc");
        if (name == "keel_mem_current") use("mem", "read");
        if (name == "keel_err_mgr_push") {
            use("err", "bind");
            scopes_.push_back(boundary("scope", "err"));
        }
        if (name == "keel_err_mgr_pop" && !scopes_.empty()) scopes_.pop_back();
        if (name == "keel_island_get_root" && !value.args.empty())
            scopes_.push_back(boundary("island", operand(value.args.front())));
        if (name == "keel_rt_trap_try_call" && !value.args.empty()) {
            if (const auto* target = std::get_if<IrFnAddr>(&value.args.front()->kind))
                call(target->target, "direct");
        }
    }

    void exprs(const std::vector<IrExprPtr>& values) {
        for (const auto& value : values) expr(value);
    }

    void stmts(const std::vector<IrStmtPtr>& values) {
        for (const auto& value : values) stmt(*value);
    }

    void stmt(const IrStmt& statement) {
        std::visit([&](const auto& value) {
            using T = std::decay_t<decltype(value)>;
            if constexpr (requires { value.init; }) expr(value.init);
            if constexpr (requires { value.expr; }) expr(value.expr);
            if constexpr (requires { value.value; }) expr(value.value);
            if constexpr (requires { value.target; }) {
                expr(value.target);
                if (value.target && !std::holds_alternative<IrVar>(value.target->kind))
                    facts_.at(function_).impure = true;
            }
            if constexpr (requires { value.stmts; }) stmts(value.stmts);
            if constexpr (requires { value.cond; }) expr(value.cond);
            if constexpr (requires { value.then_stmts; }) {
                stmts(value.then_stmts);
                stmts(value.else_stmts);
            }
            if constexpr (std::is_same_v<T, IrForRange>) {
                expr(value.start);
                expr(value.end);
            }
            if constexpr (std::is_same_v<T, IrForRange> || std::is_same_v<T, IrWhile>) {
                ++loop_depth_;
                stmts(value.body);
                --loop_depth_;
            }
        }, statement.kind);
    }

    void with(const IrWithExpr& scope) {
        const auto depth = scopes_.size();
        expr(scope.island_handle);
        if (scope.island_handle) scopes_.push_back(boundary("island", operand(scope.island_handle)));
        auto bind_mem = [&] {
            if (!scope.mem_push || std::holds_alternative<IrVoidLit>(scope.mem_push->kind)) return;
            expr(scope.mem_push);
            const auto name = operand(scope.mem_push);
            use("mem", "bind", name);
            scopes_.push_back(boundary("scope", "mem"));
            const auto id = scopes_.back() + ":manager";
            node(id, display(function_), "manager", name);
            edge(scopes_.back(), id, display(function_), "binds");
        };
        for (size_t i = 0; i <= scope.pushes.size(); ++i) {
            if (i == scope.mem_position) bind_mem();
            if (i == scope.pushes.size()) break;
            const auto& push = scope.pushes[i];
            expr(push.value);
            const auto slot = slot_name(push.context_type_id);
            use(slot, "bind", operand(push.value));
            scopes_.push_back(boundary("scope", slot));
        }
        if (scope.mem_push) ++mem_depth_;
        stmts(scope.body_stmts);
        expr(scope.body_tail);
        if (scope.mem_push) --mem_depth_;
        scopes_.resize(depth);
    }

    void expr(const IrExprPtr& expression) {
        if (!expression) return;
        std::visit([&](const auto& value) {
            using T = std::decay_t<decltype(value)>;
            if constexpr (requires { value.lhs; }) expr(value.lhs);
            if constexpr (requires { value.rhs; }) expr(value.rhs);
            if constexpr (requires { value.operand; }) expr(value.operand);
            if constexpr (requires { value.expr; }) expr(value.expr);
            if constexpr (requires { value.inner; }) expr(value.inner);
            if constexpr (requires { value.value; }) {
                if constexpr (std::is_same_v<std::decay_t<decltype(value.value)>, IrExprPtr>) expr(value.value);
            }
            if constexpr (requires { value.base; }) expr(value.base);
            if constexpr (requires { value.index; }) expr(value.index);
            if constexpr (requires { value.start; }) { expr(value.start); expr(value.end); }
            if constexpr (requires { value.args; }) exprs(value.args);
            if constexpr (requires { value.elements; }) exprs(value.elements);
            if constexpr (requires { value.values; }) exprs(value.values);
            if constexpr (requires { value.cleanup_on_err; }) stmts(value.cleanup_on_err);
            if constexpr (std::is_same_v<T, IrCall>) {
                direct(value);
            } else if constexpr (std::is_same_v<T, IrIndirectCall>) {
                expr(value.callee);
                indirect(value.callee);
            } else if constexpr (std::is_same_v<T, IrDynCall>) {
                expr(value.receiver);
                const auto target = "dyn " + value.trait_name + "#" + std::to_string(value.method_index);
                call(target, "dyn", false);
                mark_opaque_effects();
                if (const auto* declaration = lookup(target)) guarantees(strings(*declaration, "effects"));
                else guarantees({});
            } else if constexpr (std::is_same_v<T, IrSpawnClosure>) {
                use("task", "read");
                call(value.target, "spawn", false);
                expr(value.handle);
                exprs(value.captures);
                expr(value.environment);
                (void)boundary("scope", "task");
                facts_.at(function_).impure = true;
            } else if constexpr (std::is_same_v<T, IrContextGet>) {
                expr(value.key);
                use(slot_name(value.context_type_id), "read");
            } else if constexpr (std::is_same_v<T, IrWithExpr>) {
                with(value);
            } else if constexpr (std::is_same_v<T, IrHeapBox>) {
                if (value.operation == IrHeapBox::Operation::Allocate) allocation("box", false);
            } else if constexpr (std::is_same_v<T, IrNew>) {
                expr(value.manager);
                expr(value.init);
                if (!value.manager) use("mem", "read");
                allocation("new", static_cast<bool>(value.manager));
            } else if constexpr (std::is_same_v<T, IrEvacuate>) {
                facts_.at(function_).evacuates = true;
                use("mem", "read");
                allocation("evacuate", false);
            } else if constexpr (std::is_same_v<T, IrTemplate>) {
                allocation("template", false);
                facts_.at(function_).impure |= value.log;
            } else if constexpr (std::is_same_v<T, IrBinary>) {
                if (value.op == keel::TokenKind::PlusPlus) allocation("string concat (++)", false);
            } else if constexpr (std::is_same_v<T, IrEnumLit>) {
                exprs(value.payload);
            } else if constexpr (std::is_same_v<T, IrStructLit>) {
                expr(value.spread_base);
                for (const auto& field : value.fields) expr(field.second);
            } else if constexpr (std::is_same_v<T, IrOrelse>) {
                stmts(value.fallback_stmts);
                expr(value.fallback);
            } else if constexpr (std::is_same_v<T, IrCatch>) {
                stmts(value.handler_stmts);
                expr(value.handler_tail);
            } else if constexpr (std::is_same_v<T, IrIfExpr>) {
                expr(value.cond);
                stmts(value.then_stmts);
                expr(value.then_tail);
                stmts(value.else_stmts);
                expr(value.else_tail);
            } else if constexpr (std::is_same_v<T, IrMatch>) {
                expr(value.scrutinee);
                for (const auto& arm : value.arms) {
                    expr(arm.guard);
                    stmts(arm.body_stmts);
                    expr(arm.body_tail);
                }
            } else if constexpr (std::is_same_v<T, IrSelect>) {
                facts_.at(function_).suspends = true;
                for (const auto& arm : value.arms) {
                    expr(arm.operand);
                    expr(arm.payload);
                    expr(arm.body);
                }
            }
        }, expression->kind);
    }

    const IrModule& module_;
    const keel::codegen::KirSourceLocationTable& locations_;
    std::map<std::string, const Json*, std::less<>> declarations_;
    std::map<std::string, std::string> slots_;
    std::set<std::string, std::less<>> definitions_ = [&] {
        std::set<std::string, std::less<>> names;
        for (const auto& function : module_.functions) {
            if (!function.is_extern) names.insert(function.name);
        }
        return names;
    }();
    std::map<std::string, BodyFacts> facts_;
    std::set<std::string> seen_calls_, seen_context_, seen_nodes_;
    JsonRecords calls_, context_, nodes_, edges_;
    std::string function_;
    std::vector<std::string> scopes_;
    size_t next_scope_ = 0;
    size_t mem_depth_ = 0;
    size_t loop_depth_ = 0;
    int line_ = 0;
};

constexpr std::string_view empty_body =
    ",\"body_facts_available\":false,\"call_graph\":[],\"context_uses\":[],"
    "\"mgr_graph\":{\"nodes\":[],\"edges\":[]},\"inferred_effects\":[]";

keel::driver::Stage1Import import(const Json& value) {
    keel::driver::Stage1Import result;
    result.path = value.at("path").text();
    result.alias = value.at("alias").text();
    result.file = value.at("file").text();
    result.resolved_path = value.at("resolved_path").text();
    result.offset = integer(value, "offset");
    result.length = integer(value, "length");
    result.line = static_cast<int>(integer(value, "line"));
    result.col = static_cast<int>(integer(value, "col"));
    result.is_lazy = boolean(value, "is_lazy");
    return result;
}

keel::driver::Stage1File file(const Json& value) {
    keel::driver::Stage1File result;
    result.path = value.at("path").text();
    result.package = value.at("package").text();
    result.module_doc = value.at("module_doc").text();
    result.import_names = strings(value, "imports");
    for (const auto& item : value.at("import_decls").items()) result.imports.push_back(import(item));
    return result;
}

keel::driver::Stage1Symbol symbol(const Json& value) {
    keel::driver::Stage1Symbol result;
    result.kind = value.at("kind").text();
    result.name = value.at("name").text();
    result.qualified_name = value.at("qualified_name").text();
    result.owner = value.at("owner").text();
    result.signature = value.at("signature").text();
    result.type = value.at("type").text();
    result.doc = value.at("doc").text();
    result.deprecated = value.at("deprecated").text();
    result.is_pub = boolean(value, "is_pub");
    result.effects = strings(value, "effects");
    result.file = value.at("file").text();
    result.offset = integer(value, "offset");
    result.length = integer(value, "length");
    result.line = static_cast<int>(integer(value, "line"));
    result.col = static_cast<int>(integer(value, "col"));
    result.end_line = static_cast<int>(integer(value, "end_line"));
    result.end_col = static_cast<int>(integer(value, "end_col"));
    return result;
}

keel::driver::Stage1Reference reference(const Json& value) {
    keel::driver::Stage1Reference result;
    result.name = value.at("name").text();
    result.file = value.at("file").text();
    result.offset = integer(value, "offset");
    result.length = integer(value, "length");
    result.line = static_cast<int>(integer(value, "line"));
    result.col = static_cast<int>(integer(value, "col"));
    result.target_file = value.at("target_file").text();
    result.target_offset = integer(value, "target_offset");
    result.target_line = static_cast<int>(integer(value, "target_line"));
    result.target_col = static_cast<int>(integer(value, "target_col"));
    result.target_name = value.at("target_name").text();
    result.target_kind = value.at("target_kind").text();
    result.type = value.at("type").text();
    return result;
}

keel::driver::Stage1Diagnostic diagnostic(const Json& value) {
    keel::driver::Stage1Diagnostic result;
    result.code = value.at("code").text();
    result.severity = value.at("severity").text();
    result.message = value.at("message").text();
    result.hint = value.at("hint").text();
    result.file = value.at("file").text();
    result.offset = integer(value, "offset");
    result.length = integer(value, "length");
    result.line = static_cast<int>(integer(value, "line"));
    result.col = static_cast<int>(integer(value, "col"));
    result.end_line = static_cast<int>(integer(value, "end_line"));
    result.end_col = static_cast<int>(integer(value, "end_col"));
    return result;
}

keel::driver::Stage1Lint lint(const Json& value) {
    keel::driver::Stage1Lint result;
    result.rule = value.at("rule").text();
    result.code = value.at("code").text();
    result.severity = value.at("severity").text();
    result.message = value.at("message").text();
    result.file = value.at("file").text();
    result.offset = integer(value, "offset");
    result.length = integer(value, "length");
    result.line = static_cast<int>(integer(value, "line"));
    result.col = static_cast<int>(integer(value, "col"));
    result.end_line = static_cast<int>(integer(value, "end_line"));
    result.end_col = static_cast<int>(integer(value, "end_col"));
    result.fix_title = value.at("fix_title").text();
    result.fix_start = integer(value, "fix_start");
    result.fix_end = integer(value, "fix_end");
    result.fix_replacement = value.at("fix_replacement").text();
    return result;
}

std::optional<keel::driver::Stage1Snapshot> parse_snapshot(std::string_view text) {
    if (text.empty()) return std::nullopt;
    try {
        const auto root = JsonReader(text).read();
        keel::driver::Stage1Snapshot snapshot;
        snapshot.schema_version = integer(root, "schema_version");
        for (const auto& item : root.at("files").items()) snapshot.files.push_back(file(item));
        for (const auto& item : root.at("symbols").items()) snapshot.symbols.push_back(symbol(item));
        for (const auto& item : root.at("references").items()) snapshot.references.push_back(reference(item));
        for (const auto& item : root.at("diagnostics").items())
            snapshot.diagnostics.push_back(diagnostic(item));
        for (const auto& item : root.at("lints").items()) snapshot.lints.push_back(lint(item));
        snapshot.has_body_facts = boolean(root, "body_facts_available");
        for (const auto& item : root.at("call_graph").items()) {
            snapshot.call_graph.push_back({item.at("caller").text(), item.at("callee").text(),
                item.at("kind").text(), static_cast<int>(integer(item, "line"))});
        }
        for (const auto& item : root.at("context_uses").items()) {
            snapshot.context_uses.push_back({item.at("function").text(), item.at("slot").text(),
                item.at("operation").text(), item.at("manager").text()});
        }
        const auto& managers = root.at("mgr_graph");
        for (const auto& item : managers.at("nodes").items()) {
            snapshot.mgr_graph.nodes.push_back({item.at("id").text(), item.at("function").text(),
                item.at("kind").text(), item.at("name").text()});
        }
        for (const auto& item : managers.at("edges").items()) {
            snapshot.mgr_graph.edges.push_back({item.at("from").text(), item.at("to").text(),
                item.at("function").text(), item.at("kind").text(), item.at("field").text()});
        }
        for (const auto& item : root.at("inferred_effects").items()) {
            keel::driver::Stage1Effects facts;
            facts.function = item.at("function").text();
            facts.may_allocate = boolean(item, "may_allocate");
            facts.may_suspend = boolean(item, "may_suspend");
            facts.has_side_effects = boolean(item, "has_side_effects");
            facts.evacuates = boolean(item, "may_evacuate");
            facts.may_cold_err = boolean(item, "may_cold_err");
            for (const auto& site : item.at("allocations").items()) {
                facts.allocations.push_back({static_cast<int>(integer(site, "line")),
                    site.at("kind").text(), boolean(site, "in_loop"), boolean(site, "managed")});
            }
            snapshot.inferred_effects.push_back(std::move(facts));
        }
        for (const auto key : {"call_graph", "context_uses", "mgr_graph", "inferred_effects"}) {
            const auto& field = root.at(key);
            if (!field.source.empty())
                snapshot.body_json_fields += "," + json_quote(key) + ":" + std::string(field.source);
        }
        return snapshot;
    } catch (const std::exception&) {
        return std::nullopt;
    }
}

}  // namespace

extern "C" const char* keel_host_snapshot_body(const char* kir, const char* functions, const char* keys) {
    if (!kir || !functions || !keys || !std::string_view(kir).starts_with("KIR 2\n")) return empty_body.data();
    thread_local std::string output;
    try {
        keel::sema::TypePool types;
        keel::ir::IrModule module;
        keel::codegen::KirSourceLocationTable locations;
        std::string error;
        if (!keel::codegen::deserialize_kir_module(kir, types, module, error, &locations))
            return empty_body.data();
        const auto declarations = JsonReader(functions).read();
        const auto context = JsonReader(keys).read();
        output = SnapshotBody(module, locations, declarations, context).render();
        return output.c_str();
    } catch (const std::exception&) {
        return empty_body.data();
    }
}

namespace keel::driver {
void prepare_stage1_cli();
}

extern "C" void keel_host_register_stage1_analyzer(keel_stage1_analyze_fn fn) {
    if (!fn) keel::driver::prepare_stage1_cli();
    stage1_analyzer.store(fn, std::memory_order_release);
}

extern "C" int64_t keel_host_overlay_has(int64_t overlay_handle, const char* path) {
    auto* view = overlay(overlay_handle);
    if (!view || !path) return 0;
    return view->find(path) ? 1 : 0;
}

extern "C" const char* keel_host_overlay_read(int64_t overlay_handle, const char* path) {
    auto* view = overlay(overlay_handle);
    if (!view || !path) return "";
    const auto* text = view->find(path);
    return text ? text->c_str() : "";
}

extern "C" const char* keel_host_analyze_with_stage1_json(const char* entry_path,
                                                          int64_t overlay_handle,
                                                          int64_t include_lints) {
    thread_local std::string result;
    result.clear();
    const auto analyzer = effective_analyzer();
    if (!analyzer || !entry_path) return "";
    const auto* json = analyzer(entry_path, overlay_handle, include_lints);
    if (json) result = json;
    return result.c_str();
}

namespace keel::driver {

std::optional<Stage1Snapshot> parse_stage1_snapshot(std::string_view text) {
    return parse_snapshot(text);
}

bool has_stage1_analyzer() {
    if (stage1_analyzer.load(std::memory_order_acquire)) return true;
#if defined(__GNUC__) || defined(__clang__)
    return keel_fn_stage1_analyzer_available != nullptr &&
        keel_fn_stage1_analyzer_available() != 0;
#else
    return false;
#endif
}

bool has_stage1_formatter() {
#if defined(__GNUC__) || defined(__clang__)
    return keel_fn_stage1_format_available != nullptr &&
        keel_fn_stage1_format_available() != 0;
#else
    return false;
#endif
}

Stage1FormatResult format_with_stage1(const std::string& path,
                                      const std::string& content) {
    Stage1FormatResult result;
#if defined(__GNUC__) || defined(__clang__)
    if (!has_stage1_formatter()) {
        result.error = "Stage-1 formatter is not linked";
        return result;
    }
    const auto* text = keel_fn_stage1_format_source(path.c_str(), content.c_str());
    if (!text) {
        result.error = "Stage-1 formatter returned no result";
        return result;
    }
    constexpr std::string_view ok_prefix = "KEELFMT1\n";
    constexpr std::string_view error_prefix = "KEELFMTE1\n";
    const std::string_view response(text);
    if (response.starts_with(ok_prefix)) {
        result.ok = true;
        result.output = std::string(response.substr(ok_prefix.size()));
    } else if (response.starts_with(error_prefix)) {
        result.error = std::string(response.substr(error_prefix.size()));
    } else {
        result.error = "Stage-1 formatter returned an invalid response";
    }
#else
    result.error = "Stage-1 formatter is unavailable on this compiler";
#endif
    return result;
}

std::optional<Stage1Snapshot> analyze_with_stage1(const std::string& entry_path,
                                                  const ModuleLoader::Overlay* source,
                                                  bool include_lints) {
    const auto analyzer = effective_analyzer();
    if (!analyzer || entry_path.empty()) return std::nullopt;
    std::optional<OverlayView> view;
    int64_t handle = 0;
    if (source && !source->empty()) {
        view.emplace(*source);
        handle = static_cast<int64_t>(reinterpret_cast<uintptr_t>(&*view));
    }
    const auto* json = analyzer(entry_path.c_str(), handle, include_lints ? 1 : 0);
    if (!json) return std::nullopt;
    return parse_snapshot(json);
}

std::string raw_stage1_snapshot(const std::string& entry_path, const ModuleLoader::Overlay* source,
                                bool include_lints) {
    const auto analyzer = effective_analyzer();
    if (!analyzer || entry_path.empty()) return {};
    std::optional<OverlayView> view;
    if (source && !source->empty()) view.emplace(*source);
    const auto handle = view ? static_cast<int64_t>(reinterpret_cast<uintptr_t>(&*view)) : 0;
    const auto* json = analyzer(entry_path.c_str(), handle, include_lints ? 1 : 0);
    return json ? json : "";
}

}  // namespace keel::driver
