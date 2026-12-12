"""Exercise the generated index, native lookup, and the published examples."""

import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).absolute()
INDEX_NAME = "std_query.index"
EXAMPLES_NAME = "std_query_examples.kova"
sys.path.insert(0, str(ROOT / "scripts"))
import generate_std_query_index as generator


def find_file(name):
    executable = BIN.resolve()
    for base in (BIN.parent, executable.parent, executable.parent.parent):
        candidate = base / "index" / name
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(name)


class QueryIndexTests(unittest.TestCase):
    def test_release_scripts_package_and_install_index(self):
        scripts = ROOT / "scripts"
        self.assertIn('cp -R "$build/index" "$package/index"', (scripts / "package_release.sh").read_text())
        self.assertIn("Join-Path $build 'index'", (scripts / "package_release.ps1").read_text())
        install_loops = re.findall(r"for directory in ([^;]+); do", (scripts / "install.sh").read_text())
        self.assertEqual(len(install_loops), 2, install_loops)
        for directories in install_loops:
            self.assertIn("index", directories.split())
        self.assertIn("'core', 'std', 'x', 'index'", (scripts / "install.ps1").read_text())

    def test_surface_filter_handles_attributes_ffi_and_private_owners(self):
        source = """
package std.sample
// pub fn commented() {}
@internal
@note(
    "another attribute"
)
pub struct Secret {}
impl Secret { pub fn new() -> Secret {} }
pub extern "C" fn c_entry() -> i64
extern "C" pub fn c_entry_two() -> i64
pub fn __underscore() {}
pub fn _private_spelling() {}
pub fn leaks() -> Secret {}
pub enum Visible { Ready(i64), @internal Hidden, Done, __Ghost }
impl Visible {
    @internal
    @pure
    pub fn hidden(self) {}
    /// pub fn documentary()
    pub fn read(self) -> i64 { return 1 }
}
"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "contracts").mkdir()
            (root / "contracts/std_core_manifest.json").write_text(
                json.dumps({"packages": {"std.sample": {"tier": "core"}}}), encoding="utf-8"
            )
            (root / "std/sample").mkdir(parents=True)
            (root / "std/sample/sample.kova").write_text(source, encoding="utf-8")
            modules = generator.public_modules(root)
        self.assertEqual(
            {(row.owner, row.name) for _, row in modules["std.sample"]},
            {("", "Visible"), ("Visible", "Ready"), ("Visible", "Done"), ("Visible", "read")},
        )

    def test_scanner_preserves_fields_traits_and_nested_generics(self):
        source = """
