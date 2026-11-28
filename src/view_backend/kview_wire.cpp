#include "keel/view_backend/kview_wire.hpp"

#include "keel/common/sha256.hpp"
#include "utf8.hpp"

#include <algorithm>
#include <map>
#include <tuple>
#include <utility>

namespace keel::view_backend {
namespace {

constexpr std::array kTags{
    SectionTag::STRP, SectionTag::STYL, SectionTag::FIMP, SectionTag::CIMP,
    SectionTag::CHLD, SectionTag::PROG, SectionTag::HTML, SectionTag::SMAP, SectionTag::AGNT,
};
constexpr size_t kRequiredSectionCount = 6;
constexpr uint32_t kAgentBindingMask = (1u << 30) - 1;
constexpr uint32_t kAgentTableHeaderSize = 36;
using Bytes = std::vector<uint8_t>;

uint32_t wire_size(uint64_t size) {
    if (size >= kNoIndex) throw std::runtime_error("KVW1 wire size limit exceeded");
    return static_cast<uint32_t>(size);
}

template<class T>
void write(Bytes& bytes, T value) {
    static_assert(std::is_unsigned_v<T>);
    for (size_t i = 0; i < sizeof(T); ++i)
        bytes.push_back(static_cast<uint8_t>(value >> (8 * i)));
}

void patch_u32(Bytes& bytes, size_t offset, uint32_t value) {
    for (size_t i = 0; i < sizeof(value); ++i)
        bytes[offset + i] = static_cast<uint8_t>(value >> (8 * i));
}

uint32_t pad_section(Bytes& bytes) {
    while (bytes.size() % kKviewSectionAlignment != 0) bytes.push_back(0);
    return wire_size(bytes.size());
}

void write_field(Bytes& out, const FieldImport& field) {
    write(out, field.owner_type_id);
    write(out, field.field_id);
    write(out, static_cast<uint16_t>(field.codec_id));
    write(out, field.align);
    write(out, field.offset);
    write(out, field.width);
}

struct SectionData {
    Bytes bytes;
    uint32_t count = 0;
};

class StringPool {
public:
    uint32_t intern(std::string_view value) {
        if (const auto it = indexes_.find(value); it != indexes_.end()) return it->second;
        if (!detail::valid_utf8(value)) throw std::runtime_error("invalid KVW1 string UTF-8");
        const auto index = wire_size(indexes_.size());
        indexes_.emplace(value, index);
        write(data_.bytes, wire_size(value.size()));
        data_.bytes.insert(data_.bytes.end(), value.begin(), value.end());
        ++data_.count;
        return index;
    }

    SectionData release() { return std::move(data_); }

private:
    // The inputs to intern() come from the immutable HIR and encode options.
    std::map<std::string_view, uint32_t, std::less<>> indexes_;
    SectionData data_;
};

void write_literal(Bytes& out, StringPool& strings, const Literal& literal) {
    write(out, static_cast<uint16_t>(literal.codec_id));
    write(out, uint16_t{0});
    auto bits = literal.bits;
    if (literal.codec_id == CodecId::GermanString24) {
        if (bits != 0) throw std::runtime_error("string literal has scalar bits");
        bits = strings.intern(literal.text);
    } else if (!literal.text.empty()) {
        throw std::runtime_error("scalar literal has string text");
    }
    write(out, bits);
}

void write_property(Bytes& out, StringPool& strings, const PropertyWrite& property) {
    write(out, static_cast<uint16_t>(property.property_id));
    write(out, static_cast<uint8_t>(property.dirty_tier));
    write(out, uint8_t{0});
    write_literal(out, strings, property.value);
}

SectionData encode_styles(StringPool& strings, const std::vector<StyleConstant>& styles) {
    SectionData data;
    data.count = wire_size(styles.size());
    for (const auto& style : styles) {
        std::vector<const PropertyWrite*> props;
        props.reserve(style.props.size());
        for (const auto& prop : style.props) props.push_back(&prop);
        std::ranges::sort(props, {}, [](const PropertyWrite* prop) { return prop->property_id; });
        write(data.bytes, wire_size(props.size()));
        std::optional<PropertyId> previous;
        for (const auto* prop : props) {
            if (previous == prop->property_id) throw std::runtime_error("duplicate style property");
            previous = prop->property_id;
            write_property(data.bytes, strings, *prop);
        }
    }
    return data;
}

class ProgramEncoder {
public:
    ProgramEncoder(StringPool& strings, SectionData* source_map)
        : strings_(strings), source_map_(source_map) {}

