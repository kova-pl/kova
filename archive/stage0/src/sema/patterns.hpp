#pragma once

#include "keel/sema/pattern.hpp"
#include "keel/frontend/literals.hpp"

#include <functional>
#include <numeric>
#include <set>

namespace keel::sema {
namespace {

using Pattern = CheckedPattern;
using PatternKind = Pattern::Kind;

Pattern any_pattern(SemTypeId type) { return {PatternKind::Any, type}; }

class PatternChecker {
public:
    PatternChecker(const AstContext& ast, TypePool& types, DiagEngine& diag,
                   std::function<std::optional<SemTypeId>(std::string_view)> nominal_type)
        : ast_(ast), types_(types), diag_(diag), nominal_type_(std::move(nominal_type)) {}

    PatternPlan check(PatternId id, SemTypeId type) {
        PatternPlan result;
        result.pattern = pattern(id, type, result.bindings);
        return result;
    }

private:
    const AstContext& ast_;
    TypePool& types_;
    DiagEngine& diag_;
    std::function<std::optional<SemTypeId>(std::string_view)> nominal_type_;

    Pattern bind(const std::string& name, BindingMode mode, SemTypeId type, Span span, PatternBindings& bindings) {
        if (!bindings.emplace(name, PatternBinding{type, mode}).second)
            diag_.error("E0840", span, "pattern binds `" + name + "` more than once");
        return {PatternKind::Bind, type, 0, kInvalidType, name, mode};
    }

    Pattern variant(const VariantPat& pat, SemTypeId type, Span span, PatternBindings& bindings) {
        Pattern result{PatternKind::Variant, type};
        std::vector<SemTypeId> payload;
        bool known = false;
        if (pat.enum_name.empty()) {
            if (types_.is_option(type)) {
                known = pat.variant == "Some" || pat.variant == "None";
                if (pat.variant == "Some") {
                    result.value = 1;
                    payload.push_back(std::get<OptionTypeSem>(types_.get(type).kind).inner);
                }
            } else if (types_.is_result(type)) {
                known = pat.variant == "Ok" || pat.variant == "Err";
                if (known) {
                    const auto& shape = std::get<ResultTypeSem>(types_.get(type).kind);
                    result.value = pat.variant == "Ok";
                    payload.push_back(result.value ? shape.ok : shape.err);
                }
            }
        }
        if (!known && type < types_.size()) {
            std::optional<SemTypeId> qualifier;
            if (!pat.enum_name.empty()) {
                const auto* nominal = std::get_if<EnumTypeSem>(&types_.get(type).kind);
                qualifier = nominal && nominal->generic_name == pat.enum_name ? type
                    : nominal_type_(pat.enum_name).value_or(kInvalidType);
            }
            const auto found = types_.find_enum_variant(type, pat.variant, qualifier);
            if (found.ambiguous) {
                diag_.error("E0205", span, "ambiguous error variant; qualify `" + pat.variant + "`");
                return any_pattern(type);
            }
            if (found.owner != kInvalidType) {
                known = true;
                result.owner = found.owner;
                result.value = found.index;
                payload = std::get<EnumTypeSem>(types_.get(found.owner).kind).variants[found.index].payload_types;
            }
        }
        if (!known) {
            if (!pat.explicit_variant) return bind(pat.variant, BindingMode::Read, type, span, bindings);
            diag_.error("E0844", span, "variant `" + pat.variant + "` cannot match " + types_.to_string(type));
            return any_pattern(type);
        }
        if (!pat.payload.empty() && pat.payload.size() != payload.size())
            diag_.error("E0844", span, "variant pattern payload arity does not match its declaration");
        for (size_t i = 0; i < payload.size(); ++i) {
            result.children.push_back(i < pat.payload.size() ?
                pattern(pat.payload[i], payload[i], bindings) : any_pattern(payload[i]));
        }
        return result;
    }

