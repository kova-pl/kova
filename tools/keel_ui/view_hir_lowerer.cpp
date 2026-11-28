#include "view_hir_lowerer.hpp"

#include "state_snap.hpp"
#include "ui_check.hpp"

#include <algorithm>
#include <bit>
#include <cstdlib>
#include <fstream>
#include <set>

namespace keel::ui_tool {
namespace {

using namespace detail;
using namespace view_backend;

bool is_view(const Json& function) {
    return annotation(function, "x.ui.view");
}

void normalize_legacy_annotations(Json& document) {
    auto& root = std::get<Json::Object>(document.value);
    for (const auto* name : {"functions", "symbols"}) {
        const auto table = root.find(name);
        if (table == root.end()) continue;
        auto* functions = std::get_if<Json::Array>(&table->second.value);
        if (!functions) continue;
        for (auto& function : *functions) {
            auto* object = std::get_if<Json::Object>(&function.value);
            if (!object) continue;
            auto found = object->find("annotations");
            if (found == object->end()) continue;
            auto* annotations = std::get_if<Json::Array>(&found->second.value);
            if (!annotations) continue;
            for (auto& marker : *annotations) {
                if (marker.at("name").text() == "view" && marker.at("qualified_name").text() == "view")
                    std::get<Json::Object>(marker.value).at("qualified_name").value = std::string("x.ui.view");
            }
        }
    }
}

std::string qualified(std::string_view package, std::string_view name) {
    if (package.empty()) return std::string(name);
    return std::string(package) + '.' + std::string(name);
}

std::string view_identity(const Json& function) {
    return qualified(function.at("package").text(), function.at("link_name").text());
}

std::string term_key(const Json& term) {
    if (std::holds_alternative<std::string>(term.value)) return quote(term.text());
    std::string list;
    for (const auto& child : term.items()) comma_append(list, term_key(child));
    return '[' + list + ']';
}

class Analysis {
public:
    explicit Analysis(const Json& json, std::span<const int64_t> legacy_bundled_sources)
        : abi(target_abi(json)), bundled_sources_(legacy_bundled_sources.begin(), legacy_bundled_sources.end()) {
        for (auto table : {"symbols", "functions"}) {
            for (const auto& function : json.at(table).items())
                functions_[function.at("link_name").text()] = &function;
        }
        for (auto table : {"enums", "structs"}) {
            for (const auto& type : json.at(table).items()) {
                const auto ref = type.at("type_ref").text();
                if (!ref.empty()) types_[ref] = &type;
            }
        }
        for (const auto& source : json.at("sources").items()) {
            if (source.at("from_bundled").flag())
                bundled_sources_.insert(source.at("id").number<int64_t>().value_or(-1));
        }
        for (const auto& package : json.at("packages").items()) {
            const auto hash = package.at("bmeta_contract_hash").text();
            uint64_t value{};
            if (std::from_chars(hash.data(), hash.data() + hash.size(), value, 16).ec == std::errc{})
                contracts_[package.at("name").text()] = value;
        }
    }

    const Json& function(std::string_view link) const { return find(functions_, link); }
    const Json& type(std::string_view ref) const { return find(types_, ref); }

    std::string ui_builder(const Json& function) const {
        if (function.at("package").text() != "x.ui") return {};
        const auto source = function.at("span").at("source_id").number<int64_t>();
        if (!source || !bundled_sources_.contains(*source)) return {};
        return function.at("name").text();
    }

    uint64_t contract(std::string_view package) const {
        const auto it = contracts_.find(package);
        return it == contracts_.end() ? 0 : it->second;
    }

    std::optional<CodecId> codec(std::string_view ref) const {
        return field_codec(ref, type(ref).at("qualified_name").text() == "x.ui.SignalHandle");
    }

    std::string bmeta_type(std::string_view ref, std::string display) const {
        if (ref == "str") return "String";
        if (ref == "void") return "void";
        if (ref.starts_with("struct:") || ref.starts_with("enum:")) {
            const auto& record = type(ref);
            const auto identity = record.at("qualified_name").text();
            const auto package = record.at("package").text();
            if (!identity.empty()) return package.empty() ? identity : identity.substr(package.size() + 1);
        }
        // Native primitive names in signatures are canonical even when the
        // source type was spelled through an alias.
        if (codec(ref)) return std::string(ref);
        return display;
    }

    const uint32_t abi;

private:
    using Index = std::map<std::string, const Json*, std::less<>>;
    static const Json& find(const Index& index, std::string_view key) {
        const auto it = index.find(key);
        static const Json empty;
        return it == index.end() ? empty : *it->second;
    }

    Index functions_, types_;
    std::set<int64_t> bundled_sources_;
    std::map<std::string, uint64_t, std::less<>> contracts_;
};

struct Term {
    const Json* json = nullptr;
    size_t env = 0;
    const Json* owner = nullptr;

