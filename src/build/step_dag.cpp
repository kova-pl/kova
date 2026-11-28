#include "keel/build/step_dag.hpp"

#include "keel/build/global_cache.hpp"
#include "keel/build/cache_storage.hpp"
#include "keel/build/virtual_workspace.hpp"
#include "keel/build/manifest.hpp"
#include "keel/build/options.hpp"
#include "keel/build/registry.hpp"
#include "keel/build/wasm_chunks.hpp"

#include "build_script.hpp"

#include <algorithm>
#include <charconv>
#include <chrono>
#include <cctype>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <optional>
#include <random>
#include <sstream>
#include <thread>
#include <unordered_set>
#include <utility>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <io.h>
#include <process.h>
#include <sys/stat.h>
#include <windows.h>
#else
#include <cerrno>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

namespace keel::build {
namespace {

namespace fs = std::filesystem;

std::optional<std::string> build_path(std::string_view path) {
    if (path.empty() || path.front() == '/' || path.find_first_of("\\:") != std::string_view::npos ||
        std::ranges::any_of(path, [](unsigned char c) { return c < 32 || c == 127; })) return std::nullopt;
    const fs::path relative(path);
    for (const auto& part : relative) {
        if (part == "..") return std::nullopt;
    }
    auto normalized = relative.lexically_normal().generic_string();
    if (normalized.ends_with('/')) normalized.pop_back();
    if (normalized == ".") return std::nullopt;
    return normalized;
}

std::vector<StepId> dependencies(const BuildStep& step) {
    auto deps = step.deps;
    for (const auto& input : step.inputs) {
        if (input.is_generated) deps.push_back(input.producer);
    }
    std::ranges::sort(deps);
    deps.erase(std::unique(deps.begin(), deps.end()), deps.end());
    return deps;
}

bool schedule(const std::vector<BuildStep>& steps, const std::vector<bool>& active,
              std::vector<std::vector<StepId>>& batches, std::string& err) {
    std::vector<std::vector<StepId>> dependents(steps.size());
    std::vector<size_t> degree(steps.size());
    std::vector<StepId> ready;
    size_t count = 0;
    for (const auto& step : steps) {
        if (!active[step.id]) continue;
        ++count;
        for (auto dep : dependencies(step)) {
            if (dep >= steps.size()) {
                err = "invalid dependency on step `" + step.name + "`";
                return false;
            }
            ++degree[step.id];
            dependents[dep].push_back(step.id);
        }
        if (degree[step.id] == 0) ready.push_back(step.id);
    }

    size_t visited = 0;
    while (!ready.empty()) {
        std::ranges::sort(ready);
        visited += ready.size();
        batches.push_back(std::exchange(ready, {}));
        for (auto step : batches.back()) {
            for (auto dependent : dependents[step]) {
                if (--degree[dependent] == 0) ready.push_back(dependent);
            }
        }
    }
    if (visited == count) return true;
    const auto blocked = std::ranges::find_if(degree, [](auto value) { return value != 0; });
    err = "Step DAG cycle blocks `" + steps[static_cast<size_t>(blocked - degree.begin())].name + "`";
    return false;
}

std::optional<std::string> enclosing_path(const std::map<std::string, StepId>& paths, const std::string& path) {
    for (auto offset = path.find('/'); offset != std::string::npos; offset = path.find('/', offset + 1)) {
        if (auto parent = path.substr(0, offset); paths.contains(parent)) return parent;
    }
    return std::nullopt;
}

}  // namespace

StepId StepDag::add_step(BuildStep step) {
    step.id = static_cast<StepId>(steps_.size());
    steps_.push_back(std::move(step));
    return steps_.back().id;
}

LazyPath StepDag::make_generated_output(StepId producer, const std::string& rel_path) {
    if (producer < steps_.size()) {
        auto& outputs = steps_[producer].outputs;
        if (std::ranges::find(outputs, rel_path) == outputs.end()) outputs.push_back(rel_path);
    } else {
        wiring_error_ = "generated output has an invalid producer";
    }
    return {producer, rel_path, true};
}

void StepDag::depend_on(StepId consumer, StepId producer) {
    if (consumer >= steps_.size()) {
        wiring_error_ = "dependency has an invalid consumer";
        return;
    }
    auto& deps = steps_[consumer].deps;
    if (std::ranges::find(deps, producer) == deps.end()) deps.push_back(producer);
}

void StepDag::consume_lazy_path(StepId consumer, const LazyPath& path) {
    if (consumer >= steps_.size()) {
        wiring_error_ = "LazyPath has an invalid consumer";
        return;
    }
    steps_[consumer].inputs.push_back(path);
    if (path.is_generated) depend_on(consumer, path.producer);
}

bool StepDag::set_cacheable(StepId id) {
    if (id >= steps_.size() || steps_[id].kind == StepKind::UpdateSourceFiles) return false;
    steps_[id].side_effect = false;
    return true;
}

void StepDag::add_arg(StepId id, std::string arg) {
    if (id >= steps_.size()) wiring_error_ = "argument has an invalid step";
    else steps_[id].args.push_back(std::move(arg));
}

void StepDag::add_module(StepId id, std::string alias, const LazyPath& path) {
    if (id >= steps_.size() || !valid_package_name(alias) ||
        !steps_[id].modules.emplace(std::move(alias), path).second) {
        wiring_error_ = "invalid or duplicate generated module";
        return;
    }
    consume_lazy_path(id, path);
}

void StepDag::add_file(StepId id, const LazyPath& path, std::string bytes) {
    if (id >= steps_.size() || !path.is_generated || path.producer != id ||
        !steps_[id].generated_files.emplace(path.rel_path, std::move(bytes)).second) {
        wiring_error_ = "invalid or duplicate generated file";
    }
}

void StepDag::add_package_dependency(StepId id, std::string alias, std::string package) {
    if (id >= steps_.size() || !valid_package_name(alias) || !valid_package_name(package)) {
        wiring_error_ = "invalid package dependency on build step";
        return;
    }
    const auto [found, inserted] = steps_[id].package_dependencies.try_emplace(std::move(alias), package);
    if (!inserted && found->second != package) wiring_error_ = "conflicting package dependency on build step";
}

void StepDag::add_native_source(StepId id, const LazyPath& path, const std::vector<std::string>& flags) {
    consume_lazy_path(id, path);
    if (id < steps_.size()) steps_[id].native_sources.push_back({path, flags});
}

void StepDag::add_include_path(StepId id, const LazyPath& path) {
    consume_lazy_path(id, path);
    if (id < steps_.size()) steps_[id].include_paths.push_back(path);
}

bool valid_system_library(std::string_view name) {
    if (name.starts_with("framework:")) name.remove_prefix(10);
    else if (name.ends_with(".framework")) name.remove_suffix(10);
    return !name.empty() && name.front() != '-' && std::ranges::all_of(name, [](unsigned char c) {
        return std::isalnum(c) || c == '_' || c == '-' || c == '+' || c == '.';
    });
}

void StepDag::link_system_library(StepId id, std::string name) {
    if (id >= steps_.size() || !valid_system_library(name)) wiring_error_ = "invalid system library";
    else steps_[id].system_libraries.push_back(std::move(name));
}

bool StepDag::validate(std::string& err) const {
    err = wiring_error_;
    if (!err.empty()) return false;
    std::map<std::string, StepId> outputs;
    auto record_output = [&](const BuildStep& step, const std::string& raw) {
        const auto path = build_path(raw);
        if (!path) {
            err = "invalid output path `" + raw + "` on `" + step.name + "`";
            return false;
        }
        const auto [found, inserted] = outputs.emplace(*path, step.id);
        if (inserted || found->second == step.id) return true;
        err = "conflicting output path `" + *path + "` on `" + steps_[found->second].name +
              "` and `" + step.name + "`";
        return false;
    };
    for (const auto& step : steps_) {
        if (!step.output_path.empty() && !record_output(step, step.output_path)) return false;
        for (const auto& path : step.outputs) {
            if (!record_output(step, path)) return false;
        }
    }
    for (const auto& [path, owner] : outputs) {
        if (const auto parent = enclosing_path(outputs, path); parent && outputs.at(*parent) != owner) {
            err = "overlapping output paths `" + *parent + "` and `" + path + "`";
            return false;
        }
    }
    for (const auto& step : steps_) {
        for (const auto& input : step.inputs) {
            const auto path = build_path(input.rel_path);
            if (!path) {
                err = "invalid input path `" + input.rel_path + "` on `" + step.name + "`";
                return false;
            }
            const auto owner = outputs.find(*path);
            if (input.is_generated) {
                if (owner == outputs.end() || owner->second != input.producer) {
                    err = "undeclared LazyPath output `" + *path + "` on `" + step.name + "`";
                    return false;
                }
            } else {
                const auto nested = outputs.lower_bound(*path + "/");
                if (input.producer != kInvalidStep ||
                    (owner != outputs.end() && steps_[owner->second].kind != StepKind::UpdateSourceFiles) ||
                    enclosing_path(outputs, *path) ||
                    (nested != outputs.end() && nested->first.starts_with(*path + "/"))) {
                    err = "static input `" + *path + "` overlaps a generated output on `" + step.name + "`";
                    return false;
                }
            }
        }
        for (const auto& [path, bytes] : step.generated_files) {
            const auto canonical = build_path(path);
            if (!canonical || !outputs.contains(*canonical) || outputs.at(*canonical) != step.id) {
                err = "generated file `" + path + "` has no declared output";
                return false;
            }
        }
    }

    std::vector<std::vector<StepId>> layers;
    if (!schedule(steps_, std::vector<bool>(steps_.size(), true), layers, err)) return false;
    std::vector<StepId> source_writer(steps_.size(), kInvalidStep);
    for (const auto& layer : layers) {
        for (const auto id : layer) {
            const auto& step = steps_[id];
            if (step.kind == StepKind::UpdateSourceFiles) source_writer[id] = id;
            for (const auto dependency : dependencies(step)) {
                if (source_writer[dependency] != kInvalidStep) source_writer[id] = source_writer[dependency];
            }
            if ((step.kind == StepKind::Install || step.kind == StepKind::CompileTest || step.name == "test" ||
                 step.name == "install") && source_writer[id] != kInvalidStep) {
                err = "step `" + step.name + "` cannot depend on UpdateSourceFiles source writer `" +
                      steps_[source_writer[id]].name + "`";
                return false;
            }
        }
    }
    return true;
}

bool StepDag::parallel_plan(StepId target, std::vector<std::vector<StepId>>& out, std::string& err) const {
    if (target >= steps_.size()) {
        err = "unknown build target";
        return false;
    }
    if (!validate(err)) return false;
    std::vector<bool> active(steps_.size());
    std::vector<StepId> reachable{target};
    active[target] = true;
    for (size_t i = 0; i < reachable.size(); ++i) {
        for (auto dep : dependencies(steps_[reachable[i]])) {
            if (!active[dep]) {
                active[dep] = true;
                reachable.push_back(dep);
            }
        }
    }
    std::vector<std::vector<StepId>> layers;
    if (!schedule(steps_, active, layers, err)) return false;
    out = std::move(layers);
    return true;
}

std::vector<StepId> StepDag::prune_and_schedule(StepId target) const {
    std::vector<StepId> order;
    std::vector<std::vector<StepId>> layers;
    std::string err;
    if (parallel_plan(target, layers, err)) {
        for (const auto& layer : layers) order.insert(order.end(), layer.begin(), layer.end());
    }
    return order;
}

std::string GraphKey::to_hex() const {
    std::ostringstream text;
    text.imbue(std::locale::classic());
    text << std::hex << std::setfill('0') << std::setw(16) << hash;
    return text.str();
}

namespace {

using namespace detail::build_script;
using detail::BuildLexer;
using detail::InvalidBuildSyntax;
using detail::TokenKind;
using detail::decode_string_literal;
using detail::parse_integer_magnitude;

struct BuilderHandle {};
struct OptionsHandle { size_t index; };
struct PackageHandle { std::string name; };
using Value = std::variant<std::monostate, bool, int64_t, std::string, EnumOptionValue, LazyPath,
                           StepId, TargetTriple, BuilderHandle, OptionsHandle, PackageHandle,
                           std::vector<std::string>, std::vector<LazyPath>>;

constexpr size_t kMaxBuildSource = 256 * 1024;
constexpr size_t kMaxDepth = detail::kMaxBuildNesting;

void pack(std::string& key, std::string_view value) {
    key += std::to_string(value.size());
    key += ':';
    key += value;
}

std::string native_host_triple() {
#if defined(__aarch64__) || defined(_M_ARM64)
    constexpr std::string_view arch = "aarch64";
#else
    constexpr std::string_view arch = "x86_64";
#endif
#if defined(__APPLE__)
    constexpr std::string_view platform = "-macos-none";
#elif defined(_WIN32)
    constexpr std::string_view platform = "-windows-msvc";
#else
    constexpr std::string_view platform = "-linux-gnu";
#endif
    return std::string(arch) + std::string(platform);
}

bool is_compile(StepKind kind) {
    return kind == StepKind::CompileExe || kind == StepKind::CompileLib ||
           kind == StepKind::CompileTest || kind == StepKind::CompileBench;
}

Value option_to_eval(const OptionValue& value) {
    return std::visit([](const auto& scalar) { return Value{scalar}; }, value);
}

std::optional<OptionValue> eval_to_option(const Value& value) {
    switch (value.index()) {
        case 1: return std::get<bool>(value);
        case 2: return std::get<int64_t>(value);
        case 3: return std::get<std::string>(value);
        case 4: return std::get<EnumOptionValue>(value);
        default: return std::nullopt;
    }
}

struct BuildCall {
    ExprId base;
    std::string_view method;
    std::span<const BuildType> types;
};

std::optional<BuildCall> build_call(const BuildScript& script, const CallExpr& call) {
    const auto& callee = script.exprs.get(call.callee.index).kind;
    if (const auto* field = std::get_if<FieldExpr>(&callee)) {
        return BuildCall{field->base, field->field, field->type_args};
    }
    return std::nullopt;
}

bool build_method(std::string_view method) {
    static const std::unordered_set<std::string_view> methods = {
        "path", "standard_target", "standard_optimize", "option", "add_exe", "add_lib",
        "add_test", "add_bench", "add_doc", "add_run_artifact", "add_write_files",
        "add_update_source_files", "install_artifact", "add_install_file", "step",
        "default_step", "depend_on", "emitted_bin", "add_file_arg", "add_arg", "add_output_file",
        "add_generated_module", "add_options", "add", "dependency", "build_dependency", "dev_dependency",
        "add_dep", "add_c_source_files", "add_include_path", "link_system_library", "add_system_cmd",
    };
    return methods.contains(method);
}

class GraphEvaluator {
public:
    GraphEvaluator(const BuildEvalDomain& domain, const SourceFile& source, const BuildScript& script,
                   const Manifest& manifest, std::string& error)
        : domain_(domain), source_(source), script_(script), manifest_(manifest), err_(error) {}

