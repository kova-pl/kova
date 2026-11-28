#pragma once

#include "keel/comptime/reflection.hpp"

#include <bit>
#include <cmath>
#include <limits>
#include <map>
#include <stdexcept>

namespace keel::comptime {
namespace {

class Vm {
public:
    Vm(const AstContext& ast, DiagEngine& diag, const ComptimeConfig& config)
        : ast_(ast), diag_(diag), config_(config) {}

    void index(const FileAst& file) {
        for (const auto id : file.decls) {
            const auto& decl = ast_.decls.get(id.index);
            const auto& package = decl.package_name;
            if (const auto* fn = std::get_if<FnDecl>(&decl.kind)) {
                functions_.emplace(qualified(package, fn->name), Function{fn, package});
            } else if (const auto* record = std::get_if<StructDecl>(&decl.kind)) {
                records_.emplace(qualified(package, record->name), Record{record, package});
                types_.emplace(qualified(package, record->name), record->type_params.size());
            } else if (const auto* enumeration = std::get_if<EnumDecl>(&decl.kind)) {
                types_.emplace(qualified(package, enumeration->name), enumeration->type_params.size());
            } else if (const auto* alias = std::get_if<TypeAliasDecl>(&decl.kind)) {
                types_.emplace(qualified(package, alias->name), alias->type_params.size());
            } else if (const auto* global = std::get_if<GlobalDecl>(&decl.kind); global && global->is_const && global->binding.init.valid() && !is_context_key(*global)) {
                constants_.emplace(qualified(package, global->binding.name), Constant{global->binding.init, package});
            } else if (const auto* impl = std::get_if<ImplDecl>(&decl.kind); impl && !impl->trait_type.valid()) {
                if (const auto* target = std::get_if<NamedType>(&ast_.types.get(impl->target_type.index).kind);
                    target && target->path.size() == 1) {
                    const auto receiver = qualified(package, target->path.front());
                    for (const auto method : impl->methods) {
                        const auto& fn = std::get<FnDecl>(ast_.decls.get(method.index).kind);
                        functions_.emplace(qualified(receiver, fn.name), Function{&fn, package});
                    }
                }
            }
        }
    }

    bool is_context_key(const GlobalDecl& global) const {
        const auto* literal = std::get_if<StructLitExpr>(&ast_.exprs.get(global.binding.init.index).kind);
        return literal && literal->path == std::vector<std::string>{"Key"};
    }

    void fold_constants(AstContext& ast) {
        for (auto& [_, entry] : constants_) {
            if (!entry.init.valid()) continue;
            steps_ = depth_ = 0;
            try {
                const auto result = constant(entry, ast_.exprs.get(entry.init.index).span);
                materialize(ast, entry.init, result);
            } catch (const Failure&) {
                ast.exprs.get(entry.init.index).kind = ErrorExpr{};
            }
        }
    }

    bool fold(AstContext& ast, ExprId id, const std::string& package) {
        const auto* expression = std::get_if<ComptimeExpr>(&ast_.exprs.get(id.index).kind);
        if (!expression) return false;
        steps_ = depth_ = 0;
        try {
            Frame frame{package};
            const auto result = evaluate(expression->operand, frame);
            materialize(ast, id, frame.flow == Flow::Return ? frame.result : result);
        } catch (const Failure&) {
            ast.exprs.get(id.index).kind = ErrorExpr{};
        }
        return true;
    }

    std::optional<ConstantValue> annotation_value(ExprId id, const std::string& package) {
        steps_ = depth_ = 0;
        const auto previous = std::exchange(evaluating_annotation_, true);
        std::optional<ConstantValue> output;
        try {
            Frame frame{package};
            const auto result = evaluate(id, frame);
            const auto& value = frame.flow == Flow::Return ? frame.result : result;
            if (!value.failed && !value.fields) output = value.value;
        } catch (const Failure&) {
        }
        evaluating_annotation_ = previous;
        return output;
    }

    std::optional<ConstantValue> scalar_value(ExprId id,
        const std::unordered_map<uint32_t, ConstantValue>& bindings, bool require_binding) {
        scalar_bindings_ = &bindings;
        read_scalar_binding_ = false;
        const auto result = annotation_value(id, {});
        scalar_bindings_ = nullptr;
        return !require_binding || read_scalar_binding_ ? result : std::nullopt;
    }