    explicit operator bool() const { return json && !std::holds_alternative<std::monostate>(json->value); }
    size_t size() const { return json ? json->items().size() : 0; }
    Term at(size_t index) const {
        return index < size() ? Term{&json->items()[index], env, owner} : Term{};
    }
    std::string text() const { return json ? json->text() : std::string{}; }
    std::string op() const { return at(0).text(); }
};

struct ChildLayout {
    bool row = false;
    bool flex_main = false;
    bool stretch_cross = false;
};

std::optional<PrimitiveKind> primitive(std::string_view builder) {
    using enum PrimitiveKind;
    if (builder == "Column" || builder == "Row" || builder == "Container"
        || builder == "View" || builder == "When" || builder == "Each") return View;
    if (builder == "Text") return Text;
    if (builder == "Image") return Image;
    if (builder == "Scroll") return Scroll;
    if (builder == "VirtualList") return VirtualList;
    if (builder == "Input") return Input;
    if (builder == "Canvas") return Canvas;
    if (builder == "Overlay") return Overlay;
    return {};
}

std::optional<uint64_t> integer(std::string_view text) {
    bool negative = text.starts_with('-');
    if (negative) text.remove_prefix(1);
    uint64_t bits{};
    const auto end = text.data() + text.size();
    const auto parsed = std::from_chars(text.data(), end, bits);
    if (parsed.ec != std::errc{} || parsed.ptr != end) return {};
    return negative ? uint64_t{0} - bits : bits;
}

std::optional<uint32_t> color_token(std::string_view variant) {
    constexpr std::pair<std::string_view, uint32_t> colors[] = {
        {"Transparent", 0x00000000}, {"FgPrimary", 0x172033ff}, {"FgSecondary", 0x526078ff},
        {"Surface", 0xf5f7fbff}, {"SurfaceCard", 0xffffffff}, {"BorderSubtle", 0xdce2ecff},
        {"Accent", 0x2563ebff},
    };
    for (const auto& [name, value] : colors)
        if (name == variant) return value;
    return {};
}

PropertyWrite write(PropertyId id, Literal value) {
    return {id, property_schema(id)->dirty_tier, std::move(value)};
}

bool none(Term term) {
    return term.op() == "wrap" && term.at(1).text() == "none";
}

Term payload(Term wrap) {
    // Callable option types expand to a prefix atom and a separate signature.
    return wrap.size() >= 4 ? wrap.at(wrap.size() - 1) : Term{};
}

class Lowerer {
public:
    Lowerer(const Analysis& analysis, const Json& function, std::vector<Diagnostic>& diagnostics,
            InitialViewValues& initial_values)
        : analysis_(analysis), function_(function), diagnostics_(diagnostics), initial_values_(initial_values) {
        unit_.view_id = fingerprint(view_identity(function));
        unit_.module = function.at("package").text();
        unit_.fn_name = function.at("name").text();
        unit_.target_abi_id = analysis.abi;
        fallback_ = source_span(function.at("span"));
        if (fallback_.col) fallback_.col += 3; // The legacy fallback points to the name after "fn ".
        fallback_.end_line = fallback_.line;
        fallback_.end_col = fallback_.col + static_cast<uint32_t>(unit_.fn_name.size());
        if (fallback_.file.empty()) fallback_.file = function.at("file").text();
    }

    ViewHirUnit lower() {
        make_template(returned(function_, {}, 0), 0);
        return std::move(unit_);
    }

private:
    struct Binding { std::string name; Term value; size_t parent; };

    Term lookup(Term term, const std::string& name) const {
        for (auto env = term.env; env; env = bindings_[env - 1].parent) {
            const auto& binding = bindings_[env - 1];
            if (binding.name == name) return binding.value;
        }
        return {};
    }

    size_t bind(size_t env, std::string name, Term value) {
        bindings_.push_back({std::move(name), value, env});
        return bindings_.size();
    }

    Term returned(const Json& function, Term args, size_t first_arg) {
        const Term body{&function.at("kir_body"), 0, &function};
        if (body.at(0).op() != "FN") return {};
        const auto header = body.at(0);
        size_t env = 0;
        for (size_t i = 3; i < header.size(); ++i) {
            const auto param = header.at(i).text();
            const auto colon = param.find(':');
            if (colon == std::string::npos) break;
            if (const auto arg = args.at(first_arg++))
                env = bind(env, param.substr(0, colon), arg);
            if (colon + 1 == param.size() && header.at(i + 1).size()) ++i;
        }
        auto statements = body;
        if (body.at(1).op() == "EXPR" && body.at(1).at(1).op() == "with_expr") {
            statements = body.at(1).at(1).at(3);
            if (statements.op() != "block") return {};
        }
        for (size_t i = 1; i < statements.size(); ++i) {
            auto statement = statements.at(i);
            statement.env = env;
            const auto op = statement.op();
            if (op == "RET" || op == "ret" || op == "tail") return statement.at(1);
            if (op != "LET" && op != "let") return {};
            env = bind(env, statement.at(1).text(), statement.at(3));
        }
        return {};
    }