    Pattern structure(const StructPat& pat, SemTypeId type, Span span, PatternBindings& bindings) {
        const auto* st = type < types_.size() ? std::get_if<StructTypeSem>(&types_.get(type).kind) : nullptr;
        if (!st || (st->name != pat.name && st->generic_name != pat.name)) {
            diag_.error("E0844", span, "struct pattern `" + pat.name + "` cannot match " + types_.to_string(type));
            return any_pattern(type);
        }
        Pattern result{PatternKind::Struct, type};
        const auto fields = st->fields;
        for (const auto& field : fields) result.children.push_back(any_pattern(field.type));
        std::unordered_set<std::string_view> seen;
        for (const auto& [name, child] : pat.fields) {
            const auto field = std::ranges::find(fields, name, &StructFieldSem::name);
            if (field == fields.end() || !seen.insert(name).second) {
                diag_.error("E0841", ast_.patterns.get(child.index).span, "unknown or duplicate struct pattern field `" + name + "`");
            } else {
                result.children[field - fields.begin()] = pattern(child, field->type, bindings);
            }
        }
        if (!pat.has_rest && seen.size() != fields.size())
            diag_.error("E0841", span, "struct pattern must list every field or include `..`");
        return result;
    }

    Pattern sequence(const SlicePat& pat, SemTypeId type, Span span, PatternBindings& bindings) {
        const auto* slice = types_.slice(type);
        const auto element = slice ? slice->element : types_.u8_type();
        const bool bytes = (slice && element == types_.u8_type()) || type == types_.string_type();
        if (!slice && !bytes) {
            const bool fixed = std::ranges::any_of(pat.elements, [](const auto& item) { return !item.width.empty(); });
            diag_.error(fixed ? "E0843" : "E0844", span, "slice pattern requires a compatible slice or String");
            return any_pattern(type);
        }
        Pattern result{PatternKind::Slice, type};
        const auto segment_type = type == types_.string_type() ? type : types_.make_slice(element);
        uint64_t total = 0;
        for (const auto& item : pat.elements) {
            uint64_t width = 1;
            const bool fixed = !item.width.empty();
            if (item.is_rest) {
                if (result.rest) continue;
                result.rest = result.children.size();
                width = 0;
            } else if (fixed) {
                const auto parsed = parse_integer_magnitude(item.width);
                if (!bytes || parsed.error != std::errc{} || parsed.magnitude == 0 || parsed.magnitude > INT64_MAX ||
                    total > INT64_MAX - parsed.magnitude) {
                    diag_.error("E0843", span, "fixed byte segment requires a positive width on String or []u8");
                } else {
                    width = parsed.magnitude;
                }
            }
            const auto subtype = item.is_rest || fixed ? segment_type : element;
            Pattern child = any_pattern(subtype);
            if (item.pattern.valid()) {
                // A named segment always binds the projection, independent of variant names in scope.
                child = pattern(item.pattern, subtype, bindings);
                if ((fixed || item.is_rest) && !child.unconstrained())
                    diag_.error("E0843", span, "byte segments must bind a name or use a wildcard");
            }
            if (total <= INT64_MAX - width) total += width;
            else diag_.error("E0843", span, "slice pattern width exceeds i64");
            result.widths.push_back(width);
            result.children.push_back(std::move(child));
        }
        result.value = total;
        return result;
    }