    bool run() {
        if (script_.package_annotated) return fail({}, "build package annotations are unsupported");
        if (!script_.package_path.empty() && script_.package_path != std::vector<std::string>{"build"}) {
            return fail({}, "expected package build");
        }
        for (const auto& import : script_.imports) {
            if (import.path != std::vector<std::string>{"std", "build"}) {
                return fail(import.span, "only std.build may be imported");
            }
        }
        const FnDecl* entry = nullptr;
        for (const auto& decl : script_.decls) {
            if (const auto* definition = std::get_if<EnumDecl>(&decl.kind)) {
                if (definition->generic || definition->annotated ||
                    !enums_.try_emplace(definition->name).second) {
                    return fail(decl.span, "expected a unique, payload-free option enum");
                }
                for (const auto& tag : definition->variants) {
                    if (tag.payload || tag.annotated) {
                        return fail(tag.span, "option enum variants cannot carry payloads or annotations");
                    }
                    enums_.at(definition->name).push_back(tag.name);
                }
                continue;
            }
            const auto* fn = std::get_if<FnDecl>(&decl.kind);
            if (entry || !fn || fn->name != "build" || fn->is_extern ||
                fn->generic || fn->annotated || fn->params.size() != 1 || !fn->body) {
                return fail(decl.span, "expected one build function and optional enum declarations");
            }
            entry = fn;
        }
        if (!entry) return fail({}, "missing build function");
        const auto& param = entry->params.front();
        const auto& type = param.type;
        if (!type || type->shape != BuildType::Named || type->generic) return fail(param.span, "expected Build parameter");
        legacy_ = type->path == std::vector<std::string>{"i64"};
        if (!legacy_ && (type->path.empty() || type->path.back() != "Build")) {
            return fail(param.span, "expected Build parameter");
        }
        if (entry->ret_type && entry->ret_type->shape != BuildType::Void) {
            return fail({}, "build function must return void");
        }
        if (!allowed_expressions()) return false;
        scopes_.emplace_back();
        scopes_.back().emplace(param.name, Binding{BuilderHandle{}, false});
        if (!eval(entry->body, 0)) return false;
        for (const auto& [flag, value] : domain_.flags) {
            if (!options_.find(flag)) return fail({}, "unknown build option `-D" + flag + "`");
        }
        if (legacy_ && dag_.steps().empty()) {
            const auto source = LazyPath{kInvalidStep, "src/main.keel", false};
            const auto exe = compile(manifest_.name, source, StepKind::CompileExe, domain_.target_triple, {});
            install(exe, "keel-out/bin/" + manifest_.name);
        }
        const bool explicit_default = result_.default_target != kInvalidStep;
        if (!explicit_default) {
            if (const auto target = result_.targets.find("install"); target != result_.targets.end()) {
                result_.default_target = target->second;
            }
        }
        if (result_.default_target == kInvalidStep && first_compile_ != kInvalidStep) {
            result_.default_target = first_compile_;
        }
        if (result_.default_target == kInvalidStep && result_.entry_step != kInvalidStep) {
            result_.default_target = result_.entry_step;
        }
        if (!dag_.validate(err_)) return false;
        if (explicit_default) {
            const auto reachable = dag_.prune_and_schedule(result_.default_target);
            if (std::ranges::find(reachable, result_.entry_step) == reachable.end()) {
                result_.entry_step = kInvalidStep;
                result_.entry_source.clear();
                for (const auto id : reachable) {
                    const auto& node = dag_.steps()[id];
                    if (!is_compile(node.kind)) continue;
                    result_.entry_step = id;
                    result_.entry_source = node.inputs.front().rel_path;
                    break;
                }
            }
        }
        return true;
    }

    StepDag dag_;
    BuildOptions options_;
    BuildEvalResult result_;

private:
    struct Binding {
        Value value;
        bool mut;
    };

    bool fail(Span span, std::string message) {
        if (err_.empty()) {
            auto location = source_.line_col(span.offset);
            err_ = "build.keel:" + std::to_string(location.line) + ":" + std::to_string(location.col) +
                   ": BuildEvalDomain: " + message;
        }
        return false;
    }

    std::optional<Value> reject(Span span, std::string message) {
        fail(span, std::move(message));
        return std::nullopt;
    }

    bool allowed_expressions() {
        for (const auto& expression : script_.exprs.all()) {
            const auto& node = expression.kind;
            if (const auto* call = std::get_if<CallExpr>(&node)) {
                const auto method = build_call(script_, *call);
                if (!method || !build_method(method->method)) {
                    return fail(expression.span, "call is outside the std.build allowlist");
                }
            } else if (const auto* block = std::get_if<BlockExpr>(&node)) {
                if (block->is_unsafe) return fail(expression.span, "unsafe block is forbidden");
            } else if (std::holds_alternative<Unsupported>(node)) {
                return fail(expression.span, "expression is outside the build domain");
            }
        }
        for (const auto& statement : script_.stmts.all()) {
            if (statement.annotated || std::holds_alternative<Unsupported>(statement.kind)) {
                return fail(statement.span, "statement is outside the build domain");
            }
        }
        return true;
    }

    Binding* lookup(const std::string& name) {
        for (auto scope = scopes_.rbegin(); scope != scopes_.rend(); ++scope) {
            if (auto it = scope->find(name); it != scope->end()) return &it->second;
        }
        return nullptr;
    }

    bool statement(StmtId id, size_t depth) {
        const auto& stmt = script_.stmts.get(id.index);
        if (const auto* let = std::get_if<LetStmt>(&stmt.kind)) {
            if (!let->init || let->tuple || !valid_package_name(let->name)) {
                return fail(stmt.span, "expected a named binding with an initializer");
            }
            auto value = eval(let->init, depth + 1);
            if (!value) return false;
            if (legacy_ && scopes_.size() == 2) {
                if (auto scalar = eval_to_option(*value); scalar && !std::holds_alternative<EnumOptionValue>(*scalar)) {
                    if (!options_.declare({let->name, {}, *scalar, *scalar, {}, false}, err_)) return false;
                    if (const auto flag = domain_.flags.find(let->name); flag != domain_.flags.end()) {
                        if (!options_.apply_flag(flag->first, flag->second, err_)) return false;
                        *value = option_to_eval(options_.find(let->name)->current_value);
                    }
                }
            }
            if (!scopes_.back().emplace(let->name, Binding{std::move(*value), let->is_mut}).second) {
                return fail(stmt.span, "duplicate local `" + let->name + "`");
            }
            return true;
        }
        if (const auto* assign = std::get_if<AssignStmt>(&stmt.kind)) {
            const auto* ident = std::get_if<IdentExpr>(&script_.exprs.get(assign->target.index).kind);
            auto* binding = ident ? lookup(ident->name) : nullptr;
            if (assign->op != TokenKind::Eq || !binding || !binding->mut) {
                return fail(stmt.span, "only mutable build locals may be assigned");
            }
            auto value = eval(assign->value, depth + 1);
            if (!value) return false;
            if (value->index() != binding->value.index()) return fail(stmt.span, "assignment changes local type");
            binding->value = std::move(*value);
            return true;
        }
        return eval(std::get<ExprStmt>(stmt.kind).expr, depth + 1).has_value();
    }

    std::optional<Value> eval(ExprId id, size_t depth) {
        if (!id) return Value{};
        const auto& expression = script_.exprs.get(id.index);
        const auto& node = expression.kind;
        const auto span = expression.span;
        if (depth > kMaxDepth) return reject(span, "expression nesting limit exceeded");
        if (const auto* string = std::get_if<StringExpr>(&node)) return decode_string_literal(string->text);
        if (const auto* array = std::get_if<ArrayLitExpr>(&node)) {
            std::vector<std::string> strings;
            std::vector<LazyPath> paths;
            if (array->elems.size() > 256) return reject(span, "invalid build list");
            for (auto item : array->elems) {
                auto value = eval(item, depth + 1);
                if (!value) return std::nullopt;
                if (auto* str = std::get_if<std::string>(&*value); str && paths.empty()) {
                    if (str->find('\0') != std::string::npos) return reject(span, "NUL in build list");
                    strings.push_back(std::move(*str));
                } else if (auto* path = std::get_if<LazyPath>(&*value); path && strings.empty()) {
                    paths.push_back(std::move(*path));
                } else return reject(span, "expected a list of Strings or LazyPaths");
            }
            if (!paths.empty()) return paths;
            return strings;
        }
        if (const auto* boolean = std::get_if<BoolExpr>(&node)) return boolean->value;
        if (const auto* number = std::get_if<IntExpr>(&node)) return integer(number->text, false, span);
        if (const auto* tag = std::get_if<InferredVariantExpr>(&node)) return EnumOptionValue{tag->name};
        if (std::holds_alternative<VoidExpr>(node)) return Value{};
        if (const auto* ident = std::get_if<IdentExpr>(&node)) {
            if (!ident->generic) {
                if (const auto* binding = lookup(ident->name)) return binding->value;
            }
            return reject(span, "unknown build identifier");
        }
        if (const auto* field = std::get_if<FieldExpr>(&node)) {
            const auto& root = script_.exprs.get(field->base.index).kind;
            if (const auto* ident = std::get_if<IdentExpr>(&root)) {
                const auto type = enums_.find(ident->name);
                if (type != enums_.end() && std::ranges::find(type->second, field->field) != type->second.end()) {
                    return EnumOptionValue{field->field};
                }
            }
            auto base = eval(field->base, depth + 1);
            if (!base) return std::nullopt;
            if (std::holds_alternative<BuilderHandle>(*base) && field->field == "host") return host_;
            if (const auto* target = std::get_if<TargetTriple>(&*base)) {
                if (field->field == "arch") return EnumOptionValue{target->arch};
                if (field->field == "os") return EnumOptionValue{target->os};
                if (field->field == "abi") return EnumOptionValue{target->abi};
            }
            return reject(span, "unknown build field `" + field->field + "`");
        }
        if (const auto* unary = std::get_if<UnaryExpr>(&node)) {
            if (unary->op == TokenKind::Minus) {
                const auto& operand = script_.exprs.get(unary->operand.index).kind;
                if (const auto* number = std::get_if<IntExpr>(&operand)) return integer(number->text, true, span);
            }
            if (unary->op == TokenKind::Bang) {
                const auto operand = eval(unary->operand, depth + 1);
                if (operand && std::holds_alternative<bool>(*operand)) return !std::get<bool>(*operand);
            }
            return reject(span, "invalid unary build expression");
        }
        if (const auto* binary = std::get_if<BinaryExpr>(&node)) return binary_value(*binary, span, depth);
        if (const auto* call = std::get_if<CallExpr>(&node)) return call_value(*call, span, depth);
        if (const auto* condition = std::get_if<IfExpr>(&node)) {
            auto value = eval(condition->cond, depth + 1);
            if (!value || !std::holds_alternative<bool>(*value)) return reject(span, "expected bool condition");
            return eval(std::get<bool>(*value) ? condition->then_branch : condition->else_branch, depth + 1);
        }
        if (const auto* block = std::get_if<BlockExpr>(&node)) {
            scopes_.emplace_back();
            for (auto action : block->stmts) {
                if (!statement(action, depth + 1)) {
                    scopes_.pop_back();
                    return std::nullopt;
                }
            }
            auto value = eval(block->tail, depth + 1);
            scopes_.pop_back();
            return value;
        }
        return reject(span, "unsupported build expression");
    }

    std::optional<Value> integer(std::string_view raw, bool negative, Span span) {
        const auto parsed = parse_integer_magnitude(raw);
        constexpr auto limit = static_cast<uint64_t>(std::numeric_limits<int64_t>::max());
        if (parsed.error != std::errc{} || parsed.magnitude > limit + negative) {
            return reject(span, "invalid i64 literal");
        }
        return negative && parsed.magnitude != 0
            ? -static_cast<int64_t>(parsed.magnitude - 1) - 1 : static_cast<int64_t>(parsed.magnitude);
    }

    std::optional<Value> binary_value(const BinaryExpr& binary, Span span, size_t depth) {
        if (binary.op == TokenKind::KwOrelse) {
            const auto* call = std::get_if<CallExpr>(&script_.exprs.get(binary.lhs.index).kind);
            if (call) {
                const auto method = build_call(script_, *call);
                if (method && method->method == "option") return call_value(*call, span, depth, binary.rhs);
            }
            return reject(span, "orelse is supported only for a build option default");
        }
        auto lhs = eval(binary.lhs, depth + 1);
        if (!lhs) return std::nullopt;
        if (binary.op == TokenKind::AmpAmp || binary.op == TokenKind::PipePipe) {
            if (auto* condition = std::get_if<bool>(&*lhs)) {
                if ((binary.op == TokenKind::AmpAmp && !*condition) ||
                    (binary.op == TokenKind::PipePipe && *condition)) return *condition;
                auto rhs = eval(binary.rhs, depth + 1);
                if (rhs && std::holds_alternative<bool>(*rhs)) return rhs;
            }
            return reject(span, "logical operators require bool values");
        }
        auto rhs = eval(binary.rhs, depth + 1);
        if (!rhs) return std::nullopt;
        const auto left = eval_to_option(*lhs);
        const auto right = eval_to_option(*rhs);
        if (left && right && left->index() == right->index()) {
            if (binary.op == TokenKind::EqEq) return *left == *right;
            if (binary.op == TokenKind::BangEq) return *left != *right;
            if (binary.op == TokenKind::PlusPlus && std::holds_alternative<std::string>(*left)) {
                const auto& a = std::get<std::string>(*left);
                const auto& b = std::get<std::string>(*right);
                if (a.size() + b.size() > kMaxBuildSource) return reject(span, "build string exceeds size limit");
                return a + b;
            }
        }
        return reject(span, "unsupported binary build expression");
    }

    std::optional<Value> option(const BuildCall& method, const std::vector<Value>& args,
                                ExprId fallback, Span span, size_t depth) {
        if (method.types.size() != 1 || args.size() != (fallback ? 2 : 3) ||
            !std::holds_alternative<std::string>(args[0]) || !std::holds_alternative<std::string>(args[1])) {
            return reject(span, "expected b.option[T](name, description) orelse default");
        }
        const auto& type = method.types.front();
        if (type.shape != BuildType::Named || type.path.size() != 1 || type.generic) {
            return reject(span, "unsupported build option type");
        }
        const auto fallback_value = fallback ? eval(fallback, depth + 1) : std::optional<Value>(args[2]);
        if (!fallback_value) return std::nullopt;
        const auto scalar = eval_to_option(*fallback_value);
        if (!scalar) return reject(span, "build option default must be a scalar");
        const auto& name = std::get<std::string>(args[0]);
        BuildOptionDef definition{name, std::get<std::string>(args[1]), *scalar, *scalar, {}, false};
        const auto& type_name = type.path.front();
        if (type_name == "bool" && std::holds_alternative<bool>(*scalar)) {}
        else if (type_name == "i64" && std::holds_alternative<int64_t>(*scalar)) {}
        else if (type_name == "String" && std::holds_alternative<std::string>(*scalar)) {}
        else if (auto tags = enums_.find(type_name);
                 tags != enums_.end() && std::holds_alternative<EnumOptionValue>(*scalar)) {
            definition.enum_tags = tags->second;
        } else {
            return reject(span, "default does not match build option type `" + type_name + "`");
        }
        if (!options_.declare(std::move(definition), err_)) return std::nullopt;
        if (const auto flag = domain_.flags.find(name); flag != domain_.flags.end() &&
            !options_.apply_flag(name, flag->second, err_)) return std::nullopt;
        return option_to_eval(options_.find(name)->current_value);
    }

    StepId step(std::string name, StepKind kind, std::string output = {}, bool side_effect = false) {
        BuildStep node;
        node.name = std::move(name);
        node.kind = kind;
        node.side_effect = side_effect;
        node.output_path = std::move(output);
        return dag_.add_step(std::move(node));
    }

    StepId named_step(const std::string& name) {
        if (const auto it = result_.targets.find(name); it != result_.targets.end()) return it->second;
        const auto id = step(name, StepKind::Aggregate);
        result_.targets.emplace(name, id);
        return id;
    }

    StepId compile(const std::string& name, const LazyPath& root, StepKind kind,
                   const std::string& target, std::string optimize, bool shared = false) {
        const std::string prefix = kind == StepKind::CompileTest ? "test" :
            kind == StepKind::CompileBench ? "bench" : kind == StepKind::CompileLib ? "lib" : "exe";
        BuildStep node;
        node.name = "compile:" + prefix + ":" + name;
        node.kind = kind;
        node.target = target;
        node.optimize = std::move(optimize);
        node.shared_library = shared;
        const std::string suffix = !shared ? ".a" :
            target.find("-macos-") != std::string::npos ? ".dylib" :
            target.find("-windows-") != std::string::npos ? ".dll" : ".so";
        node.output_path = ".keel-cache/" + prefix + "/" + name +
                           (kind == StepKind::CompileLib ? suffix : "");
        if (first_compile_ == kInvalidStep && (kind == StepKind::CompileExe || kind == StepKind::CompileLib)) {
            first_compile_ = static_cast<StepId>(dag_.steps().size());
            result_.entry_step = first_compile_;
            result_.entry_source = root.rel_path;
        } else if (result_.entry_step == kInvalidStep) {
            result_.entry_step = static_cast<StepId>(dag_.steps().size());
            result_.entry_source = root.rel_path;
        }
        for (const auto& [alias, dep] : manifest_.deps) node.package_dependencies.emplace(alias, dep.package);
        if (kind == StepKind::CompileTest || kind == StepKind::CompileBench) {
            for (const auto& [alias, dep] : manifest_.dev_deps) node.package_dependencies.insert_or_assign(alias, dep.package);
        }
        const auto id = dag_.add_step(std::move(node));
        dag_.consume_lazy_path(id, root);
        return id;
    }