    Term resolve(Term term, unsigned depth = 0) {
        if (depth >= 96) return {};
        const auto op = term.op();
        if (op == "var") {
            if (const auto bound = lookup(term, term.at(1).text())) return resolve(bound, depth + 1);
        } else if (op == "field") {
            if (const auto member = field(term.at(1), term.at(2).text(), depth + 1))
                return resolve(member, depth + 1);
        } else if (op == "new") {
            return resolve(term.at(1), depth + 1);
        } else if (op == "ifexpr") {
            const auto condition = resolve(term.at(2), depth + 1);
            if (condition.op() == "bool")
                return resolve(term.at(condition.at(1).text() == "1" ? 3 : 4), depth + 1);
        } else if (op == "call") {
            const auto link = term.at(1).text();
            const auto& callee = analysis_.function(link);
            if (is_rx_method(callee, link, "const")) return resolve(term.at(2), depth + 1);
            if (is_rx_method(callee, link, "peek_once")) {
                const auto rx = resolve(term.at(2), depth + 1);
                const auto constructor = rx.at(1).text();
                const auto& target = analysis_.function(constructor);
                if (rx.op() == "call") {
                    if (is_rx_method(target, constructor, "from_signal") || is_rx_method(target, constructor, "bind_slot"))
                        return resolve(rx.at(3), depth + 1);
                    if (is_rx_method(target, constructor, "bind")) {
                        if (const auto initial = closure_result(resolve(rx.at(4))))
                            return resolve(initial, depth + 1);
                    }
                }
                return rx;
            }
            if (!is_view(callee) && callee.at("effects").at("is_pure").flag()
                && analysis_.type(callee.at("return_type_ref").text()).at("qualified_name").text() == "x.ui.Style") {
                if (const auto value = returned(callee, term, 2)) return resolve(value, depth + 1);
            }
        }
        return term;
    }

    static bool is_rx_method(const Json& function, const std::string& link, std::string_view name) {
        return link.starts_with("$impl.Rx." + std::string(name) + '$')
            && (function.at("package").text() == "x.ui" || function.at("package").text().empty());
    }

    Term field(Term term, std::string_view name, unsigned depth = 0) {
        if (depth >= 96) return {};
        const auto base = resolve(term, depth + 1);
        const auto op = base.op();
        if (op != "struct" && op != "struct_spread") return {};
        const bool spread = op == "struct_spread";
        const auto key = std::string(name) + '=';
        for (size_t i = spread ? 3 : 2; i + 1 < base.size(); i += 2)
            if (base.at(i).text() == key) return base.at(i + 1);
        return spread ? field(base.at(2), name, depth + 1) : Term{};
    }

    bool known_struct(Term term) {
        for (unsigned depth = 0; depth < 96; ++depth) {
            term = resolve(term);
            if (term.op() != "struct_spread") return term.op() == "struct";
            term = term.at(2);
        }
        return false;
    }

    void index_spans(const Json& function) {
        std::map<std::string, std::vector<SourceSpan>, std::less<>> sites;
        for (const auto& call : function.at("calls").items())
            sites[term_key(call.at("term"))].push_back(source_span(call.at("span")));
        std::map<std::string, size_t, std::less<>> occurrences;
        const auto visit = [&](auto&& self, const Json& term) -> void {
            if (operand(term, 0).text() == "call") {
                const auto key = term_key(term);
                if (const auto it = sites.find(key); it != sites.end()) {
                    const auto index = occurrences[key]++;
                    if (index < it->second.size()) spans_.emplace(&term, it->second[index]);
                }
            }
            for (const auto& child : term.items()) self(self, child);
        };
        visit(visit, function.at("kir_body"));
    }

    SourceSpan span(Term term) {
        if (term.owner && indexed_.try_emplace(term.owner).second) index_spans(*term.owner);
        if (const auto it = spans_.find(term.json); it != spans_.end() && !it->second.file.empty()) return it->second;
        return fallback_;
    }

    void fail(const SourceSpan& where, std::string detail) {
        diagnostics_.push_back(diagnostic("E_UI_VIEW_HIR", std::move(detail) + " cannot be represented in ViewHIR v1", where));
    }

    std::optional<Literal> scalar(Term term, CodecId codec) const {
        const auto op = term.op();
        using enum CodecId;
        if (codec == GermanString24 && op == "str") {
            if (auto value = decode_kir_string(term.at(1).text())) return Literal{codec, 0, std::move(*value)};
            return {};
        }
        std::optional<uint64_t> bits;
        if (codec == Bool && op == "bool") bits = integer(term.at(1).text());
        if ((codec == U32 || codec == EnumTag32) && op == "enum") {
            if (codec == U32 && analysis_.type("enum:" + term.at(1).text()).at("qualified_name").text() == "x.ui.ColorToken")
                bits = color_token(term.at(2).text());
            else bits = integer(term.at(3).text());
        }
        if (op == "int" || op == "scalar") {
            const auto value = term.at(op == "int" ? 1 : 2).text();
            if (codec == F32) bits = std::bit_cast<uint32_t>(std::strtof(value.c_str(), nullptr));
            if (codec == F64) bits = std::bit_cast<uint64_t>(std::strtod(value.c_str(), nullptr));
            if (codec == I32 || codec == I64 || codec == U32 || codec == U64) bits = integer(value);
            if (bits && codec == I32) *bits &= UINT32_MAX;
        }
        if (bits) return Literal{codec, *bits, {}};
        return {};
    }