    Pattern pattern(PatternId id, SemTypeId type, PatternBindings& bindings) {
        const auto& node = ast_.patterns.get(id.index);
        return std::visit([&](const auto& pat) -> Pattern {
            using T = std::decay_t<decltype(pat)>;
            if constexpr (std::is_same_v<T, WildcardPat>) return any_pattern(type);
            if constexpr (std::is_same_v<T, BindPat>) return bind(pat.name, pat.mode, type, node.span, bindings);
            if constexpr (std::is_same_v<T, VariantPat>) return variant(pat, type, node.span, bindings);
            if constexpr (std::is_same_v<T, StructPat>) return structure(pat, type, node.span, bindings);
            if constexpr (std::is_same_v<T, SlicePat>) return sequence(pat, type, node.span, bindings);
            if constexpr (std::is_same_v<T, BoolPat>) {
                if (type == types_.bool_type()) return {PatternKind::Literal, type, pat.value};
            }
            if constexpr (std::is_same_v<T, IntPat>) {
                if (pat.character && type == types_.char_type()) {
                    if (const auto character = decode_character_literal(pat.literal))
                        return {PatternKind::Literal, type, *character};
                } else if (!pat.character && types_.is_int_type(type)) {
                    const auto parsed = parse_integer_magnitude(pat.literal);
                    const bool signed_type = types_.is_signed_int(type);
                    const auto width = types_.int_bit_width(type);
                    const auto bits = std::min(64u, width);
                    const auto limit = width > 64 ? UINT64_MAX : signed_type ?
                        (uint64_t{1} << (bits - 1)) - !pat.negative : UINT64_MAX >> (64 - bits);
                    if (parsed.error == std::errc{} && (!pat.negative || signed_type) && parsed.magnitude <= limit)
                        return {PatternKind::Literal, type, pat.negative ? 0 - parsed.magnitude : parsed.magnitude};
                }
            }
            if constexpr (std::is_same_v<T, OrPat>) {
                Pattern result{PatternKind::Or, type};
                PatternBindings common;
                for (auto alternative : pat.alternatives) {
                    PatternBindings local;
                    result.children.push_back(pattern(alternative, type, local));
                    if (result.children.size() == 1) common = std::move(local);
                    else if (common != local)
                        diag_.error("E0840", ast_.patterns.get(alternative.index).span,
                            "OR alternatives must bind the same names, types, and modes");
                }
                for (const auto& [name, binding] : common)
                    bind(name, binding.mode, binding.type, node.span, bindings);
                return result;
            }
            diag_.error("E0844", node.span, "pattern is incompatible with " + types_.to_string(type));
            return any_pattern(type);
        }, node.kind);
    }
};

class PatternCoverage {
    using Row = std::vector<const Pattern*>;
    using Rows = std::vector<Row>;
    using Witness = std::vector<std::string>;
    struct Constructor {
        PatternKind kind;
        uint64_t key = 0;
        SemTypeId owner = kInvalidType;
        std::string name{};
        std::vector<SemTypeId> fields{};
        std::vector<uint64_t> positions{};
    };

public:
    explicit PatternCoverage(const TypePool& types) : types_(types) {}

    bool reachable(const Pattern& candidate, const std::vector<Pattern>& previous) const {
        return solve(rows(previous), {&candidate}, {candidate.type}).has_value();
    }

    std::optional<std::string> missing(SemTypeId type, const std::vector<Pattern>& previous) const {
        if (auto witness = solve(rows(previous), {nullptr}, {type})) return witness->front();
        return std::nullopt;
    }

private:
    const TypePool& types_;

    static Rows rows(const std::vector<Pattern>& patterns) {
        Rows matrix;
        for (const auto& pattern : patterns) matrix.push_back({&pattern});
        return matrix;
    }

    static bool any(const Pattern* pattern) { return !pattern || pattern->unconstrained(); }

    static void expand_head(const Row& row, Rows& expanded) {
        if (row.front() && row.front()->kind == PatternKind::Or) {
            Row alternative = row;
            for (const auto& next : row.front()->children) {
                alternative[0] = &next;
                expand_head(alternative, expanded);
            }
        } else {
            expanded.push_back(row);
        }
    }

    static std::optional<Row> project(const Pattern* pattern, const Constructor& ctor) {
        Row fields(ctor.fields.size(), nullptr);
        if (any(pattern)) return fields;
        if (pattern->kind != ctor.kind) return std::nullopt;
        if (ctor.kind == PatternKind::Slice) {
            if (pattern->rest ? ctor.key < pattern->value : ctor.key != pattern->value) return std::nullopt;
            uint64_t offset = 0;
            for (size_t index = 0; index < pattern->children.size(); ++index) {
                if (pattern->rest && index == *pattern->rest) offset += ctor.key - pattern->value;
                else if (pattern->widths[index] == 1 && !any(&pattern->children[index])) {
                    const auto column = std::ranges::lower_bound(ctor.positions, offset);
                    if (column != ctor.positions.end() && *column == offset) fields[column - ctor.positions.begin()] = &pattern->children[index];
                }
                offset += pattern->widths[index];
            }
        } else {
            if (pattern->value != ctor.key || pattern->owner != ctor.owner) return std::nullopt;
            for (size_t index = 0; index < fields.size(); ++index)
                fields[index] = &pattern->children[index];
        }
        return fields;
    }