    void install(StepId artifact, const std::string& output) {
        const auto& node = dag_.steps()[artifact];
        const auto source = LazyPath{artifact, node.output_path, true};
        if ((node.kind == StepKind::CompileExe && !installed_exe_) ||
            (node.kind == StepKind::CompileLib && !installed_lib_ && !installed_exe_)) {
            result_.entry_source = node.inputs.front().rel_path;
            result_.entry_step = artifact;
            installed_exe_ = node.kind == StepKind::CompileExe;
            installed_lib_ = node.kind == StepKind::CompileLib;
        }
        install_file(source, output);
    }

    StepId install_file(const LazyPath& from, const std::string& output) {
        const auto id = step("install:" + output, StepKind::Install, output);
        dag_.consume_lazy_path(id, from);
        dag_.depend_on(named_step("install"), id);
        return id;
    }

    template <typename T>
    static const T* arg(const std::vector<Value>& args, size_t index) {
        return index < args.size() ? std::get_if<T>(&args[index]) : nullptr;
    }

    std::optional<Value> builder_call(const BuildCall& method, const std::vector<Value>& args,
                                      ExprId fallback, Span span, size_t depth) {
        const auto name = method.method;
        const auto* text = arg<std::string>(args, 0);
        const auto* id = arg<StepId>(args, 0);
        if (name == "option") return option(method, args, fallback, span, depth);
        if (name == "path" && args.size() == 1 && text) {
            if (auto path = build_path(*text)) return LazyPath{kInvalidStep, *path, false};
            return reject(span, "expected a relative source path inside the package");
        }
        if (name == "standard_target" && args.empty()) return target_;
        if (name == "standard_optimize" && args.empty()) return EnumOptionValue{"debug"};
        if (name == "add_exe" || name == "add_lib" || name == "add_test" || name == "add_bench" ||
            name == "add_doc") {
            const size_t offset = text ? 1 : 0;
            const auto* root = arg<LazyPath>(args, offset);
            if (!root) return reject(span, "expected a compile root");
            const TargetTriple* target = nullptr;
            const EnumOptionValue* optimize = nullptr;
            const EnumOptionValue* linkage = nullptr;
            for (size_t i = offset + 1; i < args.size(); ++i) {
                if (const auto* triple = arg<TargetTriple>(args, i); triple && !target) {
                    target = triple;
                } else if (const auto* tag = arg<EnumOptionValue>(args, i)) {
                    if (name == "add_lib" && (tag->tag == "static" || tag->tag == "dynamic") && !linkage)
                        linkage = tag;
                    else if (!optimize && tag->tag != "static" && tag->tag != "dynamic" && tag->tag != "keel_mod")
                        optimize = tag;
                    else return reject(span, "invalid compile step option");
                } else return reject(span, "invalid compile step argument");
            }
            auto label = text ? build_path(*text) : build_path(root->rel_path);
            if (!label || label->starts_with('.') || (text && label->find('/') != std::string::npos)) {
                // Generated roots live below .keel-cache; keep their basename as the synthetic label.
                if (!text) label = fs::path(root->rel_path).filename().generic_string();
                else return reject(span, "invalid build artifact name");
            }
            if (name == "add_doc") {
                const auto docs = step("doc:" + *label, StepKind::GenerateDocs, "keel-out/doc/" + *label);
                dag_.consume_lazy_path(docs, *root);
                return docs;
            }
            const StepKind kind = name == "add_lib" ? StepKind::CompileLib :
                name == "add_test" ? StepKind::CompileTest :
                name == "add_bench" ? StepKind::CompileBench : StepKind::CompileExe;
            return compile(*label, *root, kind, target ? target->str() : target_.str(),
                           optimize ? optimize->tag : "debug", linkage && linkage->tag == "dynamic");
        }
        if (name == "add_run_artifact" && args.size() == 1 && id &&
            is_compile(dag_.steps()[*id].kind) && dag_.steps()[*id].kind != StepKind::CompileLib) {
            const auto command = LazyPath{*id, dag_.steps()[*id].output_path, true};
            const auto run = step("run:" + dag_.steps()[*id].name, StepKind::Run, {}, true);
            dag_.consume_lazy_path(run, command);
            return run;
        }
        if (name == "add_system_cmd" && args.size() == 1) {
            const auto* argv = arg<std::vector<std::string>>(args, 0);
            if (!argv || argv->empty() || argv->front().empty())
                return reject(span, "expected a nonempty command argv");
            if (std::ranges::find(manifest_.capabilities, "proc") == manifest_.capabilities.end())
                return reject(span, "add_system_cmd requires the .proc capability in keel.mod");
            const auto run = step("system:" + std::to_string(dag_.steps().size()), StepKind::SystemCommand, {}, true);
            for (const auto& token : *argv) dag_.add_arg(run, token);
            return run;
        }
        if (name == "add_write_files" && args.empty()) {
            return step("write:" + std::to_string(dag_.steps().size()), StepKind::WriteFiles);
        }
        if (name == "add_update_source_files" && args.empty()) {
            return step("update-source:" + std::to_string(dag_.steps().size()), StepKind::UpdateSourceFiles, {}, true);
        }
        if (name == "install_artifact" && args.size() == 1 && id && is_compile(dag_.steps()[*id].kind)) {
            const auto& source = dag_.steps()[*id];
            install(*id, (source.kind == StepKind::CompileLib ? "keel-out/lib/" : "keel-out/bin/") +
                         fs::path(source.output_path).filename().generic_string());
            return Value{};
        }
        if (name == "add_install_file" && args.size() == 2) {
            const auto* input = arg<LazyPath>(args, 0);
            const auto* path = arg<std::string>(args, 1);
            if (input && path) {
                if (auto destination = build_path(*path)) return install_file(*input, "keel-out/" + *destination);
            }
        }
        if (name == "step" && args.size() == 2 && text && arg<std::string>(args, 1) &&
            (valid_package_name(*text) || *text == "test" || *text == "bench")) {
            return named_step(*text);
        }
        if (name == "default_step" && args.size() == 1 && id) {
            result_.default_target = *id;
            return Value{};
        }
        if (name == "add_options" && args.empty()) {
            option_sets_.emplace_back();
            return OptionsHandle{option_sets_.size() - 1};
        }
        if ((name == "dependency" || name == "build_dependency" || name == "dev_dependency") &&
            args.size() == 1 && text) {
            const auto& declared = name == "dependency" ? manifest_.deps :
                name == "build_dependency" ? manifest_.build_deps : manifest_.dev_deps;
            if (auto it = declared.find(*text); it != declared.end()) return PackageHandle{it->second.package};
            return reject(span, "undeclared dependency `" + *text + "`");
        }
        return reject(span, "invalid arguments to std.build." + std::string(name));
    }

    std::optional<Value> step_call(StepId id, std::string_view method, const std::vector<Value>& args, Span span) {
        const auto kind = dag_.steps()[id].kind;
        if (method == "depend_on" && args.size() == 1 && arg<StepId>(args, 0)) {
            dag_.depend_on(id, *arg<StepId>(args, 0));
            return Value{};
        }
        if (method == "step" && args.empty()) return id;
        if (method == "emitted_bin" && args.empty() && is_compile(kind)) {
            return LazyPath{id, dag_.steps()[id].output_path, true};
        }
        const auto* text = arg<std::string>(args, 0);
        if (method == "add_c_source_files" && is_compile(kind) && args.size() == 2) {
            const auto* paths = arg<std::vector<LazyPath>>(args, 0);
            const auto* flags = arg<std::vector<std::string>>(args, 1);
            const auto* empty = arg<std::vector<std::string>>(args, 0);
            if (!flags || (!paths && (!empty || !empty->empty())))
                return reject(span, "expected native source LazyPaths and String flags");
            if (!paths) return Value{};
            for (const auto& path : *paths) {
                const auto ext = fs::path(path.rel_path).extension();
                if (ext != ".c" && ext != ".cpp" && ext != ".cc" && ext != ".mm" && ext != ".m")
                    return reject(span, "unsupported native source extension in " + path.rel_path);
                dag_.add_native_source(id, path, *flags);
            }
            return Value{};
        }
        if (method == "add_include_path" && is_compile(kind) && args.size() == 1 && arg<LazyPath>(args, 0)) {
            dag_.add_include_path(id, *arg<LazyPath>(args, 0));
            return Value{};
        }
        if (method == "link_system_library" && is_compile(kind) && args.size() == 1 && text) {
            if (!valid_system_library(*text)) return reject(span, "invalid system library name");
            dag_.link_system_library(id, *text);
            return Value{};
        }
        const bool command_step = kind == StepKind::Run || kind == StepKind::SystemCommand;
        if (method == "add_arg" && command_step && args.size() == 1 && text && text->find('\0') == std::string::npos) {
            dag_.add_arg(id, *text);
            return Value{};
        }
        if (method == "add_file_arg" && command_step && args.size() == 1 && arg<LazyPath>(args, 0)) {
            const auto& input = *arg<LazyPath>(args, 0);
            dag_.consume_lazy_path(id, input);
            dag_.add_arg(id, input.rel_path);
            return Value{};
        }
        if (method == "add_output_file" && command_step && args.size() == 1 && text) {
            if (auto relative = build_path(*text)) {
                (void)dag_.set_cacheable(id);
                auto generated = dag_.make_generated_output(id, ".keel-cache/gen/" + std::to_string(id) + "/" + *relative);
                dag_.add_arg(id, generated.rel_path);
                return generated;
            }
        }
        if (method == "add" && (kind == StepKind::WriteFiles || kind == StepKind::UpdateSourceFiles) &&
            args.size() == 2 && text && arg<std::string>(args, 1)) {
            if (auto relative = build_path(*text)) {
                const auto output = kind == StepKind::WriteFiles
                    ? ".keel-cache/files/" + std::to_string(id) + "/" + *relative : *relative;
                auto path = dag_.make_generated_output(id, output);
                dag_.add_file(id, path, *arg<std::string>(args, 1));
                return path;
            }
        }
        if (method == "add_generated_module" && is_compile(kind) && args.size() == 2 && text &&
            arg<LazyPath>(args, 1) && arg<LazyPath>(args, 1)->is_generated) {
            dag_.add_module(id, *text, *arg<LazyPath>(args, 1));
            return Value{};
        }
        if (method == "add_options" && is_compile(kind) && args.size() == 2 && text && valid_package_name(*text)) {
            if (const auto* config = arg<OptionsHandle>(args, 1)) {
                const auto file = step("options:" + *text, StepKind::WriteFiles);
                auto generated = dag_.make_generated_output(file, ".keel-cache/files/" + std::to_string(file) + "/" + *text + ".keel");
                auto module = option_sets_[config->index].emit_build_cfg_keel();
                module.replace(8, 9, *text);
                dag_.add_file(file, generated, std::move(module));
                dag_.add_module(id, *text, generated);
                return Value{};
            }
        }
        if (method == "add_dep" && is_compile(kind) && args.size() == 2 && text && arg<PackageHandle>(args, 1)) {
            dag_.add_package_dependency(id, *text, arg<PackageHandle>(args, 1)->name);
            return Value{};
        }
        return reject(span, "invalid receiver or arguments for step method `" + std::string(method) + "`");
    }

