"""Exercise the generated index, native lookup, and the published examples."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import io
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
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).absolute()
STRICT_BENCH = os.environ.get("KOVA_QUERY_STRICT_BENCH") == "1"
LOOKUPS = (
    (("std.collections.Vec.push",), "std.collections.Vec.push"),
    (("offload", "--layer=all"), "std.task.TaskMgr"),
    (("not-a-match",), None),
)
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


def pin_recipe_checksum(data, fingerprint, protected=()):
    """Compensate in an unused record while keeping the fixture valid JSON."""
    data = bytearray(data)
    header = json.loads(data)
    marker = b'"fingerprint":"'
    at = data.index(marker) + len(marker)
    data[at:at + 16] = fingerprint.encode("ascii")
    first = data.index(b'"directory":{\n') + len(b'"directory":{\n')
    payload = first + header["directory_bytes"] + len(b'},\n"records":[\n')
    protected_ranges = []
    for key in protected:
        for span in header["directory"][key].split(","):
            offset, size = map(int, span.split(":"))
            protected_ranges.append((payload + offset - 1, payload + offset + size + 1))
    mask = (1 << 64) - 1
    prime = 1099511628211
    inverse = pow(prime, -1, 1 << 64)
    start = first // 8 * 8
    end = len(data) // 8 * 8
    prefixes = []
    checksum = 0xcbf29ce484222325
    for pos in range(start, end, 8):
        prefixes.append(checksum)
        checksum = ((checksum ^ int.from_bytes(data[pos:pos + 8], "little")) * prime) & mask
    target = int(fingerprint, 16)
    for byte in reversed(data[end:]):
        target = ((target * inverse) & mask) ^ byte
    for pos in range(end - 8, start - 1, -8):
        word = prefixes[(pos - start) // 8] ^ ((target * inverse) & mask)
        replacement = word.to_bytes(8, "little")
        if (pos > payload and pos + 8 < len(data) - 4
                and all(32 <= byte <= 126 and byte not in (34, 92) for byte in replacement)
                and all(pos + 8 <= left or pos >= right for left, right in protected_ranges)):
            old = data[pos:pos + 8]
            data[pos:pos + 8] = replacement
            try:
                json.loads(data)
            except (UnicodeDecodeError, json.JSONDecodeError):
                data[pos:pos + 8] = old
            else:
                return data
        target = ((target * inverse) & mask) ^ int.from_bytes(data[pos:pos + 8], "little")
    raise ValueError("could not preserve the fixture checksum in an unused record")


class QueryIndexTests(unittest.TestCase):
    def test_release_scripts_package_and_install_index(self):
        scripts = ROOT / "scripts"
        self.assertIn('cp -R "$build/index" "$package/index"', (scripts / "package_release.sh").read_text())
        self.assertIn("Join-Path $build 'index'", (scripts / "package_release.ps1").read_text())
        install_loops = re.findall(r"for directory in ([^;]+); do", (scripts / "install.sh").read_text())
        self.assertEqual(len(install_loops), 2, install_loops)
        for directories in install_loops:
            self.assertIn("runtime", directories.split())
            self.assertIn("index", directories.split())
        self.assertIn("'.mjs'", (scripts / "package_release.ps1").read_text())
        self.assertIn("-name '*.mjs'", (scripts / "package_release.sh").read_text())
        self.assertIn("'runtime', 'core', 'std', 'x', 'index'", (scripts / "install.ps1").read_text())

    def test_surface_filter_handles_attributes_ffi_and_private_owners(self):
        source = """
