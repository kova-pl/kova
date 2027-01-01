"""KOV-1981 first-party single-private-field newtype derive pilot."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def consume_compiler_arg() -> None:
    """Accept the CTest-style compiler path without letting unittest parse it as a test name."""
    for index, arg in enumerate(sys.argv[1:], start=1):
        if arg.startswith("-"):
            continue
        candidate = Path(arg)
        if candidate.is_file():
            os.environ.setdefault("KOVA_BIN", str(candidate.resolve()))
            sys.argv.pop(index)
            return


def kova() -> str:
    return os.environ.get("KOVA_BIN", str(ROOT / "build" / "kova"))


def environment():
    return {
        **os.environ,
        "KOVA_SOURCE_ROOT": str(ROOT),
        "KOVA_STD_DIR": str(ROOT / "std"),
        "KEEL_STD_DIR": str(ROOT / "std"),
        "KOVA_NO_CACHE": "1",
    }


def run(*args, cwd=None, status=0):
    result = subprocess.run(
        [kova(), *args],
        cwd=cwd or HERE,
        env=environment(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert result.returncode == status, (result.returncode, result.stdout, result.stderr)
    return result


def diagnostics(path):
    result = run("check", "--format=json", str(path), status=1)
    report = json.loads(result.stdout)
    return [dict(item, file=Path(item["file"]).name) for target in report["targets"]
            for item in target["diagnostics"]]


def sema_symbols(path):
    result = run("check", "--emit-sema-json", str(path))
    return json.loads(result.stdout)["symbols"]


class FirstPartyNewtypeDerivePilot(unittest.TestCase):
    def test_generated_declaration_matches_handwritten_signature(self):
        symbols = sema_symbols(HERE / "newtype.kova")
        generated = next(item for item in symbols
                         if item["name"] == "new" and item.get("owner") == "UserId")
        handwritten = next(item for item in symbols
                           if item["name"] == "new" and item.get("owner") == "HandId")
        self.assertEqual(generated["qualified_name"], "app.newtype_pilot.UserId.new")
        self.assertEqual(generated["type"], handwritten["type"].replace("HandId", "UserId"))
        self.assertIs(generated["is_pub"], True)
        self.assertNotIn("file", generated)
        self.assertEqual(handwritten["line"], 30)
        checked = next(item for item in symbols
                       if item["name"] == "try_new" and item.get("owner") == "PositiveAmount")
        self.assertEqual(
            checked["type"],
            "Result[app.newtype_pilot.PositiveAmount,app.newtype_pilot.CorrespondenceError]",
        )
        self.assertIs(checked["is_pub"], True)
        self.assertFalse(any(item["name"] == "new" and item.get("owner") == "PositiveAmount"
                             for item in symbols))

    def test_handwritten_and_generated_roundtrip(self):
        result = run("run", str(HERE / "newtype.kova"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_checked_constructor_remains_handwritten_gap(self):
        result = run("run", str(HERE / "checked_handwritten.kova"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        gap = (
            "package app.derive_gap_probe\n"
            "import std.meta\n"
            "import std.derive.{comptime_derive}\n"
            "@comptime_derive\n"
            "pub fn derive_new[T](value: i64) -> T {\n"
            "    return meta.construct_struct[T](|_field| value)\n"
            "}\n"
            "@comptime_derive\n"
            "pub trait Checked {\n"
            "    fn try_new(value: i64) -> Result[Self, String] {\n"
            "        return Ok(derive_new[Self](value))\n"
            "    }\n"
            "}\n"
            "@derive(Checked)\n"
            "pub struct Positive { value: i64 }\n"
            "fn main() -> i64 { return Positive.try_new(1) catch { return 1 }.value }\n"
        )
        with tempfile.TemporaryDirectory(prefix="kov1981-gap-") as directory:
            (Path(directory) / "mod.kova").write_text(
                'Mod { name: "derive_gap_probe", version: "0.1.0", allow_experimental: ["std.meta"] }\n',
                encoding="utf-8",
            )
            source = Path(directory) / "gap.kova"
            source.write_text(gap, encoding="utf-8")
            result = run("check", "--format=json", str(source), status=1)
        report = json.loads(result.stdout)
        messages = [item for target in report["targets"] for item in target["diagnostics"]]
        self.assertEqual([(item["code"], item["line"], item["col"]) for item in messages],
                         [("E0202", 16, 20)], messages)
        self.assertEqual(messages[0]["message"],
                         "return type mismatch: expected `i64`, got `app.derive_gap_probe.Positive`")

    def test_multi_field_rejection_points_to_handwritten_constructor(self):
        result = run("check", "--format=json", str(HERE / "multi_field_rejected.kova"), status=1)
        report = json.loads(result.stdout)
        diagnostics = [item for target in report["targets"] for item in target["diagnostics"]]
        self.assertEqual(len(diagnostics), 1, diagnostics)
        self.assertEqual(diagnostics[0]["code"], "E0827")
        self.assertEqual(diagnostics[0]["line"], 28)
        self.assertEqual(diagnostics[0]["col"], 1)
        self.assertIn("multiple fields", diagnostics[0]["message"])
        self.assertIn("handwritten constructor", diagnostics[0]["message"])

    def test_conflict_new_preserves_handwritten_body(self):
        result = run("run", str(HERE / "conflict_new.kova"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        symbols = sema_symbols(HERE / "conflict_new.kova")
        generated = [item for item in symbols
                     if item["name"] == "new" and item.get("owner") == "UserId"]
        self.assertEqual(len(generated), 1, generated)
        self.assertEqual(Path(generated[0]["file"]).name, "conflict_new.kova")
        self.assertEqual(generated[0]["line"], 21)

    def test_conflict_try_new_preserves_handwritten_error_mapping(self):
        result = run("run", str(HERE / "conflict_try_new.kova"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        symbols = sema_symbols(HERE / "conflict_try_new.kova")
        generated = [item for item in symbols
                     if item["name"] == "try_new" and item.get("owner") == "Amount"]
        self.assertEqual(len(generated), 1, generated)
        self.assertEqual(
            generated[0]["type"],
            "Result[app.newtype_pilot_conflict_try_new.Amount,app.newtype_pilot_conflict_try_new.AmountError]",
        )

    def test_ambiguity_never_silently_overwrites(self):
        result = run("run", str(HERE / "ambiguity.kova"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        symbols = sema_symbols(HERE / "ambiguity.kova")
        heads = [item for item in symbols
                 if item.get("owner") == "AmbiguousId" and item["name"].endswith("make")]
        self.assertEqual(len(heads), 2, heads)
        self.assertEqual(
            sorted(item["name"] for item in heads),
            ["$tr$FirstFactory$make", "$tr$SecondFactory$make"],
        )
        self.assertEqual(
            [item["qualified_name"] for item in heads],
            ["app.newtype_pilot_ambiguity.AmbiguousId.$tr$FirstFactory$make",
             "app.newtype_pilot_ambiguity.AmbiguousId.$tr$SecondFactory$make"],
        )

    def test_ambiguity_handwritten_method_wins(self):
        result = run("run", str(HERE / "ambiguity_resolution.kova"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        symbols = sema_symbols(HERE / "ambiguity_resolution.kova")
        heads = [item for item in symbols
                 if item.get("owner") == "AmbiguousId" and item["name"].endswith("make")]
        # `hdrv_has_method` suppresses both default bodies once a handwritten
        # method exists, so only the source-backed method is materialized.
        self.assertEqual(len(heads), 1, heads)
        self.assertEqual(
            heads[0]["qualified_name"],
            "app.newtype_pilot_ambiguity_resolution.AmbiguousId.make",
        )
        self.assertEqual(Path(heads[0]["file"]).name, "ambiguity_resolution.kova")
        self.assertEqual(heads[0]["line"], 9)

    def test_source_map_stability_and_repeated_monomorphization(self):
        # This fixture returns 7 on purpose: the checks below inspect sema output,
        # while a zero exit would hide an accidental constructor call.
        result = run("run", str(HERE / "source_map.kova"), status=7)
        symbols = sema_symbols(HERE / "source_map.kova")
        generated = next(item for item in symbols if item["name"] == "new" and item.get("owner") == "EffectivePermissions")
        self.assertNotIn("file", generated)
        self.assertNotIn("line", generated)
        self.assertEqual(generated["qualified_name"], "app.newtype_pilot_source_map.EffectivePermissions.new")
        self.assertIs(generated["is_pub"], True)
        # The repeated use below is the downstream 197/149 hook: the
        # generated body must not acquire a second implicit conversion path.
        source = (
            HERE / "source_map.kova"
        ).read_text(encoding="utf-8")
        self.assertIn("EffectivePermissions", source)
        self.assertFalse("operator" in source or "cast" in source)

    def test_noncopy_generated_constructor_consumes_once(self):
        result = run("run", str(HERE / "noncopy_consumption.kova"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_noncopy_use_after_move_is_rejected(self):
        rejected = diagnostics(HERE / "noncopy_use_after_move.kova")
        self.assertEqual(rejected, [{
            "code": "E0208", "severity": "error", "file": "noncopy_use_after_move.kova",
            "line": 33, "col": 35, "package": "app.newtype_pilot_noncopy_negative",
            "end_line": 33, "end_col": 35,
            "message": "use of moved `@unique` value `job`",
        }])

    def test_r16_transparent_does_not_inherit_five_traits(self):
        rejected = diagnostics(HERE / "float_not_hashable.kova")
        self.assertEqual(sorted(item["code"] for item in rejected), ["E0201"] * 5)
        self.assertEqual(sorted(item["message"] for item in rejected), sorted([
            "no method `eq` found for type `app.newtype_pilot_float_negative.Ratio`",
            "no method `cmp` found for type `app.newtype_pilot_float_negative.Ratio`",
            "no method `hash_into` found for type `app.newtype_pilot_float_negative.Ratio`",
            "no method `clone` found for type `app.newtype_pilot_float_negative.Ratio`",
            "no method `debug_str` found for type `app.newtype_pilot_float_negative.Ratio`",
        ]))

    def test_r16_business_id_optin_five_traits(self):
        result = run("run", str(HERE / "business_id_optin.kova"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        symbols = sema_symbols(HERE / "business_id_optin.kova")
        owner_heads = {item["name"] for item in symbols
                       if item.get("owner") == "UserId"}
        self.assertTrue({
            "eq", "partial_cmp", "cmp", "hash_into", "clone", "debug_str",
        } <= owner_heads, owner_heads)


if __name__ == "__main__":
    consume_compiler_arg()
    unittest.main()