    std::optional<Value> call_value(const CallExpr& call, Span span, size_t depth, ExprId fallback = {}) {
        const auto method = build_call(script_, call);
        if (!method) return reject(span, "expected std.build method call");
        auto receiver = eval(method->base, depth + 1);
        if (!receiver) return std::nullopt;
        std::vector<Value> args;
        for (auto expression : call.args) {
            auto value = eval(expression, depth + 1);
            if (!value) return std::nullopt;
            args.push_back(std::move(*value));
        }
        if ((!method->types.empty() || fallback) && method->method != "option") {
            return reject(span, "only b.option takes a type argument or a fallback");
        }
        if (std::holds_alternative<BuilderHandle>(*receiver)) return builder_call(*method, args, fallback, span, depth);
        if (const auto* id = std::get_if<StepId>(&*receiver)) return step_call(*id, method->method, args, span);
        if (const auto* config = std::get_if<OptionsHandle>(&*receiver);
            config && method->method == "add" && args.size() == 2 && arg<std::string>(args, 0)) {
            const auto& name = *arg<std::string>(args, 0);
            const auto value = eval_to_option(args[1]);
            if (!value) return reject(span, "build_cfg values must be scalar");
            BuildOptionDef def{name, {}, *value, *value, {}, false};
            if (const auto* tag = std::get_if<EnumOptionValue>(&*value)) {
                const auto* option_def = options_.find(name);
                def.enum_tags = option_def && !option_def->enum_tags.empty() ? option_def->enum_tags
                                                                           : std::vector<std::string>{tag->tag};
            }
            if (!option_sets_[config->index].declare(std::move(def), err_)) return std::nullopt;
            return Value{};
        }
        return reject(span, "invalid std.build method receiver");
    }

public:
    bool targets() {
        if (!TargetTriple::parse(domain_.target_triple, target_) ||
            !TargetTriple::parse(domain_.host_triple, host_)) {
            return fail({}, "invalid build or host target triple");
        }
        return true;
    }

private:
    const BuildEvalDomain& domain_;
    const SourceFile& source_;
    const BuildScript& script_;
    const Manifest& manifest_;
    std::string& err_;
    TargetTriple target_;
    TargetTriple host_;
    std::map<std::string, std::vector<std::string>> enums_;
    std::vector<std::unordered_map<std::string, Binding>> scopes_;
    std::vector<BuildOptions> option_sets_;
    StepId first_compile_ = kInvalidStep;
    bool legacy_ = false;
    bool installed_exe_ = false;
    bool installed_lib_ = false;
};

}  // namespace

bool BuildEvalDomain::evaluate(const std::string& source, const Manifest& mod, StepDag& dag,
                                BuildOptions& opts, BuildEvalResult& out, std::string& err) const {
    err.clear();
    if (source.size() > kMaxBuildSource) {
        err = "BuildEvalDomain: build.keel exceeds size limit";
        return false;
    }
    const SourceFile file("build.keel", source);
    const auto scanned = BuildLexer(file.text()).scan();
    const auto& tokens = scanned.tokens;
    if (scanned.nesting_limit) {
        err = "BuildEvalDomain: build.keel exceeds nesting limit";
        return false;
    }
    size_t nesting = 0, unary = 0;
    for (const auto& token : tokens) {
        if (token.kind == TokenKind::LBrace || token.kind == TokenKind::LBracket || token.kind == TokenKind::LParen) {
            ++nesting;
        } else if (nesting && (token.kind == TokenKind::RBrace || token.kind == TokenKind::RBracket ||
                               token.kind == TokenKind::RParen)) {
            --nesting;
        }
        unary = token.kind == TokenKind::Bang || token.kind == TokenKind::Minus || token.kind == TokenKind::Plus ||
                token.kind == TokenKind::Tilde || token.kind == TokenKind::Amp || token.kind == TokenKind::Star ||
                token.kind == TokenKind::KwTry || token.kind == TokenKind::KwComptime ? unary + 1 : 0;
        if (nesting > kMaxDepth || unary > kMaxDepth) {
            err = "BuildEvalDomain: build.keel exceeds nesting limit";
            return false;
        }
    }
    if (scanned.invalid) {
        err = "syntax error in build.keel";
        return false;
    }
    BuildScript script;
    try {
        ScriptReader(file.text(), tokens, script).read();
    } catch (const ParseLimit&) {
        err = "BuildEvalDomain: build.keel exceeds nesting limit";
        return false;
    } catch (const InvalidBuildSyntax&) {
        err = "syntax error in build.keel";
        return false;
    }
    auto effective = *this;
    if (effective.host_triple.empty()) effective.host_triple = native_host_triple();
    GraphEvaluator evaluator(effective, file, script, mod, err);
    if (!evaluator.targets() || !evaluator.run()) return false;
    std::string key = "keel.graph.v1";
    pack(key, mod.name);
    pack(key, mod.version);
    pack(key, format_fingerprint_hex(mod.fingerprint));
    pack(key, target_triple);
    pack(key, effective.host_triple);
    pack(key, source);
    pack(key, evaluator.options_.emit_build_cfg_keel());
    for (const auto& node : evaluator.dag_.steps()) {
        pack(key, node.name);
        pack(key, std::to_string(node.package_dependencies.size()));
        for (const auto& [alias, package] : node.package_dependencies) {
            pack(key, alias);
            pack(key, package);
        }
    }
    const auto digest = blake3_hex(key);
    (void)std::from_chars(digest.data(), digest.data() + 16, evaluator.result_.graph_key.hash, 16);
    dag = std::move(evaluator.dag_);
    opts = std::move(evaluator.options_);
    out = std::move(evaluator.result_);
    return true;
}

bool evaluate_build_keel(const std::string& source, const Manifest& mod, const std::string& target,
                         StepDag& dag, BuildOptions& opts, BuildEvalResult& out, std::string& err) {
    return BuildEvalDomain{target, {}, {}}.evaluate(source, mod, dag, opts, out, err);
}

bool synthesize_default_step_dag(const DefaultStepDag& layout, const Manifest& mod, const std::string& target,
                                 StepDag& dag, BuildEvalResult& out, std::string& err) {
    BuildOptions options;
    return evaluate_build_keel(eject_build_keel(mod, layout), mod, target, dag, options, out, err);
}

namespace {

constexpr size_t kActionRecordLimit = 1024 * 1024;
constexpr size_t kCasBlobLimit = 256 * 1024 * 1024;
constexpr std::string_view kRecordHeaderV1 = "keel.action.v1";
constexpr std::string_view kRecordHeaderV2 = "keel.action.v2";
constexpr std::string_view kRecordHeaderV3 = "keel.action.v3";
constexpr std::string_view kEarlyRecordHeader = "keel.early.v1";
constexpr std::string_view kUsedSymbolsMarker = "@used-symbols";
constexpr auto kRecordMode = fs::perms::owner_read | fs::perms::group_read | fs::perms::others_read;
constexpr std::string_view kStatIndexHeader = "stat-index.v2";
constexpr std::string_view kStepDagSnapshot = "step_dag.v1";

bool valid_digest(std::string_view key) {
    return key.size() == 64 && key.find_first_not_of("0123456789abcdef") == std::string_view::npos;
}

std::string hex_encode(std::string_view bytes) {
    static constexpr char kHex[] = "0123456789abcdef";
    std::string out(bytes.size() * 2, '0');
    for (size_t i = 0; i < bytes.size(); ++i) {
        out[i * 2] = kHex[static_cast<unsigned char>(bytes[i]) >> 4];
        out[i * 2 + 1] = kHex[static_cast<unsigned char>(bytes[i]) & 0x0F];
    }
    return out;
}

std::optional<std::string> hex_decode(std::string_view text) {
    if (text.size() % 2 != 0) return std::nullopt;
    const auto digit = [](char ch) -> int {
        if (ch >= '0' && ch <= '9') return ch - '0';
        if (ch >= 'a' && ch <= 'f') return ch - 'a' + 10;
        if (ch >= 'A' && ch <= 'F') return ch - 'A' + 10;
        return -1;
    };
    std::string out(text.size() / 2, '\0');
    for (size_t i = 0; i < out.size(); ++i) {
        const int high = digit(text[i * 2]);
        const int low = digit(text[i * 2 + 1]);
        if (high < 0 || low < 0) return std::nullopt;
        out[i] = static_cast<char>((high << 4) | low);
    }
    return out;
}

bool parse_unsigned(std::string_view text, uint64_t& out) {
    if (text.empty()) return false;
    const auto parsed = std::from_chars(text.data(), text.data() + text.size(), out);
    return parsed.ec == std::errc{} && parsed.ptr == text.data() + text.size();
}

std::string shard_slot(std::string_view key) {
    if (key.size() < 2) return "00";
    return std::string(key.substr(0, 2));
}

const char* env_value(const char* name) {
    const auto* value = std::getenv(name);
    return value && *value ? value : nullptr;
}

std::string strip_blake3_prefix(std::string_view hash) {
    if (hash.starts_with("blake3-")) hash.remove_prefix(7);
    return std::string(hash);
}

bool load_cache_file(const fs::path& path, size_t limit, std::string& out) {
    std::error_code error;
    if (!fs::is_regular_file(fs::symlink_status(path, error)) || error) return false;
    const auto size = fs::file_size(path, error);
    if (error || size > limit) return false;
    std::ifstream input(path, std::ios::binary);
    if (!input) return false;
    std::string bytes(static_cast<size_t>(size), '\0');
    if (!input.read(bytes.data(), static_cast<std::streamsize>(bytes.size())) ||
        input.peek() != std::ifstream::traits_type::eof() || input.bad()) return false;
    out = std::move(bytes);
    return true;
}

bool load_cache_or_base(const fs::path& path, size_t limit, std::string& out) {
    if (load_cache_file(path, limit, out)) return true;
    // Cache records and artifacts use a three-component shard path.
    const auto entry = path.parent_path().parent_path().filename() / path.parent_path().filename() /
                       path.filename();
    if (const auto bytes = find_base_cache_entry(entry.generic_string()); bytes && bytes->size() <= limit) {
        out.assign(*bytes);
        return true;
    }
    return false;
}

bool read_cas(const GlobalCacheLayout& layout, std::string_view digest, std::string& out) {
    if (!valid_digest(digest)) return false;
    const auto path = layout.cas_path(digest);
    try {
        const MappedCacheFile mapping(path);
        const auto bytes = mapping.bytes();
        if (bytes.size() <= kCasBlobLimit && blake3_hex(bytes) == digest) {
            out.assign(bytes);
            return true;
        }
    } catch (const std::exception&) {
        // Continue with the read-only cache tiers.
    }
    const auto relative = path.lexically_relative(layout.root()).generic_string();
    if (const auto bytes = find_base_cache_entry(relative);
        bytes && bytes->size() <= kCasBlobLimit && blake3_hex(*bytes) == digest) {
        out.assign(*bytes);
        return true;
    }
    return false;
}

void make_writable(const fs::path& path) noexcept {
    std::error_code ignored;
#ifdef _WIN32
    const auto attributes = GetFileAttributesW(path.c_str());
    if (attributes != INVALID_FILE_ATTRIBUTES) {
        (void)SetFileAttributesW(path.c_str(), attributes & ~static_cast<DWORD>(FILE_ATTRIBUTE_READONLY));
    }
#else
    (void)::chmod(path.c_str(), 0644);
#endif
    (void)ignored;
}

std::string read_source_bytes(const fs::path& path, uint64_t size, std::string& error) {
    if (size > 512ull * 1024 * 1024) {
        error = "source file too large: " + path.string();
        return {};
    }
    std::ifstream input(path, std::ios::binary);
    std::string bytes(static_cast<size_t>(size), '\0');
    if (!input || (!bytes.empty() && !input.read(bytes.data(), static_cast<std::streamsize>(size))) ||
        input.peek() != std::ifstream::traits_type::eof() || input.bad()) {
        error = "cannot read source file: " + path.string();
        return {};
    }
    return bytes;
}

bool stat_file_key(const fs::path& file, FileStatKey& key, std::string& error) {
#ifdef _WIN32
    struct _stat64 info {};
    if (_wstat64(file.c_str(), &info) != 0) {
        error = "cannot stat " + file.string();
        return false;
    }
    if (!(info.st_mode & _S_IFREG) || (info.st_mode & _S_IFMT) != _S_IFREG) {
        error = "not a regular file: " + file.string();
        return false;
    }
    key.device = static_cast<uint64_t>(info.st_dev);
    key.inode = static_cast<uint64_t>(info.st_ino);
    key.size = static_cast<uint64_t>(info.st_size);
    key.mtime_ns = static_cast<uint64_t>(info.st_mtime) * 1'000'000'000ull;
    // The CRT's st_ctime describes creation time on Windows.
#else
    struct stat info {};
    if (::stat(file.c_str(), &info) != 0) {
        error = "cannot stat " + file.string();
        return false;
    }
    if (!S_ISREG(info.st_mode)) {
        error = "not a regular file: " + file.string();
        return false;
    }
    key.device = static_cast<uint64_t>(info.st_dev);
    key.inode = static_cast<uint64_t>(info.st_ino);
    key.size = static_cast<uint64_t>(info.st_size);
#if defined(__APPLE__)
    key.mtime_ns = static_cast<uint64_t>(info.st_mtimespec.tv_sec) * 1'000'000'000ull +
                   static_cast<uint64_t>(info.st_mtimespec.tv_nsec);
    key.ctime_ns = static_cast<uint64_t>(info.st_ctimespec.tv_sec) * 1'000'000'000ull +
                   static_cast<uint64_t>(info.st_ctimespec.tv_nsec);
#else
    key.mtime_ns = static_cast<uint64_t>(info.st_mtim.tv_sec) * 1'000'000'000ull +
                   static_cast<uint64_t>(info.st_mtim.tv_nsec);
    key.ctime_ns = static_cast<uint64_t>(info.st_ctim.tv_sec) * 1'000'000'000ull +
                   static_cast<uint64_t>(info.st_ctim.tv_nsec);
#endif
#endif
    return true;
}

bool settled_stat_key(const FileStatKey& key) {
    using namespace std::chrono;
    const auto cutoff = duration_cast<nanoseconds>(system_clock::now().time_since_epoch() -
                                                   seconds(3)).count();
    return cutoff > 0 && key.ctime_ns != 0 &&
           std::max(key.mtime_ns, key.ctime_ns) < static_cast<uint64_t>(cutoff);
}

bool stat_size_matches(const fs::path& path, std::optional<uint64_t> expected, std::string& error) {
    std::error_code status_error;
    const auto status = fs::symlink_status(path, status_error);
    if (status_error || !fs::is_regular_file(status)) {
        error = "missing cache blob " + path.string();
        return false;
    }
    if (!expected) return true;
    const auto size = fs::file_size(path, status_error);
    if (status_error || static_cast<uint64_t>(size) != *expected) {
        error = "cache blob size mismatch " + path.string();
        return false;
    }
    return true;
}

bool write_atomic_file(const fs::path& path, std::string_view bytes) {
    try {
        publish_cache_file(path, bytes, false);
        return true;
    } catch (const std::exception&) {
        return false;
    }
}

void remove_file_safe(const fs::path& path) {
    std::error_code ignored;
    make_writable(path);
    (void)fs::remove(path, ignored);
}

void remove_tree_safe(const fs::path& path) {
    std::error_code ignored;
    if (!fs::exists(fs::symlink_status(path, ignored))) return;
    for (auto it = fs::recursive_directory_iterator(path, ignored);
         !ignored && it != fs::recursive_directory_iterator(); ++it) {
        if (fs::is_regular_file(it->symlink_status(ignored))) make_writable(it->path());
    }
    ignored.clear();
    (void)fs::remove_all(path, ignored);
}

std::set<std::string> output_paths(const BuildStep& step) {
    std::set<std::string> paths(step.outputs.begin(), step.outputs.end());
    if (!step.output_path.empty()) paths.insert(step.output_path);
    return paths;
}

bool declared_outputs(const BuildStep& step, const CachedActionResult& result) {
    const auto paths = output_paths(step);
    return paths.empty() || (paths.size() == result.artifacts.size() &&
        std::ranges::all_of(paths, [&](const auto& path) { return result.artifacts.contains(path); }));
}

bool load_action(const fs::path& path, CachedActionResult& result) {
    std::string record;
    if (!load_cache_or_base(path, kActionRecordLimit, record) || record.empty() || record.back() != '\n') return false;
    std::istringstream input(std::move(record));
    std::string line;
    if (!std::getline(input, line)) return false;
    const bool v3 = line == kRecordHeaderV3;
    const bool v2 = line == kRecordHeaderV2;
    if (!v3 && !v2 && line != kRecordHeaderV1) return false;
    if (!std::getline(input, line) || line.empty()) return false;
    if (v2 || v3) {
        const auto split = line.find('\t');
        if (split == std::string::npos) return false;
        const auto digest = line.substr(0, split);
        const auto size = line.substr(split + 1);
        if (digest != "-") {
            if (!valid_digest(digest)) return false;
            result.public_bmeta = digest;
        }
        if (size != "-") {
            uint64_t value = 0;
            const auto parsed = std::from_chars(size.data(), size.data() + size.size(), value);
            if (parsed.ec != std::errc() || parsed.ptr != size.data() + size.size()) return false;
            result.public_bmeta_size = value;
        }
    } else if (line != "-") {
        if (!valid_digest(line)) return false;
        result.public_bmeta = line;
    }
    bool used_section = false;
    while (std::getline(input, line)) {
        if (v3 && line == kUsedSymbolsMarker) {
            used_section = true;
            break;
        }
        if (line.size() < 66 || line[64] != '\t') return false;
        const auto digest = line.substr(0, 64);
        auto rest = line.substr(65);
        std::optional<uint64_t> size;
        if (v2 || v3) {
            const auto split = rest.rfind('\t');
            if (split == std::string::npos) return false;
            const auto size_text = rest.substr(split + 1);
            rest.resize(split);
            uint64_t value = 0;
            const auto parsed = std::from_chars(size_text.data(), size_text.data() + size_text.size(), value);
            if (parsed.ec != std::errc() || parsed.ptr != size_text.data() + size_text.size()) return false;
            size = value;
        }
        if (!valid_digest(digest) || build_path(rest) != rest ||
            !result.artifacts.emplace(rest, digest).second) {
            return false;
        }
        if (size) result.artifact_sizes.emplace(rest, *size);
    }
    if (!v3) return true;
    if (!used_section) return false;
    UsedSymbols* current = nullptr;
    uint64_t expected_positive = 0;
    uint64_t expected_negative = 0;
    uint64_t seen_positive = 0;
    uint64_t seen_negative = 0;
    const auto finish = [&] {
        return current == nullptr || (seen_positive == expected_positive && seen_negative == expected_negative);
    };
    while (std::getline(input, line)) {
        if (line.empty()) return false;
        const auto tab = line.find('\t');
        if (tab == std::string::npos || tab == 0) return false;
        const auto tag = line.substr(0, tab);
        const auto rest = line.substr(tab + 1);
        if (tag == "U") {
            if (!finish()) return false;
            const auto first = rest.find('\t');
            const auto second = first == std::string::npos ? std::string::npos : rest.find('\t', first + 1);
            if (first == std::string::npos || second == std::string::npos) return false;
            const auto package = hex_decode(rest.substr(0, first));
            const auto positive = rest.substr(first + 1, second - first - 1);
            const auto negative = rest.substr(second + 1);
            if (!package || !parse_unsigned(positive, expected_positive) ||
                !parse_unsigned(negative, expected_negative) || package->empty() ||
                result.used_symbols.contains(*package)) {
                return false;
            }
            auto [it, inserted] = result.used_symbols.emplace(*package, UsedSymbols{});
            if (!inserted) return false;
            it->second.upstream_package = *package;
            current = &it->second;
            seen_positive = 0;
            seen_negative = 0;
        } else if (tag == "P") {
            if (current == nullptr) return false;
            const auto split = rest.rfind('\t');
            if (split == std::string::npos) return false;
            const auto name = hex_decode(rest.substr(0, split));
            const auto digest = rest.substr(split + 1);
            if (!name || name->empty() || !valid_digest(digest)) return false;
            current->referenced.push_back({*name, digest});
            ++seen_positive;
        } else if (tag == "N") {
            if (current == nullptr) return false;
            const auto name = hex_decode(rest);
            if (!name) return false;
            current->negative.push_back(*name);
            ++seen_negative;
        } else {
            return false;
        }
    }
    if (!finish()) return false;
    for (auto& [package, used] : result.used_symbols) {
        (void)package;
        used.normalize();
    }
    return true;
}

std::string render_action_record(const CachedActionResult& result) {
    const bool v3 = !result.used_symbols.empty();
    std::string record(v3 ? kRecordHeaderV3 : kRecordHeaderV2);
    record += "\n" + result.public_bmeta.value_or("-") + "\t" +
              (result.public_bmeta_size ? std::to_string(*result.public_bmeta_size) : "-") + "\n";
    for (const auto& [name, digest] : result.artifacts) {
        record += digest + "\t" + name;
        if (const auto size = result.artifact_sizes.find(name); size != result.artifact_sizes.end())
            record += "\t" + std::to_string(size->second);
        else
            record += "\t0";
        record += "\n";
    }
    if (!v3) return record;
    record += std::string(kUsedSymbolsMarker) + "\n";
    for (const auto& [package, used] : result.used_symbols) {
        record += "U\t" + hex_encode(package) + "\t" + std::to_string(used.referenced.size()) +
                  "\t" + std::to_string(used.negative.size()) + "\n";
        for (const auto& reference : used.referenced) {
            record += "P\t" + hex_encode(reference.name) + "\t" + reference.symbol_digest + "\n";
        }
        for (const auto& name : used.negative) record += "N\t" + hex_encode(name) + "\n";
    }
    return record;
}

std::string render_early_record(const std::string& previous_action_key,
                                const std::map<std::string, HostBmeta>& upstreams) {
    std::string record(kEarlyRecordHeader);
    record += "\n" + previous_action_key + "\n" + std::to_string(upstreams.size()) + "\n";
    for (const auto& [path, meta] : upstreams) {
        record += "A\t" + hex_encode(path) + "\n";
        record += "H\t" + hex_encode(meta.pkg_name) + "\t" + meta.semantic_fingerprint + "\t" +
                  meta.link_fingerprint + "\t" + std::to_string(meta.symbols.size()) + "\n";
        for (const auto& symbol : meta.symbols) {
            record += "S\t" + std::to_string(static_cast<unsigned>(symbol.kind)) + "\t" +
                      (symbol.is_template ? "1" : "0") + (symbol.is_comptime ? "1" : "0") + "\t" +
                      hex_encode(symbol.name) + "\t" + hex_encode(symbol.signature) + "\t" +
                      symbol.symbol_digest + "\n";
        }
    }
    return record;
}

bool parse_early_record(const fs::path& path, std::string& previous_action_key,
                        std::map<std::string, HostBmeta>& upstreams) {
    std::string record;
    if (!load_cache_or_base(path, kActionRecordLimit, record) || record.empty() || record.back() != '\n') return false;
    std::istringstream input(std::move(record));
    std::string line;
    if (!std::getline(input, line) || line != kEarlyRecordHeader) return false;
    if (!std::getline(input, previous_action_key) || !valid_digest(previous_action_key)) return false;
    if (!std::getline(input, line)) return false;
    uint64_t count = 0;
    if (!parse_unsigned(line, count) || count > 4096) return false;
    for (uint64_t index = 0; index < count; ++index) {
        if (!std::getline(input, line) || !line.starts_with("A\t")) return false;
        const auto path_bytes = hex_decode(line.substr(2));
        if (!path_bytes || path_bytes->empty() || upstreams.contains(*path_bytes)) return false;
        if (!std::getline(input, line) || !line.starts_with("H\t")) return false;
        const auto first = line.find('\t', 2);
        const auto second = first == std::string::npos ? std::string::npos : line.find('\t', first + 1);
        const auto third = second == std::string::npos ? std::string::npos : line.find('\t', second + 1);
        if (third == std::string::npos) return false;
        const auto pkg = hex_decode(line.substr(2, first - 2));
        const auto semantic = line.substr(first + 1, second - first - 1);
        const auto link = line.substr(second + 1, third - second - 1);
        const auto symbol_count_text = line.substr(third + 1);
        if (!pkg || pkg->empty() || !valid_digest(semantic) || !valid_digest(link)) return false;
        uint64_t symbol_count = 0;
        if (!parse_unsigned(symbol_count_text, symbol_count) || symbol_count > 1'000'000) return false;
        HostBmeta meta;
        meta.pkg_name = *pkg;
        meta.semantic_fingerprint = semantic;
        meta.link_fingerprint = link;
        for (uint64_t slot = 0; slot < symbol_count; ++slot) {
            if (!std::getline(input, line) || !line.starts_with("S\t")) return false;
            const auto f1 = line.find('\t', 2);
            const auto f2 = f1 == std::string::npos ? std::string::npos : line.find('\t', f1 + 1);
            const auto f3 = f2 == std::string::npos ? std::string::npos : line.find('\t', f2 + 1);
            const auto f4 = f3 == std::string::npos ? std::string::npos : line.find('\t', f3 + 1);
            if (f4 == std::string::npos) return false;
            const auto kind_text = line.substr(2, f1 - 2);
            const auto flags = line.substr(f1 + 1, f2 - f1 - 1);
            const auto name = hex_decode(line.substr(f2 + 1, f3 - f2 - 1));
            const auto signature = hex_decode(line.substr(f3 + 1, f4 - f3 - 1));
            const auto digest = line.substr(f4 + 1);
            uint64_t kind = 0;
            if (!parse_unsigned(kind_text, kind) || kind > 7 || flags.size() != 2 ||
                !name || !signature || !valid_digest(digest)) {
                return false;
            }
            ExportedSymbol symbol;
            symbol.kind = static_cast<ExportKind>(kind);
            symbol.name = *name;
            symbol.signature = *signature;
            symbol.symbol_digest = digest;
            symbol.is_template = flags[0] == '1';
            symbol.is_comptime = flags[1] == '1';
            if (symbol.name.empty()) return false;
            meta.symbols.push_back(std::move(symbol));
        }
        upstreams.emplace(*path_bytes, std::move(meta));
    }
    return true;
}

}  // namespace

std::string CachedActionResult::artifact_digest() const {
    std::string key = "keel.artifacts.v1";
    for (const auto& [name, digest] : artifacts) {
        pack(key, name);
        pack(key, digest);
    }
    return blake3_hex(key);
}

std::string CachedActionResult::compile_digest() const {
    return public_bmeta ? *public_bmeta : artifact_digest();
}

namespace {

std::string compose_action_key(const BuildStep& step, const ActionSpec& spec,
                               const PathVirtualizer& virtualizer, bool early) {
    const auto path_key = [&](std::string_view path) {
        return virtualizer.empty() ? normalize_cache_path(path) : virtualizer.virtualize(path);
    };
    std::string key = early ? "keel.early.v1" : "keel.action.v1";
    pack(key, std::to_string(static_cast<unsigned>(step.kind)));
    pack(key, step.name);
    pack(key, spec.toolchain);
    pack(key, spec.target);
    pack(key, spec.options_key);
    pack(key, step.target);
    pack(key, step.optimize);
    const auto paths = output_paths(step);
    pack(key, std::to_string(paths.size()));
    for (const auto& path : paths) pack(key, path);
    pack(key, std::to_string(step.args.size()));
    for (const auto& arg : step.args) pack(key, arg);
    pack(key, std::to_string(step.inputs.size()));
    for (const auto& input : step.inputs) {
        pack(key, path_key(input.rel_path));
        pack(key, input.is_generated ? "generated" : "source");
    }
    if (!step.native_sources.empty() || !step.include_paths.empty() ||
        !step.system_libraries.empty() || step.shared_library) {
        pack(key, "native");
        pack(key, step.shared_library ? "shared" : "default");
        pack(key, std::to_string(step.native_sources.size()));
        for (const auto& source : step.native_sources) {
            pack(key, path_key(source.path.rel_path));
            pack(key, std::to_string(source.flags.size()));
            for (const auto& flag : source.flags) pack(key, flag);
        }
        pack(key, std::to_string(step.include_paths.size()));
        for (const auto& path : step.include_paths) pack(key, path_key(path.rel_path));
        pack(key, std::to_string(step.system_libraries.size()));
        for (const auto& library : step.system_libraries) pack(key, library);
    }
    pack(key, std::to_string(step.generated_files.size()));
    for (const auto& [name, bytes] : step.generated_files) {
        pack(key, name);
        pack(key, blake3_hex(bytes));
    }
    pack(key, std::to_string(step.package_dependencies.size()));
    for (const auto& [alias, package] : step.package_dependencies) {
        pack(key, alias);
        pack(key, package);
    }
    pack(key, std::to_string(step.modules.size()));
    for (const auto& [name, mount] : step.modules) {
        pack(key, name);
        pack(key, path_key(mount.rel_path));
    }
    pack(key, std::to_string(spec.inputs.size()));
    for (const auto& [name, digest] : spec.inputs) {
        pack(key, path_key(name));
        if (early && spec.upstreams.contains(name)) {
            // The early index is keyed by the consumer's own inputs and the
            // identity of its upstreams, never by the volatile `.bmeta` bytes.
            pack(key, "<upstream>");
            pack(key, spec.upstreams.at(name).pkg_name);
        } else {
            pack(key, digest);
        }
    }
    pack(key, std::to_string(spec.upstreams.size()));
    for (const auto& [name, meta] : spec.upstreams) {
        pack(key, path_key(name));
        pack(key, meta.pkg_name);
    }
    return blake3_hex(key);
}

fs::path early_index_path(const fs::path& global_root, std::string_view key) {
    return global_root / "early" / shard_slot(key) / std::string(key);
}

}  // namespace

std::string specialization_key(const SpecializationSpec& spec) {
    std::string material = "keel.specialization.v1";
    pack(material, spec.fn_id);
    pack(material, std::to_string(spec.concrete_type_args.size()));
    for (const auto& type : spec.concrete_type_args) pack(material, type);
    pack(material, spec.target_abi_fingerprint);
    pack(material, std::to_string(spec.spec_abi_rev));
    pack(material, std::to_string(spec.bmeta_deps.size()));
    for (const auto& [identity, digest] : spec.bmeta_deps) {
        pack(material, identity);
        pack(material, digest);
    }
    return blake3_hex(material);
}

std::string ActionCache::action_key(const BuildStep& step, const ActionSpec& spec) {
    return action_key(step, spec, PathVirtualizer{});
}

std::string ActionCache::action_key(const BuildStep& step, const ActionSpec& spec,
                                    const PathVirtualizer& virtualizer) {
    return compose_action_key(step, spec, virtualizer, false);
}

void ActionCache::set_path_virtualizer(PathVirtualizer virtualizer) {
    std::lock_guard lock(mutex_);
    virtualizer_ = std::move(virtualizer);
}

PathVirtualizer ActionCache::path_virtualizer() const {
    std::lock_guard lock(mutex_);
    return virtualizer_;
}

bool ActionCache::try_early_cutoff(const BuildStep& step, const ActionSpec& spec,
                                   const fs::path& action_path, const fs::path& early_path,
                                   CachedActionResult& out) {
    if (spec.upstreams.empty()) return false;
    std::string previous_key;
    std::map<std::string, HostBmeta> previous_upstreams;
    if (!parse_early_record(early_path, previous_key, previous_upstreams)) return false;
    if (previous_key == action_path.filename().string()) return false;
    CachedActionResult prior;
    if (!load_action(GlobalCacheLayout(global_root_).action_path(previous_key), prior)) return false;
    if (!declared_outputs(step, prior)) return false;
    if (prior.used_symbols.size() != spec.upstreams.size()) return false;
    std::string ignored;
    if (!verify_cas(global_root_, prior, false, ignored)) return false;

    bool level2 = false;
    for (const auto& [path, current] : spec.upstreams) {
        const auto previous = previous_upstreams.find(path);
        if (previous == previous_upstreams.end()) return false;
        const auto used = prior.used_symbols.find(current.pkg_name);
        if (used == prior.used_symbols.end()) return false;
        const auto verdict = evaluate_early_cutoff(previous->second, current, used->second, true);
        if (!verdict.hit()) {
            std::lock_guard guard(mutex_);
            ++early_stats_.invalidations;
            return false;
        }
        if (verdict.kind == EarlyCutoffVerdictKind::Level2) level2 = true;
    }

    // Reuse the consumer's cached artifacts under the new action key and chain
    // the early index forward so later runs hit the exact record directly.
    CachedActionResult result = prior;
    try {
        publish_cache_file(action_path, render_action_record(result), false, kRecordMode);
        publish_cache_file(
            early_path,
            render_early_record(action_path.filename().string(), spec.upstreams), false, kRecordMode);
    } catch (const std::exception&) {
        return false;
    }
    {
        std::lock_guard guard(mutex_);
        ++metrics_.hits;
        if (level2) ++early_stats_.level2_hits;
        else ++early_stats_.level1_hits;
    }
    out = std::move(result);
    return true;
}

bool ActionCache::run(const BuildStep& step, const ActionSpec& spec, const Executor& execute,
                       CachedActionResult& out, std::string& err) {
    err.clear();
    const bool cacheable = !step.side_effect && step.kind != StepKind::UpdateSourceFiles;
    if (cacheable && (spec.toolchain.empty() || !std::ranges::all_of(spec.inputs, [](const auto& item) {
            return valid_digest(item.second);
        }) || !std::ranges::all_of(step.inputs, [&](const auto& input) {
            return spec.inputs.contains(input.rel_path);
        }) || !std::ranges::all_of(spec.upstreams, [&](const auto& upstream) {
            return spec.inputs.contains(upstream.first);
        }))) {
        err = "cacheable action requires a toolchain identity and a BLAKE3 digest for every input";
        return false;
    }

    const auto virtualizer = path_virtualizer();
    return run_keyed(step, spec, virtualizer, action_key(step, spec, virtualizer), execute, out, err);
}

bool ActionCache::run_specialization(const SpecializationSpec& spec,
                                     const SpecializationCompiler& compile,
                                     std::string& object_digest, std::string& err) {
    object_digest.clear();
    err.clear();
    if (!valid_digest(spec.fn_id) || spec.target_abi_fingerprint.empty() || spec.spec_abi_rev == 0 ||
        spec.concrete_type_args.empty() ||
        !std::ranges::all_of(spec.concrete_type_args, [](const auto& type) { return !type.empty(); }) ||
        !std::ranges::all_of(spec.bmeta_deps, [](const auto& dep) {
            return !dep.first.empty() && valid_digest(dep.second);
        })) {
        err = "specialization requires a function content ID, concrete types, an ABI, and valid .bmeta digests";
        return false;
    }
    BuildStep step;
    step.name = "generic specialization";
    step.kind = StepKind::CompileLib;
    step.outputs = {"specialization.o"};
    CachedActionResult result;
    const auto execute = [&](ActionOutputs& outputs, std::string& error) {
        std::string object;
        if (!compile(object, error)) return false;
        if (object.empty()) {
            error = "specialization compiler returned an empty object";
            return false;
        }
        outputs.artifacts.emplace(step.outputs.front(), std::move(object));
        return true;
    };
    if (!run_keyed(step, {}, {}, specialization_key(spec), execute, result, err)) return false;
    object_digest = result.artifacts.at(step.outputs.front());
    return true;
}

bool ActionCache::run_wasm_chunk(const WasmChunk& chunk, const WasmChunkCompiler& compile,
                                 std::string& wasm_digest, std::string& err) {
    wasm_digest.clear();
    err.clear();
    if (!valid_digest(chunk.key)) {
        err = "invalid WASM chunk key for `" + chunk.package.name + "`";
        return false;
    }
    BuildStep step;
    step.name = "WASM chunk " + chunk.package.name;
    step.kind = StepKind::CompileLib;
    step.outputs = {"chunk.wasm"};
    CachedActionResult result;
    const auto execute = [&](ActionOutputs& outputs, std::string& error) {
        if (!compile) {
            error = "layered WASM builds require a chunk code generator (use check to inspect the plan)";
            return false;
        }
        std::string wasm;
        if (!compile(chunk, wasm, error)) return false;
        constexpr std::string_view header{"\0asm\1\0\0\0", 8};
        if (!std::string_view(wasm).starts_with(header)) {
            error = "chunk compiler returned invalid WebAssembly for `" + chunk.package.name + "`";
            return false;
        }
        outputs.artifacts.emplace(step.outputs.front(), std::move(wasm));
        return true;
    };
    if (!run_keyed(step, {}, {}, chunk.key, execute, result, err)) return false;
    wasm_digest = result.artifacts.at(step.outputs.front());
    return true;
}

bool ActionCache::run_native_package(const std::string& key, const Executor& compile,
                                     CachedActionResult& result, std::string& error) {
    if (!valid_digest(key)) {
        error = "invalid native package action key";
        return false;
    }
    BuildStep step;
    step.name = "native PIC package";
    step.kind = StepKind::CompileLib;
    step.outputs = {"package.a"};
    return run_keyed(step, {}, {}, key, [&](ActionOutputs& outputs, std::string& failure) {
        if (!compile(outputs, failure)) return false;
        if (!outputs.public_bmeta || outputs.public_bmeta->empty()) {
            failure = "native PIC package is missing binary interface metadata";
            return false;
        }
        return true;
    }, result, error);
}

bool ActionCache::run_keyed(const BuildStep& step, const ActionSpec& spec,
                             const PathVirtualizer& virtualizer, const std::string& key,
                             const Executor& execute, CachedActionResult& out, std::string& err) {
    const bool cacheable = !step.side_effect && step.kind != StepKind::UpdateSourceFiles;
    const GlobalCacheLayout layout(global_root_);
    const auto action = layout.action_path(key);
    std::unique_lock lock(mutex_);
    if (cacheable) {
        completed_.wait(lock, [&] { return !in_flight_.contains(key); });
        CachedActionResult cached;
        std::string ignored;
        if (load_action(action, cached) && declared_outputs(step, cached) &&
            verify_cas(global_root_, cached, false, ignored)) {
            ++metrics_.hits;
            out = std::move(cached);
            return true;
        }
        ++metrics_.misses;
        in_flight_.insert(key);
    } else {
        ++metrics_.bypasses;
    }
    lock.unlock();

    // Cross-process singleflight: the first process publishes, everyone else
    // waits here and then re-checks the action cache for free.
    std::optional<SingleflightLock> flight;
    if (cacheable) {
        try {
            flight.emplace(cache_lock_path(layout.lock_path(key), current_cache_zones().scratch));
        } catch (const std::exception& error) {
            err = "cannot acquire cache lock for `" + step.name + "`: " + error.what();
            lock.lock();
            in_flight_.erase(key);
            lock.unlock();
            completed_.notify_all();
            return false;
        }
        CachedActionResult cached;
        std::string ignored;
        if (load_action(action, cached) && declared_outputs(step, cached) &&
            verify_cas(global_root_, cached, false, ignored)) {
            {
                std::lock_guard guard(mutex_);
                ++metrics_.hits;
            }
            out = std::move(cached);
            lock.lock();
            in_flight_.erase(key);
            lock.unlock();
            completed_.notify_all();
            return true;
        }
    }

    const bool supports_cutoff = cacheable && !spec.upstreams.empty();
    const auto early = supports_cutoff
        ? early_index_path(global_root_, compose_action_key(step, spec, virtualizer, true))
        : fs::path{};
    const auto publish = [&] {
        if (supports_cutoff && try_early_cutoff(step, spec, action, early, out)) {
            return true;
        }
        ActionOutputs outputs;
        if (!execute(outputs, err)) {
            if (err.empty()) err = "action failed: " + step.name;
            return false;
        }
        CachedActionResult result;
        for (const auto& [name, bytes] : outputs.artifacts) {
            if (build_path(name) != name || bytes.size() > kCasBlobLimit) {
                err = "invalid or oversized action output `" + name + "`";
                return false;
            }
            result.artifacts.emplace(name, blake3_hex(bytes));
            result.artifact_sizes.emplace(name, static_cast<uint64_t>(bytes.size()));
        }
        if (outputs.public_bmeta) {
            if (outputs.public_bmeta->size() > kCasBlobLimit) {
                err = "public .bmeta exceeds cache blob limit";
                return false;
            }
            result.public_bmeta = blake3_hex(*outputs.public_bmeta);
            result.public_bmeta_size = static_cast<uint64_t>(outputs.public_bmeta->size());
        }
        result.used_symbols = outputs.used_symbols;
        for (auto& [package, used] : result.used_symbols) {
            if (used.upstream_package.empty()) used.upstream_package = package;
            used.normalize();
        }
        if (!declared_outputs(step, result)) {
            err = "action output does not match declared paths for `" + step.name + "`";
            return false;
        }
        const auto record = render_action_record(result);
        if (record.size() > kActionRecordLimit) {
            err = "action output manifest exceeds cache limit";
            return false;
        }

        lock.lock();
        const auto save_blob = [&](const std::string& digest, std::string_view bytes) {
            const auto path = layout.cas_path(digest);
            std::string existing;
            if (load_cache_file(path, bytes.size(), existing) && existing == bytes) return;
            publish_cache_file(path, bytes, false, kRecordMode);
        };
        for (const auto& [name, digest] : result.artifacts) save_blob(digest, outputs.artifacts.at(name));
        if (result.public_bmeta) save_blob(*result.public_bmeta, *outputs.public_bmeta);
        if (cacheable) {
            publish_cache_file(action, record, false, kRecordMode);
            if (!spec.upstreams.empty())
                publish_cache_file(early, render_early_record(key, spec.upstreams), false, kRecordMode);
        }
        out = std::move(result);
        return true;
    };

    bool success = false;
    try {
        success = publish();
    } catch (const std::exception& error) {
        err = "action `" + step.name + "` failed: " + error.what();
    } catch (...) {
        err = "action `" + step.name + "` failed with an unknown error";
    }
    if (cacheable) {
        if (!lock.owns_lock()) lock.lock();
        in_flight_.erase(key);
        lock.unlock();
        completed_.notify_all();
    }
    return success;
}

bool ActionCache::read_blob(std::string_view digest, std::string& out) const {
    std::lock_guard lock(mutex_);
    return read_cas(GlobalCacheLayout(global_root_), digest, out);
}

bool ActionCache::trim(size_t max_actions, std::string& err) {
    std::lock_guard lock(mutex_);
    err.clear();
    try {
        const GlobalCacheLayout layout(global_root_);
        const auto scan_shard = [&](std::string_view directory) {
            std::vector<fs::path> paths;
            const auto root = layout.root() / directory;
            if (!fs::is_directory(fs::symlink_status(root))) return paths;
            for (const auto& shard : fs::directory_iterator(root)) {
                if (!fs::is_directory(shard.symlink_status())) continue;
                for (const auto& entry : fs::directory_iterator(shard.path())) {
                    if (valid_digest(entry.path().filename().string())) paths.push_back(entry.path());
                }
            }
            std::ranges::sort(paths);
            return paths;
        };
        auto actions = scan_shard("ac");
        std::set<std::string> referenced;
        size_t retained = 0;
        for (auto action = actions.rbegin(); action != actions.rend(); ++action) {
            CachedActionResult result;
            std::string ignored;
            if (retained >= max_actions || !load_action(*action, result) ||
                !verify_cas(global_root_, result, false, ignored)) {
                remove_file_safe(*action);
                ++metrics_.action_evictions;
                continue;
            }
            ++retained;
            if (result.public_bmeta) referenced.insert(*result.public_bmeta);
            for (const auto& [name, digest] : result.artifacts) referenced.insert(digest);
        }
        for (const auto& blob : scan_shard("cas")) {
            if (!referenced.contains(blob.filename().string())) {
                remove_file_safe(blob);
                ++metrics_.blob_evictions;
            }
        }
        const auto prune_shards = [&](std::string_view directory) {
            std::error_code ignored;
            const auto root = layout.root() / directory;
            if (!fs::is_directory(fs::symlink_status(root, ignored))) return;
            std::vector<fs::path> empty;
            for (const auto& shard : fs::directory_iterator(root, ignored)) {
                std::error_code empty_error;
                if (shard.is_directory(empty_error) && !empty_error && fs::is_empty(shard.path(), empty_error) &&
                    !empty_error) {
                    empty.push_back(shard.path());
                }
            }
            for (const auto& shard : empty) fs::remove(shard, ignored);
        };
        prune_shards("ac");
        prune_shards("cas");
        return true;
    } catch (const fs::filesystem_error& error) {
        err = "cache eviction failed: " + std::string(error.what());
        return false;
    }
}

CacheMetrics ActionCache::metrics() const {
    std::lock_guard lock(mutex_);
    return metrics_;
}

EarlyCutoffStats ActionCache::early_cutoff_stats() const {
    std::lock_guard lock(mutex_);
    return early_stats_;
}

GlobalCacheLayout::GlobalCacheLayout(std::filesystem::path root)
    : root_(std::move(root).lexically_normal()) {}

std::filesystem::path GlobalCacheLayout::cas_path(std::string_view digest) const {
    return root_ / "cas" / shard_slot(digest) / std::string(digest);
}

std::filesystem::path GlobalCacheLayout::cgu_object_path(std::string_view key) const {
    return root_ / "cas" / shard_slot(key) / ("cgu-" + std::string(key) + ".o");
}

std::filesystem::path GlobalCacheLayout::kir_manifest_path(std::string_view key) const {
    return root_ / "cas" / shard_slot(key) / ("kir-" + std::string(key) + ".cgu");
}

std::vector<std::string> parse_cgu_cache_index(std::string_view filename, std::string_view bytes) {
    constexpr size_t row_size = 65;  // 64 hex digits and a newline
    if (bytes.size() > kActionRecordLimit ||
        bytes.size() < 2 * row_size || bytes.size() % row_size != 0 ||
        bytes[64] != '\n' ||
        bytes.substr(0, 64) != blake3_hex(std::string(filename).append(bytes.substr(row_size)))) {
        return {};
    }
    std::vector<std::string> digests;
    for (size_t offset = row_size; offset < bytes.size(); offset += row_size) {
        const auto digest = bytes.substr(offset, 64);
        if (!valid_digest(digest) || bytes[offset + 64] != '\n') return {};
        digests.emplace_back(digest);
    }
    return digests;
}

std::vector<std::string> read_cgu_cache_index(const std::filesystem::path& path) {
    std::string bytes;
    if (!load_cache_or_base(path, kActionRecordLimit, bytes)) return {};
    return parse_cgu_cache_index(path.filename().string(), bytes);
}

void write_cgu_cache_index(const std::filesystem::path& path, std::span<const std::string> digests) {
    if (digests.empty() || digests.size() >= kActionRecordLimit / 65) return;
    std::string rows;
    for (const auto& digest : digests) {
        if (!valid_digest(digest)) return;
        rows += digest;
        rows.push_back('\n');
    }
    // An unwritable index is a cache miss on the next build.
    (void)write_atomic_file(path, blake3_hex(path.filename().string() + rows) + "\n" + rows);
}

std::filesystem::path GlobalCacheLayout::action_path(std::string_view key) const {
    return root_ / "ac" / shard_slot(key) / std::string(key);
}

std::filesystem::path GlobalCacheLayout::package_shard(std::string_view hash) const {
    return root_ / "p" / shard_slot(hash);
}

std::filesystem::path GlobalCacheLayout::package_path(std::string_view hash) const {
    return package_shard(hash) / std::string(hash);
}

std::filesystem::path GlobalCacheLayout::runtime_path(std::string_view target) const {
    return root_ / "rt" / std::string(target);
}

std::filesystem::path GlobalCacheLayout::lock_path(std::string_view key) const {
    return root_ / "locks" / shard_slot(key) / (std::string(key) + ".lock");
}

bool cache_native_dylib(const GlobalCacheLayout& layout, std::string_view key, std::string_view suffix,
                        const NativeDylibBuilder& link, fs::path& library, std::string& error) {
    if (!valid_digest(key) || (suffix != ".so" && suffix != ".dylib" && suffix != ".dll")) {
        error = "invalid merged native dependency key or library suffix";
        return false;
    }
    const auto name = "libkeel_deps_" + std::string(key) + std::string(suffix);
    const auto directory = layout.runtime_path("native-deps") / key;
    const auto ready = [&](const fs::path& candidate) {
        std::error_code ec;
        const auto nonempty = [&](const fs::path& path) {
            return fs::is_regular_file(fs::symlink_status(path, ec)) && fs::file_size(path, ec) > 0 && !ec;
        };
        return nonempty(candidate) && (suffix != ".dll" || nonempty(fs::path(candidate).replace_extension(".lib")));
    };
    library = directory / name;
    if (ready(library)) return true;

    try {
        SingleflightLock flight(layout.lock_path(key));
        if (ready(library)) return true;
        const auto staging = directory.parent_path() /
            (std::string(key) + "." + cache_random_suffix() + ".tmp");
        fs::create_directories(directory.parent_path());
        if (!fs::create_directory(staging)) throw std::runtime_error("cannot stage merged native library");
        struct RemoveStaging {
            const fs::path& path;
            ~RemoveStaging() {
                std::error_code ec;
                fs::remove_all(path, ec);
            }
        } cleanup{staging};
        const auto candidate = staging / name;
        if (!link(candidate, error)) return false;
        if (!ready(candidate)) {
            error = "native linker did not produce the merged dependency library";
            return false;
        }
        fs::remove_all(directory);  // Discard an incomplete entry under the writer lock.
        fs::rename(staging, directory);
        return true;
    } catch (const std::exception& failure) {
        error = "cannot cache merged native library: " + std::string(failure.what());
        return false;
    }
}

std::filesystem::path resolve_global_cache_root(std::optional<std::filesystem::path> override) {
    if (override) return override->lexically_normal();
    if (const auto* env = env_value("KEEL_GLOBAL_CACHE_DIR")) return fs::path(env).lexically_normal();
#ifdef _WIN32
    if (const auto* local = env_value("LOCALAPPDATA")) {
        return (fs::path(local) / "keel" / "cache").lexically_normal();
    }
#else
#if defined(__linux__)
    if (const auto* xdg = env_value("XDG_CACHE_HOME")) return (fs::path(xdg) / "keel").lexically_normal();
#endif
    if (const auto* home = env_value("HOME")) return (fs::path(home) / ".cache" / "keel").lexically_normal();
#endif
    return (fs::temp_directory_path() / "keel-cache").lexically_normal();
}

std::filesystem::path resolve_local_cache_root(const std::filesystem::path& project,
                                               std::optional<std::filesystem::path> override) {
    if (override) return override->lexically_normal();
    if (const auto* env = env_value("KEEL_LOCAL_CACHE_DIR")) return fs::path(env).lexically_normal();
    return resolve_cache_zones(project).local_cache;
}

bool global_package_cache_enabled() {
    if (env_value("KEEL_GLOBAL_CACHE_DIR")) return true;
    const auto* opt_in = env_value("KEEL_GLOBAL_CACHE");
    return opt_in && std::string_view(opt_in) != "0" && std::string_view(opt_in) != "false";
}

CacheRoots resolve_cache_roots(const std::filesystem::path& project,
                               std::optional<std::filesystem::path> global_override,
                               std::optional<std::filesystem::path> local_override) {
    CacheRoots roots;
    roots.local = resolve_local_cache_root(project, local_override);
    if (global_override) {
        roots.global = global_override->lexically_normal();
        roots.global_source = "explicit";
    } else if (env_value("KEEL_GLOBAL_CACHE_DIR")) {
        roots.global = resolve_global_cache_root();
        roots.global_source = "KEEL_GLOBAL_CACHE_DIR";
    } else {
        roots.global = resolve_global_cache_root();
#ifdef _WIN32
        roots.global_source = env_value("LOCALAPPDATA") ? "LOCALAPPDATA" : "fallback";
#elif defined(__linux__)
        roots.global_source = env_value("XDG_CACHE_HOME") ? "XDG_CACHE_HOME" : "HOME";
#else
        roots.global_source = "HOME";
#endif
    }
    roots.global_packages_enabled = global_package_cache_enabled();
    return roots;
}

std::string normalize_cache_path(std::string_view path) {
    if (path.empty()) return {};
    auto normalized = fs::path(std::string(path)).lexically_normal().generic_string();
    while (normalized.size() > 1 && normalized.ends_with('/')) normalized.pop_back();
    return normalized;
}

namespace {

std::string strip_slashes(std::string value) {
    while (value.size() > 1 && value.ends_with('/')) value.pop_back();
    if (!value.empty() && value.front() != '/') value.insert(value.begin(), '/');
    return value;
}

}  // namespace

void PathVirtualizer::add_mapping(std::string real_prefix, std::string virtual_prefix) {
    auto normalized_real = normalize_cache_path(real_prefix);
    auto normalized_virtual = strip_slashes(normalize_cache_path(virtual_prefix));
    if (normalized_real.empty() || normalized_virtual.empty()) return;
    std::erase_if(mappings_, [&](const PathMapping& mapping) {
        return mapping.real_prefix == normalized_real || mapping.virtual_prefix == normalized_virtual;
    });
    mappings_.push_back({std::move(normalized_real), std::move(normalized_virtual)});
    std::ranges::sort(mappings_, [](const PathMapping& a, const PathMapping& b) {
        return a.real_prefix.size() > b.real_prefix.size();
    });
}

std::string PathVirtualizer::virtualize(std::string_view path) const {
    const auto normalized = normalize_cache_path(path);
    for (const auto& mapping : mappings_) {
        if (normalized == mapping.real_prefix) return mapping.virtual_prefix;
        if (mapping.real_prefix == "/") {
            if (normalized.starts_with('/') && normalized.size() > 1) {
                return mapping.virtual_prefix + normalized.substr(1);
            }
            continue;
        }
        if (normalized.size() > mapping.real_prefix.size() &&
            normalized.starts_with(mapping.real_prefix) &&
            normalized[mapping.real_prefix.size()] == '/') {
            return mapping.virtual_prefix + normalized.substr(mapping.real_prefix.size());
        }
    }
    return normalized;
}

std::string PathVirtualizer::devirtualize(std::string_view path) const {
    const auto normalized = normalize_cache_path(path);
    for (const auto& mapping : mappings_) {
        if (normalized == mapping.virtual_prefix) return mapping.real_prefix;
        if (normalized.size() > mapping.virtual_prefix.size() &&
            normalized.starts_with(mapping.virtual_prefix) &&
            normalized[mapping.virtual_prefix.size()] == '/') {
            return mapping.real_prefix + normalized.substr(mapping.virtual_prefix.size());
        }
    }
    return normalized;
}

std::string package_virtual_prefix(std::string_view name, std::string_view version,
                                   std::string_view hash) {
    auto digest = strip_blake3_prefix(hash);
    if (digest.size() > 8) digest.resize(8);
    std::string result = "/keel-pkg/" + std::string(name);
    if (!version.empty()) result += "@" + std::string(version);
    if (!digest.empty()) result += "-" + digest;
    return result;
}

std::string workspace_virtual_prefix(std::string_view package) {
    return "/keel-ws/" + std::string(package);
}

std::string virtualize_path(std::string_view path, const PathVirtualizer& virtualizer) {
    return virtualizer.virtualize(path);
}

std::string devirtualize_path(std::string_view path, const PathVirtualizer& virtualizer) {
    return virtualizer.devirtualize(path);
}

std::optional<std::string> read_workspace_source(const fs::path& file, std::string& error) {
    auto& stats = cache_io_stats();
    for (int attempt = 0; attempt < 3; ++attempt) {
        error.clear();
        FileStatKey before, after;
        ++stats.stat_count;
        if (!stat_file_key(file, before, error)) return std::nullopt;
        ++stats.source_files_read;
        auto bytes = read_source_bytes(file, before.size, error);
        std::string stat_error;
        ++stats.stat_count;
        if (!stat_file_key(file, after, stat_error) || before != after) continue;
        if (!error.empty()) return std::nullopt;
        return bytes;
    }
    error = "source changed while reading: " + file.string();
    return std::nullopt;
}

WorkspaceHashIndex::WorkspaceHashIndex(std::filesystem::path index_path)
    : index_path_(std::move(index_path)) {}

WorkspaceHashIndex WorkspaceHashIndex::for_local_cache(const std::filesystem::path& local_root) {
    return WorkspaceHashIndex(local_root / kStatIndexHeader);
}

void WorkspaceHashIndex::clear() {
    std::lock_guard lock(mutex_);
    entries_.clear();
    ++revision_;
}

uint64_t WorkspaceHashIndex::hits() const noexcept {
    std::lock_guard lock(mutex_);
    return hits_;
}

uint64_t WorkspaceHashIndex::full_reads() const noexcept {
    std::lock_guard lock(mutex_);
    return full_reads_;
}

uint64_t WorkspaceHashIndex::stat_count() const noexcept {
    std::lock_guard lock(mutex_);
    return stat_count_;
}

std::optional<FileStatKey> WorkspaceHashIndex::stat_file(const fs::path& file, std::string& error) const {
    {
        std::lock_guard lock(mutex_);
        ++stat_count_;
    }
    FileStatKey key;
    if (!stat_file_key(file, key, error)) return std::nullopt;
    return key;
}

std::optional<std::string> WorkspaceHashIndex::lookup(const std::filesystem::path& file) const {
    std::string error;
    const auto key = stat_file(file, error);
    if (!key || !settled_stat_key(*key)) return std::nullopt;
    std::lock_guard lock(mutex_);
    const auto found = entries_.find(*key);
    if (found == entries_.end() || found->second.path != normalize_cache_path(file.string()))
        return std::nullopt;
    return found->second.digest;
}

std::optional<std::string> WorkspaceHashIndex::hash_file(const std::filesystem::path& file,
                                                         std::string& error) {
    const auto path = normalize_cache_path(file.string());
    for (int attempt = 0; attempt < 3; ++attempt) {
        error.clear();
        const auto before = stat_file(file, error);
        if (!before) return std::nullopt;
        {
            std::lock_guard lock(mutex_);
            const auto found = entries_.find(*before);
            if (settled_stat_key(*before) && found != entries_.end() &&
                found->second.path == path) {
                ++hits_;
                return found->second.digest;
            }
            ++full_reads_;
        }
        const auto bytes = read_source_bytes(file, before->size, error);
        std::string stat_error;
        auto after = stat_file(file, stat_error);
        if (const auto* forced = env_value("KEEL_TEST_FORCE_TORN_READ");
            attempt == 0 && forced && std::string_view(forced) == "1" && after)
            after->ctime_ns ^= 1;
        if (after != before) continue;
        if (!error.empty()) return std::nullopt;
        auto digest = blake3_hex(bytes);
        if (before->ctime_ns != 0) {
            std::lock_guard lock(mutex_);
            const auto found = entries_.find(*before);
            if (found == entries_.end() || found->second.path != path || found->second.digest != digest) {
                entries_.insert_or_assign(*before, Entry{*before, digest, path});
                ++revision_;
            }
        }
        return digest;
    }
    error = "source changed while hashing: " + file.string();
    return std::nullopt;
}

std::optional<std::string> WorkspaceHashIndex::hash_file(const std::filesystem::path& file) {
    std::string error;
    return hash_file(file, error);
}

std::string WorkspaceHashIndex::hash_file_or_throw(const std::filesystem::path& file) {
    std::string error;
    const auto digest = hash_file(file, error);
    if (!digest) throw std::runtime_error(error);
    return *digest;
}

void WorkspaceHashIndex::remember(const std::filesystem::path& file, std::string digest) {
    FileStatKey key;
    std::string error;
    if (!stat_file_key(file, key, error) || key.ctime_ns == 0) return;
    std::lock_guard lock(mutex_);
    entries_[key] = {key, std::move(digest), normalize_cache_path(file.string())};
    ++revision_;
}

bool WorkspaceHashIndex::load(std::string& error) {
    error.clear();
    if (!fs::exists(fs::symlink_status(index_path_))) return true;
    std::string contents;
    if (!load_cache_file(index_path_, 64ull * 1024 * 1024, contents)) {
        error = "cannot read " + index_path_.string();
        return false;
    }
    std::istringstream input(contents);
    std::string line;
    if (!std::getline(input, line) || line != kStatIndexHeader) {
        error = "invalid stat index header";
        return false;
    }
    std::map<FileStatKey, Entry> entries;
    while (std::getline(input, line)) {
        if (line.empty()) continue;
        std::istringstream fields(line);
        Entry entry;
        std::string digest;
        if (!(fields >> entry.key.device >> entry.key.inode >> entry.key.size >> entry.key.mtime_ns >>
              entry.key.ctime_ns >> digest >> std::ws) || entry.key.ctime_ns == 0 ||
            !valid_digest(digest)) {
            error = "invalid stat index entry";
            return false;
        }
        std::getline(fields, entry.path);
        entry.digest = digest;
        entries[entry.key] = std::move(entry);
    }
    {
        std::lock_guard lock(mutex_);
        entries_ = std::move(entries);
        saved_revision_ = ++revision_;
    }
    return true;
}

bool WorkspaceHashIndex::save(std::string& error) const {
    error.clear();
    std::ostringstream output;
    output << kStatIndexHeader << '\n';
    uint64_t snapshot;
    {
        std::lock_guard lock(mutex_);
        if (saved_revision_ == revision_) return true;
        snapshot = revision_;
        for (const auto& [key, entry] : entries_) {
            output << key.device << ' ' << key.inode << ' ' << key.size << ' ' << key.mtime_ns << ' '
                   << key.ctime_ns << ' ' << entry.digest << ' ' << entry.path << '\n';
        }
    }
    // Serialize saves so an older snapshot cannot overtake a newer one.
    std::lock_guard lock(mutex_);
    if (snapshot != revision_ || snapshot == saved_revision_) return true;
    if (!write_atomic_file(index_path_, output.str())) {
        error = "cannot write " + index_path_.string();
        return false;
    }
    saved_revision_ = snapshot;
    return true;
}

SingleflightLock::SingleflightLock(std::filesystem::path lock_path)
    : path_(std::move(lock_path)) {
    if (const auto* forced = env_value("KEEL_TEST_FORCE_ENOLCK"); forced && std::string_view(forced) == "1") {
        degraded_ = true;
        return;
    }
    const auto unavailable = [](const std::error_code& error) {
        return error == std::errc::no_lock_available || error == std::errc::operation_not_supported ||
            error == std::errc::function_not_supported || error == std::errc::read_only_file_system;
    };
    std::error_code error;
    try {
        ensure_cache_directory(path_.parent_path());
    } catch (const fs::filesystem_error& failure) {
        if (unavailable(failure.code())) { degraded_ = true; return; }
        throw;
    }
#ifdef _WIN32
    const auto unsupported_lock = [](DWORD failure) {
        return failure == ERROR_NOT_SUPPORTED || failure == ERROR_INVALID_FUNCTION ||
               failure == ERROR_CALL_NOT_IMPLEMENTED || failure == ERROR_WRITE_PROTECT ||
               failure == ERROR_NO_SYSTEM_RESOURCES;
    };
    handle_ = CreateFileW(path_.c_str(), GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                          nullptr, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (handle_ == INVALID_HANDLE_VALUE) {
        handle_ = nullptr;
        if (unsupported_lock(GetLastError())) { degraded_ = true; return; }
        throw std::runtime_error("cannot open lock " + path_.string());
    }
    OVERLAPPED overlapped{};
    if (!LockFileEx(handle_, LOCKFILE_EXCLUSIVE_LOCK, 0, MAXDWORD, MAXDWORD, &overlapped)) {
        const auto failure = GetLastError();
        CloseHandle(handle_);
        handle_ = nullptr;
        if (unsupported_lock(failure)) { degraded_ = true; return; }
        throw std::runtime_error("cannot acquire lock " + path_.string());
    }
#else
    fd_ = ::open(path_.c_str(), O_RDWR | O_CREAT | O_CLOEXEC, 0644);
    if (fd_ < 0) {
        error = {errno, std::generic_category()};
        if (unavailable(error)) { degraded_ = true; return; }
        throw fs::filesystem_error("open cache lock", path_, error);
    }
    while (::flock(fd_, LOCK_EX) != 0) {
        if (errno == EINTR) continue;
        error = {errno, std::generic_category()};
        ::close(fd_);
        fd_ = -1;
        if (unavailable(error)) { degraded_ = true; return; }
        throw fs::filesystem_error("acquire cache lock", path_, error);
    }
#endif
    locked_ = true;
}

SingleflightLock::~SingleflightLock() {
    unlock();
}

SingleflightLock::SingleflightLock(SingleflightLock&& other) noexcept
    : path_(std::move(other.path_)) {
#ifdef _WIN32
    handle_ = std::exchange(other.handle_, nullptr);
#else
    fd_ = std::exchange(other.fd_, -1);
#endif
    locked_ = std::exchange(other.locked_, false);
    degraded_ = std::exchange(other.degraded_, false);
}

SingleflightLock& SingleflightLock::operator=(SingleflightLock&& other) noexcept {
    if (this == &other) return *this;
    unlock();
    path_ = std::move(other.path_);
#ifdef _WIN32
    handle_ = std::exchange(other.handle_, nullptr);
#else
    fd_ = std::exchange(other.fd_, -1);
#endif
    locked_ = std::exchange(other.locked_, false);
    degraded_ = std::exchange(other.degraded_, false);
    return *this;
}

void SingleflightLock::unlock() {
    if (!locked_) return;
#ifdef _WIN32
    OVERLAPPED overlapped{};
    (void)UnlockFileEx(handle_, 0, MAXDWORD, MAXDWORD, &overlapped);
    if (handle_) CloseHandle(handle_);
    handle_ = nullptr;
#else
    (void)::flock(fd_, LOCK_UN);
    if (fd_ >= 0) ::close(fd_);
    fd_ = -1;
#endif
    locked_ = false;
}

namespace {

uint64_t path_bytes(const fs::path& path) {
    std::error_code error;
    if (!fs::exists(fs::symlink_status(path, error)) || error) return 0;
    if (fs::is_regular_file(fs::symlink_status(path, error))) {
        const auto size = fs::file_size(path, error);
        return error ? 0 : static_cast<uint64_t>(size);
    }
    uint64_t total = 0;
    for (auto it = fs::recursive_directory_iterator(path, error);
         !error && it != fs::recursive_directory_iterator(); ++it) {
        std::error_code entry_error;
        if (it->is_regular_file(entry_error) && !entry_error) {
            const auto size = it->file_size(entry_error);
            if (!entry_error) total += static_cast<uint64_t>(size);
        }
    }
    return total;
}

std::vector<fs::path> shard_files(const fs::path& root, std::string_view directory,
                                  bool (*accept)(std::string_view)) {
    std::vector<fs::path> files;
    std::error_code error;
    const auto base = root / directory;
    if (!fs::is_directory(fs::symlink_status(base, error)) || error) return files;
    for (const auto& shard : fs::directory_iterator(base, error)) {
        if (error) break;
        if (!shard.is_directory(error) || error) continue;
        for (const auto& entry : fs::directory_iterator(shard.path(), error)) {
            if (error) break;
            if (!entry.is_regular_file(error) || error) continue;
            const auto name = entry.path().filename().string();
            if (accept(name)) files.push_back(entry.path());
        }
    }
    return files;
}

std::string json_escape(std::string_view text) {
    std::string out;
    for (const char c : text) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default: out += c; break;
        }
    }
    return out;
}

std::string human_bytes(uint64_t bytes) {
    static constexpr std::string_view units[] = {"B", "KiB", "MiB", "GiB", "TiB"};
    double value = static_cast<double>(bytes);
    size_t unit = 0;
    while (value >= 1024.0 && unit + 1 < std::size(units)) {
        value /= 1024.0;
        ++unit;
    }
    std::ostringstream out;
    out << std::fixed << std::setprecision(unit == 0 ? 0 : 1) << value << ' ' << units[unit];
    return out.str();
}

bool is_older_than(const fs::path& path, fs::file_time_type cutoff) {
    std::error_code error;
    const auto stamp = fs::last_write_time(path, error);
    return !error && stamp < cutoff;
}

}  // namespace