pub fn ok(_unused: i64) {}
pub struct Wrapper[T] { pub value: Map[String, T], private_value: T }
pub trait Read { fn read(self) -> i64 }
impl[T] Read for Wrapper[Option[T]] { fn read(self) -> i64 { return 0 } }
impl Wrapper[Option[i64]] { pub fn unwrap(self) -> i64 { return 0 } }
"""
        exports, _ = generator.scan_exports(source, generator.mask_keel_source(source), "std/sample.kova")
        self.assertEqual({(e.owner, e.name, e.trait) for e in exports}, {
            ("", "ok", ""), ("", "Wrapper", ""), ("Wrapper", "value", ""),
            ("", "Read", ""), ("Read", "read", "Read"), ("Wrapper", "read", "Read"),
            ("Wrapper", "unwrap", ""),
        })
        field, = (e for e in exports if e.kind == "field")
        self.assertEqual((field.signature, field.file, field.line), ("value: Map[String, T]", "std/sample.kova", 3))

    def test_index_is_reproducible(self):
        rows, examples = generator.build_rows(ROOT)
        version = generator.VERSION.search((ROOT / "compiler/kova_s1.kova").read_text())[1]
        first = generator.index_bytes(rows, version)
        self.assertEqual(first, generator.index_bytes(dict(reversed(list(rows.items()))), version))
        index = json.loads(first)
        self.assertEqual(index["schema_version"], 2)
        self.assertRegex(index["fingerprint"], r"^[0-9a-f]{16}$")
        self.assertEqual(index["version"], version)
        keys = list(index["directory"])
        self.assertEqual(keys, sorted(set(keys)))
        directory, payload = first.split(b'"directory":{\n', 1)[1].split(b'},\n"records":[\n', 1)
        self.assertEqual(index["directory_bytes"], len(directory))
        self.assertEqual(index["payload_bytes"], len(payload) - len(b"\n]}\n"))
        spans = {span for key, offsets in index["directory"].items()
                 if not key.startswith(("s:", "r:")) for span in offsets.split(",")}
        self.assertEqual(len(spans), len(index["records"]))
        for span, record in zip(sorted(spans, key=lambda span: int(span.split(":")[0])), index["records"]):
            start, size = map(int, span.split(":"))
            self.assertEqual(json.loads(b"[" + payload[start:start + size] + b"]"), record)
        self.assertGreater(len(examples), 100)
        count = 0
        for row, text, *expanded in index["records"]:
            self.assertNotRegex(json.dumps(row), r"\b_\w+\b(?!\s*:)|\bstd\.(internal|contracts)\b|@internal|\bextern\b")
            card = row.get("card")
            if card:
                count += 1
                members, fields = expanded
                self.assertEqual(card["total_members"], len(members))
                self.assertEqual(fields[:len(card["fields"])], card["fields"])
                self.assertLessEqual(len(text.encode()), 450, row["symbol"])
                self.assertLessEqual(len(generator.encoded(card).encode()), 450, row["symbol"])
                self.assertLessEqual(len(card["members"]), 3)
        self.assertGreater(count, 100)

    def test_directory_keys_and_same_version_fingerprint(self):
        for key in ['e:é', 'e:"quote', 'e:back\\slash', 'e:control\n']:
            with self.subTest(key=key), self.assertRaises(ValueError):
                generator.index_bytes({key: []}, "same")
        fingerprints = [json.loads(generator.index_bytes({"e:test": [{"symbol": name}]}, "same"))["fingerprint"]
                        for name in ("First", "Second")]
        self.assertNotEqual(*fingerprints)

    def test_query_index_is_outside_stage_a_inputs(self):
        build = Path(os.environ.get("KOVA_BUILD_DIR", ROOT / "build"))
        if not (build / "build.ninja").is_file():
            self.skipTest("set KOVA_BUILD_DIR to a configured Ninja build")
        cache = (build / "CMakeCache.txt").read_text(encoding="utf-8").splitlines()
        ninja = next(line.split("=", 1)[1] for line in cache if line.startswith("CMAKE_MAKE_PROGRAM:"))
        executable = "kova.exe" if os.name == "nt" else "kova"
        tool = [ninja, "-C", str(build), "-t", "inputs"]
        stage_a = subprocess.check_output([*tool, f"stage1-bin/{executable}"], text=True)
        public = subprocess.check_output([*tool, "kova"], text=True)
        for path in (INDEX_NAME, EXAMPLES_NAME, "generate_std_query_index.py", "std/http/server.kova", "x/toml/toml.kova"):
            with self.subTest(path=path):
                self.assertNotIn(path, stage_a)
                self.assertIn(path, public)


class KovaQueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not BIN.is_file():
            raise FileNotFoundError(f"KOVA_BIN does not exist: {BIN}")

    def run_query(self, *args, status=0, binary=BIN, cwd=ROOT, env=None):
        result = subprocess.run(
            [str(binary), "query", *args], cwd=cwd, env=env, capture_output=True, timeout=10
        )
        self.assertEqual(result.returncode, status, result.stderr.decode(errors="replace"))
        return result

    def query_json(self, *args):
        return json.loads(self.run_query(*args, "--json").stdout)

    def run_logged(self, argv, cwd, env, timeout, marker):
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(argv, cwd=cwd, env=env, stdout=output, stderr=subprocess.STDOUT,
                                    timeout=timeout)
            if result.returncode:
                output.seek(max(0, output.tell() - 32_768))
                tail = output.read().decode(errors="replace").splitlines()[-80:]
                self.fail(f"Exit status {result.returncode}\n" + "\n".join(tail))
            output.seek(0)
            return [line.decode(errors="replace").strip() for line in output if line.startswith(marker)]

    def test_rosetta_aliases_use_canonical_imports(self):
        aliases = {
            "thread": "std.task.TaskMgr", "mutex": "std.sync.Mutex", "select": "std.sync.Channel",
            "Arc": "std.mem.SharedBuffer", "anyhow": "std.err.AnyError",
            "HashMap": "std.collections.HashMap", "Vec": "std.collections.Vec",
            "Regex": "std.text.Regex", "Json": "std.json.JsonBuilder", "Http": "std.http.HttpClient",
            "TcpListener": "std.net.TcpListener", "File": "std.fs.File", "Channel": "std.sync.Channel",
        }
        for query, symbol in aliases.items():
            with self.subTest(query=query):
                envelope = self.query_json(query)
                self.assertEqual(envelope["layer"], "l1")
                self.assertEqual(envelope["query"], query)
                row, = envelope["results"]
                self.assertEqual(row["symbol"], symbol)
                module, name = symbol.rsplit(".", 1)
                self.assertEqual(row["card"]["import"], f"import {module}.{{{name}}}")
                self.assertLessEqual(len(self.run_query(query).stdout), 450)
        self.assertIn("select {", self.query_json("select")["results"][0]["card"]["example"])

    def test_type_card_schema_and_order(self):
        first = self.run_query("thread", "--json")
        second = self.run_query("thread", "--json")
        self.assertEqual(first.stdout, second.stdout)
        envelope = json.loads(first.stdout)
        self.assertEqual(set(envelope), {"schema_version", "version", "fingerprint", "query", "layer", "results", "suggestions"})
        self.assertEqual(envelope["schema_version"], 2)
        self.assertEqual(envelope["fingerprint"], json.loads(find_file(INDEX_NAME).read_bytes())["fingerprint"])
        self.assertEqual(envelope["suggestions"], [])
        self.assertEqual(envelope["version"], json.loads(find_file(INDEX_NAME).read_bytes())["version"])
        row, = envelope["results"]
        self.assertEqual(set(row), {"symbol", "kind", "module", "scope", "file", "line", "card"})
        card = row["card"]
        self.assertEqual(set(card), {"import", "constructor", "cleanup", "members", "example", "fields", "total_members"})
        rendered = self.run_query("thread").stdout.decode().splitlines()
        self.assertEqual(rendered, [card["import"], card["constructor"], card["cleanup"],
                                    *card["members"], *card["fields"], card["example"]])
        self.assertTrue(card["constructor"].startswith("TaskMgr.new("))
        self.assertIn(".destroy()", card["cleanup"])
        self.assertIn("using let", card["cleanup"])
        self.assertIn("spawn(", card["members"][0])
        member = self.query_json("std.task.TaskMgr.join")["results"][0]
        self.assertTrue(member["signature"].startswith("join("))
        variant = self.query_json("std.sync.SyncErr.Closed")["results"][0]
        self.assertEqual((variant["kind"], variant["signature"]), ("variant", "Closed"))

    def test_layer_routing_usage_and_misses(self):
        for name in ("std.collections.Vec.push", "std.collections.vec.Vec.push"):
            row, = self.query_json(name)["results"]
            self.assertEqual(row["symbol"], "std.collections.Vec.push")
            self.assertEqual(row["signature"], "push(self, value: T) -> void")
        l0 = self.query_json("offload")
        l1 = self.query_json("offload", "--layer=all")
        self.assertEqual(l0, self.query_json("offload", "--layer=l0"))
        self.assertEqual((l0["layer"], l0["results"][0]["kind"]), ("l0", "module"))
        self.assertEqual((l1["layer"], l1["results"][0]["symbol"]), ("l1", "std.task.TaskMgr"))
        self.assertEqual(self.query_json("std.sync")["layer"], "l1")
        self.assertEqual(self.query_json("std::sync::Mutex")["results"][0]["symbol"], "std.sync.Mutex")
        for hidden in ("__spawn_entry", "keel_tcp_listen_loopback", "std.internal", "γ\tweird"):
            self.assertEqual(self.query_json(hidden)["results"], [])
        self.assertIn(b"kova query", self.run_query("--help").stdout)
        for args in [(), ("",), ("--module",), ("vec", "--layer=l1"), ("vec", "--json", "--json")]:
            self.run_query(*args, status=2)

    def test_packaged_index_needs_no_std_tree_or_external_tools(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            binary = root / "bin" / BIN.name
            binary.parent.mkdir()
            shutil.copy2(BIN, binary)
            for dependency in BIN.resolve().parent.glob("*"):
                if dependency.suffix in (".dll", ".dylib", ".so") and dependency.is_file():
                    shutil.copy2(dependency, binary.parent / dependency.name)
            index = root / "index" / INDEX_NAME
            index.parent.mkdir()
            shutil.copyfile(find_file(INDEX_NAME), index)
            env = os.environ.copy()
            missing = str(root / "missing")
            env.update(PATH=missing, KOVA_TOOL_PATH=missing, KOVA_STD_DIR=missing,
                       KEEL_STD_DIR=missing, KEEL_INSTALLED_ROOT=missing,
                       HTTPS_PROXY="http://127.0.0.1:1", HTTP_PROXY="http://127.0.0.1:1")
            result = self.run_query("Arc", "--json", cwd=root, binary=binary, env=env)
            self.assertEqual(json.loads(result.stdout)["results"][0]["symbol"], "std.mem.SharedBuffer")
            original = index.read_bytes()
            directory = json.loads(original)["directory"]
            offset, _ = map(int, directory["e:arc"].split(",")[0].split(":"))
            payload = original.index(b'"records":[\n') + len(b'"records":[\n')
            damaged = bytearray(original)
            self.assertEqual(damaged[payload + offset], ord("{"))
            damaged[payload + offset] = ord("!")
            index.write_bytes(damaged)
            error = self.run_query("Arc", "--json", status=1, cwd=root, binary=binary, env=env)
            self.assertIn("invalid offline index record", json.loads(error.stdout)["error"])
            index.write_bytes(original)
            index.write_bytes(index.read_bytes().replace(b'"schema_version":2', b'"schema_version":0', 1))
            error = self.run_query("Arc", status=1, cwd=root, binary=binary, env=env)
            self.assertIn(b"missing or incompatible", error.stderr)

    def test_subprocess_latency(self):
        self.run_query("thread", "--json")
        # Process startup varies across CI hosts; the in-process test below
        # separately enforces the 5 ms index-to-serialized-result budget.
        for args in (("std.collections.Vec.push",), ("offload", "--layer=all"), ("not-a-match",)):
            elapsed = []
            for _ in range(5):
                started = time.perf_counter_ns()
                self.run_query(*args, "--json")
                elapsed.append(time.perf_counter_ns() - started)
            with self.subTest(args=args):
                self.assertLess(statistics.median(elapsed) / 1_000_000, 50)

    def test_in_process_index_read_lookup_and_serialization_latency(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            # Preserve canonical compiler paths for imports of private std modules.
            for entry in (ROOT / "compiler").iterdir():
                if entry.name not in {"tests", "kova_s1.kova"}:
                    (project / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
            shutil.copyfile(find_file(INDEX_NAME), project / INDEX_NAME)
            source = project / "query_benchmark.kova"
            version = json.loads(find_file(INDEX_NAME).read_bytes())["version"]
            source.write_text(f"""