package std.sample
import std.internal.sample.{HiddenType as Restricted}
pub fn restricted() -> Restricted {}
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
@io @must_use pub fn visible(Secret: i64) -> i64 {}
pub fn leaks() -> Secret {}
pub enum Visible { Ready(i64), @internal Hidden, @doc(hidden) Suppressed, Done, __Ghost }
impl Visible {
    pub fn uses(self, value: Restricted) {}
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
                json.dumps({"query_files": {"std/sample/sample.kova": "std.sample"}, "packages": {"std.sample": {"tier": "TIER1_FREEZE"}}}), encoding="utf-8"
            )
            (root / "std/sample").mkdir(parents=True)
            (root / "std/sample/sample.kova").write_text(source, encoding="utf-8")
            (root / "std/sample/unknown.kova").write_text("package std.sample\npub fn leaked() {}")
            modules = generator.public_modules(root)
            self.assertNotIn("std.sample.unknown", modules)
            self.assertIn("@io @must_use pub fn visible(Secret: i64) -> i64",
                          [row.signature for _, row in modules["std.sample"]])
        self.assertEqual(
            {(row.owner, row.name) for _, row in modules["std.sample"]},
            {("", "visible"), ("", "Visible"), ("Visible", "Ready"), ("Visible", "Done"), ("Visible", "read")},
        )

    def test_experimental_scanner(self):
        source = """
// @experimental(reason: "comment")
pub fn stable() {}
@experimental(reason: "unstable")
@pure
pub fn preview() {}
pub fn after() {}
"""
        exports, _ = generator.scan_exports(source, generator.mask_keel_source(source))
        self.assertEqual({e.name: generator.result("std.sample", e)["stability"] for e in exports},
                         {"stable": "stable", "preview": "experimental", "after": "stable"})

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

    def test_scanner_covers_all_std_implementations(self):
        scanned = set()
        declared = set()
        for path in (ROOT / "std").rglob("*.kova"):
            source = path.read_text(encoding="utf-8")
            masked = generator.mask_keel_source(source)
            exports, _ = generator.scan_exports(source, masked, path.relative_to(ROOT).as_posix())
            scanned.update((e.file, e.trait, e.owner) for e in exports if e.trait and e.owner != e.trait)
            for trait, owner in re.findall(r"(?m)^impl(?:\[[^\n]*?\])?\s+(\w+)\s+for\s+(\w+)", masked):
                declared.add((path.relative_to(ROOT).as_posix(), trait, owner))
        self.assertEqual(scanned, declared)

    def test_index_is_reproducible(self):
        rows, examples = generator.build_rows(ROOT)
        vec, = rows["e:std.collections.vec"]
        self.assertIn(".drop()", vec["card"]["cleanup"])
        self.assertIn("drop(move self) -> void", vec["_members"])
        self.assertNotIn("i:std.err.isolationbody.isolationcall", rows)
        self.assertNotIn("e:contextlayout.write_record", rows)
        version = generator.VERSION.search((ROOT / "compiler/kova_s1.kova").read_text())[1]
        first = generator.index_bytes(rows, version)
        for name in (b"KeyDependencies", b"CoMutex", b"IsolationBody", b"IsolationCall"):
            self.assertFalse(name in first, name)
        self.assertEqual(first, generator.index_bytes(dict(reversed(list(rows.items()))), version))
        if BIN.is_file():
            self.assertTrue(first == find_file(INDEX_NAME).read_bytes(),
                            "the compiler's offline index is stale for this SDK surface")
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
        for row, text, contract, *expanded in index["records"]:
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

    def test_bilingual_index_is_bound_to_symbol_surface(self):
        rows, _ = generator.build_rows(ROOT)
        symbols = find_file(INDEX_NAME).read_bytes()
        self.assertLessEqual(len(symbols), 5_000_000)
        header = json.loads(symbols)
        sdk = header["version"] + "-" + header["fingerprint"]
        data = generator.recipe_index(ROOT, rows, sdk)
        self.assertLessEqual(len(data), 300_000)
        self.assertEqual(data, find_file("std_query_recipes.index").read_bytes())
        index = json.loads(data)
        self.assertEqual(index["sdk_id"], "query-v3-" + sdk)
        self.assertIn("w:重试", index["directory"])
        self.assertIn("w:backoff", index["directory"])
        self.assertNotIn(b"std.obs.counter:", data)
        self.assertNotIn(b"std.obs.Counter", symbols)
        self.assertNotIn(b"e:std.obs.counter", symbols)
        recipe_records = [r for r in index["records"] if r[0].get("kind") == "recipe"]
        diag_records = [r for r in index["records"] if r[0].get("kind") == "diagnostic"]
        self.assertIn(len(recipe_records), range(12, 19))
        self.assertGreaterEqual(len(diag_records), 200)
        self.assertIn("x:e0925", index["directory"])
        self.assertIn("x:kov-perf-001", index["directory"])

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
            "Regex": "std.regex.Regex", "Json": "std.json.JsonBuilder", "Http": "std.http.HttpClient",
            "TcpListener": "std.net.TcpListener", "File": "std.fs.File", "Channel": "std.sync.Channel",
        }
        for query, symbol in aliases.items():
            with self.subTest(query=query):
                envelope = self.query_json(query)
                self.assertEqual(envelope["layer"], "l1")
                self.assertEqual(envelope["query"], query)
                row = envelope["results"][0]
                self.assertEqual(row["symbol"], symbol)
                module, name = symbol.rsplit(".", 1)
                self.assertEqual(row["card"]["import"], f"import {module}.{{{name}}}")
                self.assertLessEqual(len(self.run_query(query, "--limit=1").stdout), 450)
        self.assertIn("select {", self.query_json("select")["results"][0]["card"]["example"])

    def test_stability_across_facades_and_expansion(self):
        for symbol in ("std.http.HttpClient", "std.mem.ArenaIsland", "std.io.Reactor", "std.obs.ProgressIncident"):
            with self.subTest(symbol=symbol):
                row, = self.query_json(symbol, "--full")["results"]
                self.assertEqual(row["stability"], "experimental")
        for symbol in ("std.io.Reader", "std.collections.Vec", "std.bytes.bitpack.BitpackReader", "std.regex.Regex"):
            row, = self.query_json(symbol, "--full")["results"]
            self.assertEqual(row["stability"], "stable")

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
        self.assertEqual(set(row) - {"cost"}, {"symbol", "kind", "module", "scope", "stability", "file", "line", "card"})
        self.assertEqual(row["stability"], "stable")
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
            self.assertEqual(row["signature"], "push(mut self, move value: T) -> void")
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

    def test_public_fields_traits_and_implementation_provenance(self):
        response, = self.query_json("HttpResponse")["results"]
        self.assertIn("status: i64", response["card"]["fields"])
        field, = self.query_json("HttpResponse.status")["results"]
        self.assertEqual((field["kind"], field["owner"], field["signature"]),
                         ("field", "HttpResponse", "status: i64"))
        trait, = self.query_json("HashKey")["results"]
        self.assertEqual(trait["kind"], "trait")
        self.assertTrue(any(m.endswith("hash(self) -> i64") for m in trait["card"]["members"]))
        for owner in ("HashKey", "Decimal", "String", "i64"):
            with self.subTest(owner=owner):
                method, = self.query_json(owner + ".hash")["results"]
                self.assertEqual((method["owner"], method["kind"], method["trait"]), (owner, "method", "HashKey"))
                self.assertTrue(method["signature"].endswith("hash(self) -> i64"))
        self.assertEqual({row["trait"] for row in self.query_json("File.read")["results"]}, {"Reader"})

    def test_expansion_respects_layer_budgets(self):
        summary = self.run_query("new", "--layer=l0", "--full", "--json").stdout
        self.assertLessEqual(len(summary), 512)
        self.assertTrue(json.loads(summary)["results"])
        for flags in [(), ("--schema=3",)]:
            answer = self.run_query("Vec", "--limit=56", "--json", *flags).stdout
            self.assertLessEqual(len(answer), 1536)
            self.assertEqual(json.loads(answer)["results"], self.query_json("Vec", *flags)["results"])

    def test_compact_expanded_and_exact_members(self):
        vec, = self.query_json("Vec")["results"]
        self.assertEqual(vec["scope"], "std")
        self.assertGreaterEqual(vec["card"]["total_members"], 40)
        self.assertLessEqual(len(generator.encoded(vec["card"]).encode()), 450)
        full, = self.query_json("--type", "Vec", "--full")["results"]
        methods = full["card"]["members"]
        self.assertEqual(len(methods), vec["card"]["total_members"])
        self.assertTrue(all("(" in method for method in methods))
        self.assertIn(".drop()", vec["card"]["cleanup"])
        self.assertIn("drop(", self.run_query("Vec", "--full").stdout.decode())
        limited, = self.query_json("Vec", "--limit=8")["results"]
        self.assertEqual(limited["card"]["members"], methods[:8])
        preview, = self.query_json("std.url.Url")["results"]
        expanded, = self.query_json("std.url.Url", "--full")["results"]
        fields = expanded["card"]["fields"]
        self.assertGreater(len(fields), len(preview["card"]["fields"]))
        self.assertEqual(self.query_json("std.url.Url", "--limit=5")["results"][0]["card"]["fields"], fields[:5])
        for name in ("push", "sort_by_no_suspend", "try_push_observed"):
            with self.subTest(name=name):
                method, = self.query_json("Vec." + name)["results"]
                self.assertEqual((method["kind"], method["owner"], method["trait"]), ("method", "Vec", None))
                self.assertEqual(method["import"], "import std.collections.{Vec}")
                self.assertTrue(method["signature"].startswith(name + "("))
                self.assertIn(method["signature"], methods)
                self.assertTrue(method["file"].startswith("std/"))
                self.assertIn("fn " + name, (ROOT / method["file"]).read_text().splitlines()[method["line"] - 1])
        compact = self.query_json("--module", "std.collections", "--limit=4")["results"]
        self.assertEqual([row["symbol"] for row in compact[:4]],
                         ["std.collections." + name for name in ("Vec", "HashMap", "HashSet", "Deque")])
        exports = self.query_json("--module", "std.collections")["results"]
        self.assertGreater(len(exports), 5)
        self.assertEqual([r["symbol"] for r in exports[:4]], [r["symbol"] for r in compact])
        self.assertLessEqual(len(exports), len(json.loads(find_file(INDEX_NAME).read_bytes())
                                           ["directory"]["d:std.collections"].split(",")))
        self.assertEqual(len(self.query_json("--module", "std.collections", "--limit=9")["results"]), 9)

    def test_honest_misses_and_bounded_hints(self):
        for key in ("std.sys", "std.sys.workspace", "std.contracts", "std.contracts.collections", "Vec.create", "std.internal",
                    "NoSuchSymbolXYZ", 'extern "C"', "Vec.lenght", "Vec.ln", "Vec.pus"):
            with self.subTest(key=key):
                answer = self.query_json(key)
                self.assertEqual(answer["results"], [])
                self.assertLessEqual(len(answer["suggestions"]), 5)
                self.assertEqual(answer, self.query_json(key))
        for key, expected in (("Vec.lenght", "Vec.len"), ("Vec.ln", "Vec.len"), ("Vec.pus", "Vec.push")):
            self.assertIn(expected, self.query_json(key)["suggestions"])
        for key in ("String", "Option", "Result", "Box", "RwLock", "Duration", "Path", "Command"):
            answer = self.query_json(key)
            self.assertTrue(bool(answer["results"]) ^ bool(answer["suggestions"]), key)

    def test_constructor_contract_and_qualification(self):
        slot, = self.query_json("FrozenVersionSlot", "--schema=3")["results"]
        self.assertIn("move initial", slot["card"]["constructor"])
        self.assertEqual(slot["data_movement"], "move")
        self.assertEqual(slot["failure"], "Result[FrozenVersionSlot[T], VersionSlotErr]")
        address, = self.query_json("AddrPort")["results"]
        self.assertTrue(address["card"]["constructor"].startswith("@pure AddrPort.new("))
        self.assertIn(b"@pure AddrPort.new(", self.run_query("AddrPort", "--format=agent").stdout)

    def test_v3_contracts_and_caps(self):
        for args, budget in [(("Vec", "--layer=l0"), 512), (("std.collections",), 1536),
                             (("--module", "std.collections"), 8192), (("Vec", "HashMap"), 8192)]:
            for fmt in [("--json",), ("--format=agent",), ("--json", "--schema=3")]:
                self.assertLessEqual(len(self.run_query(*args, *fmt).stdout), budget)
        self.assertNotIn("ownership", self.query_json("MemoryWriter")["results"][0])
        v3 = self.query_json("MemoryWriter", "--schema=3")
        self.assertEqual(v3["schema_version"], 3)
        self.assertEqual(v3["results"][0]["ownership"], "unique")
        agent = self.run_query("read_exact", "--format=agent").stdout
        self.assertIn(b"failure=Result[void, IoErr]", agent)
        self.assertIn(b"data_movement=borrow", agent)

    def test_bilingual_recall(self):
        # Two languages per task, including competing domains and hard filters.
        cases = (
            ("io.read_exact", "fill a slice", "精确读取字节", "no_alloc read buffer", "有界读满文件缓冲区"),
            ("io.write_all", "send all bytes", "完整写入切片", "writeall to a file", "全部写入消息字节"),
            ("io.memory_writer", "take bytes from memorywriter", "转移缓冲区所有权", "zero_copy writer", "零拷贝内存写入器"),
            ("collections.ordered_dedup", "remove duplicates in order", "保序去重", "linkedhashset for bytes", "文件集合去重"),
            ("collections.bounded_recover", "recover rejected value", "容量溢出取回元素", "bounded vector push", "有界集合拒绝恢复"),
            ("bytes.try_with_capacity", "fallible bytes reserve", "字节预分配", "try_reserve buffer", "内存容量申请失败"),
            ("json.cursor_roundtrip", "json encode and decode", "游标解析往返", "serialize json file", "配置序列化构建游标"),
            ("task.scope_timeout", "taskgroup deadline", "任务作用域超时", "cancel task on timeout", "通道任务超时取消"),
            ("sync.channel_select", "select receive channel", "多路复用通道", "bounded queue select", "有界通道接收字节"),
            ("sync.mutex_with_lock", "protect shared state", "互斥加锁", "lock a shared buffer", "保护文件临界区"),
            ("fs.write_atomic", "replace file safely", "临时文件落盘", "atomic save json", "原子写入配置文件"),
            ("err.anyerror_context", "wrap error cause", "错误上下文", "anyhow chain parse error", "任务异常包装根因"),
            ("std.bytes.bitpack", "extract packed fields", "二进制提取位域", "zero_copy decode bits", "无分配读取位流"),
            ("x.config_toml", "load toml settings", "加载分层配置", "parse toml file", "读取配置文件"),
            ("x.resilience", "retry with backoff", "失败重试策略", "bounded exponential delay", "有界任务重试退避"),
        )
        tags = {"zero_copy": "零拷贝", "no_alloc": "无分配", "bounded": "有界", "atomic": "原子"}
        ranks = []
        for expected, *prompts in cases:
            for prompt in prompts:
                results = self.query_json("--intent", prompt)["results"]
                required = {tag for tag, zh in tags.items() if tag in prompt or zh in prompt}
                for item in results:
                    self.assertLessEqual(required, set(item.get("constraints", [])), prompt)
                ids = [item["symbol"] for item in results[:2]]
                ranks.append(1 / (1 + ids.index(expected)) if expected in ids else 0)
        self.assertEqual(len(ranks), 60)
        recall = sum(bool(rank) for rank in ranks) / len(ranks)
        mrr = statistics.mean(ranks)
        print(f"Recall@2={recall:.4f} MRR@2={mrr:.4f}")
        self.assertGreaterEqual(recall, 0.95)
        self.assertGreaterEqual(mrr, 0.90)


    def test_v2_structured_cost_metadata(self):
        # Structured cost metadata is a backward-compatible schema_version: 2 extension.
        layout = self.query_json("std.alloc.Layout")
        self.assertEqual(layout["schema_version"], 2)
        row = layout["results"][0]
        self.assertEqual(row["cost"]["alloc"], "no_alloc")
        self.assertEqual(row["cost"]["suspend"], "no_suspend")
        self.assertIn("pure", row["cost"]["effects"])
        self.assertEqual(row["cost"]["complexity"], "O(1)")
        backoff = self.query_json("x.resilience.backoff_delay_ms")["results"][0]
        self.assertEqual(backoff["cost"]["alloc"], "no_alloc")
        self.assertEqual(backoff["cost"]["complexity"], "O(min(attempt, 63))")
        recipe = self.query_json("--recipe", "io.read_exact")
        self.assertEqual(recipe["schema_version"], 2)
        self.assertEqual(recipe["results"][0]["cost"]["alloc"], "no_alloc")
        agent = self.run_query("std.alloc.Layout", "--format=agent").stdout.decode()
        self.assertIn("cost=alloc:no_alloc", agent)
        self.assertIn("complexity:O(1)", agent)

    def test_cost_complexity_with_pipes_round_trips_in_all_formats(self):
        symbol = "std.math.gcd_i64"
        cost = {
            "alloc": "no_alloc",
            "suspend": "no_suspend",
            "effects": ["pure"],
            "complexity": "O(log(min(|a|,|b|)))",
        }
        for schema, flags in ((2, ()), (3, ("--schema=3",))):
            with self.subTest(schema=schema):
                answer = self.query_json(symbol, *flags)
                self.assertEqual(answer["schema_version"], schema)
                self.assertEqual(answer["results"][0]["symbol"], symbol)
                self.assertEqual(answer["results"][0]["cost"], cost)
        agent = self.run_query(symbol, "--format=agent").stdout.decode().splitlines()
        self.assertIn("cost=alloc:no_alloc,suspend:no_suspend,effects:pure,"
                      "complexity:O(log(min(|a|,|b|)))", agent)

    def test_error_code_and_bilingual_symptom_retrieval(self):
        for flag_args, expected_code in (
            (("--error", "E0925"), "E0925"),
            (("--error", "e0712"), "E0712"),
            (("--error", "borrow_escape"), "E0712"),
            (("--error", "KOV-PERF-001"), "KOV-PERF-001"),
            (("--error", "W0101"), "W0101"),
            (("E0925",), "E0925"),
            (("E0712",), "E0712"),
            (("KOV-PERF-001",), "KOV-PERF-001"),
        ):
            with self.subTest(args=flag_args):
                ans = self.query_json(*flag_args)
                self.assertEqual(ans["schema_version"], 2)
                self.assertEqual(ans["layer"], "l2")
                row = ans["results"][0]
                self.assertEqual(row["kind"], "diagnostic")
                self.assertEqual(row["code"], expected_code)
                self.assertTrue(row["invariant"] and row["wrong"] and row["right"])
        # Bilingual EN/ZH symptom retrieval via --problem / --intent
        symptom_cases = (
            ("E0925", "私有内部导入 std.internal"),
            ("E0925", "internal private import boundary"),
            ("E0712", "借用逃逸 视图生命周期"),
            ("E0712", "borrow escape view lifetime"),
            ("E0121", "legacy error union syntax"),
            ("E0725", "废弃 挂起 注解 may_suspend"),
            ("KOV-PERF-001", "大参数拷贝 热路径性能"),
        )
        for expected_code, prompt in symptom_cases:
            with self.subTest(prompt=prompt):
                results = self.query_json("--problem", prompt)["results"]
                codes = [r.get("code") for r in results[:2]]
                self.assertIn(expected_code, codes, f"{prompt} -> {codes}")

    def test_bilingual_and_error_p95_latency(self):
        queries = (
            ("--intent", "零拷贝内存写入器"),
            ("--intent", "retry with backoff"),
            ("--problem", "借用逃逸 视图生命周期"),
            ("--error", "E0925"),
            ("std.alloc.Layout",),
        )
        in_proc_ms = []
        for args in queries:
            for _ in range(5):
                result = self.run_query(*args, "--json", "--timings")
                self.assertRegex(result.stderr, rb"^lookup-ns=[1-9]\d*\r?\n$")
                in_proc_ms.append(int(result.stderr.split(b"=")[1]) / 1_000_000.0)
        in_proc_ms.sort()
        p95 = in_proc_ms[int(0.95 * (len(in_proc_ms) - 1))]
        self.assertLess(p95, 30.0, f"in-process P95 {p95:.3f}ms exceeded 30ms")

    def test_external_recipes(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            paths = sorted((ROOT / "std/recipes").glob("*.kova"))
            self.assertEqual(len(paths), 15)

            def run_recipe(path):
                header, body = path.read_text().split("package main", 1)
                name = header.splitlines()[0].split()[-1]
                code = self.run_query("--recipe", name, "--format=code").stdout
                self.assertLessEqual(len(code), 8192)
                self.assertEqual(code.decode(), "package main" + body)
                self.assertNotRegex(code.decode(), r"\[\s*\d+\s*\]\s*\w|\?|\.new\b|\blet\s+mut\b")
                folder = project / path.stem
                folder.mkdir()
                (folder / path.name).write_bytes(code)
                summaries = self.run_logged([str(BIN), "test", path.name],
                                            folder, self.compiler_env(), 240, b"[PASS] ")
                self.assertEqual(summaries, [f"[PASS] {name}"])

            with ThreadPoolExecutor(max_workers=4) as workers:
                jobs = {path: workers.submit(run_recipe, path) for path in paths}
                for path, job in jobs.items():
                    with self.subTest(recipe=path.stem):
                        job.result()
            source = project / "private.kova"
            source.write_text("package main\nimport std.internal\nfn main() -> i64 { return 0 }\n")
            result = subprocess.run([str(BIN), "check", "--format=json", source.name],
                                    cwd=project, env=self.compiler_env(), capture_output=True, timeout=60)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual([d["code"] for d in json.loads(result.stdout)["targets"][0]["diagnostics"]], ["E0925"])

    def test_intent_cjk_punctuation_breaks_han_runs(self):
        spaced = "零拷贝 无分配"
        expected_terms = list(generator.intent_terms(spaced))
        expected = self.query_json("--intent", spaced, "--schema=3")
        for punctuation in "，。、：；？！（）“”—…":
            with self.subTest(punctuation=punctuation):
                query = "零拷贝" + punctuation + "无分配"
                self.assertEqual(list(generator.intent_terms(query)), expected_terms)
                actual = self.query_json("--intent", query, "--schema=3")
                self.assertEqual(actual["results"], expected["results"])
                self.assertEqual(actual["suggestions"], expected["suggestions"])

        # A crafted posting list makes the Dice denominator decisive: extra
        # punctuation terms would reverse the two candidates' scores.
        original = json.loads(find_file("std_query_recipes.index").read_bytes())
        records = {record[0]["symbol"]: record for record in original["records"]}
        def recipe(name):
            row, code, contract = records[name]
            return {**row, "_code": code, "_contract": contract}
        rows = {
            "n:docs": "fs.write_atomic:3:1,io.write_all:3:20",
            "n:recipes": "2",
            "p:fs.write_atomic": [recipe("fs.write_atomic")],
            "p:io.write_all": [recipe("io.write_all")],
            "p:zz_unused": [{**recipe("io.write_all"), "_code": "unused " * 10000}],
            "w:零拷": "0:100,1:25",
            "w:拷贝": "1:25", "w:无分": "1:25", "w:分配": "1:25",
        }
        fixture = pin_recipe_checksum(generator.index_bytes(rows, original["version"]),
                                      original["fingerprint"], ("p:fs.write_atomic", "p:io.write_all"))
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
            index.with_name("std_query_recipes.index").write_bytes(fixture)
            missing = str(root / "missing")
            env = dict(os.environ, KOVA_STD_DIR=missing, KEEL_STD_DIR=missing, KEEL_INSTALLED_ROOT=missing)
            for query in (spaced, "零拷贝，无分配"):
                with self.subTest(scoring_query=query):
                    answer = self.run_query("--intent", query, "--schema=3", "--json",
                                            binary=binary, cwd=root, env=env)
                    results = json.loads(answer.stdout)["results"]
                    self.assertEqual([row["symbol"] for row in results],
                                     ["fs.write_atomic", "io.write_all"])

    def test_intent_skips_missing_recipe_record(self):
        baseline = self.query_json("--intent", "file", "--schema=3")["results"]
        self.assertEqual(baseline[0]["symbol"], "fs.write_atomic")
        self.assertGreaterEqual(len(baseline), 2)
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
            recipes = bytearray(find_file("std_query_recipes.index").read_bytes())
            parsed = json.loads(recipes)
            docs = parsed["directory"]["n:docs"].split(",")
            original = next(doc.encode() for doc in docs[:int(parsed["directory"]["n:recipes"])]
                            if doc.startswith("fs.write_atomic:"))
            self.assertEqual(recipes.count(original), 1)
            recipes = recipes.replace(original, original.replace(b"fs.write_atomic:", b"fs.write_atomiX:"), 1)

            # The final record is unrelated to this query.
            recipes = pin_recipe_checksum(recipes, parsed["fingerprint"], ("p:fs.write_atomic",))
            index.with_name("std_query_recipes.index").write_bytes(recipes)
            missing = str(root / "missing")
            env = dict(os.environ, KOVA_STD_DIR=missing, KEEL_STD_DIR=missing, KEEL_INSTALLED_ROOT=missing)
            answer = self.run_query("--intent", "file", "--schema=3", "--json",
                                    binary=binary, cwd=root, env=env)
            results = json.loads(answer.stdout)["results"]
            self.assertTrue(results)
            self.assertIn(baseline[1]["symbol"], [row["symbol"] for row in results])
            self.assertNotIn("fs.write_atomic", [row["symbol"] for row in results])

    def test_recipe_and_intent_protocol(self):
        for selector in ("--how", "--problem", "--intent"):
            answer = self.query_json(selector, "指数退避", "--schema=3")
            recipe = answer["results"][0]
            self.assertEqual(recipe["id"], "x.resilience")
            self.assertEqual(recipe["failure"], "Result[T,E]")
        self.assert_lookup(self.run_query("--how", "hashmap", "--json").stdout, "std.collections.HashMap")
        self.assertEqual(self.query_json("--recipe", "missing")["results"], [])
        self.assertEqual(self.query_json("--how", "atomic no_alloc")["results"], [])
        agent = self.run_query("--recipe", "io.memory_writer", "--format=agent").stdout
        self.assertIn(b"ownership=unique", agent)
        self.assertIn(b"data_movement=move", agent)
        self.assertIn(b"failure=IoErr", agent)
        self.assertEqual(self.run_query("--intent", "atomic file", "--format=code").stdout,
                         self.run_query("--recipe", "fs.write_atomic", "--format=code").stdout)
        self.run_query("--recipe", "missing", "--format=code", status=1)
        for args in (("--how",), ("--recipe",), ("Vec", "--format=code"),
                     ("--recipe", "io.write_all", "--format=code", "--json")):
            self.run_query(*args, status=2)

    def test_excluded_experimental_type(self):
        for symbol in ("std.obs.Counter", "std.obs.Counter.inc", "Counter.create"):
            self.assertEqual(self.query_json(symbol)["results"], [])

    def test_impl_and_redirects(self):
        first, = self.query_json("--impl", "Fs", "--limit=1")["results"]
        self.assertEqual((first["owner"], first["stability"]), ("MemFs", "stable"))
        self.assertEqual(self.query_json("--impl", "HashKey.String")["results"][0]["trait"], "HashKey")
        for old, new in (("std.config", "x.config"), ("std.extract", "std.bytes.bitpack")):
            self.assertEqual(self.query_json(old)["suggestions"], [new])
        self.assertIn("std.json.JsonCursor", [r["symbol"] for r in self.query_json("json")["results"]])

    def test_merged_and_summary_layers(self):
        for key, expected in (("json", "std.json.JsonCursor"), ("http", "std.http.HttpResponse"),
                              ("regex", "std.regex.Regex")):
            with self.subTest(key=key):
                answer = self.query_json(key, "--layer=all")
                symbols = [row["symbol"] for row in answer["results"]]
                self.assertIn(expected, symbols)
                self.assertEqual(len(symbols), len(set(symbols)))
                self.assertEqual(answer["suggestions"], [])
        summary = self.query_json("Vec", "--layer=l0")
        self.assertEqual(summary["layer"], "l0")
        self.assertIn("std.collections", [row["symbol"] for row in summary["results"]])
        self.assertTrue(all(row["stability"] == "stable" for row in summary["results"]))
        self.assertTrue(all(row["kind"] == "module" for row in summary["results"]))

    def test_batch_and_extensions(self):
        keys = ["Vec", "HashMap", "x.toml"]
        batch = json.loads(self.run_query(*keys, "--format=json").stdout)
        self.assertEqual(set(batch), {"schema_version", "version", "fingerprint", "queries"})
        self.assertEqual(batch["schema_version"], 2)
        self.assertEqual([answer["query"] for answer in batch["queries"]], keys)
        for answer in batch["queries"]:
            self.assertEqual(set(answer), {"query", "layer", "results", "suggestions"})
            single = self.query_json(answer["query"])
            self.assertEqual(single, {**{k: batch[k] for k in batch if k != "queries"}, **answer})
        self.assertEqual(self.query_json("--batch", "Vec")["queries"], batch["queries"][:1])
        packages = json.loads((ROOT / "contracts/std_core_manifest.json").read_text())["packages"]
        for key in sorted(name for name in packages if name.startswith("x.")):
            results = self.query_json("--module", key)["results"]
            self.assertTrue(results)
            self.assertTrue(all(row["scope"] == "x" and row["stability"] == "x" and row["file"].startswith("x/") for row in results))

    def test_scoped_help(self):
        result = subprocess.run([str(BIN), "help", "query"], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(b"CLI0001", result.stderr + result.stdout)
        self.assertEqual(result.stdout, self.run_query("--help").stdout)
        self.assertIn(b"--batch", result.stdout)

    def test_error_schema(self):
        for flags, schema in [((), 2), (("--schema=3",), 3)]:
            for args in [("a" * 257,), ("Vec", "--bad"), ("Vec",) * 25]:
                error = json.loads(self.run_query(*args, "--json", *flags, status=2).stdout)
                self.assertEqual(error["schema_version"], schema)
                self.assertFalse(error["ok"])

    def test_adversarial_queries_and_json_usage_errors(self):
        for key in ('a"b', "a\nb", "::"):
            with self.subTest(key=key[:16]):
                answer = self.query_json(key)
                self.assertEqual(answer["query"], key)
                self.assertEqual(answer["results"], [])
        self.run_query("a" * 8192, "--json", status=2)
        for args in (("--bad", "--json"), ("--limit=-1", "--json"), ("--limit=0", "--json"),
                     ("--format=json", "--type"), ("--layer=l1", "--format=json")):
            with self.subTest(args=args):
                error = json.loads(self.run_query("Vec", *args, status=2).stdout)
                self.assertEqual(error["schema_version"], 2)
                self.assertIs(error["ok"], False)
                self.assertTrue(error["error"])

    @unittest.skipIf(os.name == "nt", "symlinking an executable requires privileges on Windows")
    def test_symlink_with_isolated_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            link = root / "bin/kova"
            link.parent.mkdir()
            link.symlink_to(BIN)
            missing = str(root / "absent")
            env = dict(os.environ, PATH="/usr/bin:/bin", KEEL_INSTALLED_ROOT=missing, KOVA_STD_DIR=missing)
            answer = self.run_query("Vec", "--json", binary=link, cwd=root, env=env)
            self.assertEqual(json.loads(answer.stdout)["results"][0]["symbol"], "std.collections.Vec")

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
            recipes = index.with_name("std_query_recipes.index")
            data = find_file(recipes.name).read_bytes()
            lookup = ("--intent", "backoff", "--json")
            for broken in (data[:-1], data.replace(b"query-v3-", b"query-v2-", 1)):
                recipes.write_bytes(broken)
                self.run_query(*lookup, status=1, cwd=root, binary=binary, env=env)
            recipes.write_bytes(data)
            self.assert_lookup(self.run_query(*lookup, cwd=root, binary=binary, env=env).stdout,
                               "x.resilience")
            sdk = root / "relocated"
            (sdk / "index").mkdir(parents=True)
            (sdk / "std").mkdir()
            moved = index.rename(sdk / "index" / INDEX_NAME)
            for variable, location in (
                ("KEEL_INSTALLED_ROOT", sdk), ("KEEL_INSTALLED_ROOT", str(sdk) + "/"),
                ("KOVA_STD_DIR", sdk / "std"), ("KOVA_STD_DIR", str(sdk / "std") + "/"),
            ):
                with self.subTest(variable=variable, location=location):
                    relocated = dict(env, PATH="/usr/bin:/bin", **{variable: str(location)})
                    result = self.run_query("Vec", "--format=json", binary=binary, cwd=root, env=relocated)
                    self.assertEqual(json.loads(result.stdout)["results"][0]["symbol"], "std.collections.Vec")
            missing_index = self.run_query("Vec", "--json", status=1, binary=binary, cwd=root, env=env)
            self.assertIs(json.loads(missing_index.stdout)["ok"], False)
            shared = root / "share/kova/index" / INDEX_NAME
            shared.parent.mkdir(parents=True)
            moved.rename(shared)
            shared_result = self.run_query("Vec", "--json", binary=binary, cwd=root, env=env)
            self.assertEqual(json.loads(shared_result.stdout)["results"][0]["symbol"], "std.collections.Vec")
            shared.rename(index)
            original = index.read_bytes()
            # A self-consistent same-version pair must not outrank this compiler's SDK.
            version = json.loads(original)["version"]
            stale = generator.index_bytes({"e:arc": [{"symbol": "OldArc"}]}, version)
            stale_sdk = version + "-" + json.loads(stale)["fingerprint"]
            index.write_bytes(stale)
            recipes.write_bytes(generator.index_bytes({"n:recipes": "0"}, stale_sdk))
            rejected = self.run_query("Arc", "--schema=3", "--json", status=1, cwd=root, binary=binary, env=env)
            self.assertEqual(json.loads(rejected.stdout)["schema_version"], 3)
            shared.write_bytes(original)
            shared_recipes = shared.with_name(recipes.name)
            shared_recipes.write_bytes(data)
            self.assert_lookup(self.run_query(*lookup, cwd=root, binary=binary, env=env).stdout, "x.resilience")
            shared.unlink()
            shared_recipes.unlink()
            index.write_bytes(original)
            recipes.write_bytes(generator.index_bytes({"n:recipes": "0"}, json.loads(data)["version"]))
            self.run_query(*lookup, status=1, cwd=root, binary=binary, env=env)
            recipes.write_bytes(data)
            directory = json.loads(original)["directory"]
            offset, _ = map(int, directory["e:arc"].split(",")[0].split(":"))
            payload = original.index(b'"records":[\n') + len(b'"records":[\n')
            damaged = bytearray(original)
            self.assertEqual(damaged[payload + offset], ord("{"))
            damaged[payload + offset] = ord("!")
            index.write_bytes(damaged)
            error = self.run_query("Arc", "--json", status=1, cwd=root, binary=binary, env=env)
            self.assertIn("incompatible", json.loads(error.stdout)["error"])
            shared.write_bytes(original)
            self.run_query("Arc", "--json", cwd=root, binary=binary, env=env)
            shared.unlink()
            span = directory["e:arc"].encode()
            for invalid in (b"9" * len(span), b"0:" + b"9" * (len(span) - 2), b"-" * len(span)):
                marker = b'"e:arc":"' + span
                index.write_bytes(original.replace(marker, b'"e:arc":"' + invalid, 1))
                error = self.run_query("Vec", "Arc", "--format=json", status=1, cwd=root, binary=binary, env=env)
                self.assertIs(json.loads(error.stdout)["ok"], False)
            for invalid in (original[:-8], original.replace(b'"schema_version":2', b'"schema_version":0', 1)):
                index.write_bytes(invalid)
                error = self.run_query("Arc", "--json", status=1, cwd=root, binary=binary, env=env)
                self.assertIs(json.loads(error.stdout)["ok"], False)
            error = self.run_query("Arc", status=1, cwd=root, binary=binary, env=env)
            self.assertIn(b"missing or incompatible", error.stderr)

            # A read-only descriptor rejects writes. Help would normally exit
            # with 0 and the damaged index with 1. A failed write must yield 2.
            with open(os.devnull, "rb") as rejected:
                for args in (["--help"], ["Arc", "--json", "--schema=3"], ["Arc"]):
                    result = subprocess.run([str(binary), "query", *args], cwd=root, env=env,
                                            stdout=rejected, stderr=rejected, timeout=10)
                    self.assertEqual(result.returncode, 2, args)

    def assert_lookup(self, response, expected):
        results = json.loads(response)["results"]
        if expected is None:
            self.assertEqual(results, [])
        else:
            self.assertEqual(results[0]["symbol"], expected)

    def test_subprocess_latency(self):
        for args, expected in LOOKUPS:
            with self.subTest(args=args):
                elapsed = []
                for _ in range(5 if STRICT_BENCH else 1):
                    started = time.perf_counter_ns()
                    response = self.run_query(*args, "--json").stdout
                    elapsed.append(time.perf_counter_ns() - started)
                    self.assert_lookup(response, expected)
                if STRICT_BENCH:
                    self.assertLess(statistics.median(elapsed) / 1_000_000, 50)

    def test_in_process_index_read_lookup_and_serialization_latency(self):
        # Time the installed driver from index load through serialization. The
        # subprocess clock in test_subprocess_latency also includes startup.
        for args, expected in LOOKUPS:
            with self.subTest(args=args):
                measurements = []
                for _ in range(9):
                    result = self.run_query(*args, "--json", "--timings")
                    self.assert_lookup(result.stdout, expected)
                    self.assertRegex(result.stderr, rb"^lookup-ns=[1-9]\d*\r?\n$")
                    measurements.append(int(result.stderr.split(b"=")[1]))
                if STRICT_BENCH:
                    self.assertLess(statistics.median(measurements) / 1_000_000, 5)

    @staticmethod
    def compiler_env():
        return dict(os.environ, KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"),
                    KEEL_INSTALLED_ROOT=str(ROOT))

    def test_index_publication_rejects_a_nonexistent_example_method(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "compiler").mkdir()
            shutil.copy(ROOT / "compiler/kova_s1.kova", root / "compiler/kova_s1.kova")
            rows = {"d:std.collections": [{"symbol": "std.collections.Vec", "module": "std.collections",
                                          "kind": "struct", "stability": "stable"}]}
            examples = {("import std.collections.{Vec}",
                         "let v = Vec[i64].new(); defer v.drop(); v.missing_query_example()")}
            argv = ["generate_std_query_index.py", "--root", str(root)]
            out = root / "index"
            errors = io.StringIO()
            verify = generator.verify_doc_examples
            with patch.object(generator, "build_rows", return_value=(rows, examples)), \
                    patch.object(generator, "verify_doc_examples",
                                 side_effect=lambda _, compiler, data: verify(ROOT, compiler, data)):
                with patch.object(sys, "argv", [*argv, "--update-fingerprints"]):
                    generator.main()
                with patch.object(sys, "argv", [*argv, "--out", str(out / INDEX_NAME),
                                               "--doc-examples", str(out / EXAMPLES_NAME),
                                               "--compiler", str(BIN)]), redirect_stderr(errors):
                    with self.assertRaises(SystemExit) as failed:
                        generator.main()
            self.assertEqual(failed.exception.code, 2)
            self.assertIn("E0201", errors.getvalue())
            self.assertIn("missing_query_example", errors.getvalue())
            self.assertFalse(out.exists())

    def test_published_examples_pass_native_doc_runner(self):
        # The native runner checks each module in a separate compiler process.
        # Distribute complete fences across workers without merging their imports.
        blocks = find_file(EXAMPLES_NAME).read_text(encoding="utf-8").split("\n///\n")
        self.assertTrue(all(block.startswith("/// ```kova,no_run\n") for block in blocks))
        workers = min(8, len(blocks))

        def check_group(group):
            with tempfile.TemporaryDirectory() as temp:
                examples = Path(temp) / EXAMPLES_NAME
                examples.write_text("\n///\n".join(group).rstrip() + "\n", encoding="utf-8")
                summaries = self.run_logged([str(BIN), "test", "--doc", str(examples), "--compiler", str(BIN)],
                                            temp, self.compiler_env(), 240, b"doc-test result:")
                self.assertEqual(summaries, [f"doc-test result: ok. {len(group)} passed; 0 failed; 0 ignored"])

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(check_group, (blocks[i::workers] for i in range(workers))))


if __name__ == "__main__":
    unittest.main()
