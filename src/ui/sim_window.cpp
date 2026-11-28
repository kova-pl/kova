#include "keel/ui/sim_window.hpp"

#include <algorithm>
#include <charconv>
#include <locale>
#include <ostream>
#include <sstream>
#include <set>
#include <utility>
#include <variant>

namespace keel::ui {
namespace {

using namespace view_backend;
using enum CodecId;

void require(bool valid, const char* message) {
    if (!valid) throw std::invalid_argument(message);
}

size_t event_index(EventKind kind) {
    const auto index = static_cast<size_t>(kind);
    require(index < 3, "invalid SimWindow event kind");
    return index;
}

uint32_t low(const Literal& v) { return static_cast<uint32_t>(v.bits); }

Composite parse_transform(std::string_view text, Composite c) {
    c.a = c.d = 1;
    c.b = c.c = c.tx = c.ty = 0;
    if (text.empty() || text == "none") return c;
    require(text.starts_with("matrix(") && text.ends_with(')'), "invalid HIR affine transform");
    text.remove_prefix(7);
    text.remove_suffix(1);
    for (float* value : {&c.a, &c.b, &c.c, &c.d, &c.tx, &c.ty}) {
        const auto start = text.find_first_not_of(" \t");
        require(start != text.npos, "missing HIR affine component");
        text.remove_prefix(start);
        const auto result = std::from_chars(text.data(), text.data() + text.size(), *value);
        require(result.ec == std::errc{}, "invalid HIR affine component");
        text.remove_prefix(static_cast<size_t>(result.ptr - text.data()));
        const auto next = text.find_first_not_of(" \t");
        text = next == text.npos ? std::string_view{} : text.substr(next);
        if (value != &c.ty) {
            require(text.starts_with(','), "missing HIR affine separator");
            text.remove_prefix(1);
        }
    }
    require(text.empty(), "trailing HIR affine transform content");
    return c;
}

void check_property(PropertyId property, DirtyTier tier, const Literal& value) {
    const auto* schema = property_schema(property);
    require(schema && schema->codec_id == value.codec_id && schema->dirty_tier == tier,
            "invalid HIR property codec or dirty tier");
}

void apply_style(Style& s, PropertyId property, const Literal& v) {
    using enum PropertyId;
    const auto u = low(v);
    const float f = std::bit_cast<float>(u);
    switch (property) {
    case Transform: s.composite = parse_transform(v.text, s.composite); break;
    case Opacity: s.composite.opacity = f; break;
    case ScrollX: s.composite.scroll_x = f; break;
    case ScrollY: s.composite.scroll_y = f; break;
    case Bg: s.paint.bg = u; break;
    case Color: s.paint.color = u; break;
    case BorderColor: s.paint.border_color = u; break;
    case Shadow: s.paint.shadow = u; break;
    case Radius: s.paint.radius = f; break;
    case Backdrop: s.paint.backdrop = u; break;
    case Width: s.width = f; break;
    case Height: s.height = f; break;
    case MinWidth: s.min_width = f; break;
    case MinHeight: s.min_height = f; break;
    case MaxWidth: s.max_width = f; break;
    case MaxHeight: s.max_height = f; break;
    case Padding: s.padding = Edges::all(f); break;
    case Margin: s.margin = Edges::all(f); break;
    case Gap: s.gap = f; break;
    case Flex: s.flex = f; break;
    case Direction:
        require(u <= static_cast<uint32_t>(ui::Direction::Column), "invalid HIR direction");
        s.direction = static_cast<ui::Direction>(u);
        break;
    case Align:
        require(u <= static_cast<uint32_t>(ui::Align::Baseline), "invalid HIR alignment");
        s.align = static_cast<ui::Align>(u);
        break;
    case Justify:
        require(u <= static_cast<uint32_t>(ui::Justify::SpaceEvenly), "invalid HIR justification");
        s.justify = static_cast<ui::Justify>(u);
        break;
    case Font: s.font_token = u; break;
    case FontSize: s.font_size = f; break;
    case BorderWidth: s.border_width = f; break;
    case WindowDrag: s.window_drag = u != 0; break;
    case Src: case Placeholder: break;
    default: throw std::invalid_argument("HIR structural properties use child bindings");
    }
}

void apply_property(NodeSpec& n, const PropertyWrite& p) {
    check_property(p.property_id, p.dirty_tier, p.value);
    if (p.property_id == PropertyId::Text) n.text = p.value.text;
    else apply_style(n.style, p.property_id, p.value);
}

bool numeric(CodecId type) { return type >= I32 && type <= F64; }

template<class T>
T number(const Literal& value) {
    if constexpr (sizeof(T) == 4) return std::bit_cast<T>(low(value));
    else return std::bit_cast<T>(value.bits);
}

template<class T>
Literal encode(CodecId type, T value) {
    if constexpr (sizeof(T) == 4) return {type, std::bit_cast<uint32_t>(value), {}};
    else return {type, std::bit_cast<uint64_t>(value), {}};
}

template<class T>
Literal arithmetic(ExprOp op, const Literal& left, const Literal& right) {
    using enum ExprOp;
    const T a = number<T>(left), b = number<T>(right);
    if (op == Less) return {Bool, a < b, {}};
    if (op == Equal) return {Bool, a == b, {}};
    if (op == Divide) {
        require(b != 0, "division by zero in HIR expression");
        if constexpr (std::is_integral_v<T> && std::is_signed_v<T>) {
            require(a != std::numeric_limits<T>::min() || b != -1, "HIR integer division overflow");
        }
        return encode(left.codec_id, static_cast<T>(a / b));
    }
    // Integer arithmetic has the width of its codec, including on overflow.
    if constexpr (std::is_integral_v<T>) {
        using U = std::make_unsigned_t<T>;
        const U x = static_cast<U>(a), y = static_cast<U>(b);
        if (op == Add) return encode(left.codec_id, x + y);
        if (op == Subtract) return encode(left.codec_id, x - y);
        return encode(left.codec_id, x * y);
    } else {
        if (op == Add) return encode(left.codec_id, a + b);
        if (op == Subtract) return encode(left.codec_id, a - b);
        return encode(left.codec_id, a * b);
    }
}

Literal arithmetic(ExprOp op, const Literal& a, const Literal& b) {
    require(a.codec_id == b.codec_id && numeric(a.codec_id), "invalid HIR arithmetic operands");
    switch (a.codec_id) {
    case I32: return arithmetic<int32_t>(op, a, b);
    case I64: return arithmetic<int64_t>(op, a, b);
    case U32: return arithmetic<uint32_t>(op, a, b);
    case U64: return arithmetic<uint64_t>(op, a, b);
    case F32: return arithmetic<float>(op, a, b);
    case F64: return arithmetic<double>(op, a, b);
    default: throw std::logic_error("invalid HIR numeric codec");
    }
}

template<class T>
std::string format_number(T value) {
    char buffer[64];
    const auto result = std::to_chars(std::begin(buffer), std::end(buffer), value);
    return {buffer, result.ptr};
}

std::string format(const Literal& value) {
    switch (value.codec_id) {
    case Bool: return value.bits ? "true" : "false";
    case I32: return format_number(number<int32_t>(value));
    case I64: return format_number(number<int64_t>(value));
    case U32: case EnumTag32: return format_number(low(value));
    case U64: return format_number(value.bits);
    case F32: return format_number(number<float>(value));
    case F64: return format_number(number<double>(value));
    case GermanString24: return value.text;
    default: throw std::invalid_argument("unsupported HIR string conversion");
    }
}

void json_string(std::ostream& out, std::string_view value) {
    out << '"';
    constexpr char hex[] = "0123456789abcdef";
    for (unsigned char byte : value) {
        if (byte < 32) {
            out << "\\u00" << hex[byte >> 4] << hex[byte & 15];
        } else {
            if (byte == '"' || byte == '\\') out << '\\';
            out << static_cast<char>(byte);
        }
    }
    out << '"';
}

std::string_view role_name(Role role) {
    constexpr std::string_view names[] = {
        "None", "Group", "Heading", "Text", "Button", "Link", "Image", "List",
        "ListItem", "Option", "TextBox", "Dialog", "Status",
    };
    return static_cast<size_t>(role) < std::size(names) ? names[static_cast<size_t>(role)] : names[0];
}

void accessibility_json(std::ostream& out, const LayoutPipeline& layout, NodeId id) {
    const auto& n = layout.node(id);
    out << "{\"node_id\":" << id << ",\"role\":";
    json_string(out, role_name(n.role));
    out << ",\"name\":";
    json_string(out, n.name);
    out << ",\"children\":[";
    for (NodeId child = n.first_child; child != kNoNode; child = layout.node(child).next_sibling) {
        if (child != n.first_child) out << ',';
        accessibility_json(out, layout, child);
    }
    out << "]}";
}

} // namespace

struct SimWindow::State {
    using Unit = std::shared_ptr<const ViewHirUnit>;
    using SubscriptionId = uint64_t;

