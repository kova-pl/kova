"""KOV-2078 source, staged enforcement and offline package contracts."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SEED = Path(__file__).parents[1] / "fixtures" / "kov2078" / "seed.kova"


class Openness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.source = self.work / "seed.kova"
        shutil.copyfile(SEED, self.source)

    def cli(self, *args, strict=False, ok=True, fast=False):
        env = dict(os.environ, KOVA_REQUIRE_TYPE_OPENNESS="1" if strict else "0")
        env.update(KOVA_CACHE_DIR=str(self.work / "cache"), KOVA_NO_CACHE="0",
                   KOVA_NOOP_FASTPATH="1", KOVA_FRONTEND_CACHE="1")
        env["KOVA_QUERY_CHECK"] = "1" if fast else "0"
        compiler = Path(env["KOVA_BIN"]).resolve()
        if sys.platform == "win32" and not compiler.suffix:
            compiler = compiler.with_suffix(".exe")
        result = subprocess.run([compiler, *args], cwd=self.work, env=env,
                                text=True, encoding="utf-8", capture_output=True, timeout=90)
        self.assertGreaterEqual(result.returncode, 0, result)
        self.assertEqual(result.returncode == 0, ok, result)
        return result.stdout if ok else result.stdout + result.stderr

    def emit(self, name="seed", strict=False):
        return json.loads(self.cli("check", "--emit-bmeta", name + ".kova", strict=strict))

    def test_seed_and_staged_gate(self):
        types = self.emit(strict=True)["summary"]["wire"]["types"]
        self.assertEqual({t["name"]: t["openness"] for t in types},
                         {"State": "open", "Point": "closed"})
        for decl in ("pub struct New {}", "pub enum New { A }"):
            self.source.write_text("package seed\n" + decl + "\n", encoding="utf-8", newline="\n")
            self.assertEqual(self.emit()["summary"]["wire"]["types"][0]["openness"],
                             "unspecified")
            for fast in (False, True):
                err = self.cli("check", self.source.name, strict=True, ok=False, fast=fast)
                self.assertIn("requires @open or @closed", err)

    def test_invalid_annotations(self):
        for decl in ("@open struct Internal {}", "@closed enum Local { A }",
                     "@open @open pub struct S {}", "@closed @closed pub enum E { A }",
                     "@open @closed pub enum E { A }", "@open(1) pub struct S {}",
                     "@closed() pub struct S {}", "@open fn f() {}", "@closed type T = i64",
                     "struct S { @open x: i64 }", "enum E { @closed A }",
                     "@closed const X: i64 = 1", "@open trait T {}",
                     "@annotation struct open {}", "@annotation struct closed {}",
                     "@fake.open pub struct S {}", "@open pub enum Option { A }",
                     "@open pub enum Result { A }", "@open pub enum Ordering { A }"):
            with self.subTest(decl=decl):
                self.source.write_text("package seed\n" + decl + "\n", encoding="utf-8", newline="\n")
                self.assertIn("E0801", self.cli("check", self.source.name, ok=False))

    def test_closure_dependency_cold_and_cached(self):
        self.source.write_text("package seed\n@open pub enum State { Ready }\nfn read(s: State) -> i64 { return match s { State.Ready => 1, } }\n"
                               "pub fn add(x: i64) -> i64 {\n"
                               "    let f: fn(i64) -> i64 = |y: i64| { return x + y }\n"
                               "    return f(1)\n}\n", encoding="utf-8", newline="\n")
        main = self.work / "main.kova"
        for value in (1, 2):
            # Invalidate only the consumer so the second build rehydrates seed.
            main.write_text("package app\nimport seed\n"
                            f"fn main() {{ let _ = seed.add({value}) }}\n", encoding="utf-8", newline="\n")
            self.cli("build", "main.kova", "-o", "app.exe" if sys.platform == "win32" else "app")

    def test_open_match_depends_on_defining_package(self):
        match = "fn read(s: State) -> i64 { return match s { State.Ready => 1, } }\n"
        self.source.write_text("package seed\n@open pub enum State { Ready }\n" + match, encoding="utf-8", newline="\n")
        self.cli("check", "seed.kova")
        (self.work / "main.kova").write_text("package app\nimport seed.{State}\n" + match, encoding="utf-8", newline="\n")
        self.assertIn("E0846", self.cli("check", "main.kova", ok=False))

    def test_strict_after_warm_compat_build(self):
        self.source.write_text("package seed\npub struct New {}\nfn main() {}\n", encoding="utf-8", newline="\n")
        args = ("build", "seed.kova", "-o", "app.exe" if sys.platform == "win32" else "app")
        self.cli(*args)
        self.cli(*args)
        self.assertIn("requires @open or @closed", self.cli(*args, strict=True, ok=False))

    def start_query_daemon(self, strict=False):
        socket = (self.work / "query.sock").as_posix()
        self.cli("daemon", "start", "--socket", socket, strict=strict)
        self.addCleanup(self.cli, "daemon", "stop", "--socket", socket)
        return ("daemon", "query-check", "--socket", socket)

    @unittest.skipIf(sys.platform == "win32", "daemon worker spawn requires POSIX")
    def test_explicit_daemon_client_mode(self):
        self.source.write_text("package seed\npub struct New {}\n", encoding="utf-8", newline="\n")
        args = (*self.start_query_daemon(), "seed.kova")
        self.cli(*args)
        self.assertIn("requires @open or @closed", self.cli(*args, strict=True, ok=False))
        self.cli(*args)

    def test_associated_type_annotations(self):
        for ann in ("@open", "@closed", "@fake.open", "@closed(1)"):
            for decl in (f"trait T {{ {ann} type Item }}",
                         "trait T { type Item }\nstruct S {}\n"
                         f"impl T for S {{ {ann} type Item = i64 }}"):
                with self.subTest(decl=decl):
                    self.source.write_text("package seed\n" + decl + "\n", encoding="utf-8", newline="\n")
                    self.assertIn("E0801", self.cli("check", self.source.name, ok=False))

    def test_derive(self):
        self.source.write_text("package seed\n@derive(Debug)\n@open\n"
                               "pub struct Label { pub value: i64 }\n", encoding="utf-8", newline="\n")
        summary = self.emit()["summary"]
        self.assertEqual(summary["wire"]["types"][0]["openness"], "open")
        self.assertEqual(summary["definition_locations"][0]["file"], "seed.kova")

    def test_offline_reexport_and_legacy_rejection(self):
        header = self.emit()
        self.source.unlink()
        metadata = self.work / "seed.bmeta"
        metadata.write_text(json.dumps(header), encoding="utf-8", newline="\n")
        relay = self.work / "relay.kova"
        relay.write_text("package relay\nimport seed as src\npub type Alias = src.Point\n", encoding="utf-8", newline="\n")
        forwarded = self.emit("relay")
        self.assertEqual(forwarded["summary"]["reexports"]["Alias"], "seed.Point")
        relay.unlink()
        (self.work / "relay.bmeta").write_text(json.dumps(forwarded), encoding="utf-8", newline="\n")
        (self.work / "main.kova").write_text(
            "package app\nimport relay\nimport seed\n"
            "fn take(x: relay.Alias) -> seed.Point { return x }\nfn main() {}\n", encoding="utf-8", newline="\n")
        self.cli("check", "main.kova")
        if sys.platform != "win32":
            query = (*self.start_query_daemon(), "main.kova")
            self.cli(*query)
            self.cli(*query)
        info = json.loads(self.cli("query", "relay.Alias", "--file", "main.kova", "--json"))
        self.assertEqual(info["openness"], "closed")
        self.assertEqual(info["canonical_symbol"], "seed.Point")
        self.assertEqual(info["defining_package_id"], header["summary"]["package_instance"])
        self.assertEqual(info["definition"]["file"], "seed.kova")
        self.assertEqual(info["definition"]["line"], 4)
        for row in header["summary"]["wire"]["types"]:
            del row["openness"]
        header["summary"]["required_features"].remove("type_openness_v1")
        metadata.write_text(json.dumps(header), encoding="utf-8", newline="\n")
        self.assertIn("rebuild", self.cli("check", "main.kova", ok=False))
        if sys.platform == "win32":
            return
        self.assertIn("rebuild", self.cli(*query, ok=False))
        (self.work / "main.kova").write_text("package app\nfn main() {}\n", encoding="utf-8", newline="\n")
        self.cli(*query)

    @unittest.skipIf(sys.platform == "win32", "daemon worker spawn requires POSIX")
    def test_daemon_recovers_after_stale_header_pin(self):
        # Keep both headers individually valid so the error occurs only when
        # the daemon checks relay's pin against the replacement seed.
        relay = self.work / "relay.kova"
        relay.write_text("package relay\nimport seed as src\npub type Alias = src.Point\n", encoding="utf-8", newline="\n")
        forwarded = self.emit("relay")
        relay.unlink()
        (self.work / "relay.bmeta").write_text(json.dumps(forwarded), encoding="utf-8", newline="\n")
        self.source.write_text("package seed\n@closed pub struct Point { pub x: i64, pub y: i64 }\n", encoding="utf-8", newline="\n")
        replacement = self.emit()
        self.source.unlink()
        (self.work / "seed.bmeta").write_text(json.dumps(replacement), encoding="utf-8", newline="\n")

        main = self.work / "main.kova"
        main.write_text("package app\nimport relay\nimport seed\nfn main() {}\n", encoding="utf-8", newline="\n")
        query = (*self.start_query_daemon(), main.name)
        self.assertIn("metadata dependency identity mismatch for seed", self.cli(*query, ok=False))
        # Same workspace and socket. Leave the offending header on disk.
        main.write_text("package app\nfn main() {}\n", encoding="utf-8", newline="\n")
        self.cli(*query)