    ConstantValue run_function(std::string_view name, const std::vector<ComptimeValue>& arguments) {
        steps_ = depth_ = 0;
        try {
            std::vector<Value> values;
            for (const auto& arg : arguments) values.push_back({arg});
            const auto result = call({}, name, values, {});
            if (result.failed) fail("E0814", {}, "comptime returned Err: " + display(result.value));
            if (result.fields) fail("E0811", {}, "comptime host evaluation requires a scalar result");
            return result.value;
        } catch (const Failure&) {
            return {};
        }
    }

private:
    struct Failure {};
    struct Value {
        ConstantValue value;
        bool failed = false;
        std::optional<std::vector<std::string>> fields{};
    };
    struct Record {
        const StructDecl* decl;
        std::string package;
    };
    struct Function {
        const FnDecl* decl;
        std::string package;
    };
    struct Constant {
        ExprId init;
        std::string package;
        enum State { Pending, Running, Ready, Failed } state = Pending;
        Value result{};
    };
    enum class Flow { Next, Return, Break, Continue };
    struct Frame {
        explicit Frame(std::string package) : package(std::move(package)) {}
        std::string package;
        struct Local { Value value; bool mutable_binding = false; };
        std::vector<std::unordered_map<std::string, Local>> locals{{}};
        Flow flow = Flow::Next;
        Value result{};

        Local* find(const std::string& name) {
            for (auto it = locals.rbegin(); it != locals.rend(); ++it) {
                if (auto found = it->find(name); found != it->end()) return &found->second;
            }
            return nullptr;
        }
    };
    struct Depth {
        unsigned& depth;
        explicit Depth(unsigned& depth) : depth(depth) { ++depth; }
        ~Depth() { --depth; }
    };

    const AstContext& ast_;
    const std::unordered_map<uint32_t, ConstantValue>* scalar_bindings_ = nullptr;
    bool read_scalar_binding_ = false;
    DiagEngine& diag_;
    const ComptimeConfig& config_;
    uint64_t steps_ = 0;
    bool evaluating_annotation_ = false;
    unsigned depth_ = 0;
    std::map<std::string, Function> functions_;
    std::map<std::string, Constant> constants_;
    std::map<std::string, Record> records_;
    std::map<std::string, size_t> types_;

    [[noreturn]] void fail(std::string code, Span span, std::string message) {
        // Invalid annotation constructions report the schema diagnostic at the application.
        if (!evaluating_annotation_ || code != "E0811") diag_.error(std::move(code), span, std::move(message));
        throw Failure{};
    }

    void tick(Span span) {
        const auto limit = std::min<uint64_t>(config_.max_steps, 1'000'000);
        if (++steps_ > limit) fail("E0812", span, "comptime exceeded " + std::to_string(limit) + " steps");
        if (depth_ >= std::min(256u, config_.max_depth)) fail("E0813", span, "comptime stack limit exceeded");
    }

    static std::string qualified(std::string_view package, std::string_view name) {
        return package.empty() ? std::string(name) : std::string(package) + "." + std::string(name);
    }

    static std::string display(const ConstantValue& value) {
        return std::visit([](const auto& data) -> std::string {
            using T = std::decay_t<decltype(data)>;
            if constexpr (std::is_same_v<T, std::monostate>) return "void";
            else if constexpr (std::is_same_v<T, std::string>) return data;
            else if constexpr (std::is_same_v<T, bool>) return data ? "true" : "false";
            else return std::to_string(data);
        }, value);
    }

    void materialize(AstContext& ast, ExprId id, const Value& value) {
        const auto span = ast.exprs.get(id.index).span;
        if (value.failed) fail("E0814", span, "comptime returned Err: " + display(value.value));
        if (value.fields) {
            ArrayLitExpr names;
            names.reflected_fields = true;
            for (const auto& field : *value.fields)
                names.elems.push_back(ast.add_expr({span, ConstantExpr{field}}));
            ast.exprs.get(id.index).kind = std::move(names);
        } else {
            ast.exprs.get(id.index).kind = ConstantExpr{value.value};
        }
    }