    float number(Term term) {
        const auto value = resolve(term);
        const auto op = value.op();
        if (op == "scalar" || op == "int" || op == "bool")
            return std::strtof(value.at(op == "scalar" ? 2 : 1).text().c_str(), nullptr);
        return -1;
    }

    std::optional<Literal> edges(Term term) {
        const auto value = resolve(term);
        if (value.op() == "call") {
            const auto link = value.at(1).text();
            if (link == "$method.Edges.zero") return Literal{CodecId::F32, 0, {}};
            if (link == "$method.Edges.all"
                || (link == "$method.Edges.symmetric" && number(value.at(2)) == number(value.at(3))))
                return scalar(resolve(value.at(2)), CodecId::F32);
        }
        if (!known_struct(value)) return {};
        const auto top = field(value, "top");
        const auto size = number(top);
        for (auto side : {"left", "right", "bottom"})
            if (size != number(field(value, side))) return {};
        return scalar(resolve(top), CodecId::F32);
    }

    uint32_t style(Term props, const std::string& builder, const SourceSpan& where) {
        const auto value = resolve(field(props, "style"));
        if (!value) return kNoIndex;
        if (!known_struct(value)) {
            fail(where, "dynamic style");
            return kNoIndex;
        }
        StyleConstant result;
        const bool stack = builder == "Column" || builder == "Row";
        for (const auto& schema : property_schemas()) {
            const auto id = schema.property_id;
            auto member = field(value, schema.name);
            if (id == PropertyId::Gap && stack) {
                const auto gap = field(props, "gap");
                if (number(gap) >= 0) member = gap;
            }
            if (id == PropertyId::Direction && stack) {
                result.props.push_back(write(id, {CodecId::EnumTag32, builder == "Column" ? 1u : 0u, {}}));
            } else if (member) {
                const auto literal = id == PropertyId::Padding || id == PropertyId::Margin
                    ? edges(member) : scalar(resolve(member), schema.codec_id);
                if (literal) result.props.push_back(write(id, *literal));
                else fail(where, "style field `" + std::string(schema.name) + "`");
            }
        }
        const auto overflow = resolve(field(value, "overflow"));
        if (overflow && !(overflow.op() == "enum" && overflow.at(3).text() == "0"))
            fail(where, "style field `overflow`");
        const auto found = std::ranges::find(unit_.style_constants, result);
        const auto index = static_cast<uint32_t>(found - unit_.style_constants.begin());
        if (found == unit_.style_constants.end()) unit_.style_constants.push_back(std::move(result));
        return index;
    }

    ChildLayout layout(ViewNode& node, Term style, const std::string& builder, ChildLayout parent) {
        const bool scroll = node.primitive == PrimitiveKind::Scroll || node.primitive == PrimitiveKind::VirtualList;
        const bool flex = parent.flex_main && number(field(style, "flex")) > 0;
        const bool width = number(field(style, "width")) >= 0 || (parent.row ? flex : parent.stretch_cross);
        const bool height = number(field(style, "height")) >= 0 || (parent.row ? parent.stretch_cross : flex);
        if (scroll || node.primitive == PrimitiveKind::Overlay || (width && height)
            || number(field(style, "sized_by_parent")) == 1) node.boundary_flags |= BOUNDARY_RELAYOUT_RIGID;
        if (scroll || number(field(style, "repaint_boundary")) == 1) node.boundary_flags |= BOUNDARY_REPAINT_LAYER;
        const auto direction = resolve(field(style, "direction"));
        const auto align = resolve(field(style, "align"));
        const bool row = builder == "Row" || (builder != "Column" && direction.at(2).text() == "Row");
        return {row, !scroll && (row ? width : height),
                align.at(2).text() == "Stretch" && (row ? height : width)};
    }

    void platform_bags(ViewNode& node, Term props) {
        struct Bag { const char* name; uint8_t mask; const char* unsupported; int expected; };
        constexpr Bag bags[] = {
            {"macos", PLATFORM_MACOS, "vibrancy", 0},
            {"windows", PLATFORM_WINDOWS, "mica_alt", 0},
            {"linux", PLATFORM_LINUX_GTK4, nullptr, 0},
            {"web", PLATFORM_WEB, nullptr, 0},
            {"desktop", PLATFORM_MACOS | PLATFORM_WINDOWS | PLATFORM_LINUX_GTK4 | PLATFORM_SIM, "focusable", 1},
        };
        for (const auto& bag : bags) {
            const auto option = resolve(field(props, bag.name));
            if (!option || none(option)) continue;
            const bool desktop = std::string_view(bag.name) == "desktop";
            const auto id = desktop ? PropertyId::WindowDrag : PropertyId::Backdrop;
            const auto* schema = property_schema(id);
            const auto value = payload(option);
            const auto literal = scalar(resolve(field(value, schema->name)), schema->codec_id);
            if (!literal || (bag.unsupported && number(field(value, bag.unsupported)) != bag.expected))
                fail(node.source_span, "platform bag `" + std::string(bag.name) + "`");
            else
                node.platform_bags.push_back({bag.mask, {write(id, *literal)}});
        }
    }

