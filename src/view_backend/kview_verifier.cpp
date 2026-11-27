#include "keel/view_backend/kview_verifier.hpp"

#include "utf8.hpp"

#include <algorithm>
#include <bit>
#include <set>
#include <tuple>

namespace keel::view_backend {
namespace {

using enum CodecId;
using enum Opcode;
using FieldKey = std::pair<uint64_t, uint32_t>;
using CallbackKey = std::tuple<uint64_t, uint64_t, CallbackRole>;

constexpr uint8_t kBoundaryMask = BOUNDARY_RELAYOUT_RIGID | BOUNDARY_REPAINT_LAYER;
constexpr uint8_t kPlatformMask =
    PLATFORM_MACOS | PLATFORM_WINDOWS | PLATFORM_LINUX_GTK4 | PLATFORM_WEB | PLATFORM_SIM;

void require(bool valid, const char* error) {
    if (!valid) throw std::runtime_error(error);
}

void check_index(uint64_t index, size_t count, const char* error) {
    require(index < count, error);
}

void check_record_size(const KviewSection& section, uint32_t width) {
    require(uint64_t{section.count} * width == section.length, "invalid KVW1 record count or length");
}

void require_end(const KviewCursor& cursor) {
    require(cursor.remaining() == 0, "trailing bytes in KVW1 section");
}

void verify_strings(const KviewSection& section) {
    KviewCursor cursor(section.bytes);
    for (uint32_t i = 0; i < section.count; ++i)
        require(detail::valid_utf8(cursor.read_string()), "invalid UTF-8 in KVW1 STRP");
    require_end(cursor);
}

bool value_codec(CodecId codec) {
    return codec_width(codec) != 0 && codec != SignalHandle8;
}

bool numeric_codec(CodecId codec) {
    return codec == I32 || codec == I64 || codec == U32 || codec == U64 ||
           codec == F32 || codec == F64;
}

CodecId read_literal(KviewCursor& cursor, uint32_t string_count) {
    const auto codec = static_cast<CodecId>(cursor.read<uint16_t>());
    require(cursor.read<uint16_t>() == 0, "nonzero KVW1 literal reserved bits");
    const auto bits = cursor.read<uint64_t>();
    require(value_codec(codec), "invalid KVW1 literal codec");
    if (codec == GermanString24) {
        check_index(bits, string_count, "KVW1 string literal index out of bounds");
    } else if (codec == Bool) {
        require(bits <= 1, "invalid KVW1 Bool literal");
    } else if (codec_width(codec) == 4) {
        require(bits <= UINT32_MAX, "noncanonical KVW1 32-bit literal");
    }
    return codec;
}

void check_property(PropertyId id, DirtyTier tier, CodecId codec) {
    const auto* schema = property_schema(id);
    require(schema && schema->dirty_tier == tier && schema->codec_id == codec,
            "KVW1 property dirty tier or codec violates schema");
}

PropertyId verify_literal_property(KviewCursor& cursor, uint32_t string_count) {
    const auto id = static_cast<PropertyId>(cursor.read<uint16_t>());
    const auto tier = static_cast<DirtyTier>(cursor.read<uint8_t>());
    require(cursor.read<uint8_t>() == 0, "nonzero KVW1 property reserved bits");
    check_property(id, tier, read_literal(cursor, string_count));
    return id;
}

void verify_styles(const KviewSection& section, uint32_t string_count) {
    KviewCursor cursor(section.bytes);
    for (uint32_t i = 0; i < section.count; ++i) {
        const auto count = cursor.read<uint32_t>();
        require(count <= property_schemas().size(), "too many KVW1 style properties");
        std::optional<PropertyId> previous;
        for (uint32_t j = 0; j < count; ++j) {
            const auto id = verify_literal_property(cursor, string_count);
            require(!previous || *previous < id, "KVW1 style properties are not normalized");
            previous = id;
        }
    }
    require_end(cursor);
}

struct ResolvedField {
    CodecId codec;
    std::optional<CodecId> signal_codec;
};

std::vector<ResolvedField> verify_fields(const KviewSection& section, const ViewHostRegistry& registry) {
    check_record_size(section, kKviewImportSize);
    std::map<FieldKey, const FieldImport*> allowed;
    for (const auto& field : registry.field_imports) {
        require(allowed.emplace(FieldKey{field.owner_type_id, field.field_id}, &field).second,
                "ambiguous KVW1 host field contract");
    }

    std::vector<ResolvedField> fields;
    fields.reserve(section.count);
    KviewCursor cursor(section.bytes);
    for (uint32_t i = 0; i < section.count; ++i) {
        const auto field = read_kview_field(cursor);
        require(field.width != 0 && field.width == codec_width(field.codec_id) &&
                std::has_single_bit(field.align) && field.offset % field.align == 0 &&
                uint64_t{field.offset} + field.width <= UINT32_MAX,
                "invalid KVW1 field layout");
        const FieldKey key{field.owner_type_id, field.field_id};
        const auto host = allowed.find(key);
        require(host != allowed.end() && *host->second == field, "unauthorized KVW1 field import");
        const auto signal = registry.signal_value_codecs.find(key);
        fields.push_back({field.codec_id,
            signal == registry.signal_value_codecs.end() ? std::nullopt : std::optional{signal->second}});
    }
    return fields;
}

std::vector<const CallbackContract*> verify_callbacks(
    const KviewSection& section, const ViewHostRegistry& registry, uint32_t string_count, bool sandbox) {
    check_record_size(section, kKviewImportSize);
    std::map<CallbackKey, const CallbackContract*> allowed;
    for (const auto& callback : registry.callback_imports) {
        const auto& import = callback.import;
        require(allowed.emplace(CallbackKey{import.callback_id, import.signature_id, import.role},
                                &callback).second,
                "ambiguous KVW1 host callback contract");
    }

    std::vector<const CallbackContract*> callbacks;
    callbacks.reserve(section.count);
    KviewCursor cursor(section.bytes);
    for (uint32_t i = 0; i < section.count; ++i) {
        const auto callback = read_kview_callback(cursor);
        check_index(callback.name_str_idx, string_count, "KVW1 callback name index out of bounds");
        require(callback.role <= CallbackRole::PackageHostFn, "invalid KVW1 callback role");
        const auto host = allowed.find({callback.callback_id, callback.signature_id, callback.role});
        require(host != allowed.end(), "unauthorized KVW1 callback import");
        const auto& contract = *host->second;
        require(!sandbox || (callback.package_callable && contract.import.package_callable),
                "KVW1 callback is private to the host");
        require(contract.parameters.size() <= kMaxViewDepth &&
                std::ranges::all_of(contract.parameters, value_codec) &&
                (!contract.result || (callback.role != CallbackRole::EventVoid && value_codec(*contract.result))),
                "invalid KVW1 host callback type contract");
        callbacks.push_back(&contract);
    }
    return callbacks;
}

void verify_children(const KviewSection& section, const ViewHostRegistry& registry, uint32_t string_count) {
    check_record_size(section, kKviewImportSize);
    std::map<uint64_t, uint64_t> allowed;
    for (const auto& child : registry.child_imports) {
        require(allowed.emplace(child.child_view_id, child.bmeta_contract_hash).second,
                "ambiguous KVW1 host child view contract");
    }
    KviewCursor cursor(section.bytes);
    for (uint32_t i = 0; i < section.count; ++i) {
        const auto child = read_kview_child(cursor);
        check_index(child.name_str_idx, string_count, "KVW1 child name index out of bounds");
        const auto host = allowed.find(child.child_view_id);
        require(host != allowed.end() && host->second == child.bmeta_contract_hash,
                "unauthorized KVW1 child view import");
    }
}

void verify_html(const KviewSection& section, uint32_t string_count) {
    KviewCursor cursor(section.bytes);
    const auto fragments = cursor.read<uint32_t>();
    const auto css = cursor.read<uint32_t>();
    require(uint64_t{fragments} + css == section.count &&
            uint64_t{section.count} * sizeof(uint32_t) == cursor.remaining(),
            "invalid KVW1 HTML table size");
    for (uint32_t i = 0; i < section.count; ++i)
        check_index(cursor.read<uint32_t>(), string_count, "KVW1 HTML string index out of bounds");
}

class SourceMapVerifier {
public:
    SourceMapVerifier(std::optional<KviewSection> section, uint32_t string_count)
        : cursor_(section ? section->bytes : std::span<const uint8_t>{}), string_count_(string_count) {
        if (section) check_record_size(*section, kKviewSourceMapEntrySize);
        read_next();
    }

