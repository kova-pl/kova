"""Exercise the generated index, native lookup, and the published examples."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import unittest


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
HAN_RE = re.compile(r"[\u3400-\u9fff]+")


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def intent_terms(text):
    words = re.findall(r"[a-z0-9]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text).lower())
    yield from words
    for run in HAN_RE.findall(text):
        for i in range(len(run) - 1):
            yield run[i:i + 2]


def recipe_sources(root):
    sources = [*(root / "std/recipes").glob("*.kova"), *(root / "x").glob("*/recipes/*.kova")]
    return sorted(sources, key=lambda path: (path.name, path))


def fixture_index_bytes(rows, version):
    """Minimal fixture serializer for negative checksum/stale-index tests."""
    payload = bytearray()
    directory = []
    spans = {}
    for key, rows_at_key in sorted(rows.items()):
        if isinstance(rows_at_key, str):
            directory.append(f"{encoded(key)}:{encoded(rows_at_key)}")
            continue
        offsets = []
        for row in rows_at_key:
            public = {k: v for k, v in row.items() if not k.startswith("_")}
            parts = [public, row.get("_code") or "\n", row.get("_contract", ["value", "copy", "infallible"])]
            record = ",\t".join(map(encoded, parts)).encode()
            if record not in spans:
                if payload:
                    payload.extend(b",\n")
                payload.extend(b"[")
                spans[record] = f"{len(payload)}:{len(record)}"
                payload.extend(record)
                payload.extend(b"]")
            offsets.append(spans[record])
        directory.append(f'{encoded(key)}:"{",".join(offsets)}"')
    directory_bytes = (",\n".join(directory) + "\n").encode("utf-8")
    header = (f'{{"schema_version":2,"version":{encoded(version)},'
              f'"sdk_id":"query-v3-{version}","fingerprint":"0000000000000000","directory_bytes":{len(directory_bytes)},'
              f'"payload_bytes":{len(payload)},\n"directory":{{\n').encode("ascii")
    data = header + directory_bytes + b'},\n"records":[\n' + payload + b"\n]}\n"
    checksum = 0xcbf29ce484222325
    end = len(data) & ~7
    for word, in struct.iter_unpack("<Q", memoryview(data)[len(header) & ~7:end]):
        checksum = ((checksum ^ word) * 1099511628211) & 0xffffffffffffffff
    for byte in data[end:]:
        checksum = ((checksum ^ byte) * 1099511628211) & 0xffffffffffffffff
    return data.replace(b"0000000000000000", f"{checksum:016x}".encode(), 1)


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
        self.assertIn("'runtime', 'std', 'x', 'index'", (scripts / "install.ps1").read_text())

    def test_native_reindex_and_check_index_reproducibility(self):
        if not BIN.is_file():
            self.skipTest(f"KOVA_BIN does not exist: {BIN}")
        check = subprocess.run(
            [str(BIN), "query", "--check-index", "--root", str(ROOT)],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        bare = subprocess.run(
            [str(BIN), "query", "--reindex", "--root", str(ROOT)],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(bare.returncode, 2, bare.stdout + bare.stderr)
        with tempfile.TemporaryDirectory() as temp:
            out_a = Path(temp) / "a" / INDEX_NAME
            ex_a = Path(temp) / "a" / EXAMPLES_NAME
            out_b = Path(temp) / "b" / INDEX_NAME
            ex_b = Path(temp) / "b" / EXAMPLES_NAME
            for out_path, ex_path in ((out_a, ex_a), (out_b, ex_b)):
                res = subprocess.run(
                    [str(BIN), "query", "--reindex", "--root", str(ROOT),
                     "--out", str(out_path), "--doc-examples", str(ex_path)],
                    cwd=ROOT, capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            first = out_a.read_bytes()
            self.assertEqual(first, out_b.read_bytes())
            self.assertEqual(ex_a.read_bytes(), ex_b.read_bytes())
            self.assertEqual(
                out_a.with_name("std_query_recipes.index").read_bytes(),
                out_b.with_name("std_query_recipes.index").read_bytes(),
            )
            self.assertEqual(first, find_file(INDEX_NAME).read_bytes(),
                             "the compiler's offline index is stale for this SDK surface")
            for name in (b"KeyDependencies", b"CoMutex", b"IsolationBody", b"IsolationCall"):
                self.assertFalse(name in first, name)
            index = json.loads(first)
            self.assertEqual(index["schema_version"], 2)
            self.assertRegex(index["fingerprint"], r"^[0-9a-f]{16}$")
            keys = list(index["directory"])
            self.assertEqual(keys, sorted(set(keys)))
            for module in ("simd", "bits", "math", "mem", "derive", "meta", "par"):
                self.assertIn(f"d:std.{module}", index["directory"])
            self.assertNotIn("i:std.err.isolationbody.isolationcall", index["directory"])
            self.assertNotIn("e:contextlayout.write_record", index["directory"])
            directory, payload = first.split(b'"directory":{\n', 1)[1].split(b'},\n"records":[\n', 1)
            self.assertEqual(index["directory_bytes"], len(directory))
            self.assertEqual(index["payload_bytes"], len(payload) - len(b"\n]}\n"))
            spans = {span for key, offsets in index["directory"].items()
                     if not key.startswith(("s:", "r:")) for span in offsets.split(",")}
            self.assertEqual(len(spans), len(index["records"]))
            for span, record in zip(sorted(spans, key=lambda span: int(span.split(":")[0])), index["records"]):
                start, size = map(int, span.split(":"))
                self.assertEqual(json.loads(b"[" + payload[start:start + size] + b"]"), record)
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
                    self.assertLessEqual(len(encoded(card).encode()), 450, row["symbol"])
                    self.assertLessEqual(len(card["members"]), 3)
            self.assertGreater(count, 100)

    def test_bilingual_index_is_bound_to_symbol_surface(self):
        symbols = find_file(INDEX_NAME).read_bytes()
        self.assertLessEqual(len(symbols), 7_000_000)
        header = json.loads(symbols)
        sdk = header["version"] + "-" + header["fingerprint"]
        data = find_file("std_query_recipes.index").read_bytes()
        self.assertLessEqual(len(data), 300_000)
        index = json.loads(data)
        self.assertEqual(index["sdk_id"], "query-v3-" + sdk)
        self.assertIn("w:重试", index["directory"])
        self.assertIn("w:backoff", index["directory"])
        self.assertNotIn(b"std.obs.counter:", data)
        self.assertNotIn(b"std.obs.Counter", symbols)
        self.assertNotIn(b"e:std.obs.counter", symbols)
        self.assertEqual(len(index["records"]), len(recipe_sources(ROOT)))
        self.assertEqual(int(index["directory"]["n:recipes"]), len(index["records"]))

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
        for path in (INDEX_NAME, EXAMPLES_NAME, "std/http/server.kova", "x/toml/toml.kova"):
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
        self.assertEqual(set(row), {"symbol", "kind", "module", "scope", "stability", "file", "line", "card"})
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
        traits = self.query_json("Hash")["results"]
        trait, = (row for row in traits if row["symbol"] == "std.hash.Hash")
        self.assertEqual(trait["kind"], "trait")
        self.assertTrue(any("hash_into" in m for m in trait["card"]["members"]))
        for owner in ("Hash", "Decimal", "String", "i64"):
            with self.subTest(owner=owner):
                methods = self.query_json(owner + ".hash_into")["results"]
                self.assertTrue(any((row["owner"], row["kind"], row["trait"]) ==
                                    (owner, "method", "Hash") for row in methods), methods)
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
        self.assertLessEqual(len(encoded(vec["card"]).encode()), 450)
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

    def test_performance_recipes(self):
        cases = {
            "zero-copy-view": ("zero copy view", "零拷贝切片"),
            "avoid-loop-clone": ("avoid clone in loop", "避免循环克隆"),
            "hot-loop-alloc": ("W0961 W0952", "热循环预分配"),
            "vectorize-loop": ("vectorize loop", "向量化"),
            "hashmap-vs-btree": ("HashMap BTree", "哈希表集合"),
        }
        for name, prompts in cases.items():
            with self.subTest(recipe=name):
                recipe, = self.query_json("--recipe", name)["results"]
                self.assertEqual(recipe["id"], name)
                for prompt in prompts:
                    self.assertEqual(self.query_json("--how", prompt)["results"][0]["symbol"], name, prompt)
        self.assert_lookup(self.run_query("HashMap", "--json").stdout, "std.collections.HashMap")

    def test_external_recipes(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            paths = recipe_sources(ROOT)
            self.assertEqual({p.relative_to(ROOT).as_posix() for p in paths if ROOT / "x" in p.parents},
                             {"x/config/recipes/x_config_toml.kova", "x/resilience/recipes/x_resilience.kova"})
            self.assertEqual(len(paths), 21)

            def run_recipe(path):
                header, body = path.read_text().split("package main", 1)
                name = header.splitlines()[0].split()[-1]
                code = self.run_query("--recipe", name, "--format=code").stdout
                self.assertLessEqual(len(code), 8192)
                self.assertEqual(code.decode(), "package main" + body)
                # OnceLock has no create or with_capacity constructor.
                self.assertNotRegex(code.decode().replace("OnceLock[i64].new()", ""),
                                    r"\[\s*\d+\s*\]\s*\w|\?|\.new\b")
                folder = project / path.stem
                folder.mkdir()
                (folder / path.name).write_bytes(code)
                summaries = self.run_logged([str(BIN), "test", path.name],
                                            folder, self.compiler_env(), 240, b"[PASS] ")
                self.assertEqual(summaries, [f"[PASS] example_{path.stem}"])

            with ThreadPoolExecutor(max_workers=4) as workers:
                jobs = {path: workers.submit(run_recipe, path) for path in paths}
                for path, job in jobs.items():
                    with self.subTest(recipe=path.stem):
                        job.result()

    def test_external_project_rejects_private_import(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            source = project / "private.kova"
            source.write_text("package main\nimport std.internal\nfn main() -> i64 { return 0 }\n")
            result = subprocess.run([str(BIN), "check", "--format=json", source.name],
                                    cwd=project, env=self.compiler_env(), capture_output=True, timeout=60)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual([d["code"] for d in json.loads(result.stdout)["targets"][0]["diagnostics"]], ["E0925"])

    def test_intent_cjk_punctuation_breaks_han_runs(self):
        spaced = "零拷贝 无分配"
        expected_terms = list(intent_terms(spaced))
        expected = self.query_json("--intent", spaced, "--schema=3")
        for punctuation in "，。、：；？！（）“”—…":
            with self.subTest(punctuation=punctuation):
                query = "零拷贝" + punctuation + "无分配"
                self.assertEqual(list(intent_terms(query)), expected_terms)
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
        fixture = pin_recipe_checksum(fixture_index_bytes(rows, original["version"]),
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
        self.assertEqual(self.query_json("--impl", "Hash.String")["results"][0]["trait"], "Hash")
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
            stale = fixture_index_bytes({"e:arc": [{"symbol": "OldArc"}]}, version)
            stale_sdk = version + "-" + json.loads(stale)["fingerprint"]
            index.write_bytes(stale)
            recipes.write_bytes(fixture_index_bytes({"n:recipes": "0"}, stale_sdk))
            rejected = self.run_query("Arc", "--schema=3", "--json", status=1, cwd=root, binary=binary, env=env)
            self.assertEqual(json.loads(rejected.stdout)["schema_version"], 3)
            shared.write_bytes(original)
            shared_recipes = shared.with_name(recipes.name)
            shared_recipes.write_bytes(data)
            self.assert_lookup(self.run_query(*lookup, cwd=root, binary=binary, env=env).stdout, "x.resilience")
            shared.unlink()
            shared_recipes.unlink()
            index.write_bytes(original)
            recipes.write_bytes(fixture_index_bytes({"n:recipes": "0"}, json.loads(data)["version"]))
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