package kova_stage1
import driver_query
import host_platform.{{driver_tool_read}}
import runtime_abi

fn main() -> i64 {{
    let mut case = 0
    while case < 3 {{
        let key = if case == 0 {{ "std.collections.vec.push" }} else if case == 1 {{ "offload" }} else {{ "not-a-match" }}
        let mut iteration = 0
        while iteration < 9 {{
            let before = unsafe {{ keel_monotonic_now_ns() }}
            let data = driver_tool_read("{INDEX_NAME}") catch {{ return 1 }}
            let index = query_open(data, "{version}") ?? {{ return 2 }}
            let options = QueryOptions {{ json: true, batch: false, full: false, limit: 0,
                layer: if key == "offload" {{ "all" }} else {{ "" }} }}
            let input = QueryInput {{ text: key, selector: "" }}
            let response = query_answer(index, input, options) ?? {{ return 3 }}
            if response == "" {{ return 4 }}
            let elapsed = unsafe {{ keel_monotonic_now_ns() }} - before
            println("lookup-ns=" + i64_text(elapsed))
            iteration += 1
        }}
        case += 1
    }}
    return 0
}}
""", encoding="utf-8")
            samples = self.run_logged([str(BIN), "run", source.name, "--release"], project,
                                      self.compiler_env(), 180, b"lookup-ns=")
        measurements = [int(line.split("=", 1)[1]) for line in samples]
        self.assertEqual(len(measurements), 27, samples)
        for start in range(0, 27, 9):
            with self.subTest(case=start // 9):
                self.assertLess(statistics.median(measurements[start:start + 9]) / 1_000_000, 5)

    @staticmethod
    def compiler_env():
        return dict(os.environ, KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"),
                    KEEL_INSTALLED_ROOT=str(ROOT))

    def test_published_examples_pass_native_doc_runner(self):
        with tempfile.TemporaryDirectory() as temp:
            examples = Path(temp) / EXAMPLES_NAME
            shutil.copyfile(find_file(EXAMPLES_NAME), examples)
            summaries = self.run_logged([str(BIN), "test", "--doc", str(examples), "--compiler", str(BIN)],
                                        temp, self.compiler_env(), 240, b"doc-test result:")
        self.assertEqual(len(summaries), 1, summaries)
        summary, = summaries
        self.assertRegex(summary, r"doc-test result: ok\. [1-9]\d+ passed; 0 failed; 0 ignored")


if __name__ == "__main__":
    unittest.main()
