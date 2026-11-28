"""Read and query Kovar's generated Unicode 16.0.0 tables without dependencies."""

from __future__ import annotations

from bisect import bisect_right
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Sequence


TABLES_JSON = "unicode16_tables.json"
TABLES_HEADER = "unicode16_tables.h"
OUTPUT_MANIFEST = "unicode16_manifest.json"
REQUIRED_TABLE_ARTIFACTS = frozenset({TABLES_JSON, TABLES_HEADER})
CODE_POINT_LIMIT = 0x110000
GENERAL_CATEGORY_GROUPS = {
    "C": frozenset({"Cc", "Cf", "Cn", "Co", "Cs"}),
    "L": frozenset({"Ll", "Lm", "Lo", "Lt", "Lu"}),
    "LC": frozenset({"Ll", "Lt", "Lu"}),
    "M": frozenset({"Mc", "Me", "Mn"}),
    "N": frozenset({"Nd", "Nl", "No"}),
    "P": frozenset({"Pc", "Pd", "Pe", "Pf", "Pi", "Po", "Ps"}),
    "S": frozenset({"Sc", "Sk", "Sm", "So"}),
    "Z": frozenset({"Zl", "Zp", "Zs"}),
}
HANGUL_S_BASE = 0xAC00
HANGUL_L_BASE = 0x1100
HANGUL_V_BASE = 0x1161
HANGUL_T_BASE = 0x11A7
HANGUL_L_COUNT = 19
HANGUL_V_COUNT = 21
HANGUL_T_COUNT = 28
HANGUL_N_COUNT = 588
HANGUL_S_COUNT = 11172


class Unicode16LookupError(RuntimeError):
    """Raised when generated tables are missing or inconsistent."""


def _loose_key(value: str) -> str:
    return "".join(char for char in value if char not in " \t\r\n_-").casefold()


def _digest_lines(entries: Iterable[tuple[str, str]]) -> str:
    payload = "".join(f"{digest}  {path}\n" for path, digest in sorted(entries))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _artifact_records(manifest: dict[str, Any]) -> dict[str, tuple[str, int]]:
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        raise Unicode16LookupError("manifest artifacts must be an array")
    records: dict[str, tuple[str, int]] = {}
    for index, artifact in enumerate(artifacts):
        if not isinstance(artifact, dict):
            raise Unicode16LookupError(f"manifest artifacts[{index}] must be an object")
        name = artifact.get("path")
        if not isinstance(name, str) or not name:
            raise Unicode16LookupError(
                f"manifest artifacts[{index}].path must be a non-empty string"
            )
        if name not in REQUIRED_TABLE_ARTIFACTS:
            raise Unicode16LookupError(f"unexpected manifest artifact: {name!r}")
        if name in records:
            raise Unicode16LookupError(f"duplicate manifest artifact: {name!r}")
        digest = artifact.get("sha256")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
        ):
            raise Unicode16LookupError(
                f"manifest artifact {name!r} has invalid SHA-256"
            )
        size = artifact.get("bytes")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise Unicode16LookupError(
                f"manifest artifact {name!r} has invalid byte size"
            )
        records[name] = (digest, size)

    missing = sorted(REQUIRED_TABLE_ARTIFACTS - records.keys())
    if missing:
        raise Unicode16LookupError(
            "manifest is missing required table artifacts: " + ", ".join(missing)
        )
    return records


def _range_index(ranges: Sequence[Sequence[object]]) -> tuple[list[int], list[Sequence[object]]]:
    ordered = sorted(ranges, key=lambda item: int(item[0]))
    return [int(item[0]) for item in ordered], ordered