    void instruction(uint32_t pc) {
        if (!next_pc_) return;
        require(*next_pc_ >= pc, "KVW1 source map pc is outside an instruction boundary or out of order");
        if (*next_pc_ != pc) return;
        read_next();
        require(!next_pc_ || *next_pc_ > pc, "unordered KVW1 source map");
    }

    void finish() const { require(!next_pc_, "KVW1 source map pc is outside the program"); }

private:
    KviewCursor cursor_;
    uint32_t string_count_;
    std::optional<uint32_t> next_pc_;

    void read_next() {
        next_pc_.reset();
        if (cursor_.remaining() == 0) return;
        next_pc_ = cursor_.read<uint32_t>();
        check_index(cursor_.read<uint32_t>(), string_count_, "KVW1 source map file index out of bounds");
        (void)cursor_.read<uint32_t>(); // line
        (void)cursor_.read<uint32_t>(); // col
    }
};

struct TemplateEdge {
    size_t callee;
    uint32_t caller_depth;
};

struct TemplateInfo {
    KviewProgram program;
    uint32_t depth = 0;
    std::vector<TemplateEdge> calls;
};

struct ProgramContext {
    uint32_t strings;
    uint32_t styles;
    uint32_t children;
    std::span<const ResolvedField> fields;
    std::span<const CallbackContract* const> callbacks;
    bool expressions_enabled;
};

class ProgramVerifier {
public:
    ProgramVerifier(const ProgramContext& context, const std::map<uint32_t, size_t>& ids,
                    SourceMapVerifier& source_map)
        : context_(context), ids_(ids), source_map_(source_map) {}