CacheInfo inspect_global_cache(const std::filesystem::path& global_root,
                               const std::filesystem::path& local_root) {
    CacheInfo info;
    info.global_root = global_root.lexically_normal();
    info.local_root = local_root.lexically_normal();
    const GlobalCacheLayout layout(info.global_root);
    const auto cas = shard_files(layout.root(), "cas", valid_digest);
    const auto actions = shard_files(layout.root(), "ac", valid_digest);
    info.cas_count = static_cast<uint64_t>(cas.size());
    info.ac_count = static_cast<uint64_t>(actions.size());
    for (const auto& file : cas) info.cas_bytes += static_cast<uint64_t>(fs::file_size(file));
    for (const auto& file : actions) info.ac_bytes += static_cast<uint64_t>(fs::file_size(file));

    std::error_code error;
    const auto packages = layout.root() / "p";
    if (fs::is_directory(packages, error)) {
        for (const auto& shard : fs::directory_iterator(packages, error)) {
            if (!shard.is_directory(error)) continue;
            for (const auto& pkg : fs::directory_iterator(shard.path(), error)) {
                if (!pkg.is_directory(error) || error) continue;
                ++info.package_count;
                info.package_bytes += path_bytes(pkg.path());
            }
        }
    }
    info.runtime_bytes = path_bytes(layout.root() / "rt");
    info.lock_bytes = path_bytes(layout.root() / "locks");
    info.total_bytes = path_bytes(info.global_root);
    if (!info.local_root.empty()) info.local_bytes = path_bytes(info.local_root);
    return info;
}