    std::optional<uint32_t> field_import(Term term, CodecId codec) {
        if (term.op() != "field") return {};
        const auto base = resolve(term.at(1));
        if (base.op() != "var" || base.owner != &function_) return {};
        const auto binding = base.at(1).text();
        const auto& params = function_.at("params").items();
        const Term header{&operand(function_.at("kir_body"), 0)};
        size_t index = 0;
        for (size_t i = 3; i < header.size() && index < params.size(); ++i) {
            const auto param = header.at(i).text();
            const auto colon = param.find(':');
            if (colon == std::string::npos) break;
            if (param.substr(0, colon) == binding) break;
            ++index;
            if (colon + 1 == param.size() && header.at(i + 1).size()) ++i;
        }
        if (index == params.size()) return {};
        const auto ref = params[index].at("type_ref").text();
        if (!ref.starts_with("ref:struct:")) return {};
        const auto& owner = analysis_.type(std::string_view(ref).substr(4));
        if (annotation(owner, "repr") || annotation(owner, "align")) return {};
        const auto name = owner.at("qualified_name").text();
        const auto field_name = term.at(2).text();
        uint32_t offset = 0;
        uint32_t id = 0;
        for (const auto& member : owner.at("fields").items()) {
            const auto member_codec = analysis_.codec(member.at("type_ref").text());
            if (!member_codec || annotation(member, "align")) return {};
            const auto width = codec_width(*member_codec);
            const auto align = codec_alignment(*member_codec);
            offset = align_up(offset, align);
            if (member.at("name").text() == field_name) {
                if (codec != *member_codec) return {};
                const auto key = std::pair{name, id};
                const auto [entry, inserted] = fields_.try_emplace(key, static_cast<uint32_t>(unit_.field_imports.size()));
                if (inserted) {
                    unit_.field_imports.push_back({fingerprint(name), id, codec,
                        static_cast<uint16_t>(align), offset, width});
                    initial_values_.fields.push_back(scalar({&member.at("default_value")}, codec)
                        .value_or(Literal{codec, 0, {}}));
                }
                return entry->second;
            }
            offset += width;
            ++id;
        }
        return {};
    }

    Term closure_result(Term closure) {
        if (closure.op() != "CLOSURE") return {};
        const auto target = closure.at(2).text();
        if (!target.starts_with("$closure.")) return {};
        return returned(analysis_.function(target), closure, 3);
    }

    bool expression(Term term, CodecId codec, std::vector<ExprInstruction>& out, unsigned depth = 0) {
        if (depth >= 96) return false;
        const auto value = resolve(term);
        if (const auto literal = scalar(value, codec)) {
            out.push_back({ExprOp::Literal, *literal, 0});
            return true;
        }
        if (value.op() == "field") {
            if (const auto index = field_import(value, codec)) {
                out.push_back({ExprOp::ReadField, {}, *index});
                return true;
            }
        }
        if (value.op() == "call") {
            const auto link = value.at(1).text();
            const auto& callee = analysis_.function(link);
            if ((codec == CodecId::Bool || codec == CodecId::GermanString24)
                && is_rx_method(callee, link, "from_signal")) {
                if (const auto index = field_import(resolve(value.at(2)), CodecId::SignalHandle8)) {
                    const auto initial = resolve(value.at(3));
                    auto literal = scalar(initial, codec);
                    if (!literal && initial.op() == "field") {
                        if (const auto field = field_import(initial, codec))
                            literal = initial_values_.fields[*field];
                    }
                    const auto [signal, inserted] = initial_values_.signals.try_emplace(
                        *index, literal.value_or(Literal{codec, 0, {}}));
                    if (!inserted && signal->second.codec_id != codec) return false;
                    out.push_back({ExprOp::ReadSignal, {}, *index});
                    return true;
                }
            }
            if (is_rx_method(callee, link, "bind"))
                return expression(closure_result(resolve(value.at(4))), codec, out, depth + 1);
            if (is_rx_method(callee, link, "bind_slot"))
                return expression(value.at(3), codec, out, depth + 1);
        }
        if (value.op() == "un" && value.at(1).text() == "!" && codec == CodecId::Bool) {
            if (!expression(value.at(2), codec, out, depth + 1)) return false;
            out.push_back({ExprOp::Not, {}, 0});
            return true;
        }
        if (value.op() != "bin") return false;
        const auto symbol = value.at(1).text();
        using enum ExprOp;
        using enum CodecId;
        std::optional<ExprOp> op;
        if (codec == GermanString24 && symbol == "++") op = Concat;
        if (codec == Bool && symbol == "&&") op = And;
        if (codec == Bool && symbol == "||") op = Or;
        if (codec >= I32 && codec <= F64) {
            if (symbol == "+") op = Add;
            if (symbol == "-") op = Subtract;
            if (symbol == "*") op = Multiply;
            if (symbol == "/") op = Divide;
        }
        if (!op || !expression(value.at(2), codec, out, depth + 1)
            || !expression(value.at(3), codec, out, depth + 1)) return false;
        out.push_back({*op, {}, 0});
        return true;
    }