    void verify(TemplateInfo& view) {
        KviewCursor cursor(view.program.bytes);
        while (cursor.remaining() != 0) {
            const auto pc = view.program.offset + view.program.bytes.size() - cursor.remaining();
            source_map_.instruction(static_cast<uint32_t>(pc));
            const auto opcode = static_cast<Opcode>(cursor.read<uint8_t>());
            if (opcode != OpenNode) require(depth_ != 0, "KVW1 instruction outside a node");
            switch (opcode) {
                case OpenNode:
                    open_node(cursor);
                    view.depth = std::max(view.depth, depth_);
                    break;
                case CloseNode:
                    require_empty_stack();
                    --depth_;
                    break;
                case SetLiteralProperty: case SetPlatformProperty:
                    require_empty_stack();
                    if (opcode == SetPlatformProperty) {
                        const auto mask = cursor.read<uint8_t>();
                        require(mask != 0 && (mask & ~kPlatformMask) == 0,
                                "invalid KVW1 platform mask");
                    }
                    (void)verify_literal_property(cursor, context_.strings);
                    break;
                case WriteProperty: {
                    const auto id = static_cast<PropertyId>(cursor.read<uint16_t>());
                    const auto tier = static_cast<DirtyTier>(cursor.read<uint8_t>());
                    const auto codec = static_cast<CodecId>(cursor.read<uint16_t>());
                    check_property(id, tier, codec);
                    pop(codec);
                    require_empty_stack();
                    break;
                }
                case BindEvent:
                    require_empty_stack();
                    (void)cursor.read<uint32_t>(); // event_id
                    require(callback(cursor).import.role == CallbackRole::EventVoid,
                            "non-event KVW1 callback bound as event");
                    break;
                case When: case Each: case InvokeChild:
                    invoke(opcode, cursor, view);
                    break;
                default:
                    expression(opcode, cursor);
                    break;
            }
        }
        require_empty_stack();
        require(depth_ == 0, "unclosed KVW1 node");
    }

private:
    const ProgramContext& context_;
    const std::map<uint32_t, size_t>& ids_;
    SourceMapVerifier& source_map_;
    uint32_t depth_ = 0;
    std::vector<CodecId> stack_;
    std::set<uint32_t> slots_;

    void push(CodecId codec) {
        require(stack_.size() < kMaxViewDepth, "KVW1 expression stack limit exceeded");
        stack_.push_back(codec);
    }

    CodecId pop() {
        require(!stack_.empty(), "KVW1 expression stack underflow");
        const auto codec = stack_.back();
        stack_.pop_back();
        return codec;
    }