    Value constant(Constant& entry, Span span) {
        if (entry.state == Constant::Running) fail("E0810", span, "comptime constant dependency cycle");
        if (entry.state == Constant::Failed) throw Failure{};
        if (entry.state == Constant::Ready) return entry.result;
        entry.state = Constant::Running;
        try {
            Frame frame{entry.package};
            const auto result = evaluate(entry.init, frame);
            entry.result = frame.flow == Flow::Return ? frame.result : result;
            if (entry.result.failed) fail("E0814", span, "comptime returned Err: " + display(entry.result.value));
            entry.state = Constant::Ready;
            return entry.result;
        } catch (const Failure&) {
            entry.state = Constant::Failed;
            throw;
        }
    }

    Value call(std::string_view package, std::string_view name, const std::vector<Value>& args, Span span) {
        auto found = functions_.find(qualified(package, name));
        if (found == functions_.end()) {
            const auto exact = functions_.find(std::string(name));
            if (exact != functions_.end() && (exact->second.package == package || exact->second.decl->is_pub))
                found = exact;
        }
        if (found == functions_.end()) {
            const auto suffix = "." + std::string(name);
            for (auto candidate = functions_.begin(); candidate != functions_.end(); ++candidate) {
                if (!candidate->first.ends_with(suffix) || !candidate->second.decl->is_pub) continue;
                if (found != functions_.end()) fail("E0811", span, "ambiguous comptime function");
                found = candidate;
            }
        }
        if (found == functions_.end() || !found->second.decl->is_comptime || found->second.decl->is_extern ||
            !found->second.decl->body.valid()) {
            fail("E0811", span, "comptime cannot call `" + std::string(name) + "`");
        }
        const auto& fn = *found->second.decl;
        if (args.size() != fn.params.size()) fail("E0811", span, "invalid comptime call arguments");
        Frame frame{found->second.package};
        for (size_t index = 0; index < args.size(); ++index)
            frame.locals.back().emplace(fn.params[index].name, Frame::Local{args[index], fn.params[index].is_mut});
        const auto result = evaluate(fn.body, frame);
        return frame.flow == Flow::Return ? frame.result : result;
    }

    Value name(const IdentExpr& id, Frame& frame, Span span) {
        if (id.path.size() != 1) fail("E0811", span, "comptime requires a local or constant binding");
        if (auto* found = frame.find(id.path.front())) return found->value;
        auto found = constants_.find(qualified(frame.package, id.path.front()));
        if (found == constants_.end()) found = constants_.find(id.path.front());
        if (found != constants_.end()) return constant(found->second, span);
        fail("E0811", span, "comptime cannot read `" + id.path.front() + "`");
    }

    bool boolean(const Value& value, Span span) {
        if (!value.failed) if (const auto* b = std::get_if<bool>(&value.value)) return *b;
        fail("E0811", span, "comptime condition requires bool");
    }

    static std::string callable(const AstContext& ast, ExprId id) {
        const auto& kind = ast.exprs.get(id.index).kind;
        if (const auto* ident = std::get_if<IdentExpr>(&kind); ident && ident->path.size() == 1)
            return ident->path.front();
        if (const auto* field = std::get_if<FieldExpr>(&kind)) {
            auto base = callable(ast, field->base);
            if (!base.empty()) return qualified(base, field->field);
        }
        return {};
    }