    SectionData encode(const std::vector<ViewTemplate>& templates) {
        if (templates.empty()) throw std::runtime_error("missing root view template");
        data_.count = wire_size(templates.size());
        data_.bytes.resize(wire_size(uint64_t{data_.count} * kKviewProgramEntrySize));
        for (size_t index = 0; index < templates.size(); ++index) {
            const auto offset = wire_size(data_.bytes.size());
            const auto entry = index * kKviewProgramEntrySize;
            patch_u32(data_.bytes, entry, templates[index].template_id);
            patch_u32(data_.bytes, entry + 4, offset);
            encode_template(templates[index]);
            patch_u32(data_.bytes, entry + 8, wire_size(data_.bytes.size() - offset));
        }
        return std::move(data_);
    }

    bool uses_expressions() const noexcept { return uses_expressions_; }

private:
    StringPool& strings_;
    SectionData* source_map_;
    SectionData data_;
    bool uses_expressions_ = false;

    void op(Opcode opcode) { write(data_.bytes, static_cast<uint8_t>(opcode)); }

    void expression(const std::vector<ExprInstruction>& code) {
        if (code.empty()) throw std::runtime_error("missing view expression");
        uses_expressions_ = true;
        constexpr std::array opcodes{
            Opcode::PushLiteral, Opcode::ReadField, Opcode::ReadSignal, Opcode::DispatchThunk,
            Opcode::Add, Opcode::Subtract, Opcode::Multiply, Opcode::Divide, Opcode::Equal,
            Opcode::Less, Opcode::Not, Opcode::And, Opcode::Or, Opcode::ToString, Opcode::Concat,
        };
        for (const auto& instruction : code) {
            const auto index = static_cast<size_t>(instruction.op);
            if (index >= opcodes.size()) throw std::runtime_error("unknown ViewHIR expression opcode");
            op(opcodes[index]);
            switch (instruction.op) {
                case ExprOp::Literal:
                    write_literal(data_.bytes, strings_, instruction.value);
                    break;
                case ExprOp::ReadField: case ExprOp::ReadSignal: case ExprOp::DispatchThunk:
                    write(data_.bytes, instruction.import_idx);
                    break;
                default:
                    break;
            }
        }
    }

    void source_mark(const SourceSpan& span) {
        if (!source_map_ || span.file.empty()) return;
        write(source_map_->bytes, wire_size(data_.bytes.size()));
        write(source_map_->bytes, strings_.intern(span.file));
        write(source_map_->bytes, span.line);
        write(source_map_->bytes, span.col);
        ++source_map_->count;
    }

    void open_node(const ViewNode& node) {
        source_mark(node.source_span);
        op(Opcode::OpenNode);
        write(data_.bytes, static_cast<uint8_t>(node.primitive));
        write(data_.bytes, static_cast<uint8_t>(node.dirty_tier));
        write(data_.bytes, node.boundary_flags);
        write(data_.bytes, node.structural_slot_id);
        write(data_.bytes, node.style_idx);
        for (const auto& property : node.props) {
            op(Opcode::SetLiteralProperty);
            write_property(data_.bytes, strings_, property);
        }
        for (const auto& bag : node.platform_bags) {
            for (const auto& property : bag.props) {
                op(Opcode::SetPlatformProperty);
                write(data_.bytes, bag.platform_mask);
                write_property(data_.bytes, strings_, property);
            }
        }
        for (const auto& reactive : node.rx_bindings) {
            expression(reactive.expression);
            op(Opcode::WriteProperty);
            write(data_.bytes, static_cast<uint16_t>(reactive.property_id));
            write(data_.bytes, static_cast<uint8_t>(reactive.dirty_tier));
            const auto* schema = property_schema(reactive.property_id);
            if (!schema) throw std::runtime_error("unknown reactive property");
            write(data_.bytes, static_cast<uint16_t>(schema->codec_id));
        }
        for (const auto& event : node.event_bindings) {
            op(Opcode::BindEvent);
            write(data_.bytes, event.event_id);
            write(data_.bytes, event.callback_idx);
        }
    }