    struct Signal {
        Literal value;
        std::set<SubscriptionId> subscriptions;
    };
    struct ProposedSignal {
        SignalId id;
        const Literal& value;
    };
    struct Expression {
        Unit unit;
        std::vector<ExprInstruction> code;
        std::vector<SignalId> dependencies;
    };
    struct Property {
        PropertyId id;
        DirtyTier tier;
        Expression expression;
    };
    struct Group {
        ChildKind kind;
        uint32_t then_template, else_template, template_id, slot, depth;
        Expression expression;
        std::vector<uint64_t> path;
        std::vector<uint64_t> keys;
        std::vector<std::vector<NodeId>> roots;
    };
    struct NodeState {
        std::array<std::shared_ptr<EventHandler>, 3> handlers;
        std::vector<std::pair<uint32_t, CallbackImport>> events;
        std::vector<SubscriptionId> subscriptions;
        std::vector<Group> groups;
        bool hir = false;
    };
    struct Subscription {
        NodeId node;
        std::optional<Property> property;
        size_t group = 0;
    };
    struct PlannedGroup;
    struct PlannedNode {
        NodeSpec spec;
        std::vector<Property> properties;
        std::vector<std::pair<uint32_t, CallbackImport>> events;
        std::vector<PlannedGroup> groups;
    };
    struct PlannedGroup {
        Group group;
        std::vector<std::vector<PlannedNode>> instances;
    };
    struct GroupSyncPlan {
        std::vector<uint64_t> keys;
        std::vector<std::vector<NodeId>> roots;
        std::vector<std::optional<std::vector<PlannedNode>>> incoming;
        std::vector<NodeId> obsolete;
        std::set<NodeId> previous_roots;
    };
    struct SignalUpdate {
        SubscriptionId subscription;
        std::variant<std::string, Style, GroupSyncPlan> value;
    };

