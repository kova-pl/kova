"""Publish A, re-export through B and check C with no source dependencies."""
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests/fixtures/kov2101"
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build-kov2101/kova")).resolve()


class Kov2101PublishedCursorTests(unittest.TestCase):
    @classmethod
    def invoke(cls, cwd, *args, cache=False):
        return subprocess.run([BIN, *args], cwd=cwd, text=True, capture_output=True,
                              env=dict(os.environ, KOVA_STD_DIR=str(ROOT / "std"),
                                       KEEL_STD_DIR=str(ROOT / "std"), KOVA_SOURCE_ROOT=str(ROOT),
                                       KEEL_SOURCE_ROOT=str(ROOT), KOVA_NO_CACHE="0" if cache else "1",
                                       KEEL_NO_CACHE="0" if cache else "1"),
                              timeout=90)

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="kov2101-")
        cls.addClassCleanup(tmp.cleanup)
        a, b, cls.client = [Path(tmp.name) / x for x in "abc"]
        for directory in (a, b, cls.client):
            directory.mkdir()
        for src, cwd, dest in (("provider/cursor_api", a, b),
                               ("wrapper/cursor_wrap", b, cls.client)):
            path = shutil.copy(FIX / (src + ".kova"), cwd)
            result = cls.invoke(cwd, "check", Path(path).name, "--emit-bmeta")
            if result.returncode:
                raise AssertionError(result.stdout + result.stderr)
            Path(path).unlink()
            (dest / (Path(path).stem + ".bmeta")).write_text(result.stdout)
        shutil.copy(b / "cursor_api.bmeta", cls.client)

    def check(self, source, code=None, cache=False):
        (self.client / "main.kova").write_text(source)
        p = self.invoke(self.client, "check", "main.kova", "--json", cache=cache)
        self.assertEqual(p.returncode, int(bool(code)), p.stdout + p.stderr)
        errors = [d for d in json.loads(p.stdout)["targets"][0]["diagnostics"]
                  if d["severity"] == "error"]
        self.assertEqual({d["code"] for d in errors}, {code} if code else set(), errors)
        return errors

    def fixture(self, name, code=None):
        return self.check((FIX / "clients" / (name + ".kova")).read_text(), code)

    def test_00_published_direct(self):
        self.fixture("current_row")

    def test_capture_manager(self):
        error = self.fixture("stale_capture", "E0712")[0]
        self.assert_sites(error, [(6, 19), (9, 13), (10, 12)])
        managed = self.source("""    let arena = ArenaMgr.create(ByteSize.b(4096))
    defer arena.destroy()
    let Some(row) = c.next() else { return 1 }
    let data = with (mem: arena) { row.header.payload }
    c.reset()
    return data.len()""").replace("fn main()", "import std.mem.{ArenaMgr, ByteSize}\nfn main()")
        self.check(managed.replace("    c.reset()", ""), None)
        self.check(managed, "E0712")

    def test_overwrite_err(self):
        self.fixture("overwrite_err", "E0712")

    def source(self, body):
        return """package main
import cursor_api.{Cursor, RowView}
import cursor_wrap.{payload}
import std.collections.{Vec}

fn main() -> i64 {
    let mut c = Cursor.new()
""" + body + "\n}\n"

    def row(self, body):
        return self.source("    let Some(row) = c.next() else { return 1 }\n" + body)

    def projection(self, pkg, name):
        summary = json.loads((self.client / (pkg + ".bmeta")).read_text())["summary"]
        version, _, _, rows = summary["semantic_facts"]
        self.assertEqual(version, 5)
        return next(row[5] for row in rows if row[1] == name)

    def test_published_direct(self):
        proof = self.projection("cursor_api", "Cursor.next")
        self.assertEqual(proof[:7], ["cursor_api", "Cursor.next", [3], 2, 0, "header.payload", 15])
        self.check(self.row("    return row.header.payload.len()"))

    def test_deep_private_storage(self):
        doc = json.loads((self.client / "cursor_api.bmeta").read_text())
        fields = doc["declarations"].split("pub struct DeepOpaque {", 1)[1].split("}", 1)[0]
        self.assertIn("__kova_borrowed_storage: []u8,", fields)
        self.assertNotIn("Layer5", fields)

    def test_private_storage(self):
        path = self.client / "cursor_api.bmeta"
        raw = path.read_text()
        doc = json.loads(raw)
        self.assertNotIn("private_bytes", doc["declarations"])
        src = self.source("""    let Some(row) = c.opaque() else { return 1 }
    c.reset()
    let _ = row.read_byte()
    return 0""").replace("import cursor_wrap.{payload}", "")
        self.check(src.replace("    c.reset()", ""))
        self.check(src, "E0712")
        try:
            doc["declarations"] = doc["declarations"].replace("__kova_borrowed_storage: []u8,", "")
            path.write_text(json.dumps(doc))
            (self.client / "main.kova").write_text(src)
            p = self.invoke(self.client, "check", "main.kova", "--json")
            self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("KFCT0005", p.stderr + p.stdout)
        finally:
            path.write_text(raw)

    def test_nested_signature_imports(self):
        decls = json.loads((self.client / "cursor_wrap.bmeta").read_text())["declarations"]
        for name in ("Cursor", "RowView", "BatchView"):
            self.assertIn("import cursor_api.{" + name + "}", decls)
        src = self.row("    c.reset()\n    return row.header.payload.len()")
        src = src.replace("{payload}", "{forward_row}").replace("c.next()", "forward_row(mut c)")
        self.check(src.replace("    c.reset()", ""))
        self.check(src, "E0712")

    def test_if_let_union_is_unproven(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "choice.kova"
            shutil.copy(self.client / "cursor_api.bmeta", tmp)
            path.write_text("""package choice
import cursor_api.{Cursor}
pub fn choose(mut c: Cursor, fallback: []u8) -> []u8 {
    let data = if let Some(row) = c.next() {
        row.header.payload
    } else {
        fallback
    }
    return data
}
""")
            result = self.invoke(tmp, "check", path.name, "--emit-bmeta")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            proof = json.loads(result.stdout)["summary"]["semantic_facts"][3][0][5]
            self.assertIsNone(proof[4])
            self.assertTrue(proof[-1] & 1)
            path.unlink()
            (Path(tmp) / "choice.bmeta").write_text(result.stdout)
            (Path(tmp) / "main.kova").write_text(
                "package main\nimport choice.{choose}\nfn main() -> i64 { return 0 }\n")
            result = self.invoke(tmp, "check", "main.kova", "--json")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("KFCT0003", result.stdout)

    def test_published_wrapper(self):
        proof = self.projection("cursor_wrap", "payload")
        self.assertEqual(proof[:7], ["cursor_api", "Cursor.next_result", [3, 1], 2, 0, "header.payload", 15])
        self.check(self.source("""    let Ok(data) = payload(mut c, false) else { return 1 }
    c.reset()
    return data.len()"""), "E0712")
        self.check(self.row("    let _ = payload(mut c, true)\n    return row.header.payload.len()"), "E0712")

    def assert_sites(self, error, coordinates):
        sites = error["related"]
        self.assertEqual([s["kind"] for s in sites], ["created", "invalidated", "reused"])
        self.assertEqual([(s["line"], s["col"]) for s in sites], coordinates)
        self.assertTrue(all(Path(s["file"]).name == "main.kova" for s in sites))

    def test_derived_diagnostic_chain(self):
        error = self.check(self.row("""    let bytes = row.header.payload
    c.reset()
    return bytes.len()"""), "E0712")[0]
        self.assert_sites(error, [(8, 21), (10, 5), (11, 12)])
        error = self.check(self.row("""    let saved = || row.header.payload.len()
    let mut out = Vec[fn() -> i64].new()
    out.push(saved)
    c.close()
    return out.len()"""), "E0712")[0]
        self.assert_sites(error, [(8, 21), (12, 5), (13, 12)])

    def test_stale_advance_diagnostic_chain(self):
        source = self.row("    let _ = c.next()\n    return row.header.payload.len()")
        error = self.check(source, "E0712")[0]
        sites = error["related"]
        self.assertEqual([(x["kind"], x["line"]) for x in sites],
                         [("created", 8), ("invalidated", 9), ("reused", 10)])
        self.assertEqual([x["col"] for x in sites], [21, 13, 12])
        self.assertTrue(all(Path(x["file"]).name == "main.kova" for x in sites))
        self.assertEqual(error["line"], 9)

    def test_reset_close(self):
        for op in ("reset", "close"):
            with self.subTest(op=op):
                self.check(self.row(f"    c.{op}()\n    return row.header.payload.len()"), "E0712")
        self.check(self.row("""    let old = row.tag
    c.reset()
    let Some(fresh) = c.next() else { return 1 }
    return fresh.header.payload.len() - old"""))

    def test_overwrite_err_no_new_loan(self):
        self.check(self.source("""    if let Err(code) = c.next_result(true) {
        c.reset()
        return code
    }
    return 0"""))

    def test_scan_reentrant(self):
        for op in ("let _ = c.next()", "c.reset()", "c.close()"):
            with self.subTest(op=op):
                self.check(self.source("    c.scan(mut |r: RowView| { let _ = r.tag; " + op + " })\n    return 0"), "E0944")

    def test_inferred_suspend(self):
        doc = json.loads((self.client / "cursor_api.bmeta").read_text())
        rows = doc["summary"]["semantic_facts"][3]
        self.assertIs(next(r[4][2] for r in rows if r[1] == "published_wait"), True)
        self.check(self.row("    published_wait()\n    return row.header.payload.len()")
                   .replace("Cursor, RowView", "Cursor, RowView, published_wait"), "E0912")

    def test_transitive_published_suspend(self):
        src = self.row("    wait_again()\n    return row.header.payload.len()")
        src = src.replace("Cursor, RowView", "Cursor, RowView, published_wait")
        src = src.replace("fn main()", "fn wait_again() { published_wait() }\nfn main()")
        self.check(src, "E0912")

    def test_suspend(self):
        self.check(self.row("""    let _ = select { tick_ns(0) => 0 }
    return row.header.payload.len()"""), "E0912")
        self.check(self.row("    let n = row.header.payload.len()\n    return row.header.payload.len() - n"))

    def test_collect(self):
        for ty, value, use in (("RowView", "row", "out[0].header.payload.len()"),
                               ("[]u8", "row.header.payload", "out[0].len()"),
                               ("fn() -> i64", "|| row.header.payload.len()", "out[0]()")):
            with self.subTest(ty=ty):
                self.check(self.row(f"""    let mut out = Vec[{ty}].new()
    out.push({value})
    c.close()
    return {use}"""), "E0712")

    def test_nested_callbacks(self):
        for ty, value in (("Option[fn() -> i64]", "Some(saved)"),
                          ("Boxed", "Boxed { cb: saved }")):
            with self.subTest(ty=ty):
                src = self.row(f"""    let saved = || row.header.payload.len()
    let mut out = Vec[{ty}].new()
    out.push({value})
    c.close()
    return out.len()""").replace("fn main()", "struct Boxed { cb: fn() -> i64 }\nfn main()")
                self.check(src.replace("    c.close()", ""))
                self.check(src, "E0712")

    def test_independent(self):
        self.assertEqual(self.projection("cursor_api", "Cursor.external")[4], 1)
        self.fixture("stable_external")
        self.check(self.row("""    let mut other = Cursor.new()
    let _ = other.next()
    other.close()
    return row.header.payload.len()"""))
        self.check(self.row("""    let tag = row.tag
    let saved = || tag
    c.close()
    return saved()"""))

    def test_derived_fields(self):
        for bind, use in (("row.header.payload", "saved.len()"),
                          ("|| row.header.payload.len()", "saved()")):
            with self.subTest(bind=bind):
                src = self.source(f"""    let mut pair = Pair {{ left: Cursor.new(), right: Cursor.new() }}
    let Some(row) = pair.left.next() else {{ return 1 }}
    let saved = {bind}
    pair.right.reset()
    return {use}""").replace("fn main()", "struct Pair { left: Cursor, right: Cursor }\nfn main()")
                self.check(src)
                self.check(src.replace("right.reset()", "left.reset()"), "E0712")

    def test_merged_capture_diagnostic_chain(self):
        src = self.source("""    let mut pair = Pair { left: Cursor.new(), right: Cursor.new() }
    let Some(left) = pair.left.next() else { return 1 }
    let Some(right) = pair.right.next() else { return 2 }
    let both = || right.header.payload.len() + left.header.payload.len()
    let saved = || both()
    pair.right.reset()
    return saved()""").replace("fn main()", "struct Pair { left: Cursor, right: Cursor }\nfn main()")
        self.check(src.replace("    pair.right.reset()", ""))
        error = self.check(src, "E0712")[0]
        self.assert_sites(error, [(10, 22), (14, 5), (15, 12)])

    def test_indirect_field_mutation(self):
        src = """package main
import cursor_api.{Cursor}
struct Pair { left: Cursor, right: Cursor }
fn use_pair(callback: @no_suspend fn(mut Cursor) -> void) -> i64 {
    let mut pair = Pair { left: Cursor.new(), right: Cursor.new() }
    let Some(row) = pair.left.next() else { return 1 }
    callback(mut pair.right)
    return row.header.payload.len()
}
fn main() -> i64 { return 0 }
"""
        self.check(src)
        self.check(src.replace("mut pair.right", "mut pair.left"), "E0712")

    def test_independent_fields_and_batches(self):
        source = self.source("""    let mut pair = Pair { left: Cursor.new(), right: Cursor.new() }
    let Some(row) = pair.left.next() else { return 1 }
    let Some(batch) = pair.right.next_batch() else { return 2 }
    return row.header.payload.len() + batch.rows.len()""")
        source = source.replace("fn main()", "struct Pair { left: Cursor, right: Cursor }\nfn main()")
        self.check(source)
        self.check(source.replace("pair.right.next_batch()", "pair.left.next_batch()"), "E0712")
        self.check(self.source("""    let Some(batch) = c.next_batch() else { return 1 }
    let _ = c.next()
    return batch.rows.len()"""), "E0712")

    def test_pinned_generation(self):
        self.fixture("pinned_reuse", "E0712")
        p = self.invoke(ROOT, "run", "--opt=0", FIX / "lease_test.kova")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_snapshot(self):
        self.fixture("owned_snapshot")

    def test_source_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            for src in ("provider/cursor_api", "wrapper/cursor_wrap"):
                shutil.copy(FIX / (src + ".kova"), tmp)
            for case in ("current_row", "stable_external", "owned_snapshot"):
                path = shutil.copy(FIX / "clients" / (case + ".kova"), Path(tmp) / "main.kova")
                p = self.invoke(tmp, "run", "--opt=0", path)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_legacy_metadata_tampered_metadata_cache_refresh(self):
        path = self.client / "cursor_api.bmeta"
        raw = path.read_text()
        source = 'package main\nimport cursor_api.{Cursor}\nfn main() -> i64 {\n' \
                 '    let mut c = Cursor.new()\n    let Some(r) = c.next() else { return 1 }\n' \
                 '    return r.header.payload.len()\n}\n'
        self.check(source, cache=True)
        original = json.loads(raw)
        mutations = {"control": copy.deepcopy(original["summary"]["semantic_facts"])}
        for kind in ("target", "identity", "path", "insufficient", "source", "legacy", "precondition", "v4_flag", "abi"):
            section = copy.deepcopy(original["summary"]["semantic_facts"])
            proof = next(row[5] for row in section[3] if row[1] == "Cursor.next")
            if kind == "target":
                section[1] = "other-target 8 little"
            elif kind in ("precondition", "v4_flag"):
                proof[-1] |= 8 if kind == "precondition" else 32
            elif kind == "abi":
                pass  # Keep the semantic digest valid.
            elif kind == "legacy":
                section[0] = 4
                for row in section[3]:
                    row.pop()
            else:
                index, value = {"identity": (1, "Cursor.other"), "path": (5, "header.tag"),
                                "insufficient": (6, 7), "source": (4, None)}[kind]
                proof[index] = value
            mutations[kind] = section

        # Use the real wire digest implementation to distinguish semantic
        # rejection from a broken checksum. No Python BLAKE3 dependency.
        lines = ["package main", "import stage1.hir_facts.fact_wire.{bmeta_fact_digest_version}",
                 "fn main() -> i64 {"]
        for version, target, _, rows in mutations.values():
            encoded = json.dumps(json.dumps(rows, separators=(",", ":")))
            lines.append(f'    println(bmeta_fact_digest_version({version}, "cursor_api", "{target}", {encoded}))')
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "main.kova"
            helper.write_text("\n".join(lines + ["    return 0", "}"]))
            p = self.invoke(tmp, "run", "--opt=0", helper)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            digests = p.stdout.splitlines()
        self.assertEqual(len(digests), len(mutations))
        for section, digest in zip(mutations.values(), digests):
            section[2] = digest
        self.assertEqual(mutations["control"][2], original["summary"]["semantic_facts"][2])
        mutations["missing"] = None
        mutations["digest"] = copy.deepcopy(original["summary"]["semantic_facts"])
        mutations["digest"][2] = "0" * 64
        try:
            for kind, section in mutations.items():
                with self.subTest(kind=kind):
                    doc = copy.deepcopy(original)
                    if kind == "abi":
                        doc["summary"]["bmeta_layers"]["abi"] = "l3_abi_v2"
                    if section is None:
                        del doc["summary"]["semantic_facts"]
                    else:
                        doc["summary"]["semantic_facts"] = section
                    path.write_text(json.dumps(doc))
                    self.check(source, None if kind == "control" else "KFCT0003", cache=True)
        finally:
            path.write_text(raw)
        self.check(source, cache=True)


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        BIN = Path(sys.argv.pop(1)).resolve()
    unittest.main()