    void property(ViewNode& node, Term props, std::string_view name, PropertyId id, bool optional = false) {
        auto value = resolve(field(props, name));
        if ((optional && !value) || none(value)) return;
        if (value.op() == "wrap") value = resolve(payload(value));
        const auto* schema = property_schema(id);
        if (auto literal = scalar(value, schema->codec_id)) {
            node.props.push_back(write(id, std::move(*literal)));
            return;
        }
        ReactiveBinding binding{id, schema->dirty_tier, {}};
        if (expression(value, schema->codec_id, binding.expression))
            node.rx_bindings.push_back(std::move(binding));
        else fail(node.source_span, "property `" + std::string(name) + "`");
    }

    void event(ViewNode& node, Term props, std::string_view name, uint32_t id) {
        const auto option = resolve(field(props, name));
        if (!option || none(option)) return;
        const auto callback = resolve(payload(option));
        const auto target = callback.at(2).text();
        const auto& function = analysis_.function(target);
        if ((callback.op() != "CLOSURE" && callback.op() != "FN_ADDR")
            || callback.at(3) || !function.at("pub").flag()) {
            fail(node.source_span, "event callback `" + std::string(name) + "` with no exported function symbol");
            return;
        }
        const auto identity = view_identity(function);
        const auto [entry, inserted] = callbacks_.try_emplace(identity, static_cast<uint32_t>(unit_.callback_imports.size()));
        if (inserted) {
            std::string params;
            for (const auto& param : function.at("params").items())
                comma_append(params, analysis_.bmeta_type(param.at("type_ref").text(), param.at("type").text()));
            const auto signature = '(' + params + ")->"
                + analysis_.bmeta_type(function.at("return_type_ref").text(), function.at("return_type").text());
            unit_.callback_imports.push_back({fingerprint(identity), fingerprint(signature), CallbackRole::EventVoid,
                                             false, identity});
        }
        node.event_bindings.push_back({id, entry->second});
    }

    uint32_t make_template(Term root, unsigned depth) {
        const auto id = static_cast<uint32_t>(unit_.templates.size());
        unit_.templates.emplace_back();
        ViewTemplate result{id, {}};
        make_node(result.nodes, root, depth, {});
        unit_.templates[id] = std::move(result);
        return id;
    }

    uint32_t branch(Term term, unsigned depth) {
        const auto closure = resolve(term);
        const auto target = closure.at(2).text();
        if (closure.op() == "CLOSURE" || closure.op() == "FN_ADDR") {
            if (target.starts_with("$closure.")) return make_template(closure_result(closure), depth);
            if (is_view(analysis_.function(target)) && !closure.at(3)) {
                Json call;
                Json op, link;
                op.value = std::string("call");
                link.value = target;
                call.value = Json::Array{std::move(op), std::move(link)};
                return make_template({&call}, depth);
            }
        }
        return make_template({}, depth);
    }

    ChildBinding when(Term props, const SourceSpan& where, unsigned depth) {
        std::vector<ExprInstruction> condition;
        if (!expression(field(props, "cond"), CodecId::Bool, condition)) fail(where, "When condition");
        const auto yes = branch(field(props, "then_view"), depth + 1);
        const auto no = branch(field(props, "else_view"), depth + 1);
        return {ChildKind::When, yes, no, next_slot_++, std::move(condition)};
    }

    ChildBinding each(Term props, const SourceSpan& where, bool virtual_list, unsigned depth) {
        auto items = resolve(field(props, "items"));
        if (items.op() == "call") {
            const auto& callee = analysis_.function(items.at(1).text());
            if (analysis_.ui_builder(callee) == "from_array") items = returned(callee, items, 2);
        }
        auto len = resolve(field(items, "len"));
        if (len.op() == "cast" && len.at(1).text() == "i64") len = resolve(len.at(2));
        const auto count = scalar(len, CodecId::U32);
        if (!count || number(len) < 0 || number(len) >= 4294967296.0) fail(where, "dynamic list items");
        if (virtual_list && (number(field(props, "row_height")) != 0 || number(field(props, "overscan")) != 0))
            fail(where, "virtual list row height or overscan");
        const auto row = branch(field(props, virtual_list ? "render_row" : "render"), depth + 1);
        ChildBinding child{ChildKind::Each, row, kNoIndex, next_slot_++, {}};
        if (count) child.expression.push_back({ExprOp::Literal, *count, 0});
        return child;
    }

    ChildBinding invocation(Term call, const Json& callee, const SourceSpan& where) {
        if (call.at(2)) fail(where, "child view argument mapping");
        const auto name = view_identity(callee);
        const auto [entry, inserted] = children_.try_emplace(name, static_cast<uint32_t>(unit_.child_imports.size()));
        if (inserted) unit_.child_imports.push_back({fingerprint(name), analysis_.contract(callee.at("package").text()), name});
        return {ChildKind::View, entry->second, kNoIndex, next_slot_++, {}};
    }

