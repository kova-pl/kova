"""Build deterministic Unicode 16.0.0 lookup data for the Kovar runtime."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from bisect import bisect_right
from pathlib import Path
from typing import Iterable, Iterator, Sequence

from .manifest import InputManifest, REQUIRED_BUILD_INPUT_PATHS


UNICODE_VERSION = "16.0.0"
CODE_POINT_MAX = 0x10FFFF
CODE_POINT_LIMIT = CODE_POINT_MAX + 1
REQUIRED_V_MODE_STRING_PROPERTIES = (
    "Basic_Emoji",
    "Emoji_Keycap_Sequence",
    "RGI_Emoji_Modifier_Sequence",
    "RGI_Emoji_Flag_Sequence",
    "RGI_Emoji_Tag_Sequence",
    "RGI_Emoji_ZWJ_Sequence",
    "RGI_Emoji",
)
SHORT_CANONICAL_VALUE_PROPERTIES = {"General_Category"}
QUICK_CHECK_PROPERTIES = (
    "NFC_Quick_Check",
    "NFD_Quick_Check",
    "NFKC_Quick_Check",
    "NFKD_Quick_Check",
)
HANGUL = {
    "s_base": 0xAC00,
    "l_base": 0x1100,
    "v_base": 0x1161,
    "t_base": 0x11A7,
    "l_count": 19,
    "v_count": 21,
    "t_count": 28,
    "n_count": 588,
    "s_count": 11172,
}

RangeValue = tuple[int, int, str | int]
RangeSpan = tuple[int, int]
Sequence = tuple[int, ...]


class Unicode16BuildError(RuntimeError):
    """Raised when pinned UCD data cannot produce a valid table set."""


def _loose_key(value: str) -> str:
    return "".join(char for char in value if char not in " \t\r\n_-").casefold()


def _parse_range(field: str, context: str) -> tuple[int, int]:
    try:
        if ".." in field:
            first_text, last_text = field.split("..", 1)
            first, last = int(first_text, 16), int(last_text, 16)
        else:
            first = last = int(field, 16)
    except ValueError as error:
        raise Unicode16BuildError(f"{context}: invalid code-point range {field!r}") from error
    if not 0 <= first <= last <= CODE_POINT_MAX:
        raise Unicode16BuildError(f"{context}: code-point range out of bounds: {field!r}")
    return first, last


def _fields(path: Path) -> Iterator[tuple[int, list[str]]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise Unicode16BuildError(f"cannot read {path}: {error}") from error
    for line_number, line in enumerate(lines, 1):
        payload = line.split("#", 1)[0].strip()
        if payload:
            yield line_number, [field.strip() for field in payload.split(";")]


def _merge_value_ranges(
    ranges: Iterable[RangeValue],
    context: str,
) -> tuple[RangeValue, ...]:
    ordered = sorted(ranges, key=lambda item: (item[0], item[1]))
    merged: list[RangeValue] = []
    for first, last, value in ordered:
        if not 0 <= first <= last <= CODE_POINT_MAX:
            raise Unicode16BuildError(f"{context}: range out of bounds: {first:X}..{last:X}")
        if merged and first <= merged[-1][1]:
            previous_first, previous_last, previous_value = merged[-1]
            if previous_value != value:
                raise Unicode16BuildError(
                    f"{context}: conflicting ranges at U+{first:04X} "
                    f"({previous_value!r} vs {value!r})"
                )
            merged[-1] = (previous_first, max(previous_last, last), value)
        elif merged and first == merged[-1][1] + 1 and merged[-1][2] == value:
            previous_first, _, _ = merged[-1]
            merged[-1] = (previous_first, last, value)
        else:
            merged.append((first, last, value))
    return tuple(merged)


def _merge_spans(spans: Iterable[RangeSpan], context: str) -> tuple[RangeSpan, ...]:
    ordered = sorted(spans)
    merged: list[RangeSpan] = []
    for first, last in ordered:
        if not 0 <= first <= last <= CODE_POINT_MAX:
            raise Unicode16BuildError(f"{context}: range out of bounds: {first:X}..{last:X}")
        if merged and first <= merged[-1][1]:
            previous_first, previous_last = merged[-1]
            if first <= previous_last:
                raise Unicode16BuildError(
                    f"{context}: overlapping ranges at U+{first:04X}"
                )
            merged[-1] = (previous_first, max(previous_last, last))
        elif merged and first == merged[-1][1] + 1:
            previous_first, _ = merged[-1]
            merged[-1] = (previous_first, last)
        else:
            merged.append((first, last))
    return tuple(merged)


def _span_contains(spans: Sequence[RangeSpan], code_point: int) -> bool:
    starts = [first for first, _ in spans]
    index = bisect_right(starts, code_point) - 1
    return index >= 0 and code_point <= spans[index][1]


@dataclass
class AliasCatalog:
    """Canonical Unicode names and loose-matching aliases."""

    property_aliases: dict[str, set[str]]
    property_lookup: dict[str, str]
    value_aliases: dict[str, dict[str, set[str]]]
    value_lookup: dict[str, dict[str, str]]

    @classmethod
    def empty(cls) -> "AliasCatalog":
        return cls({}, {}, {}, {})

    def add_property(self, canonical: str, *aliases: str) -> None:
        values = {alias for alias in aliases if alias}
        values.add(canonical)
        existing = self.property_aliases.setdefault(canonical, set())
        existing.update(values)
        for alias in values:
            key = _loose_key(alias)
            previous = self.property_lookup.get(key)
            if previous is not None and previous != canonical:
                raise Unicode16BuildError(
                    f"property alias {alias!r} maps to both {previous!r} and {canonical!r}"
                )
            self.property_lookup[key] = canonical

    def add_value(self, property_name: str, canonical: str, *aliases: str) -> None:
        values = {alias for alias in aliases if alias}
        values.add(canonical)
        property_values = self.value_aliases.setdefault(property_name, {})
        property_values.setdefault(canonical, set()).update(values)
        lookups = self.value_lookup.setdefault(property_name, {})
        for alias in values:
            key = _loose_key(alias)
            previous = lookups.get(key)
            if previous is not None and previous != canonical:
                raise Unicode16BuildError(
                    f"{property_name} value alias {alias!r} maps to both "
                    f"{previous!r} and {canonical!r}"
                )
            lookups[key] = canonical

    def canonical_property(self, name: str) -> str:
        try:
            return self.property_lookup[_loose_key(name)]
        except KeyError as error:
            raise Unicode16BuildError(f"unknown Unicode property alias: {name!r}") from error

    def canonical_value(self, property_name: str, value: str) -> str:
        try:
            return self.value_lookup[property_name][_loose_key(value)]
        except KeyError as error:
            raise Unicode16BuildError(
                f"unknown value {value!r} for Unicode property {property_name!r}"
            ) from error

    def has_value_alias(self, property_name: str, value: str) -> bool:
        return _loose_key(value) in self.value_lookup.get(property_name, {})


@dataclass(frozen=True)
class BuildResult:
    unicode_version: str
    aliases: AliasCatalog
    general_categories: tuple[RangeValue, ...]
    general_category_default: str
    scripts: tuple[RangeValue, ...]
    script_default: str
    script_extensions: tuple[RangeValue, ...]
    grapheme_breaks: tuple[RangeValue, ...]
    grapheme_default: str
    indic_conjunct_breaks: tuple[RangeValue, ...]
    indic_conjunct_default: str
    combining_classes: tuple[RangeValue, ...]
    quick_checks: dict[str, tuple[RangeValue, ...]]
    binary_properties: dict[str, tuple[RangeSpan, ...]]
    string_properties: dict[str, tuple[Sequence, ...]]
    decompositions: dict[int, tuple[int, ...]]
    compositions: tuple[tuple[int, int, int], ...]
    v_mode_string_properties: tuple[str, ...]

    def counts(self) -> dict[str, int]:
        return {
            "code_points": CODE_POINT_LIMIT,
            "general_category_ranges": len(self.general_categories),
            "script_ranges": len(self.scripts),
            "script_extension_ranges": len(self.script_extensions),
            "grapheme_break_ranges": len(self.grapheme_breaks),
            "indic_conjunct_break_ranges": len(self.indic_conjunct_breaks),
            "combining_class_ranges": len(self.combining_classes),
            "quick_check_ranges": sum(len(ranges) for ranges in self.quick_checks.values()),
            "binary_properties": len(self.binary_properties),
            "binary_property_ranges": sum(
                len(spans) for spans in self.binary_properties.values()
            ),
            "string_properties": len(self.string_properties),
            "string_sequences": sum(
                len(sequences) for sequences in self.string_properties.values()
            ),
            "canonical_decompositions": len(self.decompositions),
            "canonical_compositions": len(self.compositions),
        }


def _load_aliases(data_root: Path) -> AliasCatalog:
    aliases = AliasCatalog.empty()
    for line_number, fields in _fields(data_root / "PropertyAliases.txt"):
        if len(fields) < 2:
            raise Unicode16BuildError(f"PropertyAliases.txt:{line_number}: expected 2+ fields")
        canonical = fields[1]
        aliases.add_property(canonical, *fields)

    for line_number, fields in _fields(data_root / "PropertyValueAliases.txt"):
        if len(fields) < 2:
            raise Unicode16BuildError(
                f"PropertyValueAliases.txt:{line_number}: expected 2+ fields"
            )
        property_name = aliases.canonical_property(fields[0])
        if property_name == "Canonical_Combining_Class":
            try:
                canonical = str(int(fields[1], 10))
            except ValueError as error:
                raise Unicode16BuildError(
                    f"PropertyValueAliases.txt:{line_number}: invalid ccc {fields[1]!r}"
                ) from error
        elif property_name in SHORT_CANONICAL_VALUE_PROPERTIES:
            canonical = fields[1]
        elif len(fields) >= 3:
            canonical = fields[2]
        else:
            canonical = fields[1]
        aliases.add_value(property_name, canonical, *fields[1:])

    for name in ("Any", "ASCII", "Assigned"):
        aliases.add_property(name, name)
    return aliases


def _load_unicode_data(
    data_root: Path,
    aliases: AliasCatalog,
) -> tuple[
    tuple[RangeValue, ...],
    tuple[RangeValue, ...],
    dict[int, tuple[int, ...]],
    tuple[RangeSpan, ...],
]:
    categories: list[RangeValue] = []
    combining_classes: list[RangeValue] = []
    decompositions: dict[int, tuple[int, ...]] = {}
    bidi_mirrored: list[RangeSpan] = []
    pending_range: tuple[int, str, int, bool] | None = None
    path = data_root / "UnicodeData.txt"

    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        fields = line.split(";")
        if len(fields) != 15:
            raise Unicode16BuildError(
                f"UnicodeData.txt:{line_number}: expected 15 fields, got {len(fields)}"
            )
        code_point = int(fields[0], 16)
        name = fields[1]
        category = fields[2]
        try:
            combining_class = int(fields[3], 10)
        except ValueError as error:
            raise Unicode16BuildError(
                f"UnicodeData.txt:{line_number}: invalid combining class {fields[3]!r}"
            ) from error
        if not 0 <= combining_class <= 255:
            raise Unicode16BuildError(
                f"UnicodeData.txt:{line_number}: combining class out of range"
            )
        mirrored_flag = fields[9]
        if mirrored_flag not in {"N", "Y"}:
            raise Unicode16BuildError(
                f"UnicodeData.txt:{line_number}: invalid Bidi_Mirrored flag {mirrored_flag!r}"
            )
        is_mirrored = mirrored_flag == "Y"
        try:
            aliases.canonical_value("General_Category", category)
        except Unicode16BuildError as error:
            raise Unicode16BuildError(f"UnicodeData.txt:{line_number}: {error}") from error

        if name.endswith(", First>"):
            if pending_range is not None:
                raise Unicode16BuildError(
                    f"UnicodeData.txt:{line_number}: nested First range"
                )
            pending_range = (code_point, category, combining_class, is_mirrored)
            continue
        if name.endswith(", Last>"):
            if pending_range is None:
                raise Unicode16BuildError(
                    f"UnicodeData.txt:{line_number}: Last without First"
                )
            first, first_category, first_combining, first_mirrored = pending_range
            if (
                first_category != category
                or first_combining != combining_class
                or first_mirrored != is_mirrored
            ):
                raise Unicode16BuildError(
                    f"UnicodeData.txt:{line_number}: inconsistent First/Last range"
                )
            if code_point < first:
                raise Unicode16BuildError(
                    f"UnicodeData.txt:{line_number}: reversed First/Last range"
                )
            categories.append((first, code_point, category))
            if combining_class:
                combining_classes.append((first, code_point, combining_class))
            if is_mirrored:
                bidi_mirrored.append((first, code_point))
            pending_range = None
            continue

        if pending_range is not None:
            raise Unicode16BuildError(
                f"UnicodeData.txt:{line_number}: character inside First/Last range"
            )
        categories.append((code_point, code_point, category))
        if combining_class:
            combining_classes.append((code_point, code_point, combining_class))
        if is_mirrored:
            bidi_mirrored.append((code_point, code_point))
        decomposition = fields[5]
        if decomposition and not decomposition.startswith("<"):
            try:
                mapping = tuple(int(item, 16) for item in decomposition.split())
            except ValueError as error:
                raise Unicode16BuildError(
                    f"UnicodeData.txt:{line_number}: invalid canonical decomposition"
                ) from error
            if not mapping:
                raise Unicode16BuildError(
                    f"UnicodeData.txt:{line_number}: empty canonical decomposition"
                )
            decompositions[code_point] = mapping

    if pending_range is not None:
        raise Unicode16BuildError("UnicodeData.txt: unterminated First range")
    return (
        _merge_value_ranges(categories, "General_Category"),
        _merge_value_ranges(combining_classes, "Canonical_Combining_Class"),
        decompositions,
        _merge_spans(bidi_mirrored, "Bidi_Mirrored"),
    )


def _load_script_data(
    data_root: Path,
    aliases: AliasCatalog,
) -> tuple[tuple[RangeValue, ...], tuple[RangeValue, ...]]:
    scripts: list[RangeValue] = []
    for line_number, fields in _fields(data_root / "Scripts.txt"):
        if len(fields) < 2:
            raise Unicode16BuildError(f"Scripts.txt:{line_number}: expected 2 fields")
        first, last = _parse_range(fields[0], f"Scripts.txt:{line_number}")
        value = aliases.canonical_value("Script", fields[1])
        scripts.append((first, last, value))

    extensions: list[RangeValue] = []
    for line_number, fields in _fields(data_root / "ScriptExtensions.txt"):
        if len(fields) < 2:
            raise Unicode16BuildError(
                f"ScriptExtensions.txt:{line_number}: expected 2 fields"
            )
        first, last = _parse_range(fields[0], f"ScriptExtensions.txt:{line_number}")
        values = tuple(
            sorted({aliases.canonical_value("Script", item) for item in fields[1].split()})
        )
        if not values:
            raise Unicode16BuildError(
                f"ScriptExtensions.txt:{line_number}: empty Script_Extensions set"
            )
        extensions.append((first, last, values))

    return (
        _merge_value_ranges(scripts, "Script"),
        _merge_value_ranges(extensions, "Script_Extensions"),
    )


def _load_grapheme_breaks(
    data_root: Path,
    aliases: AliasCatalog,
) -> tuple[RangeValue, ...]:
    ranges: list[RangeValue] = []
    for line_number, fields in _fields(
        data_root / "auxiliary" / "GraphemeBreakProperty.txt"
    ):
        if len(fields) < 2:
            raise Unicode16BuildError(
                f"GraphemeBreakProperty.txt:{line_number}: expected 2 fields"
            )
        first, last = _parse_range(
            fields[0], f"GraphemeBreakProperty.txt:{line_number}"
        )
        value = aliases.canonical_value("Grapheme_Cluster_Break", fields[1])
        ranges.append((first, last, value))
    return _merge_value_ranges(ranges, "Grapheme_Cluster_Break")


def _load_indic_conjunct_breaks(
    data_root: Path,
    aliases: AliasCatalog,
) -> tuple[RangeValue, ...]:
    ranges: list[RangeValue] = []
    for line_number, fields in _fields(data_root / "DerivedCoreProperties.txt"):
        if len(fields) != 3 or aliases.canonical_property(fields[1]) != "Indic_Conjunct_Break":
            continue
        first, last = _parse_range(
            fields[0], f"DerivedCoreProperties.txt:{line_number}"
        )
        value = aliases.canonical_value("Indic_Conjunct_Break", fields[2])
        ranges.append((first, last, value))
    if not ranges:
        raise Unicode16BuildError("Indic_Conjunct_Break data is missing")
    return _merge_value_ranges(ranges, "Indic_Conjunct_Break")


def _load_quick_checks(
    data_root: Path,
    aliases: AliasCatalog,
) -> dict[str, tuple[RangeValue, ...]]:
    ranges: dict[str, list[RangeValue]] = {
        name: [] for name in QUICK_CHECK_PROPERTIES
    }
    for line_number, fields in _fields(data_root / "DerivedNormalizationProps.txt"):
        if len(fields) != 3:
            continue
        property_name = aliases.canonical_property(fields[1])
        if property_name not in ranges:
            continue
        first, last = _parse_range(
            fields[0], f"DerivedNormalizationProps.txt:{line_number}"
        )
        value = aliases.canonical_value(property_name, fields[2])
        ranges[property_name].append((first, last, value))
    return {
        name: _merge_value_ranges(values, name)
        for name, values in sorted(ranges.items())
    }


def _load_binary_properties(
    data_root: Path,
    aliases: AliasCatalog,
    general_categories: Sequence[RangeValue],
    bidi_mirrored: Sequence[RangeSpan],
) -> dict[str, tuple[RangeSpan, ...]]:
    raw: dict[str, list[RangeSpan]] = defaultdict(list)
    paths = (
        data_root / "PropList.txt",
        data_root / "DerivedCoreProperties.txt",
        data_root / "DerivedNormalizationProps.txt",
        data_root / "emoji" / "emoji-data.txt",
    )
    for path in paths:
        for line_number, fields in _fields(path):
            if len(fields) != 2:
                continue
            first, last = _parse_range(fields[0], f"{path.name}:{line_number}")
            property_name = aliases.canonical_property(fields[1])
            raw[property_name].append((first, last))

    binary = {
        name: _merge_spans(spans, name)
        for name, spans in sorted(raw.items())
    }
    if "Bidi_Mirrored" in binary:
        raise Unicode16BuildError("Bidi_Mirrored unexpectedly came from a range file")
    binary["Bidi_Mirrored"] = _merge_spans(bidi_mirrored, "Bidi_Mirrored")
    binary["Any"] = ((0, CODE_POINT_MAX),)
    binary["ASCII"] = ((0, 0x7F),)
    assigned = _merge_spans(
        [(first, last) for first, last, value in general_categories if value != "Cn"],
        "Assigned",
    )
    binary["Assigned"] = assigned
    for name in ("Any", "ASCII", "Assigned"):
        aliases.add_property(name, name)
    return dict(sorted(binary.items()))


def _load_string_properties(
    data_root: Path,
    aliases: AliasCatalog,
) -> tuple[dict[str, tuple[Sequence, ...]], tuple[str, ...]]:
    raw: dict[str, set[Sequence]] = defaultdict(set)
    for relative in ("emoji-sequences.txt", "emoji-zwj-sequences.txt"):
        path = data_root / "emoji" / relative
        for line_number, fields in _fields(path):
            if len(fields) < 2:
                raise Unicode16BuildError(f"{relative}:{line_number}: expected 2 fields")
            tokens = fields[0].split()
            if not tokens:
                raise Unicode16BuildError(f"{relative}:{line_number}: empty sequence")
            expanded: list[Sequence] = []
            for token in tokens:
                first, last = _parse_range(token, f"{relative}:{line_number}")
                if first != last:
                    if len(tokens) != 1:
                        raise Unicode16BuildError(
                            f"{relative}:{line_number}: ranged token in a multi-code-point sequence"
                        )
                    expanded.extend((code_point,) for code_point in range(first, last + 1))
                else:
                    expanded.append((first,))
            if len(tokens) == 1 and len(expanded) > 1:
                sequences = expanded
            else:
                sequence = tuple(token[0] for token in expanded)
                for code_point in sequence:
                    if 0xD800 <= code_point <= 0xDFFF:
                        raise Unicode16BuildError(
                            f"{relative}:{line_number}: sequence contains a surrogate"
                        )
                sequences = [sequence]
            for sequence in sequences:
                if not sequence:
                    raise Unicode16BuildError(f"{relative}:{line_number}: empty sequence")
                raw[fields[1]].add(sequence)

    for property_name in raw:
        aliases.add_property(property_name, property_name)
    aliases.add_property("RGI_Emoji", "RGI_Emoji")
    for required in REQUIRED_V_MODE_STRING_PROPERTIES[:-1]:
        if required not in raw:
            raise Unicode16BuildError(f"required v-mode string property is missing: {required}")
    raw["RGI_Emoji"] = {
        sequence for sequences in raw.values() for sequence in sequences
    }
    string_properties = {
        name: tuple(sorted(sequences))
        for name, sequences in sorted(raw.items())
    }
    for name, sequences in string_properties.items():
        if not sequences:
            raise Unicode16BuildError(f"string property {name} has no sequences")
    return string_properties, REQUIRED_V_MODE_STRING_PROPERTIES


def _load_compositions(
    data_root: Path,
    aliases: AliasCatalog,
    decompositions: dict[int, tuple[int, ...]],
    binary_properties: dict[str, tuple[RangeSpan, ...]],
) -> tuple[tuple[int, int, int], ...]:
    exclusion_spans = binary_properties.get("Full_Composition_Exclusion")
    if exclusion_spans is None:
        raise Unicode16BuildError("Full_Composition_Exclusion data is missing")

    primary_exclusions: list[RangeSpan] = []
    for line_number, fields in _fields(data_root / "CompositionExclusions.txt"):
        if len(fields) < 1:
            continue
        primary_exclusions.append(
            _parse_range(fields[0], f"CompositionExclusions.txt:{line_number}")
        )
    for span in primary_exclusions:
        for code_point in range(span[0], span[1] + 1):
            if not _span_contains(exclusion_spans, code_point):
                raise Unicode16BuildError(
                    f"CompositionExclusions.txt entry U+{code_point:04X} is not listed in "
                    "Full_Composition_Exclusion"
                )

    compositions: dict[tuple[int, int], int] = {}
    for code_point, mapping in sorted(decompositions.items()):
        if len(mapping) != 2 or _span_contains(exclusion_spans, code_point):
            continue
        pair = (mapping[0], mapping[1])
        previous = compositions.get(pair)
        if previous is not None and previous != code_point:
            raise Unicode16BuildError(
                f"conflicting canonical compositions for "
                f"U+{pair[0]:04X} U+{pair[1]:04X}: U+{previous:04X} and U+{code_point:04X}"
            )
        compositions[pair] = code_point
    return tuple(
        (first, second, composite)
        for (first, second), composite in sorted(compositions.items())
    )


def build_tables(input_manifest: InputManifest) -> BuildResult:
    """Parse all pinned inputs into canonical, sorted lookup tables."""
    pinned_paths = {pin.path for pin in input_manifest.sources}
    missing = sorted(REQUIRED_BUILD_INPUT_PATHS - pinned_paths)
    if missing:
        raise Unicode16BuildError(
            "input manifest is missing required UCD source pins: " + ", ".join(missing)
        )

    data_root = input_manifest.data_root
    aliases = _load_aliases(data_root)
    (
        general_categories,
        combining_classes,
        decompositions,
        bidi_mirrored,
    ) = _load_unicode_data(data_root, aliases)
    scripts, script_extensions = _load_script_data(data_root, aliases)
    grapheme_breaks = _load_grapheme_breaks(data_root, aliases)
    indic_conjunct_breaks = _load_indic_conjunct_breaks(data_root, aliases)
    quick_checks = _load_quick_checks(data_root, aliases)
    binary_properties = _load_binary_properties(
        data_root, aliases, general_categories, bidi_mirrored
    )
    string_properties, v_mode_properties = _load_string_properties(data_root, aliases)
    compositions = _load_compositions(
        data_root, aliases, decompositions, binary_properties
    )

    for required in (
        "Alphabetic",
        "Bidi_Mirrored",
        "Emoji",
        "Extended_Pictographic",
        "Full_Composition_Exclusion",
        "Grapheme_Extend",
        "Regional_Indicator",
        "White_Space",
    ):
        if required not in binary_properties:
            raise Unicode16BuildError(f"required binary property is missing: {required}")
    for required in (
        "General_Category",
        "Script",
        "Script_Extensions",
        "Grapheme_Cluster_Break",
        "Indic_Conjunct_Break",
        "Canonical_Combining_Class",
    ):
        if required not in aliases.property_aliases:
            raise Unicode16BuildError(f"required property alias is missing: {required}")

    return BuildResult(
        unicode_version=UNICODE_VERSION,
        aliases=aliases,
        general_categories=general_categories,
        general_category_default="Cn",
        scripts=scripts,
        script_default="Unknown",
        script_extensions=script_extensions,
        grapheme_breaks=grapheme_breaks,
        grapheme_default="Other",
        indic_conjunct_breaks=indic_conjunct_breaks,
        indic_conjunct_default="None",
        combining_classes=combining_classes,
        quick_checks=quick_checks,
        binary_properties=binary_properties,
        string_properties=string_properties,
        decompositions=decompositions,
        compositions=compositions,
        v_mode_string_properties=v_mode_properties,
    )