    bool reflection_type_argument(TypeId id, Frame& frame) {
        if (!id.valid()) return true;
        const auto valid = [&](TypeId type) { return reflection_type_argument(type, frame); };
        return std::visit([&](const auto& type) {
            using T = std::decay_t<decltype(type)>;
            if constexpr (std::is_same_v<T, NamedType>) {
                std::string name;
                for (const auto& part : type.path) name = qualified(name, part);
                if (name.empty() || frame.find(name)) return false;
                constexpr std::string_view builtins[] = {"bool", "i8", "i16", "i32", "i64", "i128", "isize",
                    "u8", "u16", "u32", "u64", "u128", "usize", "f32", "f64", "char", "String", "Bytes"};
                auto known = types_.find(qualified(frame.package, name));
                if (known == types_.end()) known = types_.find(name);
                if (known == types_.end() && !name.contains('.')) {
                    const auto suffix = "." + name;
                    for (auto it = types_.begin(); it != types_.end(); ++it) {
                        if (!it->first.ends_with(suffix)) continue;
                        if (known != types_.end()) return false;
                        known = it;
                    }
                }
                const auto count = type.type_args.size();
                const bool matches = known != types_.end() ? count == known->second :
                    count == 0 ? std::ranges::find(builtins, name) != std::end(builtins) :
                    name == "Result" ? count == 2 : count == 1 && (name == "Option" || name == "Key");
                return matches && std::ranges::all_of(type.type_args, valid);
            } else if constexpr (std::is_same_v<T, RefType>) return valid(type.inner);
            else if constexpr (std::is_same_v<T, SliceType>) return valid(type.elem);
            else if constexpr (std::is_same_v<T, FixedArrayType>) {
                const auto length = evaluate(type.length, frame);
                return !length.failed && std::holds_alternative<int64_t>(length.value) &&
                    std::get<int64_t>(length.value) >= 0 && valid(type.element);
            } else if constexpr (std::is_same_v<T, FnType>)
                return valid(type.ret) && std::ranges::all_of(type.params, valid);
            else if constexpr (std::is_same_v<T, UnionType>)
                return std::ranges::all_of(type.members, valid);
            else return std::is_same_v<T, VoidType> || std::is_same_v<T, ConstArgumentType>;
        }, ast_.types.get(id.index).kind);
    }

    Value reflection(const CallExpr& call, Frame& frame, Span span) {
        if (call.args.empty() || call.args.size() > 2)
            fail("E0915", span, "field reflection requires `comptime T` and an optional field name");
        const auto target_span = ast_.exprs.get(call.args.front().index).span;
        const auto target = reflection_target(ast_, call.args.front());
        if (!target || frame.find(target->name))
            fail("E0915", target_span, "field reflection requires an explicit `comptime T` type");

        auto record = records_.find(qualified(frame.package, target->name));
        if (record == records_.end()) record = records_.find(target->name);
        if (record == records_.end() && !target->name.contains('.')) {
            const auto suffix = "." + target->name;
            for (auto item = records_.begin(); item != records_.end(); ++item) {
                if (!item->first.ends_with(suffix) || !item->second.decl->is_pub) continue;
                if (record != records_.end()) fail("E0915", target_span, "ambiguous reflection type");
                record = item;
            }
        }
        if (record == records_.end() || record->second.decl->type_params.size() != target->type_arguments.size())
            fail("E0915", target_span, "field reflection requires a concrete record type");
        for (size_t i = 0; i < target->type_arguments.size(); ++i) {
            const auto argument = target->type_arguments[i];
            const auto& syntax = ast_.types.get(argument.index);
            const bool scalar = record->second.decl->type_params[i].const_type.valid();
            if (scalar != std::holds_alternative<ConstArgumentType>(syntax.kind) ||
                !reflection_type_argument(argument, frame)) {
                fail("E0915", syntax.span, "invalid comptime reflection type argument");
            }
        }
        const bool same_package = record->second.package == frame.package;
        if (!same_package && !record->second.decl->is_pub)
            fail("E0915", target_span, "cannot reflect a private record across packages");

        std::optional<std::string_view> requested;
        Value selector;
        if (call.args.size() == 2) {
            selector = evaluate(call.args[1], frame);
            const auto* name = std::get_if<std::string>(&selector.value);
            if (!name || selector.failed)
                fail("E0915", ast_.exprs.get(call.args[1].index).span, "field name must be a comptime String");
            requested = *name;
        }
        auto reflected = reflect_fields(record->second.decl->fields, same_package, requested);
        if (reflected.status != ReflectedFields::Status::Visible) {
            const auto where = ast_.exprs.get(call.args[1].index).span;
            if (reflected.status == ReflectedFields::Status::Private)
                fail("E0915", where, "cannot reflect private field `" + std::string(*requested) + "` across packages");
            fail("E0201", where, "unknown reflected field `" + std::string(*requested) + "`");
        }
        if (requested) return {std::move(reflected.names.front())};
        return {{}, false, std::move(reflected.names)};
    }