    std::vector<Constructor> sequence_constructors(SemTypeId element, const Rows& heads) const {
        std::set<uint64_t> lengths{0};
        std::set<uint64_t> prefixes, suffixes;
        for (const auto& row : heads) {
            const auto* pat = row[0];
            if (any(pat) || pat->kind != PatternKind::Slice) continue;
            lengths.insert(pat->value);
            if (pat->value < INT64_MAX) lengths.insert(pat->value + 1);
            uint64_t offset = 0;
            for (size_t index = 0; index < pat->children.size(); ++index) {
                if (pat->widths[index] == 1 && !any(&pat->children[index])) {
                    if (pat->rest && index > *pat->rest) suffixes.insert(pat->value - offset);
                    else prefixes.insert(offset);
                }
                offset += pat->widths[index];
            }
        }
        // Between these lengths the same patterns apply and the same byte positions alias.
        for (auto left : prefixes) {
            for (auto right : suffixes) {
                if (left <= INT64_MAX - right) {
                    lengths.insert(left + right);
                    if (left + right < INT64_MAX) lengths.insert(left + right + 1);
                }
            }
        }
        std::vector<Constructor> result;
        for (auto length : lengths) {
            std::set<uint64_t> positions;
            for (auto left : prefixes) if (left < length) positions.insert(left);
            for (auto right : suffixes) if (right <= length) positions.insert(length - right);
            result.push_back({PatternKind::Slice, length, kInvalidType, {},
                std::vector<SemTypeId>(positions.size(), element), {positions.begin(), positions.end()}});
        }
        return result;
    }

    std::vector<Constructor> constructors(SemTypeId type, const Rows& heads) const {
        if (type == types_.bool_type()) return {{PatternKind::Literal, 0, kInvalidType, "false"},
            {PatternKind::Literal, 1, kInvalidType, "true"}};
        if (types_.is_int_type(type) || type == types_.char_type()) {
            std::set<uint64_t> values;
            for (const auto& row : heads) if (row[0] && row[0]->kind == PatternKind::Literal) values.insert(row[0]->value);
            uint64_t candidate = 0;
            while (values.contains(candidate)) ++candidate;
            const auto width = types_.int_bit_width(type);
            const auto positive_max = width > 64 ? UINT64_MAX : types_.is_signed_int(type) ?
                (uint64_t{1} << (std::max(1u, width) - 1)) - 1 : UINT64_MAX >> (64 - std::max(1u, width));
            if (type == types_.char_type()) {
                if (candidate == 0xD800) candidate = 0xE000;
                while (values.contains(candidate)) ++candidate;
                if (candidate <= 0x10FFFF) values.insert(candidate);
            } else if (candidate <= positive_max) {
                values.insert(candidate);
            } else if (types_.is_signed_int(type)) {
                uint64_t negative = UINT64_MAX;
                while (values.contains(negative)) --negative;
                if (negative >= UINT64_MAX - positive_max) values.insert(negative);
            }
            std::vector<Constructor> all;
            for (auto value : values) all.push_back({PatternKind::Literal, value, kInvalidType,
                types_.is_signed_int(type) ? std::to_string(std::bit_cast<int64_t>(value)) : std::to_string(value)});
            return all;
        }
        if (type == types_.string_type()) return sequence_constructors(types_.u8_type(), heads);
        if (const auto* slice = types_.slice(type)) return sequence_constructors(slice->element, heads);
        if (type >= types_.size()) return {{PatternKind::Any, 0, kInvalidType, "_"}};
        const auto& shape = types_.get(type).kind;
        if (const auto* option = std::get_if<OptionTypeSem>(&shape))
            return {{PatternKind::Variant, 0, kInvalidType, "None"}, {PatternKind::Variant, 1, kInvalidType, "Some", {option->inner}}};
        if (const auto* result = std::get_if<ResultTypeSem>(&shape))
            return {{PatternKind::Variant, 1, kInvalidType, "Ok", {result->ok}},
                {PatternKind::Variant, 0, kInvalidType, "Err", {result->err}}};
        if (const auto* st = std::get_if<StructTypeSem>(&shape)) {
            Constructor constructor{PatternKind::Struct, 0, kInvalidType, st->name};
            for (const auto& field : st->fields) constructor.fields.push_back(field.type);
            return {std::move(constructor)};
        }
        std::vector<Constructor> variants;
        const auto add_enum = [&](SemTypeId id) {
            const auto& enumeration = std::get<EnumTypeSem>(types_.get(id).kind);
            for (size_t i = 0; i < enumeration.variants.size(); ++i) {
                const auto& variant = enumeration.variants[i];
                variants.push_back({PatternKind::Variant, i, id, enumeration.name + "." + variant.name, variant.payload_types});
            }
        };
        if (std::holds_alternative<EnumTypeSem>(shape)) add_enum(type);
        else if (const auto* error_union = std::get_if<ErrorUnionTypeSem>(&shape))
            for (auto member : error_union->members) add_enum(member);
        else variants.push_back({PatternKind::Any, 0, kInvalidType, "_"});
        return variants;
    }