bool verify_cas(const std::filesystem::path& global_root, const CachedActionResult& result,
                bool full_integrity, std::string& error) {
    error.clear();
    const GlobalCacheLayout layout(global_root);
    const auto check = [&](const std::string& digest, std::optional<uint64_t> size) {
        if (!valid_digest(digest)) {
            error = "invalid CAS digest";
            return false;
        }
        if (full_integrity) {
            std::string bytes;
            if (!read_cas(layout, digest, bytes)) {
                error = "integrity failure for blob " + digest;
                return false;
            }
            return true;
        }
        const auto path = layout.cas_path(digest);
        if (stat_size_matches(path, size, error)) return true;
        std::string bytes;
        if (!read_cas(layout, digest, bytes) || (size && bytes.size() != *size)) return false;
        error.clear();
        return true;
    };
    if (result.public_bmeta && !check(*result.public_bmeta, result.public_bmeta_size)) return false;
    for (const auto& [name, digest] : result.artifacts) {
        std::optional<uint64_t> size;
        if (const auto found = result.artifact_sizes.find(name); found != result.artifact_sizes.end()) {
            size = found->second;
        }
        if (!check(digest, size)) return false;
    }
    return true;
}

bool verify_cas(const std::filesystem::path& global_root, const CachedActionResult& result,
                std::string& error) {
    return verify_cas(global_root, result, false, error);
}

