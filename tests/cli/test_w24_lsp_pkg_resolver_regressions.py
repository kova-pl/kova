"""Regression tests for W24 LSP symbol/signature/import resolution, workspace dep edges, and library root paths."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

def lsp_frame(method: str, request_id: int | None = None, params: dict | None = None) -> bytes:
    msg: dict = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        msg["id"] = request_id
    if params is not None:
        msg["params"] = params
    body = json.dumps(msg).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def lsp_responses(stream: bytes) -> list[dict]:
    out: list[dict] = []
    pos = 0
    while pos < len(stream):
        sep = stream.find(b"\r\n\r\n", pos)
        if sep < 0:
            break
        headers = stream[pos:sep].decode("ascii", errors="replace")
        length = 0
        for line in headers.split("\r\n"):
            if line.lower().startswith("content-length:"):
                length = int(line.split(":", 1)[1].strip())
        body_start = sep + 4
        body_end = body_start + length
        out.append(json.loads(stream[body_start:body_end].decode("utf-8")))
        pos = body_end
    return out


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BIN = ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova")
COMPILER = Path(os.environ.get("KOVA_BIN", DEFAULT_BIN)).absolute()


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("Z3_BIN", None)
    if extra:
        env.update(extra)
    return env


def run_lsp(session: bytes, cwd: str, extra_env: dict[str, str] | None = None) -> list[dict]:
    result = subprocess.run(
        [str(COMPILER), "lsp"],
        input=session,
        cwd=cwd,
        env=clean_env(extra_env),
        capture_output=True,
        timeout=180,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"kova lsp exited with {result.returncode}:\n"
            f"{result.stderr.decode(errors='replace')[-12000:]}"
        )
    return list(lsp_responses(result.stdout))


def write_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")



def load_ws_index_packages(idx_path: Path) -> dict[str, dict]:
    text = idx_path.read_text(encoding="utf-8")
    for line in text.splitlines():
        if '"packages":' in line:
            rec = json.loads(line.rstrip(","))
            meta = rec[0] if isinstance(rec, list) else rec
            return {pkg["package"]: pkg for pkg in meta["packages"]}
    raise AssertionError(f"packages metadata record not found in {idx_path}")


class W24LspPkgResolverRegressionTests(unittest.TestCase):
    def test_finding1_enum_impl_methods_in_document_symbol(self):
        src = (
            "package main\n\n"
            "pub enum Status {\n"
            "    Ok,\n"
            "    Err,\n"
            "}\n\n"
            "impl Status {\n"
            "    pub fn is_ok(self) -> bool {\n"
            "        match self {\n"
            "            Status.Ok => true,\n"
            "            Status.Err => false,\n"
            "        }\n"
            "    }\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-w24-f1-") as directory:
            path = Path(directory) / "main.kova"
            write_utf8(path, src)
            doc = {"uri": path.as_uri()}
            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": src,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/documentSymbol",
                    request_id=2,
                    params={"textDocument": doc},
                )
                + lsp_frame("shutdown", request_id=3)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory)
            resp = next(m for m in messages if m.get("id") == 2)
            symbols = resp["result"]
            status_sym = next(s for s in symbols if s["name"] == "Status")
            self.assertEqual(status_sym["kind"], 10)
            children = [(c["name"], c["kind"]) for c in status_sym["children"]]
            self.assertEqual(children, [("Ok", 22), ("Err", 22), ("is_ok", 6)])

        # Cross-file impl block: methods must appear as top-level fn items without leaking param/local.
        types_src = (
            "package demo\n\n"
            "pub struct Counter {\n"
            "    pub value: i64,\n"
            "}\n"
        )
        methods_src = (
            "package demo\n\n"
            "impl Counter {\n"
            "    pub fn bump(self, delta: i64) -> i64 {\n"
            "        let next = self.value + delta\n"
            "        return next\n"
            "    }\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-w24-f1-xfile-") as directory:
            types_path = Path(directory) / "types.kova"
            methods_path = Path(directory) / "methods.kova"
            write_utf8(types_path, types_src)
            write_utf8(methods_path, methods_src)
            types_doc = {"uri": types_path.as_uri()}
            methods_doc = {"uri": methods_path.as_uri()}
            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **types_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": types_src,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **methods_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": methods_src,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/documentSymbol",
                    request_id=2,
                    params={"textDocument": methods_doc},
                )
                + lsp_frame("shutdown", request_id=3)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory)
            resp = next(m for m in messages if m.get("id") == 2)
            symbols = resp["result"]
            top = [(sym["name"], sym["kind"]) for sym in symbols]
            self.assertEqual(top, [("bump", 6)])
            self.assertEqual(symbols[0]["children"], [])

    def test_finding2_signature_help_skips_effects_of_annotation(self):
        src = (
            "package main\n\n"
            "@effects_of(cb)\n"
            "pub fn apply_two(x: i64, cb: fn(i64) -> i64) -> i64 {\n"
            "    return cb(x)\n"
            "}\n\n"
            "pub struct Boxed {\n"
            "    pub v: i64,\n"
            "}\n\n"
            "impl Boxed {\n"
            "    @effects_of(cb)\n"
            "    pub fn map(self, scale: i64, cb: fn(i64) -> i64) -> i64 {\n"
            "        return cb(self.v * scale)\n"
            "    }\n"
            "}\n\n"
            "pub fn main() -> i64 {\n"
            "    let b = Boxed { v: 3 }\n"
            "    let a = apply_two(10, |n| n + 1)\n"
            "    let c = b.map(2, |n| n + 1)\n"
            "    return a + c\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-w24-f2-") as directory:
            path = Path(directory) / "main.kova"
            write_utf8(path, src)
            doc = {"uri": path.as_uri()}
            lines = src.splitlines()
            fn_line = next(i for i, l in enumerate(lines) if "apply_two(10," in l)
            fn_arg0_col = lines[fn_line].index("10")
            fn_arg1_col = lines[fn_line].index("|n|")
            m_line = next(i for i, l in enumerate(lines) if "b.map(2," in l)
            m_arg0_col = lines[m_line].index("2,")
            m_arg1_col = lines[m_line].index("|n|")

            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": src,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/signatureHelp",
                    request_id=2,
                    params={
                        "textDocument": doc,
                        "position": {"line": fn_line, "character": fn_arg0_col},
                    },
                )
                + lsp_frame(
                    "textDocument/signatureHelp",
                    request_id=3,
                    params={
                        "textDocument": doc,
                        "position": {"line": fn_line, "character": fn_arg1_col},
                    },
                )
                + lsp_frame(
                    "textDocument/signatureHelp",
                    request_id=4,
                    params={
                        "textDocument": doc,
                        "position": {"line": m_line, "character": m_arg0_col},
                    },
                )
                + lsp_frame(
                    "textDocument/signatureHelp",
                    request_id=5,
                    params={
                        "textDocument": doc,
                        "position": {"line": m_line, "character": m_arg1_col},
                    },
                )
                + lsp_frame("shutdown", request_id=6)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory)

            r2 = next(m for m in messages if m.get("id") == 2)["result"]
            r3 = next(m for m in messages if m.get("id") == 3)["result"]
            self.assertIsNotNone(r2)
            self.assertEqual(
                [p["label"] for p in r2["signatures"][0]["parameters"]],
                ["x: i64", "cb: @no_suspend fn(i64) -> i64"],
            )
            self.assertEqual(r2["activeParameter"], 0)
            self.assertEqual(
                [p["label"] for p in r3["signatures"][0]["parameters"]],
                ["x: i64", "cb: @no_suspend fn(i64) -> i64"],
            )
            self.assertEqual(r3["activeParameter"], 1)

            r4 = next(m for m in messages if m.get("id") == 4)["result"]
            r5 = next(m for m in messages if m.get("id") == 5)["result"]
            self.assertIsNotNone(r4)
            self.assertEqual(
                [p["label"] for p in r4["signatures"][0]["parameters"]],
                ["scale: i64", "cb: @no_suspend fn(i64) -> i64"],
            )
            self.assertEqual(r4["activeParameter"], 0)
            self.assertEqual(
                [p["label"] for p in r5["signatures"][0]["parameters"]],
                ["scale: i64", "cb: @no_suspend fn(i64) -> i64"],
            )
            self.assertEqual(r5["activeParameter"], 1)

    def test_finding3_disk_qualified_import_and_overlay_protection(self):
        helper_disk_v1 = (
            "package helper\n\n"
            "pub fn add(a: i64, b: i64) -> i64 {\n"
            "    return a + b\n"
            "}\n"
        )
        main_src = (
            "package main\n\n"
            "import helper.add\n\n"
            "pub fn main() -> i64 {\n"
            "    return add(1, 2)\n"
            "}\n"
        )
        # Case A: helper.kova only exists on disk, main.kova uses qualified single-symbol import.
        with tempfile.TemporaryDirectory(prefix="kova-w24-f3a-") as directory:
            write_utf8(Path(directory) / "helper.kova", helper_disk_v1)
            main_path = Path(directory) / "main.kova"
            write_utf8(main_path, main_src)
            main_doc = {"uri": main_path.as_uri()}
            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **main_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": main_src,
                        }
                    },
                )
                + lsp_frame("shutdown", request_id=2)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory)
            publishes = [
                m["params"]
                for m in messages
                if m.get("method") == "textDocument/publishDiagnostics"
                and m["params"]["uri"] == main_doc["uri"]
            ]
            self.assertTrue(publishes)
            self.assertEqual(publishes[-1]["diagnostics"], [])

        # Case B: helper.kova is open with unsaved didChange signature; disk must NOT overwrite overlay.
        helper_stale_disk = (
            "package helper\n\n"
            "pub fn add(a: i64) -> i64 {\n"
            "    return a\n"
            "}\n"
        )
        helper_unsaved_overlay = (
            "package helper\n\n"
            "pub fn add(a: i64, b: i64, c: i64) -> i64 {\n"
            "    return a + b + c\n"
            "}\n"
        )
        main_calls_overlay = (
            "package main\n\n"
            "import helper.add\n\n"
            "pub fn main() -> i64 {\n"
            "    return add(1, 2, 3)\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-w24-f3b-") as directory:
            helper_path = Path(directory) / "helper.kova"
            main_path = Path(directory) / "main.kova"
            write_utf8(helper_path, helper_stale_disk)
            write_utf8(main_path, main_calls_overlay)
            helper_doc = {"uri": helper_path.as_uri()}
            main_doc = {"uri": main_path.as_uri()}
            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **helper_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": helper_stale_disk,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**helper_doc, "version": 2},
                        "contentChanges": [{"text": helper_unsaved_overlay}],
                    },
                )
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **main_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": main_calls_overlay,
                        }
                    },
                )
                + lsp_frame("shutdown", request_id=2)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory)
            publishes = [
                m["params"]
                for m in messages
                if m.get("method") == "textDocument/publishDiagnostics"
                and m["params"]["uri"] == main_doc["uri"]
            ]
            self.assertTrue(publishes)
            self.assertEqual(publishes[-1]["diagnostics"], [])

        # Case C: Directly trigger try_load_disk_import's overlay protection branch.
        # sub/mod_b.kova is open with an unsaved didChange renaming its package from `sub.mod_b`
        # to `custom_pkg`, so has_active_pkg_or_stem("sub.mod_b.stale_only") returns false and
        # try_load_disk_import resolves dir/sub/mod_b.kova on disk and must preserve the open overlay.
        sub_disk = (
            "package sub.mod_b\n\n"
            "pub fn stale_only() -> i64 {\n"
            "    return 1\n"
            "}\n"
        )
        sub_overlay = (
            "package custom_pkg\n\n"
            "pub fn overlay_only(a: i64, b: i64) -> i64 {\n"
            "    return a + b\n"
            "}\n"
        )
        consumer_src = (
            "package consumer\n\n"
            "import custom_pkg.overlay_only\n\n"
            "pub fn run() -> i64 {\n"
            "    return overlay_only(2, 3)\n"
            "}\n"
        )
        trigger_src = (
            "package main\n\n"
            "import sub.mod_b.stale_only\n\n"
            "pub fn main() -> i64 {\n"
            "    return stale_only()\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-w24-f3c-") as directory:
            sub_path = Path(directory) / "sub" / "mod_b.kova"
            consumer_path = Path(directory) / "consumer.kova"
            trigger_path = Path(directory) / "main.kova"
            write_utf8(sub_path, sub_disk)
            write_utf8(consumer_path, consumer_src)
            write_utf8(trigger_path, trigger_src)
            sub_doc = {"uri": sub_path.as_uri()}
            consumer_doc = {"uri": consumer_path.as_uri()}
            trigger_doc = {"uri": trigger_path.as_uri()}
            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **sub_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": sub_disk,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**sub_doc, "version": 2},
                        "contentChanges": [{"text": sub_overlay}],
                    },
                )
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **trigger_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": trigger_src,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **consumer_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": consumer_src,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/documentSymbol",
                    request_id=2,
                    params={"textDocument": sub_doc},
                )
                + lsp_frame("shutdown", request_id=3)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory)
            sub_syms = next(m for m in messages if m.get("id") == 2)["result"]
            self.assertEqual([(sym["name"], sym["kind"]) for sym in sub_syms], [("overlay_only", 12)])
            consumer_pubs = [
                m["params"]
                for m in messages
                if m.get("method") == "textDocument/publishDiagnostics"
                and m["params"]["uri"] == consumer_doc["uri"]
            ]
            self.assertTrue(consumer_pubs)
            self.assertEqual(consumer_pubs[-1]["diagnostics"], [])

        # Case D: import helper.main (self-file name collision) and import helper.config
        # (sibling file name collision) must resolve dir/helper.kova instead of main.kova or config.kova.
        helper_collision_src = (
            "package helper\n\n"
            "pub fn main() -> i64 {\n"
            "    return 40\n"
            "}\n\n"
            "pub fn config() -> i64 {\n"
            "    return 2\n"
            "}\n"
        )
        unrelated_config_src = (
            "package config\n\n"
            "pub fn unrelated() -> i64 {\n"
            "    return 99\n"
            "}\n"
        )
        main_collision_src = (
            "package main\n\n"
            "import helper.main\n"
            "import helper.config\n\n"
            "pub fn entry() -> i64 {\n"
            "    return main() + config()\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-w24-f3d-") as directory:
            write_utf8(Path(directory) / "helper.kova", helper_collision_src)
            write_utf8(Path(directory) / "config.kova", unrelated_config_src)
            main_path = Path(directory) / "main.kova"
            write_utf8(main_path, main_collision_src)
            main_doc = {"uri": main_path.as_uri()}
            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **main_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": main_collision_src,
                        }
                    },
                )
                + lsp_frame("shutdown", request_id=2)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory)
            publishes = [
                m["params"]
                for m in messages
                if m.get("method") == "textDocument/publishDiagnostics"
                and m["params"]["uri"] == main_doc["uri"]
            ]
            self.assertTrue(publishes)
            self.assertEqual(publishes[-1]["diagnostics"], [])

        # Case E1: main.kova (package main) imports disk-only subpackage main/helper.kova
        # via `import main.helper.run`. Active parent package `main` must NOT suppress disk discovery.
        main_sub_helper_src = (
            "package main.helper\n\n"
            "pub fn run() -> i64 {\n"
            "    return 42\n"
            "}\n"
        )
        main_sub_entry_src = (
            "package main\n\n"
            "import main.helper.run\n\n"
            "pub fn main() -> i64 {\n"
            "    return run()\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-w24-f3e1-") as directory:
            write_utf8(Path(directory) / "main" / "helper.kova", main_sub_helper_src)
            main_path = Path(directory) / "main.kova"
            write_utf8(main_path, main_sub_entry_src)
            main_doc = {"uri": main_path.as_uri()}
            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **main_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": main_sub_entry_src,
                        }
                    },
                )
                + lsp_frame("shutdown", request_id=2)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory)
            publishes = [
                m["params"]
                for m in messages
                if m.get("method") == "textDocument/publishDiagnostics"
                and m["params"]["uri"] == main_doc["uri"]
            ]
            self.assertTrue(publishes)
            self.assertEqual(publishes[-1]["diagnostics"], [])

        # Case E2: acme.kova (package acme) is already open while main.kova imports
        # disk-only subpackage acme/payments.kova via `import acme.payments.Rate`.
        acme_parent_src = (
            "package acme\n\n"
            "pub fn version() -> i64 {\n"
            "    return 1\n"
            "}\n"
        )
        acme_payments_src = (
            "package acme.payments\n\n"
            "pub struct Rate {\n"
            "    pub bps: i64,\n"
            "}\n"
        )
        main_uses_payments_src = (
            "package main\n\n"
            "import acme.payments.Rate\n\n"
            "pub fn make_rate() -> Rate {\n"
            "    return Rate { bps: 25 }\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-w24-f3e2-") as directory:
            acme_path = Path(directory) / "acme.kova"
            write_utf8(acme_path, acme_parent_src)
            write_utf8(Path(directory) / "acme" / "payments.kova", acme_payments_src)
            main_path = Path(directory) / "main.kova"
            write_utf8(main_path, main_uses_payments_src)
            acme_doc = {"uri": acme_path.as_uri()}
            main_doc = {"uri": main_path.as_uri()}
            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **acme_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": acme_parent_src,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **main_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": main_uses_payments_src,
                        }
                    },
                )
                + lsp_frame("shutdown", request_id=2)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory)
            publishes = [
                m["params"]
                for m in messages
                if m.get("method") == "textDocument/publishDiagnostics"
                and m["params"]["uri"] == main_doc["uri"]
            ]
            self.assertTrue(publishes)
            self.assertEqual(publishes[-1]["diagnostics"], [])

    def test_finding4_workspace_dep_edge_qualified_import_and_cold_warm_parity(self):
        with tempfile.TemporaryDirectory(prefix="kova-w24-f4-") as directory:
            ws = Path(directory) / "ws"
            write_utf8(
                ws / "mod.kova",
                'Workspace {\n    members: ["packages/payments", "packages/app"],\n}\n',
            )
            write_utf8(
                ws / "packages" / "payments" / "mod.kova",
                'Mod {\n    name: "acme.payments",\n    version: "0.1.0",\n}\n',
            )
            write_utf8(
                ws / "packages" / "app" / "mod.kova",
                'Mod {\n    name: "acme.app",\n    version: "0.1.0",\n}\n',
            )
            payments_src = ws / "packages" / "payments" / "src" / "lib.kova"
            app_src = ws / "packages" / "app" / "src" / "lib.kova"
            payments_v1 = (
                "package acme.payments\n\n"
                "pub struct Rate {\n"
                "    pub v: i64,   \n"
                "}\n"
            )
            payments_v2 = (
                "package acme.payments\n\n"
                "pub struct Rate {\n"
                "    pub v: String,\n"
                "}\n"
            )
            # Equal-length replacement check (`i64,   ` -> `String,`, exact same byte length).
            self.assertEqual(len(payments_v1.encode("utf-8")), len(payments_v2.encode("utf-8")))
            app_v1 = (
                "package acme.app\n\n"
                "import acme.payments.Rate\n\n"
                "pub fn checkout(r: Rate) -> Rate {\n"
                "    return r\n"
                "}\n"
            )
            write_utf8(payments_src, payments_v1)
            write_utf8(app_src, app_v1)

            env = clean_env()
            # 1. inspect api-surface --package acme.app must pull in transitive dep acme.payments.
            pkg_surface = subprocess.run(
                [
                    str(COMPILER),
                    "inspect",
                    "api-surface",
                    str(ws),
                    "--package",
                    "acme.app",
                    "--json",
                ],
                cwd=str(ws),
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(
                pkg_surface.returncode,
                0,
                f"inspect api-surface failed:\nstdout={pkg_surface.stdout}\nstderr={pkg_surface.stderr}",
            )
            full_surface = subprocess.run(
                [str(COMPILER), "inspect", "api-surface", str(ws), "--json"],
                cwd=str(ws),
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(full_surface.returncode, 0, full_surface.stderr)
            pkg_json = json.loads(pkg_surface.stdout)
            full_json = json.loads(full_surface.stdout)
            pkg_syms = pkg_json["symbols"]
            full_app_syms = [r for r in full_json["symbols"] if r["package"] == "acme.app"]
            self.assertTrue(pkg_syms)
            self.assertEqual(pkg_syms, full_app_syms)

            # 2. Build warm workspace query index, then apply an upstream-only equal-length change
            #    to acme.payments (without touching acme.app) and verify transitive dirty propagation
            #    refreshes acme.app.checkout and matches a fresh KOVA_NO_CACHE=1 cold query byte-for-byte.
            warm_init = subprocess.run(
                [str(COMPILER), "query", "--workspace", "acme.app.checkout", "--json", "--schema=kova.query.v3"],
                cwd=str(ws),
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(warm_init.returncode, 0, warm_init.stderr)
            self.assertIn('"is_copy":true', warm_init.stdout)

            # Verify workspace_query.index recorded the acme.app -> acme.payments dep edge.
            idx_path = ws / "target" / ".kova" / "workspace_query.index"
            self.assertTrue(idx_path.is_file(), f"missing {idx_path}")
            pkg_by_name = load_ws_index_packages(idx_path)
            self.assertEqual(pkg_by_name["acme.app"]["deps"], "acme.payments")

            # Upstream-only equal-length update: modify ONLY acme.payments without touching acme.app.
            app_mtime_before = app_src.stat().st_mtime_ns
            write_utf8(payments_src, payments_v2)
            self.assertEqual(app_src.stat().st_mtime_ns, app_mtime_before)

            warm_upstream_only_checkout = subprocess.run(
                [str(COMPILER), "query", "--workspace", "acme.app.checkout", "--json", "--schema=kova.query.v3"],
                cwd=str(ws),
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(warm_upstream_only_checkout.returncode, 0, warm_upstream_only_checkout.stderr)
            self.assertIn('"is_copy":false', warm_upstream_only_checkout.stdout)

            warm_upstream_only_fee = subprocess.run(
                [str(COMPILER), "query", "--workspace", "acme.payments.Rate", "--json", "--schema=kova.query.v3"],
                cwd=str(ws),
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(warm_upstream_only_fee.returncode, 0, warm_upstream_only_fee.stderr)

            # Cold reference build in-place after wiping target/.kova cache (exact same root path, app_src still untouched).
            target_dir = ws / "target"
            if target_dir.exists():
                shutil.rmtree(target_dir)
            cold_env = clean_env({"KOVA_NO_CACHE": "1"})
            cold_ref_checkout = subprocess.run(
                [str(COMPILER), "query", "--workspace", "acme.app.checkout", "--json", "--schema=kova.query.v3"],
                cwd=str(ws),
                env=cold_env,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(cold_ref_checkout.returncode, 0, cold_ref_checkout.stderr)
            cold_ref_fee = subprocess.run(
                [str(COMPILER), "query", "--workspace", "acme.payments.Rate", "--json", "--schema=kova.query.v3"],
                cwd=str(ws),
                env=cold_env,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(cold_ref_fee.returncode, 0, cold_ref_fee.stderr)

            self.assertEqual(warm_upstream_only_checkout.stdout, cold_ref_checkout.stdout)
            self.assertEqual(warm_upstream_only_fee.stdout, cold_ref_fee.stdout)

    def test_finding4_stdlib_and_external_imports_do_not_match_workspace_leaf(self):
        with tempfile.TemporaryDirectory(prefix="kova-w24-f4-neg-") as directory:
            ws = Path(directory) / "ws"
            write_utf8(
                ws / "mod.kova",
                'Workspace {\n    members: ["packages/my_std", "packages/app"],\n}\n',
            )
            write_utf8(
                ws / "packages" / "my_std" / "mod.kova",
                'Mod {\n    name: "acme.std",\n    version: "0.1.0",\n}\n',
            )
            write_utf8(
                ws / "packages" / "app" / "mod.kova",
                'Mod {\n    name: "acme.app",\n    version: "0.1.0",\n}\n',
            )
            write_utf8(
                ws / "packages" / "my_std" / "src" / "lib.kova",
                "package acme.std\n\npub fn local_std_helper() -> i64 {\n    return 1\n}\n",
            )
            write_utf8(
                ws / "packages" / "app" / "src" / "lib.kova",
                "package acme.app\n\n"
                "import std.fmt.fmt_i64\n\n"
                "pub fn ok_fn(n: i64) -> String {\n"
                "    return fmt_i64(n)\n"
                "}\n",
            )
            env = clean_env()
            res = subprocess.run(
                [str(COMPILER), "query", "--workspace", "ok_fn", "--json"],
                cwd=str(ws),
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            idx_path = ws / "target" / ".kova" / "workspace_query.index"
            self.assertTrue(idx_path.is_file(), f"missing {idx_path}")
            pkg_by_name = load_ws_index_packages(idx_path)
            self.assertEqual(pkg_by_name["acme.app"]["deps"], "")

    def test_finding6_symlinked_source_root_library_and_windows_drive_root(self):
        lib_src = (
            "package demo\n\n"
            "pub fn helper() -> i64 {\n"
            "    return 7\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-w24-f6-") as directory:
            real_root = Path(directory) / "real_root"
            std_file = real_root / "std" / "demo.kova"
            ext_file = real_root / "x" / "ext_demo.kova"
            user_file = Path(directory) / "user" / "main.kova"
            write_utf8(std_file, lib_src)
            write_utf8(ext_file, lib_src)
            write_utf8(user_file, lib_src)

            sym_root = Path(directory) / "sym_root"
            os.symlink(real_root, sym_root)

            std_doc = {"uri": std_file.as_uri()}
            ext_doc = {"uri": ext_file.as_uri()}
            user_doc = {"uri": user_file.as_uri()}
            win_doc = {"uri": "file:///C:/main.kova"}

            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **win_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": lib_src,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **std_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": lib_src,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **ext_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": lib_src,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **user_doc,
                            "version": 1,
                            "languageId": "kova",
                            "text": lib_src,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/prepareRename",
                    request_id=2,
                    params={
                        "textDocument": std_doc,
                        "position": {"line": 2, "character": 8},
                    },
                )
                + lsp_frame(
                    "textDocument/prepareRename",
                    request_id=3,
                    params={
                        "textDocument": ext_doc,
                        "position": {"line": 2, "character": 8},
                    },
                )
                + lsp_frame(
                    "textDocument/prepareRename",
                    request_id=4,
                    params={
                        "textDocument": user_doc,
                        "position": {"line": 2, "character": 8},
                    },
                )
                + lsp_frame("shutdown", request_id=5)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory, extra_env={"KOVA_INSTALLED_ROOT": str(sym_root), "KOVA_SOURCE_ROOT": str(sym_root)})
            r_std = next(m for m in messages if m.get("id") == 2)["result"]
            r_ext = next(m for m in messages if m.get("id") == 3)["result"]
            r_user = next(m for m in messages if m.get("id") == 4)["result"]

            self.assertIsNone(r_std)
            self.assertIsNone(r_ext)
            self.assertIsNotNone(r_user)
            rng = r_user["range"] if "range" in r_user else r_user
            self.assertEqual(rng["start"], {"line": 2, "character": 7})
            self.assertEqual(rng["end"], {"line": 2, "character": 13})


if __name__ == "__main__":
    unittest.main()