    static std::string render(const Constructor& ctor, const Witness& fields) {
        if (ctor.kind == PatternKind::Slice && ctor.key > 8) return "[_, ..] (length " + std::to_string(ctor.key) + ")";
        if (ctor.fields.empty() && ctor.kind != PatternKind::Slice) return ctor.name;
        std::string result = ctor.kind == PatternKind::Slice ? "[" : ctor.name + (ctor.kind == PatternKind::Struct ? " { " : "(");
        const auto count = ctor.kind == PatternKind::Slice ? ctor.key : ctor.fields.size();
        for (size_t index = 0; index < count; ++index) {
            if (index) result += ", ";
            if (ctor.kind == PatternKind::Slice) {
                const auto position = std::ranges::lower_bound(ctor.positions, index);
                result += position != ctor.positions.end() && *position == index ? fields[position - ctor.positions.begin()] : "_";
            } else {
                result += fields[index];
            }
        }
        return result + (ctor.kind == PatternKind::Slice ? "]" : ctor.kind == PatternKind::Struct ? " }" : ")");
    }

    std::optional<Witness> solve(const Rows& matrix, const Row& query, const std::vector<SemTypeId>& types) const {
        if (query.empty()) return matrix.empty() ? std::optional<Witness>(Witness{}) : std::nullopt;
        if (std::ranges::any_of(matrix, [](const auto& row) { return std::ranges::all_of(row, any); }))
            return std::nullopt;
        Rows alternatives;
        expand_head(query, alternatives);
        Rows expanded;
        for (const auto& row : matrix) expand_head(row, expanded);
        auto heads = expanded;
        heads.insert(heads.end(), alternatives.begin(), alternatives.end());
        for (const auto& ctor : constructors(types.front(), heads)) {
            std::vector<SemTypeId> nested = ctor.fields;
            nested.insert(nested.end(), types.begin() + 1, types.end());
            Rows specialized;
            for (const auto& row : expanded) {
                if (auto fields = project(row.front(), ctor)) {
                    fields->insert(fields->end(), row.begin() + 1, row.end());
                    specialized.push_back(std::move(*fields));
                }
            }
            for (const auto& alternative : alternatives) {
                auto fields = project(alternative.front(), ctor);
                if (!fields) continue;
                fields->insert(fields->end(), alternative.begin() + 1, alternative.end());
                if (auto witness = solve(specialized, *fields, nested)) {
                    auto head = render(ctor, *witness);
                    witness->erase(witness->begin(), witness->begin() + static_cast<ptrdiff_t>(ctor.fields.size()));
                    witness->insert(witness->begin(), std::move(head));
                    return witness;
                }
            }
        }
        return std::nullopt;
    }
};

}  // namespace
}  // namespace keel::sema