CacheIntegrityReport verify_integrity(const std::filesystem::path& global_root) {
    CacheIntegrityReport report;
    const GlobalCacheLayout layout(global_root);
    for (const auto& blob : shard_files(layout.root(), "cas", valid_digest)) {
        ++report.checked;
        std::string bytes;
        if (!read_cas(layout, blob.filename().string(), bytes)) {
            ++report.corrupted;
            report.corrupt_digests.push_back(blob.filename().string());
        }
    }
    return report;
}

bool verify_integrity(const std::filesystem::path& global_root, const CachedActionResult& result,
                      std::string& error) {
    return verify_cas(global_root, result, true, error);
}

bool save_step_dag_snapshot(const std::filesystem::path& local_root, std::string_view bytes,
                            std::string& error) {
    error.clear();
    if (!write_atomic_file(local_root / kStepDagSnapshot, bytes)) {
        error = "cannot write step DAG snapshot";
        return false;
    }
    return true;
}

bool load_step_dag_snapshot(const std::filesystem::path& local_root, std::string& bytes,
                            std::string& error) {
    error.clear();
    if (!load_cache_file(local_root / kStepDagSnapshot, 64ull * 1024 * 1024, bytes)) {
        error = "cannot read step DAG snapshot";
        return false;
    }
    return true;
}