class Unicode16Tables:
    """In-memory reader for the deterministic table set and its manifest."""

    def __init__(self, directory: Path | str, *, verify_digest: bool = True) -> None:
        self.directory = Path(directory).resolve()
        try:
            manifest_payload = (self.directory / OUTPUT_MANIFEST).read_bytes()
            self.manifest = json.loads(
                manifest_payload.decode("utf-8")
            )
            if not isinstance(self.manifest, dict):
                raise Unicode16LookupError("manifest must contain an object")
            if self.manifest.get("format") != "kovar.unicode16.manifest":
                raise Unicode16LookupError("unexpected manifest format")

            records = _artifact_records(self.manifest)
            payloads: dict[str, bytes] = {}
            digests: dict[str, str] = {}
            for name in (TABLES_JSON, TABLES_HEADER):
                payload = (self.directory / name).read_bytes()
                digest = hashlib.sha256(payload).hexdigest()
                expected_digest, expected_size = records[name]
                if digest != expected_digest:
                    raise Unicode16LookupError(f"artifact SHA-256 mismatch: {name}")
                if len(payload) != expected_size:
                    raise Unicode16LookupError(f"artifact size mismatch: {name}")
                payloads[name] = payload
                digests[name] = digest

            self._dataset_sha256 = _digest_lines(digests.items())
            if verify_digest:
                expected = self.manifest.get("dataset_sha256")
                if self._dataset_sha256 != expected:
                    raise Unicode16LookupError(
                        "dataset SHA-256 mismatch: "
                        f"expected {expected}, got {self._dataset_sha256}"
                    )

            self.document = json.loads(payloads[TABLES_JSON].decode("utf-8"))
        except Unicode16LookupError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise Unicode16LookupError(f"cannot load Unicode 16 tables: {error}") from error
        if not isinstance(self.document, dict):
            raise Unicode16LookupError("tables must contain an object")
        if self.document.get("format") != "kovar.unicode16.tables":
            raise Unicode16LookupError("unexpected tables format")
        if self.document.get("unicode_version") != "16.0.0":
            raise Unicode16LookupError("tables are not Unicode 16.0.0")

        self.properties: dict[str, dict[str, object]] = self.document["properties"]
        self.binary_properties: dict[str, list[list[int]]] = self.document[
            "binary_properties"
        ]
        self.string_properties: dict[str, list[list[int]]] = self.document[
            "string_properties"
        ]
        self._range_indexes: dict[str, tuple[list[int], list[Sequence[object]]]] = {}
        for name, table in self.properties.items():
            self._range_indexes[name] = _range_index(table["ranges"])
        self._binary_indexes: dict[str, tuple[list[int], list[list[int]]]] = {}
        for name, spans in self.binary_properties.items():
            ordered = sorted(spans)
            self._binary_indexes[name] = (
                [int(span[0]) for span in ordered],
                ordered,
            )

        self._property_aliases: dict[str, set[str]] = {
            name: set(values)
            for name, values in self.document["aliases"]["properties"].items()
        }
        self._property_lookup: dict[str, str] = {}
        for canonical, values in self._property_aliases.items():
            for alias in values:
                key = _loose_key(alias)
                previous = self._property_lookup.get(key)
                if previous is not None and previous != canonical:
                    raise Unicode16LookupError(
                        f"ambiguous property alias {alias!r}: "
                        f"{previous!r} and {canonical!r}"
                    )
                self._property_lookup[key] = canonical
        self._value_aliases: dict[str, dict[str, set[str]]] = {
            name: {
                canonical: set(values)
                for canonical, values in value_map.items()
            }
            for name, value_map in self.document["aliases"]["values"].items()
        }
        self._value_lookup: dict[str, dict[str, str]] = {}
        for property_name, value_map in self._value_aliases.items():
            lookup: dict[str, str] = {}
            for canonical, values in value_map.items():
                for alias in values:
                    key = _loose_key(alias)
                    previous = lookup.get(key)
                    if previous is not None and previous != canonical:
                        raise Unicode16LookupError(
                            f"ambiguous {property_name} value alias {alias!r}: "
                            f"{previous!r} and {canonical!r}"
                        )
                    lookup[key] = canonical
            self._value_lookup[property_name] = lookup

        self._sequence_sets: dict[str, frozenset[tuple[int, ...]]] = {
            name: frozenset(tuple(sequence) for sequence in sequences)
            for name, sequences in self.string_properties.items()
        }
        decomposition_names = self.document["normalization"]["decompositions"]
        self._decompositions = {
            int(code_point): tuple(mapping)
            for code_point, mapping in decomposition_names
        }
        self._compositions = {
            (int(first), int(second)): int(composite)
            for first, second, composite in self.document["normalization"]["compositions"]
        }
        self._decomposition_cache: dict[int, tuple[int, ...]] = {}

    @property
    def dataset_sha256(self) -> str:
        return self._dataset_sha256

    def recompute_dataset_digest(self) -> str:
        """Return the digest of the table artifacts loaded and verified at open."""
        return self._dataset_sha256

    def canonical_property(self, name: str) -> str:
        if not isinstance(name, str):
            raise TypeError("Unicode property name must be a string")
        try:
            return self._property_lookup[_loose_key(name)]
        except KeyError as error:
            raise KeyError(f"unknown Unicode property alias: {name!r}") from error

    def property_aliases(self, name: str) -> tuple[str, ...]:
        canonical = self.canonical_property(name)
        return tuple(sorted(self._property_aliases[canonical]))

    def canonical_value(self, property_name: str, value: str) -> str:
        canonical_property = self.canonical_property(property_name)
        lookup_property = (
            "Script" if canonical_property == "Script_Extensions" else canonical_property
        )
        try:
            return self._value_lookup[lookup_property][_loose_key(value)]
        except KeyError as error:
            if canonical_property in self.binary_properties:
                key = _loose_key(value)
                if key in {"y", "yes", "t", "true"}:
                    return "Yes"
                if key in {"n", "no", "f", "false"}:
                    return "No"
            raise KeyError(
                f"unknown value {value!r} for Unicode property {property_name!r}"
            ) from error

    def is_binary_property(self, property_name: str) -> bool:
        return self.canonical_property(property_name) in self.binary_properties

    def is_string_property(self, property_name: str) -> bool:
        return self.canonical_property(property_name) in self.string_properties

    def _check_code_point(self, code_point: int) -> int:
        if not isinstance(code_point, int) or isinstance(code_point, bool):
            raise TypeError("code point must be an integer")
        if not 0 <= code_point < CODE_POINT_LIMIT:
            raise ValueError(f"code point out of range: {code_point!r}")
        return code_point

    def _range_value(self, property_name: str, code_point: int) -> object:
        starts, ranges = self._range_indexes[property_name]
        index = bisect_right(starts, code_point) - 1
        if index >= 0 and code_point <= int(ranges[index][1]):
            return ranges[index][2]
        return self.properties[property_name]["default"]

    def _binary_member(self, property_name: str, code_point: int) -> bool:
        starts, spans = self._binary_indexes[property_name]
        index = bisect_right(starts, code_point) - 1
        return index >= 0 and code_point <= int(spans[index][1])

    def combining_class(self, code_point: int) -> int:
        return int(self._range_value("Canonical_Combining_Class", self._check_code_point(code_point)))

    def general_category(self, code_point: int) -> str:
        return str(self._range_value("General_Category", self._check_code_point(code_point)))

    def script(self, code_point: int) -> str:
        return str(self._range_value("Script", self._check_code_point(code_point)))

    def script_extensions(self, code_point: int) -> tuple[str, ...]:
        code_point = self._check_code_point(code_point)
        value = self._range_value("Script_Extensions", code_point)
        if isinstance(value, list):
            return tuple(value)
        return (self.script(code_point),)

    def grapheme_cluster_break(self, code_point: int) -> str:
        return str(
            self._range_value(
                "Grapheme_Cluster_Break", self._check_code_point(code_point)
            )
        )

    def indic_conjunct_break(self, code_point: int) -> str:
        return str(
            self._range_value(
                "Indic_Conjunct_Break", self._check_code_point(code_point)
            )
        )

    def quick_check(self, property_name: str, code_point: int) -> str:
        canonical = self.canonical_property(property_name)
        if canonical not in ("NFC_Quick_Check", "NFD_Quick_Check",
                             "NFKC_Quick_Check", "NFKD_Quick_Check"):
            raise KeyError(f"not a normalization quick-check property: {property_name!r}")
        return str(self._range_value(canonical, self._check_code_point(code_point)))

    def property_value(self, code_point: int, property_name: str) -> object:
        code_point = self._check_code_point(code_point)
        canonical = self.canonical_property(property_name)
        if canonical == "Script_Extensions":
            return self.script_extensions(code_point)
        if canonical in self.properties:
            return self._range_value(canonical, code_point)
        if canonical in self.binary_properties:
            return self._binary_member(canonical, code_point)
        if canonical in self.string_properties:
            raise TypeError(
                f"{canonical} is a property of strings; use matches_string()"
            )
        raise KeyError(f"unsupported Unicode property: {property_name!r}")

    def matches_code_point(
        self,
        code_point: int,
        property_name: str,
        value: str | None = None,
    ) -> bool:
        code_point = self._check_code_point(code_point)
        if value is None and isinstance(property_name, str):
            for separator in ("=", ":"):
                if separator in property_name:
                    property_name, value = (
                        part.strip() for part in property_name.split(separator, 1)
                    )
                    break
        canonical = self.canonical_property(property_name)
        if canonical in self.string_properties:
            raise TypeError(
                f"{canonical} is a property of strings; use matches_string()"
            )
        if canonical in self.binary_properties:
            if value is None:
                return self._binary_member(canonical, code_point)
            canonical_binary = self.canonical_value(canonical, value)
            if canonical_binary == "Yes":
                return self._binary_member(canonical, code_point)
            if canonical_binary == "No":
                return not self._binary_member(canonical, code_point)
            raise KeyError(
                f"binary property {canonical!r} cannot use value {value!r}"
            )
        if value is None:
            raise ValueError(f"property {property_name!r} requires a value")

        canonical_value = self.canonical_value(canonical, value)
        if canonical == "General_Category":
            actual = self.general_category(code_point)
            group = GENERAL_CATEGORY_GROUPS.get(canonical_value)
            return actual in group if group is not None else actual == canonical_value
        if canonical == "Canonical_Combining_Class":
            return self.combining_class(code_point) == int(canonical_value)
        if canonical == "Script_Extensions":
            return canonical_value in self.script_extensions(code_point)
        if canonical == "Script":
            return self.script(code_point) == canonical_value
        return self._range_value(canonical, code_point) == canonical_value

    def string_sequences(self, property_name: str) -> frozenset[tuple[int, ...]]:
        canonical = self.canonical_property(property_name)
        try:
            return self._sequence_sets[canonical]
        except KeyError as error:
            raise KeyError(f"not a property of strings: {property_name!r}") from error

    def matches_string(self, text: str, property_name: str) -> bool:
        if not isinstance(text, str):
            raise TypeError("property-of-strings matching requires a string")
        sequence = tuple(ord(char) for char in text)
        return sequence in self.string_sequences(property_name)

    def _decompose_code_point(self, code_point: int) -> tuple[int, ...]:
        cached = self._decomposition_cache.get(code_point)
        if cached is not None:
            return cached
        if HANGUL_S_BASE <= code_point < HANGUL_S_BASE + HANGUL_S_COUNT:
            syllable_index = code_point - HANGUL_S_BASE
            leading = HANGUL_L_BASE + syllable_index // HANGUL_N_COUNT
            vowel = HANGUL_V_BASE + (syllable_index % HANGUL_N_COUNT) // HANGUL_T_COUNT
            trailing_index = syllable_index % HANGUL_T_COUNT
            if trailing_index:
                result = (leading, vowel, HANGUL_T_BASE + trailing_index)
            else:
                result = (leading, vowel)
        else:
            direct = self._decompositions.get(code_point)
            if direct is None:
                result = (code_point,)
            else:
                expanded: list[int] = []
                for part in direct:
                    expanded.extend(self._decompose_code_point(part))
                result = tuple(expanded)
        self._decomposition_cache[code_point] = result
        return result

    def _canonically_ordered_decomposition(self, text: str) -> list[int]:
        result: list[int] = []
        for char in text:
            for code_point in self._decompose_code_point(ord(char)):
                combining_class = self.combining_class(code_point)
                result.append(code_point)
                if combining_class:
                    index = len(result) - 1
                    while index > 0:
                        previous_class = self.combining_class(result[index - 1])
                        if previous_class == 0 or previous_class <= combining_class:
                            break
                        result[index - 1], result[index] = (
                            result[index],
                            result[index - 1],
                        )
                        index -= 1
        return result

    @staticmethod
    def _compose_hangul(first: int, second: int) -> int | None:
        leading_index = first - HANGUL_L_BASE
        if 0 <= leading_index < HANGUL_L_COUNT:
            vowel_index = second - HANGUL_V_BASE
            if 0 <= vowel_index < HANGUL_V_COUNT:
                return (
                    HANGUL_S_BASE
                    + (leading_index * HANGUL_V_COUNT + vowel_index)
                    * HANGUL_T_COUNT
                )
        syllable_index = first - HANGUL_S_BASE
        if (
            0 <= syllable_index < HANGUL_S_COUNT
            and syllable_index % HANGUL_T_COUNT == 0
        ):
            trailing_index = second - HANGUL_T_BASE
            if 0 < trailing_index < HANGUL_T_COUNT:
                return first + trailing_index
        return None

    def _compose_pair(self, first: int, second: int) -> int | None:
        hangul = self._compose_hangul(first, second)
        if hangul is not None:
            return hangul
        return self._compositions.get((first, second))

    def nfc(self, text: str) -> str:
        """Return the NFC normalization of ``text`` using the generated tables."""
        if not isinstance(text, str):
            raise TypeError("NFC input must be a string")
        ordered = self._canonically_ordered_decomposition(text)
        result: list[int] = []
        starter_position = -1
        starter = -1
        last_combining_class = 0
        for code_point in ordered:
            combining_class = self.combining_class(code_point)
            if starter_position >= 0 and (
                last_combining_class < combining_class or last_combining_class == 0
            ):
                composite = self._compose_pair(starter, code_point)
                if composite is not None:
                    result[starter_position] = composite
                    starter = composite
                    continue
            if combining_class == 0:
                starter = code_point
                starter_position = len(result)
            last_combining_class = combining_class
            result.append(code_point)
        return "".join(chr(code_point) for code_point in result)

    def grapheme_boundaries(self, text: str) -> list[int]:
        """Return Extended Grapheme Cluster boundaries as code-point offsets."""
        if not isinstance(text, str):
            raise TypeError("grapheme segmentation input must be a string")
        code_points = [ord(char) for char in text]
        if not code_points:
            return [0]
        breaks = [0]
        for index in range(1, len(code_points)):
            if self._grapheme_break_between(code_points, index):
                breaks.append(index)
        breaks.append(len(code_points))
        return breaks

    def _grapheme_break_between(self, code_points: list[int], index: int) -> bool:
        left = self.grapheme_cluster_break(code_points[index - 1])
        right = self.grapheme_cluster_break(code_points[index])
        controls = {"Control", "CR", "LF"}
        if left == "CR" and right == "LF":
            return False
        if left in controls or right in controls:
            return True
        if left == "L" and right in {"L", "V", "LV", "LVT"}:
            return False
        if left in {"LV", "V"} and right in {"V", "T"}:
            return False
        if left in {"LVT", "T"} and right == "T":
            return False
        if right in {"Extend", "ZWJ", "SpacingMark"}:
            return False
        if left == "Prepend":
            return False
        if self._indic_conjunct_no_break(code_points, index):
            return False
        if right == "Regional_Indicator":
            regional_indicator_count = 0
            cursor = index - 1
            while cursor >= 0 and self.grapheme_cluster_break(code_points[cursor]) == "Regional_Indicator":
                regional_indicator_count += 1
                cursor -= 1
            if regional_indicator_count % 2 == 1:
                return False
        if (
            left == "ZWJ"
            and self._binary_member("Extended_Pictographic", code_points[index])
        ):
            cursor = index - 2
            while cursor >= 0 and self.grapheme_cluster_break(code_points[cursor]) == "Extend":
                cursor -= 1
            if cursor >= 0 and self._binary_member(
                "Extended_Pictographic", code_points[cursor]
            ):
                return False
        return True

    def _indic_conjunct_no_break(
        self, code_points: list[int], index: int
    ) -> bool:
        if self.indic_conjunct_break(code_points[index]) != "Consonant":
            return False
        saw_linker = False
        cursor = index - 1
        while cursor >= 0:
            value = self.indic_conjunct_break(code_points[cursor])
            if value == "Linker":
                saw_linker = True
                cursor -= 1
                continue
            if value == "Extend":
                cursor -= 1
                continue
            if value == "Consonant" and saw_linker:
                return True
            return False
        return False
