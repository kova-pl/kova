"""Exercise derived methods on concrete generic types."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "conformance" / "generic_derive_eq_debug_json.kova"
MISSING_BOUND = ROOT / "tests" / "stage1_conformance" / "v02_neg_derive_generic_bound.kova"


class GenericDeriveTests(unittest.TestCase):
    def invoke(self, command, source, *, env=None):
        compiler = Path(os.environ["KOVA_BIN"]).resolve()
        return subprocess.run(
            [compiler, *command, source], cwd=source.parent, env=env,
            capture_output=True, text=True, timeout=90,
        )

    def test_concrete_instances_run(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / FIXTURE.name
            shutil.copyfile(FIXTURE, source)
            result = self.invoke(["run"], source)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.strip(), "generic derive ok")

    def test_missing_member_capability(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "missing_bound.kova"
            shutil.copyfile(MISSING_BOUND, source)
            result = self.invoke(["check", "--format=agent"], source)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            records = [json.loads(line) for line in result.stdout.splitlines()]
            diagnostics = [entry["msg"] for entry in records if entry.get("code") == "E0724"]
            self.assertTrue(
                any("Wrapper" in msg and "Opaque" in msg and "Display" in msg for msg in diagnostics),
                records,
            )
            self.assertFalse(any(entry.get("code") == "E0827" for entry in records), records)

    def test_nested_json_custom_decoder_keeps_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "nested_json.kova"
            source.write_text('''\
@derive(Json)
@json(decoder: "decode")
struct Inner { value: i64 }
impl Inner {
    fn decode(raw: String) -> Result[Inner, String] { return Ok(Inner { value: 9 }) }
}
@derive(Json)
struct Outer { inner: Inner }
fn main() {
    let value = Outer { inner: Inner { value: 7 } }
    println(value.to_json())
}
''', encoding="utf-8")
            result = self.invoke(["run"], source)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout), {"inner": {"value": 7}})

    def test_public_generic_with_private_type_argument(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "wrapper.kova").write_text('''\
package wrapper
@derive(Debug, Display, Eq, Hash, Clone, Json)
pub struct Wrapper[T] { pub value: T }
''', encoding="utf-8")
            source = root / "main.kova"
            source.write_text('''\
import wrapper.{Wrapper}
@derive(Debug, Display, Eq, Hash, Clone, Json)
struct Local { value: i64 }
fn main() -> i64 {
    let item = Wrapper[Local] { value: Local { value: 7 } }
    assert_eq(item.debug_str(), "Wrapper { value: Local { value: 7 } }")
    assert_eq(item.to_string(), "Wrapper { value: Local { value: 7 } }")
    let copy = item.clone()
    assert_eq(item.eq(copy), true)
    assert_eq(item.hash(), copy.hash())
    let raw = item.to_json()
    assert_eq(raw, "{\\"value\\":{\\"value\\":7}}")
    let decoded = Wrapper[Local].from_json(raw) catch { return 1 }
    assert_eq(item.eq(decoded), true)
    println("private generic ok")
    return 0
}
''', encoding="utf-8")
            result = self.invoke(["run"], source)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.strip(), "private generic ok")

    def test_derived_display_uses_trait_not_inherent_method(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "display.kova"
            source.write_text('''\
struct Item { value: i64 }
impl Display for Item {
    pub fn to_string(self) -> String { return "trait display" }
}
impl Item {
    pub fn to_string(self) -> i64 { return 42 }
}
@derive(Display)
struct Wrapper[T] { value: T }
fn main() {
    let value = Wrapper[Item] { value: Item { value: 7 } }
    assert_eq(value.to_string(), "Wrapper { value: trait display }")
    println("trait dispatch ok")
}
''', encoding="utf-8")
            result = self.invoke(["run"], source)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.strip(), "trait dispatch ok")

    def test_distribution_generic_derive_keeps_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            distribution = root / "distribution"
            std = distribution / "std"
            for relative in ("fmt/fmt.kova", "internal/rt/rt.kova"):
                target = std / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                bundled = (ROOT / "std" / relative).read_text(encoding="utf-8")
                # The lookup override exercises derive provenance with source
                # that can pass the application annotation gate.
                target.write_text("".join(
                    line for line in bundled.splitlines(keepends=True)
                    if line.strip() != "@doc(hidden)"
                ), encoding="utf-8")
            example = std / "example" / "example.kova"
            example.parent.mkdir()
            example.write_text(
                "package std.example\n"
                "@derive(Debug)\n"
                "pub struct Record[T] { secret: T }\n"
                "pub fn sample() -> Record[i64] { return Record[i64] { secret: 7 } }\n"
                "pub fn wrap[T](value: T) -> Record[T] { return Record[T] { secret: value } }\n",
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "KEEL_INSTALLED_ROOT": str(distribution),
                "KEEL_SOURCE_ROOT": str(distribution),
                "KOVA_STD_DIR": str(std),
                "KEEL_STD_DIR": str(std),
                "KEEL_NO_CACHE": "1",
                "KEEL_GLOBAL_CACHE_DIR": str(root / "cache"),
            }
            source = root / "consumer.kova"
            source.write_text(
                "import std.example.{sample, wrap}\n"
                "@derive(Debug)\nstruct Local { value: i64 }\n"
                "fn main() { let _ = sample().debug_str()\n"
                "let _ = wrap(Local { value: 7 }).debug_str() }\n",
                encoding="utf-8",
            )
            result = self.invoke(["check", "--format=agent"], source, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            source.write_text(
                "package std.example\n"
                "import std.example.{Record}\n"
                "fn probe(value: Record[i64]) -> i64 { return value.secret }\n",
                encoding="utf-8",
            )
            result = self.invoke(["check", "--format=agent"], source, env=env)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            records = [json.loads(line) for line in result.stdout.splitlines()]
            self.assertTrue(
                any(entry.get("code") == "E0212" and "secret" in entry["msg"] for entry in records),
                records,
            )


if __name__ == "__main__":
    unittest.main()


def test_json_vec_decoder_uses_public_constructor(kova):
    source = kova.source("array.kova", r'''import std.collections.{Vec}
@derive(Json)
struct Report { values: Vec[i64] }
fn main() -> i64 {
    let item = Report.from_json("{\"values\":[41,1]}") catch { return 1 }
    return item.values.index_get(0) + item.values.index_get(1)
}
''')
    kova.run("run", source, "--verify-llvm", "--sanitize=mem", status=42)