    void pop(CodecId codec) { require(pop() == codec, "KVW1 expression type mismatch"); }

    void require_empty_stack() const {
        require(stack_.empty(), "unbalanced KVW1 expression stack");
    }

    void slot(KviewCursor& cursor) {
        require(slots_.insert(cursor.read<uint32_t>()).second, "duplicate KVW1 structural slot");
    }

    void open_node(KviewCursor& cursor) {
        require_empty_stack();
        require(++depth_ <= kMaxViewDepth, "KVW1 nesting depth exceeds 1024");
        require(cursor.read<uint8_t>() <= static_cast<uint8_t>(PrimitiveKind::Overlay),
                "unknown KVW1 primitive");
        require(cursor.read<uint8_t>() <= static_cast<uint8_t>(DirtyTier::DIRTY_TREE),
                "unknown KVW1 node dirty tier");
        require((cursor.read<uint8_t>() & ~kBoundaryMask) == 0, "invalid KVW1 boundary flags");
        slot(cursor);
        const auto style = cursor.read<uint32_t>();
        if (style != kNoIndex) check_index(style, context_.styles, "KVW1 style index out of bounds");
    }

    void template_call(uint32_t id, TemplateInfo& view) {
        const auto target = ids_.find(id);
        require(target != ids_.end(), "unknown KVW1 child template id");
        view.calls.push_back({target->second, depth_});
    }

    void invoke(Opcode opcode, KviewCursor& cursor, TemplateInfo& view) {
        if (opcode == When) pop(Bool);
        if (opcode == Each) pop(U32);
        require_empty_stack();
        require(cursor.read<uint8_t>() == static_cast<uint8_t>(DirtyTier::DIRTY_TREE),
                "incorrect KVW1 structural dirty tier");
        slot(cursor);
        const auto target = cursor.read<uint32_t>();
        if (opcode == InvokeChild) {
            check_index(target, context_.children, "KVW1 child view index out of bounds");
            view.depth = std::max(view.depth, depth_ + 1);
        } else {
            template_call(target, view);
            if (opcode == When) {
                const auto else_template = cursor.read<uint32_t>();
                if (else_template != kNoIndex) template_call(else_template, view);
            }
        }
    }

    const CallbackContract& callback(KviewCursor& cursor) {
        const auto index = cursor.read<uint32_t>();
        check_index(index, context_.callbacks.size(), "KVW1 callback index out of bounds");
        return *context_.callbacks[index];
    }