    Value binary(TokenKind op, const Value& lhs, const Value& rhs, Span span) {
        if (lhs.failed) return lhs;
        if (rhs.failed) return rhs;
        if (lhs.fields || rhs.fields) {
            if (op == TokenKind::EqEq) return {lhs.fields == rhs.fields};
            if (op == TokenKind::BangEq) return {lhs.fields != rhs.fields};
            fail("E0811", span, "unsupported operator on reflected fields");
        }
        if (op == TokenKind::EqEq) return {lhs.value == rhs.value};
        if (op == TokenKind::BangEq) return {lhs.value != rhs.value};
        if (const auto* a = std::get_if<std::string>(&lhs.value)) {
            if (const auto* b = std::get_if<std::string>(&rhs.value); b && op == TokenKind::PlusPlus) {
                if (a->size() + b->size() > 16 * 1024 * 1024) fail("E0813", span, "comptime string size exceeded");
                return {*a + *b};
            }
        }
        if (const auto* a = std::get_if<int64_t>(&lhs.value)) {
            if (const auto* b = std::get_if<int64_t>(&rhs.value)) return integer(op, *a, *b, span);
        }
        if (const auto* a = std::get_if<double>(&lhs.value)) {
            if (const auto* b = std::get_if<double>(&rhs.value)) {
                double result;
                switch (op) {
                    case TokenKind::Lt: return {*a < *b};
                    case TokenKind::Le: return {*a <= *b};
                    case TokenKind::Gt: return {*a > *b};
                    case TokenKind::Ge: return {*a >= *b};
                    case TokenKind::Plus: result = *a + *b; break;
                    case TokenKind::Minus: result = *a - *b; break;
                    case TokenKind::Star: result = *a * *b; break;
                    case TokenKind::Slash:
                        if (*b == 0.0) fail("E0813", span, "comptime division by zero");
                        result = *a / *b;
                        break;
                    default: fail("E0811", span, "unsupported comptime floating-point operator");
                }
                if (!std::isfinite(result)) fail("E0813", span, "comptime floating-point overflow");
                return {result};
            }
        }
        fail("E0811", span, "unsupported comptime operands");
    }

    Value integer(TokenKind op, int64_t a, int64_t b, Span span) {
        constexpr auto min = std::numeric_limits<int64_t>::min();
        constexpr auto max = std::numeric_limits<int64_t>::max();
        switch (op) {
            case TokenKind::Lt: return {a < b};
            case TokenKind::Le: return {a <= b};
            case TokenKind::Gt: return {a > b};
            case TokenKind::Ge: return {a >= b};
            case TokenKind::Plus:
                if ((b > 0 && a > max - b) || (b < 0 && a < min - b)) break;
                return {a + b};
            case TokenKind::Minus:
                if ((b > 0 && a < min + b) || (b < 0 && a > max + b)) break;
                return {a - b};
            case TokenKind::Star:
                if (a == 0 || b == 0) return {int64_t{0}};
                if (a > 0 ? (b > 0 ? a > max / b : b < min / a)
                          : (b > 0 ? a < min / b : a < max / b)) break;
                return {a * b};
            case TokenKind::Slash: case TokenKind::Percent:
                if (b == 0) fail("E0813", span, "comptime division by zero");
                if (a == min && b == -1) break;
                return {op == TokenKind::Slash ? a / b : a % b};
            case TokenKind::Amp: return {a & b};
            case TokenKind::Pipe: return {a | b};
            case TokenKind::Caret: return {a ^ b};
            default: fail("E0811", span, "unsupported comptime integer operator");
        }
        fail("E0813", span, "comptime integer overflow");
    }