    State(Viewport viewport, TextMeasure measure) : layout(viewport, 256, measure) {}

    LayoutPipeline layout;
    HirHostBindings host;
    std::unordered_map<NodeId, NodeState> runtime;
    std::vector<Signal> signals;
    std::unordered_map<SubscriptionId, Subscription> subscriptions;
    SubscriptionId next_subscription = 1;
    bool dispatching = false;

    Signal& signal(SignalId id) {
        require(id != 0 && id <= signals.size(), "unknown SimWindow signal");
        return signals[id - 1];
    }

    Expression expression(Unit unit, const std::vector<ExprInstruction>& code);
    Literal evaluate(const Expression& e, const ProposedSignal* proposed);
    std::vector<uint64_t> keys(const Group& group, const ProposedSignal* proposed);
    std::vector<PlannedNode> plan_template(Unit unit, const ViewTemplate& view,
                                           const std::vector<uint64_t>& path, uint32_t depth,
                                           const ProposedSignal* proposed = nullptr);
    std::vector<PlannedNode> plan_instance(const Group& group, uint64_t key, const ProposedSignal* proposed);
    PlannedNode plan_node(Unit unit, const ViewTemplate& view, uint32_t index,
                          const std::vector<uint64_t>& path, uint32_t depth, const ProposedSignal* proposed);
    std::vector<NodeId> mount_nodes(NodeId parent, NodeId before, std::vector<PlannedNode> plans);
    void subscribe(NodeId id, std::optional<Property> property, size_t group = 0);
    void forget(NodeId id);
    std::optional<GroupSyncPlan> plan_sync_group(const Group& group, const ProposedSignal* proposed = nullptr);
    void apply_sync_group(NodeId parent, size_t index, GroupSyncPlan plan);
    void dispatch(SimWindow& sim, SimEvent event);
};

SimWindow::State::Expression SimWindow::State::expression(Unit unit, const std::vector<ExprInstruction>& code) {
    Expression e{std::move(unit), code, {}};
    for (const auto& instruction : code) {
        if (instruction.op == ExprOp::ReadSignal) {
            const auto& field = e.unit->field_imports.at(instruction.import_idx);
            require(field.codec_id == SignalHandle8 && bool(host.resolve_signal), "unbound HIR signal import");
            const auto id = host.resolve_signal(field);
            (void)signal(id);
            if (std::find(e.dependencies.begin(), e.dependencies.end(), id) == e.dependencies.end()) {
                e.dependencies.push_back(id);
            }
            // Cache the resolved signal handle in the executable expression.
            e.code[&instruction - code.data()].import_idx = id;
        }
    }
    return e;
}

Literal SimWindow::State::evaluate(const Expression& e, const ProposedSignal* proposed) {
    using enum ExprOp;
    std::vector<ui::Literal> stack;
    stack.reserve(e.code.size());
    const auto pop = [&] {
        require(!stack.empty(), "HIR expression stack underflow");
        auto value = std::move(stack.back());
        stack.pop_back();
        return value;
    };
    for (const auto& op : e.code) {
        switch (op.op) {
        case Literal: stack.push_back(op.value); break;
        case ReadField: {
            require(bool(host.read_field), "unbound HIR field import");
            const auto& import = e.unit->field_imports.at(op.import_idx);
            auto value = host.read_field(import);
            require(value.codec_id == import.codec_id && value.codec_id != SignalHandle8,
                    "invalid HIR field codec");
            stack.push_back(std::move(value));
            break;
        }
        case ReadSignal:
            stack.push_back(proposed && proposed->id == op.import_idx ? proposed->value : signal(op.import_idx).value);
            break;
        case DispatchThunk: {
            const auto& import = e.unit->callback_imports.at(op.import_idx);
            require(import.role != CallbackRole::EventVoid && host.thunk_arity && host.call_thunk,
                    "unbound HIR thunk import");
            const auto arity = host.thunk_arity(import);
            require(arity <= stack.size(), "HIR thunk argument underflow");
            const auto first = stack.size() - arity;
            auto result = host.call_thunk(import, std::span<const ui::Literal>(stack).subspan(first));
            stack.resize(first);
            stack.push_back(std::move(result));
            break;
        }
        case Not: {
            const auto v = pop();
            require(v.codec_id == Bool, "invalid HIR boolean operand");
            stack.push_back({Bool, !v.bits, {}});
            break;
        }
        case And: case Or: {
            const auto b = pop(), a = pop();
            require(a.codec_id == Bool && b.codec_id == Bool, "invalid HIR boolean operands");
            const bool result = op.op == And ? a.bits && b.bits : a.bits || b.bits;
            stack.push_back({Bool, result, {}});
            break;
        }
        case ToString: stack.push_back({GermanString24, 0, format(pop())}); break;
        case Concat: {
            auto b = pop(), a = pop();
            require(a.codec_id == GermanString24 && b.codec_id == GermanString24, "invalid HIR concatenation");
            a.text += b.text;
            stack.push_back(std::move(a));
            break;
        }
        case Equal: {
            const auto b = pop(), a = pop();
            require(a.codec_id == b.codec_id, "invalid HIR equality operands");
            stack.push_back(numeric(a.codec_id) ? arithmetic(op.op, a, b) : ui::Literal{Bool, a == b, {}});
            break;
        }
        case Add: case Subtract: case Multiply: case Divide: case Less: {
            const auto b = pop(), a = pop();
            stack.push_back(arithmetic(op.op, a, b));
            break;
        }
        default: throw std::invalid_argument("unknown HIR expression opcode");
        }
    }
    require(stack.size() == 1, "HIR expression must produce one result");
    return std::move(stack.back());
}

std::vector<uint64_t> SimWindow::State::keys(const Group& g, const ProposedSignal* proposed) {
    if (g.kind == ChildKind::Node || g.kind == ChildKind::View) return {0};
    const auto value = evaluate(g.expression, proposed);
    if (g.kind == ChildKind::When) {
        require(value.codec_id == Bool, "HIR When condition must be Bool");
        if (value.bits) return {1};
        return g.else_template == kNoIndex ? std::vector<uint64_t>{} : std::vector<uint64_t>{0};
    }
    require(value.codec_id == U32, "HIR Each count must be U32");
    const uint32_t count = low(value);
    if (count == 0) return {};
    require(bool(host.item_keys), "HIR Each needs stable host keys");
    auto order = host.item_keys({g.expression.unit->view_id, g.template_id, g.slot, g.path}, count);
    require(order.size() == count, "HIR Each key count mismatch");
    const std::set<uint64_t> unique(order.begin(), order.end());
    require(unique.size() == order.size(), "duplicate HIR Each key");
    return order;
}

std::vector<SimWindow::State::PlannedNode> SimWindow::State::plan_template(
    Unit unit, const ViewTemplate& view, const std::vector<uint64_t>& path, uint32_t depth,
    const ProposedSignal* proposed) {
    std::vector<bool> referenced(view.nodes.size());
    std::set<uint32_t> slots;
    const auto claim = [&](uint32_t slot) {
        require(slots.insert(slot).second, "duplicate HIR structural slot");
    };
    for (const auto& n : view.nodes) {
        claim(n.structural_slot_id);
        for (const auto& child : n.children) {
            if (child.kind != ChildKind::Node) {
                claim(child.structural_slot_id);
                continue;
            }
            require(child.index < referenced.size() && !referenced[child.index], "invalid HIR node graph");
            referenced[child.index] = true;
        }
    }
    std::vector<PlannedNode> roots;
    for (uint32_t i = 0; i < view.nodes.size(); ++i) {
        if (!referenced[i]) roots.push_back(plan_node(unit, view, i, path, depth, proposed));
    }
    // A cycle has no root, but may coexist with other rooted components.
    size_t edges = 0;
    for (const auto& n : view.nodes) {
        edges += std::count_if(n.children.begin(), n.children.end(), [](const ChildBinding& c) {
            return c.kind == ChildKind::Node;
        });
    }
    size_t visited_edges = 0;
    const auto count = [&](const auto& self, const PlannedNode& n) -> void {
        for (const auto& group : n.groups) {
            if (group.group.kind != ChildKind::Node) continue;
            ++visited_edges;
            self(self, group.instances.front().front());
        }
    };
    for (const auto& n : roots) count(count, n);
    require(edges == visited_edges, "cycle in HIR node graph");
    return roots;
}

std::vector<SimWindow::State::PlannedNode> SimWindow::State::plan_instance(
    const Group& g, uint64_t key, const ProposedSignal* proposed) {
    auto unit = g.expression.unit;
    auto path = g.path;
    uint32_t target = g.then_template;
    if (g.kind == ChildKind::When && key == 0) target = g.else_template;
    if (g.kind == ChildKind::Each) path.push_back(key);
    if (g.kind == ChildKind::View) {
        require(bool(host.resolve_child), "unbound HIR child view import");
        const auto& import = unit->child_imports.at(target);
        const auto* child = host.resolve_child(import);
        require(child && child->view_id == import.child_view_id && child->schema == kViewHirSchema &&
                !child->templates.empty(), "invalid HIR child view import");
        unit = std::make_shared<ViewHirUnit>(*child);
        target = unit->templates.front().template_id;
    }
    const auto view = std::find_if(unit->templates.begin(), unit->templates.end(),
                                   [=](const ViewTemplate& t) { return t.template_id == target; });
    require(view != unit->templates.end(), "unknown HIR child template");
    return plan_template(unit, *view, path, g.depth, proposed);
}

SimWindow::State::PlannedNode SimWindow::State::plan_node(
    Unit unit, const ViewTemplate& view, uint32_t index, const std::vector<uint64_t>& path, uint32_t depth,
    const ProposedSignal* proposed) {
    require(depth <= kMaxViewDepth, "HIR exceeds maximum view depth");
    const auto& n = view.nodes.at(index);
    require(n.primitive <= PrimitiveKind::Overlay, "unknown HIR primitive");
    PlannedNode plan;
    plan.spec.primitive = n.primitive;
    plan.spec.structural_slot_id = n.structural_slot_id;
    plan.spec.boundary_flags = n.boundary_flags;
    if (host.accessibility) {
        auto a = host.accessibility({unit->view_id, view.template_id, n.structural_slot_id, path});
        plan.spec.role = a.role;
        plan.spec.name = std::move(a.name);
    }
    if (n.style_idx != kNoIndex) {
        for (const auto& p : unit->style_constants.at(n.style_idx).props) apply_property(plan.spec, p);
    }
    for (const auto& p : n.props) apply_property(plan.spec, p);
    for (const auto& bag : n.platform_bags) {
        if (bag.platform_mask & PLATFORM_SIM) {
            for (const auto& p : bag.props) apply_property(plan.spec, p);
        }
    }
    for (const auto& rx : n.rx_bindings) {
        auto e = expression(unit, rx.expression);
        apply_property(plan.spec, {rx.property_id, rx.dirty_tier, evaluate(e, proposed)});
        if (!e.dependencies.empty()) plan.properties.push_back({rx.property_id, rx.dirty_tier, std::move(e)});
    }
    LayoutPipeline::validate_style(plan.spec.style);
    for (const auto& event : n.event_bindings) {
        const auto& import = unit->callback_imports.at(event.callback_idx);
        require(import.role == CallbackRole::EventVoid && bool(host.dispatch_event), "unbound HIR event import");
        plan.events.emplace_back(event.event_id, import);
    }
    for (const auto& child : n.children) {
        Group group{child.kind, child.index, child.else_template, view.template_id,
                    child.structural_slot_id, depth + 1, expression(unit, child.expression), path, {}, {}};
        PlannedGroup children{std::move(group), {}};
        auto& g = children.group;
        require(g.kind <= ChildKind::View, "unknown HIR child binding kind");
        g.keys = keys(g, proposed);
        for (auto key : g.keys) {
            if (g.kind == ChildKind::Node) {
                children.instances.push_back({});
                children.instances.back().push_back(plan_node(unit, view, child.index, path, depth + 1, proposed));
            } else {
                children.instances.push_back(plan_instance(g, key, proposed));
            }
        }
        plan.groups.push_back(std::move(children));
    }
    return plan;
}

void SimWindow::State::subscribe(NodeId id, std::optional<Property> property, size_t group) {
    auto& node = runtime[id];
    const auto subscription = next_subscription++;
    const auto& s = subscriptions.emplace(subscription, Subscription{id, std::move(property), group}).first->second;
    const auto& e = s.property ? s.property->expression : node.groups[group].expression;
    for (auto dependency : e.dependencies) signal(dependency).subscriptions.insert(subscription);
    node.subscriptions.push_back(subscription);
}

std::vector<NodeId> SimWindow::State::mount_nodes(
    NodeId parent, NodeId before, std::vector<PlannedNode> plans) {
    std::vector<NodeId> roots;
    roots.reserve(plans.size());
    for (auto& plan : plans) {
        const NodeId id = layout.create_node(parent, std::move(plan.spec), before);
        roots.push_back(id);
        auto& state = runtime[id];
        state.hir = true;
        state.events = std::move(plan.events);
        for (auto& property : plan.properties) subscribe(id, std::move(property));
        for (auto& child : plan.groups) {
            auto& group = state.groups.emplace_back(std::move(child.group));
            for (auto& instance : child.instances) {
                group.roots.push_back(mount_nodes(id, kNoNode, std::move(instance)));
            }
            if (!group.expression.dependencies.empty()) subscribe(id, {}, state.groups.size() - 1);
        }
    }
    return roots;
}

void SimWindow::State::forget(NodeId id) {
    for (NodeId child = layout.node(id).first_child; child != kNoNode; child = layout.node(child).next_sibling) {
        forget(child);
    }
    const auto it = runtime.find(id);
    if (it == runtime.end()) return;
    for (auto subscription : it->second.subscriptions) {
        const auto& s = subscriptions.at(subscription);
        const auto& e = s.property ? s.property->expression : it->second.groups[s.group].expression;
        for (auto dependency : e.dependencies) signal(dependency).subscriptions.erase(subscription);
        subscriptions.erase(subscription);
    }
    runtime.erase(it);
}

std::optional<SimWindow::State::GroupSyncPlan> SimWindow::State::plan_sync_group(
    const Group& group, const ProposedSignal* proposed) {
    auto desired = keys(group, proposed);
    if (desired == group.keys) return std::nullopt;

    GroupSyncPlan plan;
    plan.keys = std::move(desired);
    plan.roots.resize(plan.keys.size());
    plan.incoming.resize(plan.keys.size());
    std::unordered_map<uint64_t, size_t> old;
    for (size_t i = 0; i < group.keys.size(); ++i) old.emplace(group.keys[i], i);
    for (size_t i = 0; i < plan.keys.size(); ++i) {
        const auto it = old.find(plan.keys[i]);
        if (it == old.end()) plan.incoming[i] = plan_instance(group, plan.keys[i], proposed);
        else {
            plan.roots[i] = group.roots[it->second];
            old.erase(it);
        }
    }
    for (size_t i = 0; i < group.keys.size(); ++i) {
        const auto& roots = group.roots[i];
        plan.previous_roots.insert(roots.begin(), roots.end());
        if (old.contains(group.keys[i])) plan.obsolete.insert(plan.obsolete.end(), roots.begin(), roots.end());
    }
    return plan;
}

void SimWindow::State::apply_sync_group(NodeId parent, size_t index, GroupSyncPlan plan) {
    auto& state = runtime.at(parent);
    auto& group = state.groups[index];
    // An earlier plan may have changed which roots follow this group.
    NodeId after = kNoNode;
    for (size_t i = index + 1; i < state.groups.size() && after == kNoNode; ++i) {
        for (const auto& instance : state.groups[i].roots) {
            if (!instance.empty()) {
                after = instance.front();
                break;
            }
        }
    }

    // Discard obsolete instances in their previous sibling order.
    for (NodeId id : plan.obsolete) {
        forget(id);
        layout.remove_node(id);
    }
    std::vector<NodeId> ordered;
    const auto append_retained = [&] {
        for (const auto& instance : plan.roots) ordered.insert(ordered.end(), instance.begin(), instance.end());
    };
    for (NodeId id = layout.node(parent).first_child; id != kNoNode; id = layout.node(id).next_sibling) {
        if (id == after) append_retained();
        if (!plan.previous_roots.contains(id)) ordered.push_back(id);
    }
    if (after == kNoNode) append_retained();
    layout.reorder_children(parent, ordered);
    NodeId before = after;
    for (size_t i = plan.keys.size(); i-- > 0;) {
        if (plan.incoming[i]) plan.roots[i] = mount_nodes(parent, before, std::move(*plan.incoming[i]));
        if (!plan.roots[i].empty()) before = plan.roots[i].front();
    }
    group.keys = std::move(plan.keys);
    group.roots = std::move(plan.roots);
}

void SimWindow::State::dispatch(SimWindow& sim, SimEvent event) {
    require(!dispatching, "nested SimWindow event");
    const auto it = runtime.find(event.node_id);
    if (it == runtime.end()) return;
    const auto index = event_index(event.kind);
    const auto handler = it->second.handlers[index];
    std::optional<CallbackImport> import;
    if (host.event_ids[index]) {
        const auto match = std::find_if(it->second.events.begin(), it->second.events.end(), [&](const auto& e) {
            return e.first == *host.event_ids[index];
        });
        if (match != it->second.events.end()) import = match->second;
    }

    dispatching = true;
    struct EndDispatch {
        bool& active;
        ~EndDispatch() { active = false; }
    } finish{dispatching};
    if (import) host.dispatch_event(sim, *import, event);
    if (handler && layout.contains(event.node_id)) (*handler)(sim, event);
}

SimWindow::SimWindow(Viewport viewport, TextMeasure measure)
    : state_(std::make_unique<State>(viewport, measure)) {}
SimWindow::~SimWindow() = default;

void SimWindow::mount_view_hir(const ViewHirUnit& unit, HirHostBindings host) {
    auto& s = *state_;
    require(!s.dispatching && s.layout.root() == kNoNode, "mount_view_hir requires an empty SimWindow");
    require(unit.schema == kViewHirSchema && !unit.templates.empty(), "invalid HIR entry view");
    auto previous_host = std::exchange(s.host, std::move(host));
    std::vector<State::PlannedNode> plans;
    try {
        auto owned = std::make_shared<ViewHirUnit>(unit);
        plans = s.plan_template(owned, owned->templates.front(), {}, 1);
    } catch (...) {
        s.host = std::move(previous_host);
        throw;
    }
    NodeId parent = kNoNode;
    if (plans.size() > 1) {
        NodeSpec wrapper;
        wrapper.role = Role::Group;
        parent = s.layout.create_node(kNoNode, std::move(wrapper));
        s.runtime[parent].hir = true;
    }
    (void)s.mount_nodes(parent, kNoNode, std::move(plans));
    (void)commit();
}

NodeId SimWindow::create_node(NodeId parent, NodeSpec spec, NodeId before) {
    const auto it = state_->runtime.find(parent);
    require(it == state_->runtime.end() || !it->second.hir, "HIR owns its child order");
    return state_->layout.create_node(parent, std::move(spec), before);
}

void SimWindow::refresh_hir_children(NodeId parent, uint32_t slot) {
    auto& s = *state_;
    const auto& groups = s.runtime.at(parent).groups;
    for (size_t i = 0; i < groups.size(); ++i) {
        if (groups[i].kind == ChildKind::Each && groups[i].slot == slot) {
            if (auto plan = s.plan_sync_group(groups[i])) s.apply_sync_group(parent, i, std::move(*plan));
            return;
        }
    }
    throw std::invalid_argument("unknown HIR Each slot");
}

void SimWindow::remove_node(NodeId id) {
    const auto parent = layout().node(id).parent;
    const auto it = state_->runtime.find(parent);
    require(it == state_->runtime.end() || !it->second.hir, "HIR owns its child order");
    state_->forget(id);
    state_->layout.remove_node(id);
}

void SimWindow::reorder_children(NodeId parent, std::span<const NodeId> order) {
    const auto it = state_->runtime.find(parent);
    require(it == state_->runtime.end() || !it->second.hir, "HIR owns its child order");
    state_->layout.reorder_children(parent, order);
}

void SimWindow::set_style(NodeId id, Style style) { state_->layout.set_style(id, style); }

void SimWindow::set_text(NodeId id, std::string_view text) {
    state_->layout.set_text(id, text);
}

void SimWindow::set_property(NodeId id, PropertyId property, const Literal& value) {
    const auto* schema = property_schema(property);
    require(schema && schema->codec_id == value.codec_id, "invalid SimWindow property codec");
    if (property == PropertyId::Text) {
        set_text(id, value.text);
    } else {
        auto style = layout().node(id).style;
        apply_style(style, property, value);
        set_style(id, style);
    }
}

void SimWindow::resize(Viewport viewport) { state_->layout.resize(viewport); }

SignalId SimWindow::create_signal(Literal value) {
    require(value.codec_id >= Bool && value.codec_id <= EnumTag32 && value.codec_id != SignalHandle8,
            "invalid SimWindow signal codec");
    require(state_->signals.size() < UINT32_MAX, "SimWindow signal IDs exhausted");
    state_->signals.push_back({std::move(value), {}});
    return static_cast<SignalId>(state_->signals.size());
}

void SimWindow::bind_signal(NodeId id, PropertyId property, SignalId signal) {
    const auto& value = state_->signal(signal).value;
    set_property(id, property, value);
    const auto tier = property_schema(property)->dirty_tier;
    state_->subscribe(id, State::Property{property, tier, {{}, {}, {signal}}});
}

void SimWindow::set_signal(SignalId id, Literal value) {
    auto& s = *state_;
    const auto& signal = s.signal(id);
    require(signal.value.codec_id == value.codec_id, "SimWindow signal codec changed");
    if (signal.value == value) return;
    const std::vector<State::SubscriptionId> pending(signal.subscriptions.begin(), signal.subscriptions.end());
    std::vector<State::SignalUpdate> updates;
    updates.reserve(pending.size());
    std::unordered_map<NodeId, Style> styles;
    // Existing expressions and incoming subtrees see the same proposed value.
    const State::ProposedSignal proposed{id, value};
    for (auto subscription : pending) {
        const auto& binding = s.subscriptions.at(subscription);
        if (binding.property) {
            const auto& p = *binding.property;
            auto result = p.expression.unit ? s.evaluate(p.expression, &proposed) : value;
            check_property(p.id, p.tier, result);
            if (p.id == PropertyId::Text) {
                updates.push_back({subscription, std::move(result.text)});
            } else {
                auto& style = styles.try_emplace(binding.node, s.layout.node(binding.node).style).first->second;
                apply_style(style, p.id, result);
                LayoutPipeline::validate_style(style);
                updates.push_back({subscription, style});
            }
        } else {
            const auto& group = s.runtime.at(binding.node).groups[binding.group];
            if (auto plan = s.plan_sync_group(group, &proposed))
                updates.push_back({subscription, std::move(*plan)});
        }
    }

    s.signal(id).value = std::move(value);
    for (auto& update : updates) {
        // An earlier structural update may have removed this subscription.
        const auto it = s.subscriptions.find(update.subscription);
        if (it == s.subscriptions.end()) continue;
        const auto& binding = it->second;
        if (const auto* text = std::get_if<std::string>(&update.value)) {
            set_text(binding.node, *text);
        } else if (const auto* style = std::get_if<Style>(&update.value)) {
            set_style(binding.node, *style);
        } else {
            s.apply_sync_group(binding.node, binding.group, std::move(std::get<State::GroupSyncPlan>(update.value)));
        }
    }
}

void SimWindow::on(NodeId id, EventKind event, EventHandler handler) {
    (void)layout().node(id);
    auto& slot = state_->runtime[id].handlers[event_index(event)];
    slot = handler ? std::make_shared<EventHandler>(std::move(handler)) : nullptr;
}

bool SimWindow::click_by_role(Role role, std::string_view name) {
    require(!state_->dispatching, "nested SimWindow event");
    NodeId match = kNoNode;
    const auto search = [&](const auto& self, NodeId id) -> bool {
        const auto& n = layout().node(id);
        if (n.role == role && n.name == name) {
            if (match != kNoNode) return false;
            match = id;
        }
        for (NodeId child = n.first_child; child != kNoNode; child = layout().node(child).next_sibling) {
            if (!self(self, child)) return false;
        }
        return true;
    };
    const auto root = layout().root();
    if (root == kNoNode || !search(search, root) || match == kNoNode) return false;
    state_->dispatch(*this, {EventKind::Click, match, {}});
    (void)commit();
    return true;
}

void SimWindow::input_text(NodeId id, std::string_view text) {
    require(!state_->dispatching, "nested SimWindow event");
    require(layout().node(id).primitive == PrimitiveKind::Input, "SimWindow input requires an Input node");
    const std::string value(text);
    set_text(id, value);
    state_->dispatch(*this, {EventKind::Input, id, value});
    (void)commit();
}

void SimWindow::scroll_node(NodeId id, float dx, float dy) {
    require(!state_->dispatching, "nested SimWindow event");
    const auto& node = layout().node(id);
    require(node.primitive == PrimitiveKind::Scroll || node.primitive == PrimitiveKind::VirtualList,
            "SimWindow scroll requires a scrolling node");
    auto style = node.style;
    style.composite.scroll_x += dx;
    style.composite.scroll_y += dy;
    set_style(id, style);
    state_->dispatch(*this, {EventKind::Scroll, id, {}, dx, dy});
    (void)commit();
}

MountBatch SimWindow::commit() {
    require(!state_->dispatching, "SimWindow commits after the event returns");
    return state_->layout.commit();
}

MountBatch SimWindow::last_batch() const { return layout().last_batch(); }

void SimWindow::clear_trace() noexcept {
    state_->layout.clear_trace();
}

size_t SimWindow::last_commit_mount_ops() const noexcept { return layout().trace().mount_ops; }
size_t SimWindow::last_commit_relayout_nodes() const noexcept { return layout().trace().relayout_nodes; }
size_t SimWindow::last_commit_repaint_layers() const noexcept { return layout().trace().repaint_layers; }
size_t SimWindow::last_commit_composite_ops() const noexcept { return layout().trace().composite_ops; }
size_t SimWindow::frame_heap_allocs() const noexcept { return layout().trace().heap_allocs; }
bool SimWindow::has_layout_overflow() const noexcept { return layout().has_layout_overflow(); }
bool SimWindow::has_overlapping_hitboxes() const noexcept { return layout().has_overlapping_hitboxes(); }
const LayoutPipeline& SimWindow::layout() const noexcept { return state_->layout; }

std::string SimWindow::accessibility_tree_json() const {
    if (layout().root() == kNoNode) return "null";
    std::ostringstream out;
    out.imbue(std::locale::classic());
    accessibility_json(out, layout(), layout().root());
    return out.str();
}

void write_trace(std::ostream& out, const SimWindow& sim) {
    constexpr std::string_view op_names[] = {
        "CreateNode", "RemoveNode", "MoveNode", "SetComposite", "SetPaint", "SetBounds",
        "SetText", "SetRepaintLayer",
    };
    const auto batch = sim.last_batch();
    out << "{\"mount_ops\":" << sim.last_commit_mount_ops()
        << ",\"relayout_nodes\":" << sim.last_commit_relayout_nodes()
        << ",\"repaint_layers\":" << sim.last_commit_repaint_layers()
        << ",\"composite_ops\":" << sim.last_commit_composite_ops()
        << ",\"heap_allocs\":" << sim.frame_heap_allocs()
        << ",\"has_layout_overflow\":" << (sim.has_layout_overflow() ? "true" : "false")
        << ",\"has_overlapping_hitboxes\":" << (sim.has_overlapping_hitboxes() ? "true" : "false")
        << ",\"ops\":[";
    for (uint32_t i = 0; i < batch.size(); ++i) {
        const auto op = batch.op(i);
        if (i != 0) out << ',';
        out << "{\"op\":";
        json_string(out, op_names[op.opcode]);
        out << ",\"node_id\":" << op.node_id;
        if (op.opcode == KEEL_MOUNT_CREATE_NODE) {
            out << ",\"parent\":" << op.payload.create.placement.parent
                << ",\"before\":" << op.payload.create.placement.before
                << ",\"slot\":" << op.payload.create.structural_slot_id;
        } else if (op.opcode == KEEL_MOUNT_MOVE_NODE) {
            out << ",\"parent\":" << op.payload.move.parent << ",\"before\":" << op.payload.move.before;
        } else if (op.opcode == KEEL_MOUNT_SET_TEXT) {
            out << ",\"text\":";
            json_string(out, batch.string(op.payload.text.text));
        }
        out << '}';
    }
    out << "],\"accessibility\":" << sim.accessibility_tree_json() << "}\n";
}

} // namespace keel::ui