    ChildBinding child(std::vector<ViewNode>& nodes, Term term, unsigned depth, ChildLayout parent) {
        const auto call = resolve(term);
        if (call.op() == "call") {
            const auto& callee = analysis_.function(call.at(1).text());
            const auto builder = analysis_.ui_builder(callee);
            const auto where = span(call);
            if (is_view(callee)) return invocation(call, callee, where);
            if (builder == "When") return when(call.at(2), where, depth);
            if (builder == "Each") return each(call.at(2), where, false, depth);
        }
        return {ChildKind::Node, make_node(nodes, term, depth, parent), kNoIndex, 0, {}};
    }

    uint32_t make_node(std::vector<ViewNode>& nodes, Term root, unsigned depth, ChildLayout parent) {
        if (depth >= kMaxViewDepth) {
            fail(fallback_, "view nesting deeper than 1024");
            return kNoIndex;
        }
        const auto call = resolve(root);
        const auto where = span(call);
        if (call.op() != "call") {
            fail(where, "view return value");
            return kNoIndex;
        }

        const auto link = call.at(1).text();
        const auto& callee = analysis_.function(link);
        const auto builder = analysis_.ui_builder(callee);
        const auto kind = primitive(builder);
        const bool child_view = is_view(callee);
        if (!kind && !child_view) {
            const auto name = callee.at("name").text(link);
            const auto detail = primitive(name) ? "overridden UI builder" : "view call";
            fail(where, std::string(detail) + " `" + link + "`");
            return kNoIndex;
        }

        const auto index = static_cast<uint32_t>(nodes.size());
        nodes.emplace_back();
        ViewNode node;
        node.structural_slot_id = next_slot_++;
        node.source_span = where;
        if (child_view) {
            node.children.push_back(invocation(call, callee, where));
        } else {
            node.primitive = *kind;
            lower_primitive(node, nodes, call.at(2), builder, depth, parent);
        }
        if (std::ranges::any_of(node.children, [](const auto& edge) { return edge.kind != ChildKind::Node; }))
            node.dirty_tier = DirtyTier::DIRTY_TREE;
        nodes[index] = std::move(node);
        return index;
    }

    void lower_primitive(ViewNode& node, std::vector<ViewNode>& nodes, Term props,
                         const std::string& builder, unsigned depth, ChildLayout parent) {
        const auto& where = node.source_span;
        if (!known_struct(props)) fail(where, "dynamic primitive props");
        node.style_idx = style(props, builder, where);
        const auto offers = layout(node, field(props, "style"), builder, parent);
        platform_bags(node, props);
        const auto role = resolve(field(props, "role"));
        if (role && !(role.op() == "enum" && role.at(3).text() == "0")) fail(where, "property `role`");

        switch (node.primitive) {
        case PrimitiveKind::Text:
            property(node, props, "color", PropertyId::Color);
            property(node, props, "text", PropertyId::Text);
            property(node, props, "font", PropertyId::Font);
            break;
        case PrimitiveKind::Image:
            property(node, props, "src", PropertyId::Src);
            property(node, props, "alt", PropertyId::Text, true);
            break;
        case PrimitiveKind::Input:
            property(node, props, "value", PropertyId::Text);
            property(node, props, "placeholder", PropertyId::Placeholder, true);
            break;
        case PrimitiveKind::Scroll:
            property(node, props, "scroll_x", PropertyId::ScrollX);
            property(node, props, "scroll_y", PropertyId::ScrollY);
            break;
        default:
            break;
        }
        event(node, props, "on_click", 0);
        event(node, props, "on_input", 1);
        const auto list = resolve(field(props, "children"));
        if (list.op() == "SLICE_LITERAL") {
            for (size_t i = 2; i < list.size(); ++i)
                node.children.push_back(child(nodes, list.at(i), depth + 1, offers));
        } else if (list) {
            fail(where, "dynamic children");
        }
        if (builder == "When") node.children.push_back(when(props, where, depth));
        if (builder == "Each" || node.primitive == PrimitiveKind::VirtualList)
            node.children.push_back(each(props, where, node.primitive == PrimitiveKind::VirtualList, depth));
    }

