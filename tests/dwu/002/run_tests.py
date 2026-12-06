#!/usr/bin/env python3
"""Acceptance tests for Kova's pinned Unicode 16.0.0 table pipeline."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


sys.dont_write_bytecode = True

TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[2]
TOOL_DIR = REPO_ROOT / "tools" / "unicode16"
GENERATOR = TOOL_DIR / "generate.py"
INPUT_MANIFEST = TOOL_DIR / "UNICODE16_INPUT_MANIFEST.json"
DATA_ROOT = TOOL_DIR / "data" / "16.0.0"
GOLDEN = TEST_DIR / "golden"
FIXTURE = TEST_DIR / "fixtures" / "edge_cases.json"
GOLDEN_MANIFEST = GOLDEN / "unicode16_manifest.json"
OUTPUT_NAMES = {
    "unicode16_tables.h",
    "unicode16_tables.json",
    "unicode16_manifest.json",
}
GOLDEN_NAMES = {"unicode16_tables.json", "unicode16_manifest.json"}

if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from lookup import Unicode16LookupError, Unicode16Tables  # noqa: E402
from unicode16gen import ManifestError, load_input_manifest  # noqa: E402
from unicode16gen.emit import _write_read_only  # noqa: E402


def digest_lines(entries: list[tuple[str, str]]) -> str:
    payload = "".join(f"{digest}  {path}\n" for path, digest in sorted(entries))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def code_points(fields: list[str]) -> tuple[int, ...]:
    return tuple(int(field, 16) for field in fields)


def text_from_hex(fields: list[str]) -> str:
    return "".join(chr(code_point) for code_point in code_points(fields))


class Unicode16Acceptance(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        cls.golden_manifest = json.loads(GOLDEN_MANIFEST.read_text(encoding="utf-8"))
        cls.temporary = tempfile.TemporaryDirectory(
            prefix="kova-unicode16-dwu002-"
        )
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.temp = Path(cls.temporary.name)

        shuffled_manifest = json.loads(INPUT_MANIFEST.read_text(encoding="utf-8"))
        shuffled_manifest["data_root"] = str(DATA_ROOT.resolve())
        shuffled_manifest["sources"] = list(reversed(shuffled_manifest["sources"]))
        cls.shuffled_manifest = cls.temp / "shuffled-input-manifest.json"
        cls.shuffled_manifest.write_text(
            json.dumps(shuffled_manifest, indent=1) + "\n",
            encoding="utf-8",
        )

        cls.generated: dict[str, tuple[Path, dict[str, bytes]]] = {}
        cls.generated["primary"] = cls.generate(
            "primary", "1", INPUT_MANIFEST
        )
        cls.generated["repeat"] = cls.generate(
            "repeat", "987654", INPUT_MANIFEST
        )
        cls.generated["shuffled"] = cls.generate(
            "shuffled", "random", cls.shuffled_manifest
        )
        cls.tables = Unicode16Tables(cls.generated["primary"][0])

    @classmethod
    def generate(
        cls,
        label: str,
        hash_seed: str,
        manifest: Path,
    ) -> tuple[Path, dict[str, bytes]]:
        output_dir = cls.temp / label
        environment = os.environ.copy()
        environment["PYTHONHASHSEED"] = hash_seed
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        completed = subprocess.run(
            [
                sys.executable,
                "-B",
                str(GENERATOR),
                "--input-manifest",
                str(manifest),
                "--output-dir",
                str(output_dir),
            ],
            cwd=REPO_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            raise AssertionError(
                f"generator failed for {label}:\n{completed.stdout}\n{completed.stderr}"
            )
        names = {path.name for path in output_dir.iterdir()}
        if names != OUTPUT_NAMES:
            raise AssertionError(f"unexpected outputs for {label}: {sorted(names)}")
        payloads = {
            path.name: path.read_bytes()
            for path in sorted(output_dir.iterdir())
        }
        return output_dir, payloads

    def test_pinned_manifest_hashes(self) -> None:
        document = json.loads(INPUT_MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(document["unicode_version"], "16.0.0")
        self.assertEqual(document["schema_version"], 1)
        self.assertEqual(len(document["archive"]["sha256"]), 64)
        self.assertEqual(len(document["sources"]), 17)

        required = {
            "UnicodeData.txt",
            "PropertyAliases.txt",
            "PropertyValueAliases.txt",
            "PropList.txt",
            "DerivedCoreProperties.txt",
            "DerivedNormalizationProps.txt",
            "Scripts.txt",
            "ScriptExtensions.txt",
            "CompositionExclusions.txt",
            "NormalizationTest.txt",
            "auxiliary/GraphemeBreakProperty.txt",
            "auxiliary/GraphemeBreakTest.txt",
            "emoji/emoji-data.txt",
            "emoji/emoji-sequences.txt",
            "emoji/emoji-zwj-sequences.txt",
        }
        sources = {source["path"]: source for source in document["sources"]}
        self.assertTrue(required.issubset(sources))
        entries: list[tuple[str, str]] = []
        for relative, source in sources.items():
            path = DATA_ROOT / relative
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(actual, source["sha256"], relative)
            entries.append((relative, actual))
        self.assertEqual(
            digest_lines(entries),
            self.fixture["input_set_sha256"],
        )

    def test_manifest_rejects_missing_builder_source_pins(self) -> None:
        document = json.loads(INPUT_MANIFEST.read_text(encoding="utf-8"))
        document["data_root"] = str(DATA_ROOT.resolve())
        document["sources"] = [
            source for source in document["sources"] if source["path"] != "Scripts.txt"
        ]
        manifest = self.temp / "missing-scripts-input-manifest.json"
        manifest.write_text(
            json.dumps(document, indent=2) + "\n",
            encoding="utf-8",
        )

        with self.assertRaisesRegex(ManifestError, "Scripts.txt"):
            load_input_manifest(manifest)

        output_dir = self.temp / "missing-scripts-output"
        completed = subprocess.run(
            [
                sys.executable,
                "-B",
                str(GENERATOR),
                "--input-manifest",
                str(manifest),
                "--output-dir",
                str(output_dir),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("Scripts.txt", completed.stderr)
        self.assertFalse(output_dir.exists())

    def test_repeated_and_shuffled_generation_is_byte_identical(self) -> None:
        primary = self.generated["primary"][1]
        for label in ("repeat", "shuffled"):
            self.assertEqual(primary, self.generated[label][1], label)

    def test_same_directory_rerun_is_stable(self) -> None:
        output_dir, before = self.generated["primary"]
        _, after = self.generate("primary", "7", INPUT_MANIFEST)
        self.assertEqual(before, after)
        for path in output_dir.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o444, path.name)

    def test_golden_artifacts_match(self) -> None:
        primary = self.generated["primary"][1]
        for name in GOLDEN_NAMES:
            self.assertEqual(
                primary[name],
                (GOLDEN / name).read_bytes(),
                name,
            )
        manifest = json.loads(primary["unicode16_manifest.json"])
        header = next(
            artifact
            for artifact in manifest["artifacts"]
            if artifact["path"] == "unicode16_tables.h"
        )
        payload = primary["unicode16_tables.h"]
        self.assertEqual(len(payload), header["bytes"])
        self.assertEqual(hashlib.sha256(payload).hexdigest(), header["sha256"])

    def test_git_attributes_preserve_byte_compared_files(self) -> None:
        git = shutil.which("git")
        if git is None:
            self.skipTest("git is not available")

        manifest = json.loads(INPUT_MANIFEST.read_text(encoding="utf-8"))
        source_paths = [
            (
                Path("tools/unicode16/data/16.0.0") / source["path"]
            ).as_posix()
            for source in manifest["sources"]
        ]
        golden_paths = [
            (Path("tests/dwu/002/golden") / name).as_posix()
            for name in sorted(GOLDEN_NAMES)
        ]
        completed = subprocess.run(
            [
                git,
                "-c",
                "core.autocrlf=true",
                "check-attr",
                "text",
                "eol",
                "--",
                *source_paths,
                *golden_paths,
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        attributes: dict[tuple[str, str], str] = {}
        for line in completed.stdout.splitlines():
            path, attribute, value = line.split(": ", 2)
            attributes[(path, attribute)] = value

        for path in source_paths:
            self.assertEqual(attributes[(path, "text")], "unset", path)
        for path in golden_paths:
            self.assertEqual(attributes[(path, "text")], "set", path)
            self.assertEqual(attributes[(path, "eol")], "lf", path)

    def test_outputs_are_read_only_and_leave_no_staging_files(self) -> None:
        for label, (output_dir, _) in self.generated.items():
            for path in output_dir.iterdir():
                self.assertEqual(
                    path.stat().st_mode & 0o777,
                    0o444,
                    f"{label}/{path.name}",
                )
                self.assertNotIn(".tmp", path.name)
            self.assertEqual({path.name for path in output_dir.iterdir()}, OUTPUT_NAMES)

    def test_interrupted_artifact_publish_keeps_read_only_files(self) -> None:
        target = self.temp / "interrupted-artifact"
        target.write_bytes(b"previous\n")
        target.chmod(0o444)
        staged_modes: list[int] = []

        def interrupted_replace(source: str, destination: str) -> None:
            staged_modes.append(Path(source).stat().st_mode & 0o777)
            self.assertEqual(Path(destination), target)
            raise OSError("injected publish interruption")

        with mock.patch(
            "unicode16gen.emit.os.replace",
            side_effect=interrupted_replace,
        ):
            with self.assertRaisesRegex(OSError, "injected publish interruption"):
                _write_read_only(target, b"replacement\n")

        self.assertEqual(staged_modes, [0o444])
        self.assertEqual(target.stat().st_mode & 0o777, 0o444)
        self.assertEqual(target.read_bytes(), b"previous\n")
        self.assertEqual(
            [
                path
                for path in self.temp.iterdir()
                if path.name.startswith(f".{target.name}.")
            ],
            [],
        )

    def test_dataset_digest_is_stable_and_verifiable(self) -> None:
        expected = self.golden_manifest["dataset_sha256"]
        manifests = []
        for label, (_, payloads) in self.generated.items():
            manifest = json.loads(payloads["unicode16_manifest.json"])
            manifests.append(manifest)
            self.assertEqual(manifest["dataset_sha256"], expected, label)
            entries = [
                (artifact["path"], artifact["sha256"])
                for artifact in manifest["artifacts"]
            ]
            self.assertEqual(digest_lines(entries), expected, label)
            self.assertEqual(
                manifest["input_set_sha256"],
                self.fixture["input_set_sha256"],
                label,
            )
        self.assertTrue(all(manifest == manifests[0] for manifest in manifests))
        self.assertEqual(self.tables.dataset_sha256, expected)
        self.assertEqual(self.tables.recompute_dataset_digest(), expected)

    def test_lookup_reads_each_table_artifact_once(self) -> None:
        source = self.generated["primary"][0].resolve()
        counts = {name: 0 for name in OUTPUT_NAMES}
        original_read_bytes = Path.read_bytes
        original_read_text = Path.read_text

        def tracked_read_bytes(path: Path) -> bytes:
            if path.parent.resolve() == source:
                counts[path.name] += 1
            return original_read_bytes(path)

        def tracked_read_text(path: Path, *args: object, **kwargs: object) -> str:
            if path.parent.resolve() == source:
                counts[path.name] += 1
            return original_read_text(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "read_bytes", tracked_read_bytes),
            mock.patch.object(Path, "read_text", tracked_read_text),
        ):
            tables = Unicode16Tables(source)

        self.assertEqual(counts, {name: 1 for name in OUTPUT_NAMES})
        self.assertEqual(tables.dataset_sha256, self.golden_manifest["dataset_sha256"])

    def test_lookup_requires_header_and_json_artifact_entries(self) -> None:
        for missing in ("unicode16_tables.h", "unicode16_tables.json"):
            with self.subTest(missing=missing):
                directory = self.temp / f"missing-{missing.replace('.', '-')}"
                shutil.copytree(self.generated["primary"][0], directory)
                for path in directory.iterdir():
                    path.chmod(0o644)
                manifest_path = directory / "unicode16_manifest.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest["artifacts"] = [
                    artifact
                    for artifact in manifest["artifacts"]
                    if artifact["path"] != missing
                ]
                manifest["dataset_sha256"] = digest_lines(
                    [
                        (artifact["path"], artifact["sha256"])
                        for artifact in manifest["artifacts"]
                    ]
                )
                manifest_path.write_text(
                    json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                with self.assertRaises(Unicode16LookupError):
                    Unicode16Tables(directory)

    def test_code_point_edge_fixtures(self) -> None:
        for entry in self.fixture["code_points"]:
            code_point = entry["code_point"]
            for property_name, expected in entry["properties"].items():
                with self.subTest(
                    label=entry["label"],
                    code_point=f"U+{code_point:04X}",
                    property=property_name,
                ):
                    actual = self.tables.property_value(code_point, property_name)
                    if property_name == "Script_Extensions":
                        actual = list(actual)
                    self.assertEqual(actual, expected)

    def test_alias_fixtures(self) -> None:
        for alias, canonical in self.fixture["property_aliases"]:
            with self.subTest(property_alias=alias):
                self.assertEqual(self.tables.canonical_property(alias), canonical)
        for property_name, alias, expected in self.fixture["value_aliases"]:
            with self.subTest(property=property_name, value_alias=alias):
                self.assertEqual(
                    self.tables.canonical_value(property_name, alias),
                    expected,
                )

    def test_v_mode_binary_property_set_is_complete(self) -> None:
        for property_name in self.fixture["required_binary_properties"]:
            with self.subTest(property=property_name):
                self.assertIn(property_name, self.tables.binary_properties)
                self.assertTrue(self.tables.is_binary_property(property_name))
                self.assertEqual(
                    self.tables.canonical_property(property_name),
                    property_name,
                )

    def test_property_match_fixtures(self) -> None:
        for entry in self.fixture["matches"]:
            with self.subTest(
                code_point=f"U+{entry['code_point']:04X}",
                query=entry["query"],
            ):
                self.assertEqual(
                    self.tables.matches_code_point(
                        entry["code_point"], entry["query"]
                    ),
                    entry["expected"],
                )

    def test_string_property_fixtures(self) -> None:
        for entry in self.fixture["string_properties"]:
            text = text_from_hex(entry["code_points_hex"])
            with self.subTest(property=entry["property"], text=entry["code_points_hex"]):
                self.assertEqual(
                    self.tables.matches_string(text, entry["property"]),
                    entry["expected"],
                )
                self.assertEqual(
                    self.tables.matches_string(text, "RGI_Emoji"),
                    entry["rgi"],
                )
        self.assertEqual(
            set(self.tables.document["v_mode_string_properties"]),
            {
                "Basic_Emoji",
                "Emoji_Keycap_Sequence",
                "RGI_Emoji_Modifier_Sequence",
                "RGI_Emoji_Flag_Sequence",
                "RGI_Emoji_Tag_Sequence",
                "RGI_Emoji_ZWJ_Sequence",
                "RGI_Emoji",
            },
        )

    def test_normalization_edge_fixtures(self) -> None:
        for entry in self.fixture["normalization"]:
            source = text_from_hex(entry["source_hex"])
            expected = code_points(entry["nfc_hex"])
            with self.subTest(source=entry["source_hex"]):
                actual = tuple(ord(char) for char in self.tables.nfc(source))
                self.assertEqual(actual, expected)

    def test_grapheme_edge_fixtures(self) -> None:
        for entry in self.fixture["graphemes"]:
            text = text_from_hex(entry["code_points_hex"])
            with self.subTest(label=entry["label"]):
                self.assertEqual(
                    self.tables.grapheme_boundaries(text),
                    entry["boundaries"],
                )

    def test_normalization_conformance(self) -> None:
        path = DATA_ROOT / "NormalizationTest.txt"
        failures: list[str] = []
        count = 0
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            payload = line.split("#", 1)[0].strip()
            if not payload or payload.startswith("@"):
                continue
            fields = [field.strip() for field in payload.split(";")]
            if len(fields) < 5:
                continue
            sequences = [code_points(field.split()) if field else () for field in fields[:5]]
            c1, c2, c3, c4, c5 = sequences
            texts = ["".join(chr(value) for value in sequence) for sequence in sequences]
            checks = (
                (texts[0], c2),
                (texts[1], c2),
                (texts[2], c2),
                (texts[3], c4),
                (texts[4], c4),
            )
            count += 1
            for source, expected in checks:
                actual = tuple(ord(char) for char in self.tables.nfc(source))
                if actual != expected:
                    failures.append(
                        f"line {line_number}: expected {expected!r}, got {actual!r}"
                    )
                    break
            if len(failures) == 8:
                break
        self.assertGreater(count, 19000)
        if failures:
            self.fail("\n".join(failures))

    def test_grapheme_conformance(self) -> None:
        path = DATA_ROOT / "auxiliary" / "GraphemeBreakTest.txt"
        failures: list[str] = []
        count = 0
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            payload = line.split("#", 1)[0].strip()
            if not payload:
                continue
            expected: list[int] = []
            values: list[int] = []
            offset = 0
            for token in payload.split():
                if token == "÷":
                    expected.append(offset)
                elif token == "×":
                    continue
                else:
                    values.append(int(token, 16))
                    offset += 1
            count += 1
            text = "".join(chr(value) for value in values)
            actual = self.tables.grapheme_boundaries(text)
            if actual != expected:
                failures.append(
                    f"line {line_number}: expected {expected!r}, got {actual!r}"
                )
                if len(failures) == 8:
                    break
        self.assertGreater(count, 1000)
        if failures:
            self.fail("\n".join(failures))

    def test_c_header_compiles_and_looks_up(self) -> None:
        compiler = shutil.which(os.environ.get("CC", "cc"))
        if compiler is None:
            self.skipTest("no C compiler available")
        source = self.temp / "c_header_smoke.c"
        executable = self.temp / "c_header_smoke"
        source.write_text(
            r'''
#include <stdint.h>
#include <string.h>
#include "unicode16_tables.h"

static const kova_unicode16_binary_table *find_binary(const char *name)
{
    size_t index;
    for (index = 0; index < kova_unicode16_binary_property_count; ++index) {
        if (strcmp(kova_unicode16_binary_properties[index].name, name) == 0)
            return &kova_unicode16_binary_properties[index];
    }
    return 0;
}

static const kova_unicode16_string_table *find_string(const char *name)
{
    size_t index;
    for (index = 0; index < kova_unicode16_string_property_count; ++index) {
        if (strcmp(kova_unicode16_string_properties[index].name, name) == 0)
            return &kova_unicode16_string_properties[index];
    }
    return 0;
}

int main(void)
{
    const kova_unicode16_binary_table *extended_pictographic;
    const kova_unicode16_string_table *keycap;
    const kova_unicode16_set_range *script_extensions;
    const uint32_t keycap_sequence[] = {0x0023u, 0xFE0Fu, 0x20E3u};
    size_t index;
    int found_alias = 0;

    if (strcmp(kova_unicode16_general_category(0x41u), "Lu") != 0)
        return 1;
    if (strcmp(kova_unicode16_script(0x30FCu), "Common") != 0)
        return 2;
    if (kova_unicode16_combining_class(0x0301u) != 230u)
        return 3;
    if (strcmp(kova_unicode16_grapheme_break(0x1F1E6u), "Regional_Indicator") != 0)
        return 4;

    extended_pictographic = find_binary("Extended_Pictographic");
    if (extended_pictographic == 0 ||
        !kova_unicode16_span_contains(
            extended_pictographic->spans,
            extended_pictographic->span_count,
            0x1F600u))
        return 5;

    script_extensions = kova_unicode16_find_set_range(
        kova_unicode16_script_extensions,
        sizeof(kova_unicode16_script_extensions) /
            sizeof(kova_unicode16_script_extensions[0]),
        0x30FCu);
    if (script_extensions == 0)
        return 6;
    for (index = 0; index < script_extensions->value_count; ++index) {
        if (strcmp(script_extensions->values[index], "Katakana") == 0)
            break;
    }
    if (index == script_extensions->value_count)
        return 7;

    keycap = find_string("Emoji_Keycap_Sequence");
    if (keycap == 0 ||
        !kova_unicode16_string_equals(
            keycap, keycap_sequence,
            sizeof(keycap_sequence) / sizeof(keycap_sequence[0])))
        return 8;

    for (index = 0; index < kova_unicode16_property_alias_count; ++index) {
        if (strcmp(
                kova_unicode16_property_aliases[index].canonical,
                "General_Category") == 0) {
            found_alias = 1;
            break;
        }
    }
    if (!found_alias)
        return 9;
    return 0;
}
''',
            encoding="utf-8",
        )
        completed = subprocess.run(
            [
                compiler,
                "-std=c11",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-Wno-unused-const-variable",
                "-Wno-unused-function",
                f"-I{self.generated['primary'][0]}",
                str(source),
                "-o",
                str(executable),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            self.fail(f"C header compile failed:\n{completed.stderr}")
        executed = subprocess.run(
            [str(executable)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(executed.returncode, 0, executed.stderr)

    def test_lookup_rejects_tampered_tables(self) -> None:
        tampered = self.temp / "tampered"
        shutil.copytree(self.generated["primary"][0], tampered)
        for path in tampered.iterdir():
            path.chmod(0o644)
        table = tampered / "unicode16_tables.json"
        table.write_bytes(table.read_bytes() + b"\n")
        with self.assertRaises(Unicode16LookupError):
            Unicode16Tables(tampered)


if __name__ == "__main__":
    unittest.main(verbosity=2)