std::optional<uint64_t> parse_human_size(std::string_view text) {
    while (!text.empty() && (text.front() == ' ' || text.front() == '\t')) text.remove_prefix(1);
    while (!text.empty() && (text.back() == ' ' || text.back() == '\t')) text.remove_suffix(1);
    if (text.empty()) return std::nullopt;
    uint64_t value = 0;
    const auto parsed = std::from_chars(text.data(), text.data() + text.size(), value);
    if (parsed.ec != std::errc() || parsed.ptr == text.data()) return std::nullopt;
    std::string_view suffix(parsed.ptr, static_cast<size_t>(text.data() + text.size() - parsed.ptr));
    const auto lower = [&] {
        std::string out(suffix);
        std::ranges::transform(out, out.begin(), [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
        return out;
    }();
    uint64_t multiplier = 1;
    if (lower.empty() || lower == "b") multiplier = 1;
    else if (lower == "k" || lower == "kb" || lower == "kib") multiplier = 1024ull;
    else if (lower == "m" || lower == "mb" || lower == "mib") multiplier = 1024ull * 1024;
    else if (lower == "g" || lower == "gb" || lower == "gib") multiplier = 1024ull * 1024 * 1024;
    else if (lower == "t" || lower == "tb" || lower == "tib") multiplier = 1024ull * 1024 * 1024 * 1024;
    else return std::nullopt;
    if (value > std::numeric_limits<uint64_t>::max() / multiplier) return std::nullopt;
    return value * multiplier;
}

std::optional<uint64_t> parse_human_duration_seconds(std::string_view text) {
    while (!text.empty() && (text.front() == ' ' || text.front() == '\t')) text.remove_prefix(1);
    while (!text.empty() && (text.back() == ' ' || text.back() == '\t')) text.remove_suffix(1);
    if (text.empty()) return std::nullopt;
    uint64_t value = 0;
    const auto parsed = std::from_chars(text.data(), text.data() + text.size(), value);
    if (parsed.ec != std::errc() || parsed.ptr == text.data()) return std::nullopt;
    std::string_view suffix(parsed.ptr, static_cast<size_t>(text.data() + text.size() - parsed.ptr));
    uint64_t multiplier = 1;
    if (suffix.empty() || suffix == "s") multiplier = 1;
    else if (suffix == "m") multiplier = 60;
    else if (suffix == "h") multiplier = 3600;
    else if (suffix == "d") multiplier = 86400;
    else if (suffix == "w") multiplier = 7 * 86400;
    else return std::nullopt;
    if (value > std::numeric_limits<uint64_t>::max() / multiplier) return std::nullopt;
    return value * multiplier;
}

namespace {

struct CacheCliArguments {
    std::string command;
    bool json = false;
    fs::path output;
    CacheRef ref;
    std::optional<fs::path> global;
    std::optional<fs::path> local;
    fs::path project{"."};
    std::optional<IoProfile> profile;
    std::optional<uint64_t> max_size;
    std::optional<uint64_t> max_age;
};

bool take_value(std::string_view arg, std::string_view prefix, int& index, int argc, char** argv,
                std::string& value) {
    if (arg.starts_with(prefix) && arg.size() > prefix.size()) {
        if (arg[prefix.size()] == '=') value = std::string(arg.substr(prefix.size() + 1));
        else return false;
        return true;
    }
    if (arg == prefix) {
        if (index + 1 < argc) {
            value = argv[++index];
            return true;
        }
        return false;
    }
    return false;
}

bool parse_cache_cli(int argc, char** argv, CacheCliArguments& out, std::string& error) {
    error.clear();
    for (int i = 0; i < argc; ++i) {
        const std::string_view arg(argv[i]);
        if (arg == "cache") continue;
        std::string value;
        if (arg == "info" || arg == "gc" || arg == "verify" || arg == "clean" || arg == "seal" ||
            arg == "push" || arg == "pull") {
            if (!out.command.empty() && out.command != arg) {
                error = "conflicting cache subcommands";
                return false;
            }
            out.command = std::string(arg);
        } else if (arg == "--json" || arg == "--format=json") {
            out.json = true;
        } else if (arg == "--format") {
            if (i + 1 < argc && std::string_view(argv[i + 1]) == "json") out.json = true;
            ++i;
        } else if (take_value(arg, "--global-cache-dir", i, argc, argv, value)) {
            out.global = fs::path(value);
        } else if (take_value(arg, "--local-cache-dir", i, argc, argv, value)) {
            out.local = fs::path(value);
        } else if (take_value(arg, "--project", i, argc, argv, value)) {
            out.project = fs::path(value);
        } else if (take_value(arg, "--io-profile", i, argc, argv, value)) {
            out.profile = parse_io_profile(value);
            if (!out.profile) {
                error = "invalid --io-profile";
                return false;
            }
        } else if (take_value(arg, "--workspace", i, argc, argv, value)) {
            out.ref.workspace = value;
        } else if (take_value(arg, "--branch", i, argc, argv, value)) {
            out.ref.branch = value;
        } else if (take_value(arg, "--client", i, argc, argv, value)) {
            out.ref.client = value;
        } else if (take_value(arg, "--max-size", i, argc, argv, value)) {
            out.max_size = parse_human_size(value);
            if (!out.max_size) {
                error = "invalid --max-size";
                return false;
            }
        } else if (take_value(arg, "--max-age", i, argc, argv, value)) {
            out.max_age = parse_human_duration_seconds(value);
            if (!out.max_age) {
                error = "invalid --max-age";
                return false;
            }
        } else if (out.command == "seal" && out.output.empty() && !arg.empty() && arg.front() != '-') {
            out.output = fs::path(arg);
        } else if (!arg.empty() && arg.front() == '-') {
            error = "unknown cache option " + std::string(arg);
            return false;
        }
    }
    if (out.command.empty()) out.command = "info";
    return true;
}

}  // namespace

int run_cache_cli(int argc, char** argv) {
    CacheCliArguments args;
    std::string error;
    if (!parse_cache_cli(argc, argv, args, error)) {
        std::cerr << "keelc cache: " << error << '\n';
        return 2;
    }
    const auto zones = resolve_cache_zones(args.project, args.profile, args.global, args.local);
    auto roots = resolve_cache_roots(args.project, args.global, zones.local_cache);
    if (zones.hot_exec != roots.global) roots.global_source = "hot_exec";
    roots.global = zones.hot_exec;
    roots.local = zones.local_cache;
    const GlobalCacheLayout layout(roots.global);

    if (args.command == "seal") {
        if (args.output.empty()) {
            std::cerr << "usage: keelc cache seal <out.kpk>\n";
            return 2;
        }
        try {
            seal_cache_pack(zones, args.output);
            return 0;
        } catch (const std::exception& failure) {
            std::cerr << "keelc cache: " << failure.what() << '\n';
            return 1;
        }
    }

    if (args.command == "push" || args.command == "pull" ||
        (args.command == "gc" && !zones.cold_shared.empty())) {
        try {
            if (args.command == "gc") {
                const auto removed = gc_cache_bundles(zones.cold_shared, args.max_age.value_or(3600));
                std::cout << "removed " << removed << " unreferenced cache bundles\n";
                return 0;
            }
            if (args.ref.workspace.empty()) {
                std::string manifest_text;
                Manifest manifest;
                if (load_cache_file(zones.workspace / "keel.mod", kActionRecordLimit, manifest_text) &&
                    parse_keel_mod(manifest_text, manifest, error) && !manifest.name.empty())
                    args.ref.workspace = blake3_hex(manifest.name);
                else args.ref.workspace = zones.workspace_id;
            }
            if (args.ref.branch.empty()) args.ref.branch = workspace_git_branch(zones.workspace);
            if (args.command == "push") {
                if (args.ref.client.empty()) {
                    const auto slot = zones.local_cache / "archive-client";
                    if (!load_cache_file(slot, 32, args.ref.client)) {
                        publish_cache_file(slot, cache_random_suffix());
                        if (!load_cache_file(slot, 32, args.ref.client))
                            throw std::runtime_error("cannot load cache client ID");
                    }
                }
                const auto id = push_cache_bundle(zones, args.ref);
                std::cout << id << '\n';
            } else {
                const auto bytes = pull_cache_bundle(zones, args.ref);
                std::cout << "pulled " << bytes << " bytes\n";
            }
            return 0;
        } catch (const std::exception& failure) {
            std::cerr << "keelc cache: " << failure.what() << '\n';
            return 1;
        }
    }

    if (args.command == "info") {
        const auto info = inspect_global_cache(roots.global, roots.local);
        if (args.json) {
            std::cout << "{\"global_cache\":\"" << json_escape(info.global_root.string())
                      << "\",\"local_cache\":\"" << json_escape(info.local_root.string())
                      << "\",\"cache_source\":\"" << json_escape(roots.global_source)
                      << "\",\"total_bytes\":" << info.total_bytes
                      << ",\"local_bytes\":" << info.local_bytes
                      << ",\"cas_bytes\":" << info.cas_bytes
                      << ",\"ac_bytes\":" << info.ac_bytes
                      << ",\"pkg_bytes\":" << info.package_bytes
                      << ",\"runtime_bytes\":" << info.runtime_bytes
                      << ",\"cas_count\":" << info.cas_count
                      << ",\"ac_count\":" << info.ac_count
                      << ",\"pkg_count\":" << info.package_count
                      << ",\"cache_io\":" << cache_zones_json(zones) << "}\n";
        } else {
            std::cout << "global cache: " << info.global_root << " (" << human_bytes(info.total_bytes) << ")\n"
                      << "local cache:  " << info.local_root << " (" << human_bytes(info.local_bytes) << ")\n"
                      << "CAS blobs:    " << info.cas_count << " (" << human_bytes(info.cas_bytes) << ")\n"
                      << "AC records:   " << info.ac_count << " (" << human_bytes(info.ac_bytes) << ")\n"
                      << "packages:     " << info.package_count << " (" << human_bytes(info.package_bytes) << ")\n";
        }
        return 0;
    }

    if (args.command == "verify") {
        const auto report = verify_integrity(roots.global);
        std::cout << "checked " << report.checked << " CAS blobs, corrupted " << report.corrupted << '\n';
        for (const auto& digest : report.corrupt_digests) std::cerr << "corrupted: " << digest << '\n';
        return report.corrupted == 0 ? 0 : 1;
    }

    if (args.command == "clean") {
        for (const auto* directory : {"cas", "ac", "p", "rt", "locks"}) {
            const auto path = layout.root() / directory;
            std::error_code ignored;
            if (!fs::is_directory(fs::symlink_status(path, ignored))) continue;
            std::vector<fs::path> children;
            for (const auto& shard : fs::directory_iterator(path, ignored)) children.push_back(shard.path());
            for (const auto& shard : children) remove_tree_safe(shard);
        }
        std::cout << "cleaned global cache " << layout.root() << '\n';
        return 0;
    }

    if (args.command == "gc") {
        const auto now = fs::file_time_type::clock::now();
        const auto cutoff = args.max_age
            ? now - std::chrono::seconds(static_cast<int64_t>(*args.max_age))
            : fs::file_time_type::time_point::min();
        std::set<std::string> referenced;
        std::vector<fs::path> actions = shard_files(layout.root(), "ac", valid_digest);
        std::vector<fs::path> retained_actions;
        for (const auto& action : actions) {
            CachedActionResult result;
            std::string ignored;
            if (!load_action(action, result) || !verify_cas(roots.global, result, false, ignored) ||
                is_older_than(action, cutoff)) {
                remove_file_safe(action);
                continue;
            }
            retained_actions.push_back(action);
            if (result.public_bmeta) referenced.insert(*result.public_bmeta);
            for (const auto& [name, digest] : result.artifacts) referenced.insert(digest);
        }

        std::vector<fs::path> blobs = shard_files(layout.root(), "cas", valid_digest);
        for (const auto& blob : blobs) {
            if (!referenced.contains(blob.filename().string()) && is_older_than(blob, cutoff)) {
                remove_file_safe(blob);
            }
        }

        const auto remove_old_children = [&](std::string_view directory) {
            std::error_code ignored;
            const auto base = layout.root() / directory;
            if (!fs::is_directory(fs::symlink_status(base, ignored))) return;
            std::vector<fs::path> old;
            for (const auto& shard : fs::directory_iterator(base, ignored)) {
                if (!shard.is_directory(ignored)) continue;
                for (const auto& child : fs::directory_iterator(shard.path(), ignored)) {
                    if (is_older_than(child.path(), cutoff)) old.push_back(child.path());
                }
            }
            for (const auto& child : old) remove_tree_safe(child);
        };
        remove_old_children("p");
        remove_old_children("rt");

        if (args.max_size) {
            struct Candidate {
                fs::path path;
                fs::file_time_type stamp;
                bool action = false;
                bool tree = false;
            };
            std::vector<Candidate> candidates;
            for (const auto& action : retained_actions) {
                std::error_code ignored;
                candidates.push_back({action, fs::last_write_time(action, ignored), true});
            }
            for (const auto& blob : shard_files(layout.root(), "cas", valid_digest)) {
                if (referenced.contains(blob.filename().string())) continue;
                std::error_code ignored;
                candidates.push_back({blob, fs::last_write_time(blob, ignored), false});
            }
            for (const auto* directory : {"p", "rt"}) {
                std::error_code ignored;
                const auto base = layout.root() / directory;
                if (!fs::is_directory(fs::symlink_status(base, ignored))) continue;
                for (const auto& shard : fs::directory_iterator(base, ignored)) {
                    if (!shard.is_directory(ignored)) continue;
                    for (const auto& child : fs::directory_iterator(shard.path(), ignored)) {
                        std::error_code stamp_error;
                        candidates.push_back(
                            {child.path(), fs::last_write_time(child.path(), stamp_error), false, true});
                    }
                }
            }
            std::ranges::sort(candidates, [](const Candidate& a, const Candidate& b) {
                return a.stamp < b.stamp;
            });
            for (const auto& candidate : candidates) {
                if (inspect_global_cache(roots.global).total_bytes <= *args.max_size) break;
                if (candidate.action) {
                    remove_file_safe(candidate.path);
                    referenced.clear();
                    for (const auto& action : retained_actions) {
                        if (!fs::exists(fs::symlink_status(action))) continue;
                        CachedActionResult result;
                        if (!load_action(action, result)) continue;
                        if (result.public_bmeta) referenced.insert(*result.public_bmeta);
                        for (const auto& [name, digest] : result.artifacts) referenced.insert(digest);
                    }
                } else if (candidate.tree) {
                    remove_tree_safe(candidate.path);
                } else {
                    remove_file_safe(candidate.path);
                }
            }
            for (const auto& blob : shard_files(layout.root(), "cas", valid_digest)) {
                if (!referenced.contains(blob.filename().string())) remove_file_safe(blob);
            }
        }
        const auto info = inspect_global_cache(roots.global, roots.local);
        std::cout << "gc complete: " << human_bytes(info.total_bytes) << ", " << info.cas_count
                  << " CAS blobs, " << info.ac_count << " AC records\n";
        return 0;
    }

    std::cerr << "keelc cache: unknown subcommand\n";
    return 2;
}

}  // namespace keel::build