    const Analysis& analysis_;
    const Json& function_;
    std::vector<Diagnostic>& diagnostics_;
    InitialViewValues& initial_values_;
    ViewHirUnit unit_;
    SourceSpan fallback_;
    std::vector<Binding> bindings_;
    uint32_t next_slot_ = 1;
    std::map<const Json*, SourceSpan> spans_;
    std::map<const Json*, bool> indexed_;
    std::map<std::pair<std::string, uint32_t>, uint32_t> fields_;
    std::map<std::string, uint32_t, std::less<>> callbacks_, children_;
};

std::string field_json(const ViewHirUnit& unit) {
    std::string out;
    for (const auto& field : unit.field_imports) {
        comma_append(out, "{\"owner_type_id\":" + std::to_string(field.owner_type_id)
            + ",\"field_id\":" + std::to_string(field.field_id)
            + ",\"codec_id\":" + std::to_string(static_cast<uint16_t>(field.codec_id))
            + ",\"align\":" + std::to_string(field.align)
            + ",\"offset\":" + std::to_string(field.offset) + ",\"width\":" + std::to_string(field.width) + '}');
    }
    return out;
}

// Legacy JSONL orders child imports by name first and preserves KIR's
// short escapes for tab, CR, and LF in literals.
std::string legacy_json(const ViewHirUnit& unit, const StateCatalogResult& catalog) {
    auto json = serialize_view_hir_json(unit);
    const auto begin = json.find(",\"child_imports\":[") + std::string_view(",\"child_imports\":[").size();
    const auto end = json.find("],\"style_constants\":", begin);
    std::string children;
    for (const auto& child : unit.child_imports)
        comma_append(children, "{\"name\":" + quote(child.name) + ",\"child_view_id\":"
            + std::to_string(child.child_view_id) + ",\"bmeta_contract_hash\":"
            + std::to_string(child.bmeta_contract_hash) + '}');
    json.replace(begin, end - begin, children);

    constexpr std::string_view text_key = "\"text\":\"";
    for (size_t cursor = begin; (cursor = json.find(text_key, cursor)) != json.npos;) {
        cursor += text_key.size();
        while (json[cursor] != '"') {
            if (json[cursor] != '\\') { ++cursor; continue; }
            const auto escaped = std::string_view(json).substr(cursor, 6);
            if (escaped == "\\u0009") json.replace(cursor, 6, "\\t");
            if (escaped == "\\u000a") json.replace(cursor, 6, "\\n");
            if (escaped == "\\u000d") json.replace(cursor, 6, "\\r");
            cursor += 2;
        }
        ++cursor;
    }
    if (!catalog.schemas_json.empty()) {
        json.pop_back();
        json += ",\"ui_state_schemas\":" + catalog.schemas_json + '}';
    }
    return json;
}

LowerResult invalid_analysis(std::string message, std::string file = {}) {
    LowerResult result;
    result.diagnostics.push_back({"E_UI_VIEW_HIR", std::move(message), std::move(file)});
    return result;
}

} // namespace

LowerResult lower_analysis_json(std::string_view analysis_json, const LowerOptions& opts) {
    try {
        auto doc = sema::JsonReader(analysis_json).read();
        if (doc.at("schema").text() != "keel.analysis.v1")
            return invalid_analysis("expected keel.analysis.v1");
        const auto width = doc.at("pointer_bytes").number<uint32_t>();
        if (width != 4 && width != 8) return invalid_analysis("invalid analysis pointer width");
        if (opts.legacy_bundled_sources) normalize_legacy_annotations(doc);
        LowerResult result;
        if (opts.emit_state_schemas) result.state_catalog = build_state_catalog(doc);
        if (opts.check_policy) result.diagnostics = check_ui_policy(doc);
        result.diagnostics.insert(result.diagnostics.end(), result.state_catalog.diagnostics.begin(),
                                  result.state_catalog.diagnostics.end());
        if (!result.ok()) return result;

        const Analysis analysis(doc, opts.legacy_bundled_sources.value_or(std::span<const int64_t>{}));
        for (const auto& function : doc.at("functions").items()) {
            if (!is_view(function) || function.at("is_generic").flag()
                || function.at("kir_body").items().empty()) continue;
            if (annotation(function, "x.ui.view")->at("name").text() == "view")
                result.bare_view_functions.emplace_back(function.at("file").text(), function.at("name").text());
            InitialViewValues values;
            auto unit = Lowerer(analysis, function, result.diagnostics, values).lower();
            if (!values.fields.empty()) result.initial_values.emplace(unit.view_id, std::move(values));
            unit.state_layout_fingerprint = result.state_catalog.schemas_json.empty()
                ? fingerprint(std::to_string(analysis.abi) + ':' + field_json(unit))
                : result.state_catalog.state_layout_fingerprint;
            result.views.push_back(std::move(unit));
        }
        if (!result.ok()) {
            result.views.clear();
            result.initial_values.clear();
            return result;
        }
        if (opts.emit_view_hir_jsonl) {
            for (const auto& unit : result.views)
                result.view_hir_jsonl += legacy_json(unit, result.state_catalog) + '\n';
            if (result.views.empty()) result.view_hir_jsonl = result.state_catalog.catalog_jsonl;
        }
        return result;
    } catch (const std::runtime_error& error) {
        return invalid_analysis("invalid analysis JSON: " + std::string(error.what()));
    }
}

LowerResult lower_analysis_file(const std::filesystem::path& analysis_path, const LowerOptions& opts) {
    std::ifstream input(analysis_path, std::ios::binary | std::ios::ate);
    if (!input) return invalid_analysis("could not open analysis file", analysis_path.string());
    const auto size = input.tellg();
    if (size < 0) return invalid_analysis("could not size analysis file", analysis_path.string());
    std::string bytes(static_cast<size_t>(size), '\0');
    input.seekg(0);
    if (!input.read(bytes.data(), static_cast<std::streamsize>(bytes.size())))
        return invalid_analysis("could not read analysis file", analysis_path.string());
    return lower_analysis_json(bytes, opts);
}

} // namespace keel::ui_tool