    void invoke(const ChildBinding& child) {
        switch (child.kind) {
            case ChildKind::When:
                expression(child.expression);
                op(Opcode::When);
                break;
            case ChildKind::Each:
                expression(child.expression);
                op(Opcode::Each);
                break;
            case ChildKind::View:
                op(Opcode::InvokeChild);
                break;
            default:
                throw std::runtime_error("unknown ViewHIR child kind");
        }
        write(data_.bytes, static_cast<uint8_t>(DirtyTier::DIRTY_TREE));
        write(data_.bytes, child.structural_slot_id);
        write(data_.bytes, child.index);
        if (child.kind == ChildKind::When) write(data_.bytes, child.else_template);
    }

    void encode_template(const ViewTemplate& view) {
        std::vector<bool> has_parent(view.nodes.size());
        for (const auto& node : view.nodes) {
            for (const auto& child : node.children) {
                if (child.kind != ChildKind::Node) continue;
                if (child.index >= view.nodes.size() || has_parent[child.index])
                    throw std::runtime_error("invalid ViewHIR node reference");
                has_parent[child.index] = true;
            }
        }

        struct Frame { size_t node; size_t next_child; };
        std::vector<Frame> stack;
        size_t opened = 0;
        auto enter = [&](size_t node) {
            open_node(view.nodes[node]);
            stack.push_back({node, 0});
            ++opened;
        };

        for (size_t root = 0; root < view.nodes.size(); ++root) {
            if (has_parent[root]) continue;
            enter(root);
            while (!stack.empty()) {
                auto& frame = stack.back();
                const auto& children = view.nodes[frame.node].children;
                if (frame.next_child == children.size()) {
                    op(Opcode::CloseNode);
                    stack.pop_back();
                    continue;
                }
                const auto& child = children[frame.next_child++];
                if (child.kind == ChildKind::Node) enter(child.index);
                else invoke(child);
            }
        }
        if (opened != view.nodes.size()) throw std::runtime_error("cycle in ViewHIR nodes");
    }
};

SectionData encode_html(StringPool& strings, const KviewHtml& html) {
    SectionData data;
    const auto fragment_count = wire_size(html.fragments.size());
    const auto css_count = wire_size(html.atomic_css.size());
    data.count = wire_size(uint64_t{fragment_count} + css_count);
    write(data.bytes, fragment_count);
    write(data.bytes, css_count);
    for (const auto& fragment : html.fragments) write(data.bytes, strings.intern(fragment));
    for (const auto& rule : html.atomic_css) write(data.bytes, strings.intern(rule));
    return data;
}

uint16_t agent_count(size_t count) {
    if (count > UINT16_MAX) throw std::runtime_error("KVW1 AGNT table count exceeds u16");
    return static_cast<uint16_t>(count);
}

uint32_t encode_agent_binding(StringPool& strings, const AgentBinding& binding) {
    uint32_t index;
    switch (binding.kind) {
        case AgentBindingKind::StaticString:
            if (binding.field_idx != kNoIndex) throw std::runtime_error("AGNT static binding has a field");
            index = strings.intern(binding.text);
            break;
        case AgentBindingKind::Field: case AgentBindingKind::Signal:
            if (!binding.text.empty()) throw std::runtime_error("AGNT dynamic binding has static text");
            index = binding.field_idx;
            break;
        default: throw std::runtime_error("invalid AGNT binding kind");
    }
    if (index > kAgentBindingMask) throw std::runtime_error("KVW1 AGNT binding index exceeds 30 bits");
    return (static_cast<uint32_t>(binding.kind) << 30) | index;
}

SectionData encode_agents(StringPool& strings, const std::vector<AgentNodeDescriptor>& nodes,
                          bool include_source_map) {
    SectionData data;
    data.count = wire_size(nodes.size());
    Bytes records;
    const auto table_size = wire_size(uint64_t{data.count} * kKviewAgentRecordSize);
    records.reserve(table_size);
    auto& body = data.bytes;
    body.resize(table_size);
    const auto binding = [&](const std::optional<AgentBinding>& value) {
        return value ? encode_agent_binding(strings, *value) : kNoIndex;
    };
    const auto string_list = [&](const std::vector<std::string>& list) {
        write(body, wire_size(list.size()));
        for (const auto& item : list) write(body, strings.intern(item));
    };
    for (const auto& node : nodes) {
        write(records, node.template_id);
        write(records, node.structural_slot_id);
        write(records, strings.intern(node.component_kind));
        write(records, encode_agent_binding(strings, node.label_expr));
        write(records, wire_size(body.size()));
        write(records, node.row_text_slot);
        write(records, static_cast<uint8_t>(node.policy_kind));
        write(records, node.agent_flags);
        write(records, agent_count(node.actions.size()));

        string_list(node.section_chain);
        write(body, binding(node.confirm_expr));
        write(body, binding(node.shown_predicate));
        write(body, static_cast<uint8_t>(node.value_domain.kind));
        write(body, uint8_t{0});
        write(body, agent_count(node.capabilities.size()));
        write(body, agent_count(node.policies.size()));
        write(body, uint16_t{0});
        const auto* span = include_source_map && node.source_span ? &*node.source_span : nullptr;
        write(body, span ? strings.intern(span->file) : kNoIndex);
        write(body, span ? span->line : 0u);
        write(body, span ? span->col : 0u);
        write(body, span ? span->end_line : 0u);
        write(body, span ? span->end_col : 0u);

        const auto& domain = node.value_domain;
        if (domain.numeric_range.has_value() != (domain.kind == AgentValueDomainKind::NumericRange) ||
            (!domain.closed_items.empty() && domain.kind != AgentValueDomainKind::ClosedItems))
            throw std::runtime_error("KVW1 AGNT domain and payload disagree");
        if (domain.numeric_range) {
            write(body, domain.numeric_range->min_bits);
            write(body, domain.numeric_range->max_bits);
            write(body, domain.numeric_range->step_bits);
        }
        if (domain.kind == AgentValueDomainKind::ClosedItems) string_list(domain.closed_items);
        for (const auto& policy : node.policies) {
            write(body, static_cast<uint8_t>(policy.kind));
            write(body, uint8_t{0});
            write(body, uint16_t{0});
            write(body, binding(policy.confirm_expr));
        }
        for (const auto& capability : node.capabilities) {
            write(body, strings.intern(capability.name));
            write(body, capability.flags);
            write(body, capability.policy_idx);
        }
        write(records, wire_size(body.size()));
        for (const auto& action : node.actions) {
            write(body, strings.intern(action.name));
            write(body, action.callback_idx);
            write(body, action.capability_idx);
            write(body, action.policy_idx);
            write(body, agent_count(action.parameters.size()));
            write(body, uint16_t{0});
            for (const auto parameter : action.parameters) write(body, static_cast<uint16_t>(parameter));
        }
    }
    std::ranges::copy(records, body.begin());
    return data;
}

} // namespace

uint64_t compute_state_layout_fingerprint(uint32_t abi, std::span<const FieldImport> fields) {
    auto layout = std::vector(fields.begin(), fields.end());
    std::ranges::sort(layout, [](const FieldImport& a, const FieldImport& b) {
        return std::tie(a.owner_type_id, a.field_id, a.codec_id, a.align, a.offset, a.width) <
               std::tie(b.owner_type_id, b.field_id, b.codec_id, b.align, b.offset, b.width);
    });
    constexpr std::string_view domain = "keel.state_layout.v1";
    Bytes material(domain.begin(), domain.end());
    write(material, abi);
    write(material, wire_size(layout.size()));
    for (const auto& field : layout) write_field(material, field);

    const auto hash = common::sha256_bytes(
        {reinterpret_cast<const char*>(material.data()), material.size()});
    return KviewCursor(hash).read<uint64_t>();
}

std::vector<uint8_t> encode_kview_module(const ViewHirUnit& unit, const KviewEncodeOptions& options) {
    if (unit.schema != kViewHirSchema) throw std::runtime_error("unsupported ViewHIR schema");
    if (!valid_target_abi_id(unit.target_abi_id)) throw std::runtime_error("invalid KVW1 target ABI");
    auto features = options.required_features;
    if ((features & ~kSupportedKviewFeatures) != 0)
        throw std::runtime_error("unsupported KVW1 required features");
    if (!options.html && (features & FEAT_SSR_SECTION))
        throw std::runtime_error("missing KVW1 HTML section");
    const bool has_agents = !unit.agent_descriptors.empty();
    if ((features & FEAT_AGENT_SCHEMA) && !options.require_agent_schema)
        throw std::runtime_error("use require_agent_schema to require KVW1 AGNT");
    if (options.require_agent_schema) {
        if (!has_agents) throw std::runtime_error("missing KVW1 AGNT section");
        features |= FEAT_AGENT_SCHEMA;
    }
    // Keep the original encoding for modules that use only v1.0 constructs.
    const bool uses_new_roles = std::ranges::any_of(unit.callback_imports, [](const auto& callback) {
        return callback.role >= CallbackRole::PureChangeValidator;
    });

    StringPool strings;
    std::array<SectionData, kTags.size()> sections;
    sections[1] = encode_styles(strings, unit.style_constants);

    auto& fields = sections[2];
    fields.count = wire_size(unit.field_imports.size());
    for (const auto& field : unit.field_imports) write_field(fields.bytes, field);

    auto& callbacks = sections[3];
    callbacks.count = wire_size(unit.callback_imports.size());
    for (const auto& callback : unit.callback_imports) {
        write(callbacks.bytes, callback.callback_id);
        write(callbacks.bytes, callback.signature_id);
        write(callbacks.bytes, static_cast<uint8_t>(callback.role));
        write(callbacks.bytes, static_cast<uint8_t>(callback.package_callable));
        write(callbacks.bytes, uint16_t{0});
        write(callbacks.bytes, strings.intern(callback.name));
    }

    auto& children = sections[4];
    children.count = wire_size(unit.child_imports.size());
    for (const auto& child : unit.child_imports) {
        write(children.bytes, child.child_view_id);
        write(children.bytes, child.bmeta_contract_hash);
        write(children.bytes, strings.intern(child.name));
        write(children.bytes, uint32_t{0});
    }

    ProgramEncoder programs(strings, options.include_source_map ? &sections[7] : nullptr);
    sections[5] = programs.encode(unit.templates);
    if (programs.uses_expressions()) features |= FEAT_EXPR_BYTECODE;
    if (options.html) {
        features |= FEAT_SSR_SECTION;
        sections[6] = encode_html(strings, *options.html);
    }
    if (has_agents) sections[8] = encode_agents(strings, unit.agent_descriptors, options.include_source_map);
    sections[0] = strings.release();

    const auto count = static_cast<uint16_t>(
        kRequiredSectionCount + options.html.has_value() + options.include_source_map + has_agents);
    Bytes out;
    write(out, kKviewMagic);
    write(out, kKviewMajor);
    write(out, (has_agents || uses_new_roles) ? kKviewMinor : kKviewMinMinor);
    write(out, features);
    write(out, unit.target_abi_id);
    write(out, uint32_t{0}); // Patched total_byte_len.
    write(out, unit.state_layout_fingerprint);
    write(out, count);
    write(out, uint16_t{0});
    out.resize(kKviewHeaderSize + count * kKviewDirectoryEntrySize);
    size_t directory_offset = kKviewHeaderSize;
    for (size_t i = 0; i < sections.size(); ++i) {
        if ((kTags[i] == SectionTag::HTML && !options.html) ||
            (kTags[i] == SectionTag::SMAP && !options.include_source_map) ||
            (kTags[i] == SectionTag::AGNT && !has_agents)) continue;
        const auto& section = sections[i];
        const auto offset = pad_section(out);
        patch_u32(out, directory_offset, static_cast<uint32_t>(kTags[i]));
        patch_u32(out, directory_offset + 4, offset);
        patch_u32(out, directory_offset + 8, wire_size(section.bytes.size()));
        patch_u32(out, directory_offset + 12, section.count);
        directory_offset += kKviewDirectoryEntrySize;
        out.insert(out.end(), section.bytes.begin(), section.bytes.end());
    }
    patch_u32(out, 16, wire_size(out.size()));
    return out;
}

std::span<const uint8_t> KviewCursor::take(size_t length) {
    if (length > remaining_.size()) throw std::runtime_error("truncated KVW1 record");
    const auto result = remaining_.first(length);
    remaining_ = remaining_.subspan(length);
    return result;
}

std::string_view KviewCursor::read_string() {
    const auto bytes = take(read<uint32_t>());
    return {reinterpret_cast<const char*>(bytes.data()), bytes.size()};
}

KviewModuleView KviewModuleView::read(std::span<const uint8_t> bytes) {
    KviewCursor cursor(bytes);
    KviewModuleView module;
    auto& header = module.header_;
    header = {cursor.read<uint32_t>(), cursor.read<uint16_t>(), cursor.read<uint16_t>(),
              cursor.read<uint32_t>(), cursor.read<uint32_t>(), cursor.read<uint32_t>(),
              cursor.read<uint64_t>(), cursor.read<uint16_t>(), cursor.read<uint16_t>()};
    if (header.magic != kKviewMagic || header.wire_major != kKviewMajor ||
        header.wire_minor > kKviewMinor || header.reserved != 0)
        throw std::runtime_error("invalid KVW1 magic, version or reserved bits");
    if ((header.required_features & ~kSupportedKviewFeatures) != 0)
        throw std::runtime_error("unsupported KVW1 required features");
    if (!valid_target_abi_id(header.target_abi_id))
        throw std::runtime_error("invalid KVW1 target ABI");
    if (header.total_byte_len != bytes.size()) throw std::runtime_error("invalid KVW1 total length");
    if (header.section_count < kRequiredSectionCount)
        throw std::runtime_error("invalid KVW1 section count");
    const auto directory_end = kKviewHeaderSize + header.section_count * kKviewDirectoryEntrySize;
    if (directory_end > bytes.size()) throw std::runtime_error("truncated KVW1 directory");

    std::vector<KviewSection> directory;
    directory.reserve(header.section_count);
    for (size_t i = 0; i < header.section_count; ++i) {
        const auto tag = static_cast<SectionTag>(cursor.read<uint32_t>());
        const auto offset = cursor.read<uint32_t>();
        const auto length = cursor.read<uint32_t>();
        const auto count = cursor.read<uint32_t>();
        if (offset % kKviewSectionAlignment != 0 || offset < directory_end ||
            offset > bytes.size() || length > bytes.size() - offset)
            throw std::runtime_error("misaligned or out-of-bounds KVW1 section");
        directory.push_back({tag, offset, length, count, bytes.subspan(offset, length)});
    }
    std::ranges::sort(directory, {}, &KviewSection::tag);
    if (std::ranges::adjacent_find(directory, {}, &KviewSection::tag) != directory.end())
        throw std::runtime_error("duplicate KVW1 section");
    std::ranges::sort(directory, {}, &KviewSection::offset);
    uint32_t previous_end = directory_end;
    for (const auto& section : directory) {
        if (section.length != 0) {
            if (section.offset < previous_end) throw std::runtime_error("overlapping KVW1 sections");
            previous_end = section.offset + section.length;
        }
        const auto it = std::ranges::find(kTags, section.tag);
        if (it != kTags.end()) module.sections_[static_cast<size_t>(it - kTags.begin())] = section;
    }
    for (size_t i = 0; i < kRequiredSectionCount; ++i) {
        if (module.sections_[i].offset == 0) throw std::runtime_error("missing KVW1 section");
    }
    if (module.section(SectionTag::HTML).has_value() != bool(header.required_features & FEAT_SSR_SECTION))
        throw std::runtime_error("KVW1 HTML feature and section disagree");
    const bool has_agents = module.section(SectionTag::AGNT).has_value();
    if ((header.required_features & FEAT_AGENT_SCHEMA) && !has_agents)
        throw std::runtime_error("required KVW1 AGNT section is missing");
    if (has_agents && header.wire_minor == kKviewMinMinor)
        throw std::runtime_error("KVW1 AGNT requires wire version 1.1");
    return module;
}

std::optional<KviewSection> KviewModuleView::section(SectionTag tag) const noexcept {
    const auto it = std::ranges::find(kTags, tag);
    if (it == kTags.end()) return std::nullopt;
    const auto& value = sections_[static_cast<size_t>(it - kTags.begin())];
    if (value.offset == 0) return std::nullopt;
    return value;
}

KviewProgram read_kview_program(const KviewSection& section, uint32_t index) {
    if (section.tag != SectionTag::PROG || index >= section.count ||
        section.count > section.bytes.size() / kKviewProgramEntrySize)
        throw std::runtime_error("invalid KVW1 program table");
    const auto table_size = section.count * kKviewProgramEntrySize;
    KviewCursor entry(section.bytes.subspan(index * kKviewProgramEntrySize, kKviewProgramEntrySize));
    const auto id = entry.read<uint32_t>();
    const auto offset = entry.read<uint32_t>();
    const auto length = entry.read<uint32_t>();
    if (offset < table_size || offset > section.bytes.size() || length > section.bytes.size() - offset)
        throw std::runtime_error("out-of-bounds KVW1 program");
    return {id, offset, section.bytes.subspan(offset, length)};
}

FieldImport read_kview_field(KviewCursor& cursor) {
    return {cursor.read<uint64_t>(), cursor.read<uint32_t>(),
            static_cast<CodecId>(cursor.read<uint16_t>()), cursor.read<uint16_t>(),
            cursor.read<uint32_t>(), cursor.read<uint32_t>()};
}

KviewCallbackRecord read_kview_callback(KviewCursor& cursor) {
    const auto id = cursor.read<uint64_t>();
    const auto signature = cursor.read<uint64_t>();
    const auto role = static_cast<CallbackRole>(cursor.read<uint8_t>());
    const auto callable = cursor.read<uint8_t>();
    if (callable > 1 || cursor.read<uint16_t>() != 0)
        throw std::runtime_error("invalid KVW1 callback flags or reserved bits");
    return {id, signature, role, callable != 0, cursor.read<uint32_t>()};
}

KviewChildRecord read_kview_child(KviewCursor& cursor) {
    const KviewChildRecord child{cursor.read<uint64_t>(), cursor.read<uint64_t>(), cursor.read<uint32_t>()};
    if (cursor.read<uint32_t>() != 0) throw std::runtime_error("nonzero KVW1 child reserved bits");
    return child;
}

KviewAgentRecord read_kview_agent_record(KviewCursor& cursor) {
    return {cursor.read<uint32_t>(), cursor.read<uint32_t>(), cursor.read<uint32_t>(),
            cursor.read<uint32_t>(), cursor.read<uint32_t>(), cursor.read<uint32_t>(),
            cursor.read<uint16_t>(), cursor.read<uint16_t>(), cursor.read<uint32_t>()};
}

KviewAgentBinding read_kview_agent_binding(uint32_t ref) {
    const auto kind = static_cast<AgentBindingKind>(ref >> 30);
    if (kind > AgentBindingKind::Signal) throw std::runtime_error("invalid KVW1 AGNT binding kind");
    return {kind, ref & kAgentBindingMask};
}

namespace {

size_t agent_records_length(const KviewSection& section) {
    constexpr auto min_node_size = kKviewAgentRecordSize + sizeof(uint32_t) + kAgentTableHeaderSize;
    if (section.tag != SectionTag::AGNT || !section.count ||
        section.count > section.bytes.size() / min_node_size)
        throw std::runtime_error("invalid KVW1 AGNT record count or length");
    return size_t{section.count} * kKviewAgentRecordSize;
}

void check_agent_count(const KviewCursor& cursor, uint32_t count, size_t width) {
    if (count > cursor.remaining() / width) throw std::runtime_error("truncated KVW1 AGNT table");
}

std::vector<uint32_t> read_agent_string_list(KviewCursor& cursor) {
    const auto count = cursor.read<uint32_t>();
    check_agent_count(cursor, count, sizeof(uint32_t));
    std::vector<uint32_t> values;
    values.reserve(count);
    for (uint32_t i = 0; i < count; ++i) values.push_back(cursor.read<uint32_t>());
    return values;
}

} // namespace

KviewAgentReader::KviewAgentReader(const KviewSection& section)
    : length_(section.bytes.size()), records_(section.bytes.first(agent_records_length(section))),
      body_(section.bytes.subspan(records_.remaining())) {}

KviewAgentNode KviewAgentReader::read() {
    KviewAgentNode node{};
    auto& record = node.record;
    record = read_kview_agent_record(records_);
    if (record.section_list_idx != length_ - body_.remaining())
        throw std::runtime_error("invalid KVW1 AGNT section list offset");
    node.section_chain = read_agent_string_list(body_);
    node.policy = {static_cast<AgentPolicyKind>(record.policy_and_flags & 0xff), body_.read<uint32_t>()};
    node.shown_ref = body_.read<uint32_t>();
    node.domain = static_cast<AgentValueDomainKind>(body_.read<uint8_t>());
    if (body_.read<uint8_t>() != 0) throw std::runtime_error("nonzero KVW1 AGNT domain reserved bits");
    const auto capabilities = body_.read<uint16_t>();
    const auto policies = body_.read<uint16_t>();
    if (body_.read<uint16_t>() != 0) throw std::runtime_error("nonzero KVW1 AGNT header reserved bits");
    node.source_span = {body_.read<uint32_t>(), body_.read<uint32_t>(), body_.read<uint32_t>(),
                        body_.read<uint32_t>(), body_.read<uint32_t>()};
    switch (node.domain) {
        case AgentValueDomainKind::None: case AgentValueDomainKind::Bool: case AgentValueDomainKind::Text:
            break;
        case AgentValueDomainKind::NumericRange:
            node.numeric_range = AgentNumericRange{body_.read<uint64_t>(), body_.read<uint64_t>(),
                                                   body_.read<uint64_t>()};
            break;
        case AgentValueDomainKind::ClosedItems:
            node.closed_items = read_agent_string_list(body_);
            break;
        default: throw std::runtime_error("invalid KVW1 AGNT value domain");
    }

    check_agent_count(body_, policies, 8);
    node.policies.reserve(policies);
    for (uint16_t i = 0; i < policies; ++i) {
        const auto kind = static_cast<AgentPolicyKind>(body_.read<uint8_t>());
        if (body_.read<uint8_t>() != 0 || body_.read<uint16_t>() != 0)
            throw std::runtime_error("nonzero KVW1 AGNT policy reserved bits");
        node.policies.push_back({kind, body_.read<uint32_t>()});
    }
    check_agent_count(body_, capabilities, 8);
    node.capabilities.reserve(capabilities);
    for (uint16_t i = 0; i < capabilities; ++i)
        node.capabilities.push_back({body_.read<uint32_t>(), body_.read<uint16_t>(), body_.read<uint16_t>()});

    if (record.action_table_offset != length_ - body_.remaining())
        throw std::runtime_error("invalid KVW1 AGNT action table offset");
    check_agent_count(body_, record.action_count, 16);
    node.actions.reserve(record.action_count);
    for (uint16_t i = 0; i < record.action_count; ++i) {
        KviewAgentAction action{body_.read<uint32_t>(), body_.read<uint32_t>(),
                                body_.read<uint16_t>(), body_.read<uint16_t>(), {}};
        const auto parameters = body_.read<uint16_t>();
        if (body_.read<uint16_t>() != 0) throw std::runtime_error("nonzero KVW1 AGNT action reserved bits");
        check_agent_count(body_, parameters, sizeof(uint16_t));
        action.parameters.reserve(parameters);
        for (uint16_t j = 0; j < parameters; ++j)
            action.parameters.push_back(static_cast<CodecId>(body_.read<uint16_t>()));
        node.actions.push_back(std::move(action));
    }
    return node;
}

void KviewAgentReader::finish() const {
    if (records_.remaining() != 0 || body_.remaining() != 0)
        throw std::runtime_error("unclaimed KVW1 AGNT records or trailing bytes");
}

} // namespace keel::view_backend
