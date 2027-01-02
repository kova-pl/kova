"""Exercise derived methods on concrete generic types."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from bundled_sdk import stage_sdk


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "conformance" / "generic_derive_eq_debug_json.kova"
MISSING_BOUND = ROOT / "tests" / "stage1_conformance" / "v02_neg_derive_generic_bound.kova"


class GenericDeriveTests(unittest.TestCase):
    def invoke(self, command, source, *, env=None):
        compiler = Path((env or os.environ)["KOVA_BIN"]).resolve()
        return subprocess.run(
            [compiler, *command, source], cwd=source.parent, env=env,
            capture_output=True, text=True, timeout=90, encoding="utf-8",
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
            diagnostics = [entry["msg"] for entry in records if entry.get("code") == "E0210"]
            self.assertTrue(
                any("Opaque" in msg and "PartialEq" in msg for msg in diagnostics),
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
@derive(Debug, Display, PartialEq, Eq, Hash, Clone, Json)
pub struct Wrapper[T] { pub value: T }
''', encoding="utf-8")
            source = root / "main.kova"
            source.write_text('''\
import wrapper.{Wrapper}
import std.derive.{derive_hash}
@derive(Debug, Display, PartialEq, Eq, Hash, Clone, Json)
struct Local { value: i64 }
fn main() -> i64 {
    let item = Wrapper[Local] { value: Local { value: 7 } }
    assert_eq(item.debug_str(), "Wrapper { value: Local { value: 7 } }")
    assert_eq(item.to_string(), "Wrapper { value: Local { value: 7 } }")
    let copy = item.clone()
    assert_eq(item.eq(copy), true)
    assert_eq(derive_hash(item), derive_hash(copy))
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
import std.derive.{comptime_derive}
import std.meta
trait Display { fn to_string(self) -> String }
@comptime_derive
fn derive_display[T](wrapper: T) -> String {
    comptime for f in meta.fields[T]() {
        return "Wrapper { value: " + show[f.Type](meta.field_get(wrapper, f)) + " }"
    }
    return ""
}
fn show[T: Display](item: T) -> String { return item.to_string() }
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
            binary, std, overrides = stage_sdk(Path(os.environ["KOVA_BIN"]).resolve(), root)
            example = std / "example" / "example.kova"
            example.parent.mkdir(exist_ok=True)
            example.write_text(
                "package std.example\n"
                "import std.derive.{derive_debug}\n"
                "@derive(Debug)\n"
                "pub struct Record[T] { secret: T }\n"
                "pub fn sample() -> Record[i64] { return Record[i64] { secret: 7 } }\n"
                "pub fn wrap[T](value: T) -> Record[T] { return Record[T] { secret: value } }\n",
                encoding="utf-8",
            )
            env = {
                **os.environ,
                **overrides,
                "KOVA_BIN": str(binary),
                "KOVA_NO_CACHE": "1",
                "KOVA_GLOBAL_CACHE_DIR": str(root / "cache"),
            }
            source = root / "consumer.kova"
            source.write_text(
                "import std.example.{sample, wrap}\n"
                "import std.derive.{derive_debug}\n"
                "@derive(Debug)\nstruct Local { value: i64 }\n"
                "fn main() { let _ = sample().debug_str()\n"
                "let _ = wrap(Local { value: 7 }).debug_str() }\n",
                encoding="utf-8",
            )
            result = self.invoke(["check", "--format=agent"], source, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            source.write_text(
                "package consumer\n"
                "import std.example.{Record}\n"
                "fn probe(value: Record[i64]) -> i64 { return value.secret }\n",
                encoding="utf-8",
            )
            result = self.invoke(["check", "--format=agent"], source, env=env)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            records = [json.loads(line) for line in result.stdout.splitlines()]
            self.assertTrue(
                any(entry.get("code") == "E0961" and "secret" in entry["msg"] for entry in records),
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