    Value evaluate(ExprId id, Frame& frame) {
        if (!id.valid() || frame.flow != Flow::Next) return {};
        const auto& expr = ast_.exprs.get(id.index);
        tick(expr.span);
        Depth scope(depth_);
        return std::visit([&](const auto& e) -> Value {
            using T = std::decay_t<decltype(e)>;
            if constexpr (std::is_same_v<T, IntExpr>) {
                const auto n = parse_integer_magnitude(e.text);
                if (n.error != std::errc{} || n.magnitude > INT64_MAX)
                    fail("E0813", expr.span, "comptime integer literal overflow");
                return {static_cast<int64_t>(n.magnitude)};
            } else if constexpr (std::is_same_v<T, FloatExpr>) {
                const auto n = std::strtod(e.text.c_str(), nullptr);
                if (!std::isfinite(n)) fail("E0813", expr.span, "comptime float overflow");
                return {n};
            } else if constexpr (std::is_same_v<T, StringExpr>) {
                return {decode_string_literal(e.text)};
            } else if constexpr (std::is_same_v<T, CharExpr>) {
                return {static_cast<int64_t>(decode_character_literal(e.text).value_or(0))};
            } else if constexpr (std::is_same_v<T, BoolExpr>) {
                return {e.value};
            } else if constexpr (std::is_same_v<T, ConstantExpr>) {
                return {e.value};
            } else if constexpr (std::is_same_v<T, VoidExpr>) {
                return {};
            } else if constexpr (std::is_same_v<T, IdentExpr>) {
                if (scalar_bindings_) {
                    const auto found = scalar_bindings_->find(id.index);
                    if (found == scalar_bindings_->end()) fail("E0811", expr.span, "expected a scalar constant");
                    read_scalar_binding_ = true;
                    return {found->second};
                }
                return name(e, frame, expr.span);
            } else if constexpr (std::is_same_v<T, ComptimeExpr>) {
                return evaluate(e.operand, frame);
            } else if constexpr (std::is_same_v<T, UnaryExpr>) {
                if (e.op == TokenKind::Minus) {
                    if (const auto* literal = std::get_if<IntExpr>(&ast_.exprs.get(e.operand.index).kind);
                        literal && parse_integer_magnitude(literal->text).magnitude == uint64_t{1} << 63) {
                        return {INT64_MIN};
                    }
                }
                const auto value = evaluate(e.operand, frame);
                if (value.failed) return value;
                if (e.op == TokenKind::Bang) return {!boolean(value, expr.span)};
                if (e.op == TokenKind::KwTry) return value;
                if (const auto* a = std::get_if<int64_t>(&value.value)) {
                    if (e.op == TokenKind::Minus) return integer(TokenKind::Minus, 0, *a, expr.span);
                    if (e.op == TokenKind::Tilde) return {~*a};
                }
                if (const auto* a = std::get_if<double>(&value.value); a && e.op == TokenKind::Minus) return {-*a};
            } else if constexpr (std::is_same_v<T, BinaryExpr>) {
                const auto lhs = evaluate(e.lhs, frame);
                if (lhs.failed) return lhs;
                if (e.op == TokenKind::AmpAmp && !boolean(lhs, expr.span)) return {false};
                if (e.op == TokenKind::PipePipe && boolean(lhs, expr.span)) return {true};
                const auto rhs = evaluate(e.rhs, frame);
                if (e.op == TokenKind::AmpAmp || e.op == TokenKind::PipePipe)
                    return {boolean(rhs, expr.span)};
                return binary(e.op, lhs, rhs, expr.span);
            } else if constexpr (std::is_same_v<T, CallExpr>) {
                if (is_fields_call(ast_, e.callee)) return reflection(e, frame, expr.span);
                if (const auto* method = std::get_if<FieldExpr>(&ast_.exprs.get(e.callee.index).kind);
                    method && method->field == "len" && e.args.empty()) {
                    const auto& receiver = ast_.exprs.get(method->base.index).kind;
                    const auto* ident = std::get_if<IdentExpr>(&receiver);
                    if (!ident || (ident->path.size() == 1 && frame.find(ident->path.front()))) {
                        const auto sequence = evaluate(method->base, frame);
                        if (sequence.fields) return {static_cast<int64_t>(sequence.fields->size())};
                    }
                }
                const auto target = callable(ast_, e.callee);
                std::vector<Value> args;
                for (auto arg : e.args) args.push_back(evaluate(arg, frame));
                if ((target == "Err" || target == "Ok") && args.size() == 1) {
                    if (target == "Err") args[0].failed = true;
                    return args[0];
                }
                return call(frame.package, target, args, expr.span);
            } else if constexpr (std::is_same_v<T, ArrayLitExpr>) {
                if (e.reflected_fields) {
                    std::vector<std::string> names;
                    for (auto item : e.elems) names.push_back(std::get<std::string>(evaluate(item, frame).value));
                    return {{}, false, std::move(names)};
                }
            } else if constexpr (std::is_same_v<T, IndexExpr>) {
                const auto base = evaluate(e.base, frame);
                const auto index = evaluate(e.index, frame);
                const auto* text = std::get_if<std::string>(&base.value);
                const auto* offset = std::get_if<int64_t>(&index.value);
                if (base.fields) {
                    if (!offset || *offset < 0 || static_cast<uint64_t>(*offset) >= base.fields->size())
                        fail("E0813", expr.span, "comptime index out of bounds");
                    return {(*base.fields)[*offset]};
                }
                if (!text || !offset || *offset < 0 || static_cast<uint64_t>(*offset) >= text->size())
                    fail("E0813", expr.span, "comptime index out of bounds");
                return {static_cast<int64_t>(static_cast<unsigned char>((*text)[*offset]))};
            } else if constexpr (std::is_same_v<T, IfExpr>) {
                const auto cond = evaluate(e.cond, frame);
                if (cond.failed) return cond;
                return evaluate(boolean(cond, expr.span) ? e.then_branch : e.else_branch, frame);
            } else if constexpr (std::is_same_v<T, BlockExpr>) {
                if (e.is_unsafe) fail("E0811", expr.span, "unsafe blocks are forbidden in comptime");
                frame.locals.emplace_back();
                for (auto stmt : e.stmts) {
                    execute(stmt, frame);
                    if (frame.flow != Flow::Next) break;
                }
                auto value = evaluate(e.tail, frame);
                frame.locals.pop_back();
                return value;
            }
            fail("E0811", expr.span, "operation is forbidden in comptime");
        }, expr.kind);
    }