    void expression(Opcode opcode, KviewCursor& cursor) {
        require(context_.expressions_enabled, "KVW1 expression feature is required");
        switch (opcode) {
            case PushLiteral:
                push(read_literal(cursor, context_.strings));
                break;
            case ReadField: case ReadSignal: {
                const auto index = cursor.read<uint32_t>();
                check_index(index, context_.fields.size(), "KVW1 field index out of bounds");
                const auto& field = context_.fields[index];
                if (opcode == ReadSignal) {
                    require(field.codec == SignalHandle8 && field.signal_codec && value_codec(*field.signal_codec),
                            "KVW1 signal read lacks a host value codec");
                    push(*field.signal_codec);
                } else {
                    require(value_codec(field.codec), "KVW1 field read requires a value codec");
                    push(field.codec);
                }
                break;
            }
            case DispatchThunk: {
                const auto& contract = callback(cursor);
                require(contract.import.role != CallbackRole::EventVoid,
                        "KVW1 event callback dispatched as a thunk");
                for (auto it = contract.parameters.rbegin(); it != contract.parameters.rend(); ++it)
                    pop(*it);
                if (contract.result) push(*contract.result);
                break;
            }
            case Add: case Subtract: case Multiply: case Divide: case Less: {
                const auto rhs = pop();
                require(numeric_codec(rhs), "KVW1 arithmetic requires a numeric codec");
                pop(rhs);
                push(opcode == Less ? Bool : rhs);
                break;
            }
            case Equal: {
                const auto rhs = pop();
                pop(rhs);
                push(Bool);
                break;
            }
            case Not: case And: case Or:
                pop(Bool);
                if (opcode != Not) pop(Bool);
                push(Bool);
                break;
            case ToString:
                (void)pop();
                push(GermanString24);
                break;
            case Concat:
                pop(GermanString24);
                pop(GermanString24);
                push(GermanString24);
                break;
            default:
                throw std::runtime_error("unknown KVW1 opcode");
        }
    }
};

void verify_template_graph(std::vector<TemplateInfo>& templates) {
    // Compute the longest nesting path from leaves toward callers. A graph
    // with nodes left over after processing the leaves contains a cycle.
    struct Dependency { size_t caller; uint32_t caller_depth; };
    std::vector<std::vector<Dependency>> callers(templates.size());
    std::vector<size_t> outstanding;
    std::vector<size_t> ready;
    outstanding.reserve(templates.size());
    for (size_t i = 0; i < templates.size(); ++i) {
        auto& view = templates[i];
        outstanding.push_back(view.calls.size());
        if (view.calls.empty()) ready.push_back(i);
        for (const auto& call : view.calls)
            callers[call.callee].push_back({i, call.caller_depth});
    }

    size_t completed = 0;
    while (!ready.empty()) {
        const auto index = ready.back();
        ready.pop_back();
        ++completed;
        const auto depth = templates[index].depth;
        require(depth <= kMaxViewDepth, "KVW1 nesting depth exceeds 1024");
        for (const auto& dependency : callers[index]) {
            auto& caller_depth = templates[dependency.caller].depth;
            caller_depth = std::max(caller_depth, dependency.caller_depth + std::max(depth, 1u));
            if (--outstanding[dependency.caller] == 0) ready.push_back(dependency.caller);
        }
    }
    require(completed == templates.size(), "cycle in KVW1 child templates");
}

void verify_programs(const KviewSection& section, const ProgramContext& context,
                     SourceMapVerifier& source_map) {
    require(section.count != 0 && section.count <= section.length / kKviewProgramEntrySize,
            "invalid KVW1 program table size");
    std::vector<TemplateInfo> templates;
    templates.reserve(section.count);
    std::map<uint32_t, size_t> ids;

    size_t next_offset = section.count * kKviewProgramEntrySize;
    for (uint32_t i = 0; i < section.count; ++i) {
        const auto program = read_kview_program(section, i);
        require(program.offset == next_offset, "noncontiguous KVW1 program bytecode");
        require(program.template_id != kNoIndex && ids.emplace(program.template_id, i).second,
                "invalid or duplicate KVW1 template id");
        templates.push_back({program, 0, {}});
        next_offset += program.bytes.size();
    }
    require(next_offset == section.length, "unclaimed KVW1 program bytes");
    for (auto& view : templates) ProgramVerifier(context, ids, source_map).verify(view);
    source_map.finish();
    verify_template_graph(templates);
}

} // namespace

KviewVerificationResult verify_kview_module(
    std::span<const uint8_t> bytes, const ViewHostRegistry& registry, bool sandbox_mode) {
    try {
        auto module = KviewModuleView::read(bytes);
        const auto& header = module.header();
        require(header.target_abi_id == registry.target_abi_id, "KVW1 target ABI mismatch");
        require(header.state_layout_fingerprint == registry.state_layout_fingerprint,
                "KVW1 state layout fingerprint mismatch");
        const bool sandbox = sandbox_mode || (header.required_features & FEAT_SANDBOX_PKG);
        const auto strings = *module.section(SectionTag::STRP);
        const auto styles = *module.section(SectionTag::STYL);
        const auto children = *module.section(SectionTag::CHLD);
        verify_strings(strings);
        verify_styles(styles, strings.count);
        const auto fields = verify_fields(*module.section(SectionTag::FIMP), registry);
        const auto callbacks = verify_callbacks(
            *module.section(SectionTag::CIMP), registry, strings.count, sandbox);
        verify_children(children, registry, strings.count);
        if (const auto html = module.section(SectionTag::HTML)) verify_html(*html, strings.count);
        SourceMapVerifier source_map(module.section(SectionTag::SMAP), strings.count);
        verify_programs(*module.section(SectionTag::PROG),
                        {strings.count, styles.count, children.count, fields, callbacks,
                         bool(header.required_features & FEAT_EXPR_BYTECODE)}, source_map);
        return {module, {}};
    } catch (const std::runtime_error& error) {
        return {std::nullopt, error.what()};
    }
}

} // namespace keel::view_backend