    void execute(StmtId id, Frame& frame) {
        const auto& stmt = ast_.stmts.get(id.index);
        tick(stmt.span);
        std::visit([&](const auto& s) {
            using T = std::decay_t<decltype(s)>;
            if constexpr (std::is_same_v<T, LetStmt>) {
                frame.locals.back()[s.name] = {evaluate(s.init, frame), s.is_mut};
            } else if constexpr (std::is_same_v<T, ReturnStmt>) {
                frame.result = evaluate(s.value, frame);
                frame.flow = Flow::Return;
            } else if constexpr (std::is_same_v<T, ExprStmt>) {
                const auto value = evaluate(s.expr, frame);
                if (value.failed) { frame.flow = Flow::Return; frame.result = value; }
            } else if constexpr (std::is_same_v<T, AssignStmt>) {
                const auto* target = std::get_if<IdentExpr>(&ast_.exprs.get(s.target.index).kind);
                auto* slot = target && target->path.size() == 1 ? frame.find(target->path.front()) : nullptr;
                if (!slot || !slot->mutable_binding) fail("E0811", stmt.span, "comptime assignment requires a mutable local");
                const auto value = evaluate(s.value, frame);
                switch (s.op) {
                    case TokenKind::Eq: slot->value = value; return;
                    case TokenKind::PlusEq: slot->value = binary(TokenKind::Plus, slot->value, value, stmt.span); return;
                    case TokenKind::MinusEq: slot->value = binary(TokenKind::Minus, slot->value, value, stmt.span); return;
                    case TokenKind::StarEq: slot->value = binary(TokenKind::Star, slot->value, value, stmt.span); return;
                    case TokenKind::SlashEq: slot->value = binary(TokenKind::Slash, slot->value, value, stmt.span); return;
                    default: fail("E0811", stmt.span, "unsupported comptime assignment");
                }
            } else if constexpr (std::is_same_v<T, WhileStmt>) {
                while (boolean(evaluate(s.cond, frame), stmt.span)) {
                    tick(stmt.span);
                    const auto result = evaluate(s.body, frame);
                    if (result.failed) { frame.flow = Flow::Return; frame.result = result; }
                    if (frame.flow == Flow::Return) break;
                    if (frame.flow == Flow::Break) { frame.flow = Flow::Next; break; }
                    frame.flow = Flow::Next;
                }
            } else if constexpr (std::is_same_v<T, BreakStmt>) {
                frame.flow = Flow::Break;
            } else if constexpr (std::is_same_v<T, ContinueStmt>) {
                frame.flow = Flow::Continue;
            } else {
                fail("E0811", stmt.span, "statement is forbidden in comptime");
            }
        }, stmt.kind);
    }
};

}  // namespace
}  // namespace keel::comptime
