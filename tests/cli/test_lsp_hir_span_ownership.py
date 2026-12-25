"""LSP HIR span ownership: synthetic file ID isolation and imported constant navigation."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


def pos_of(source: str, needle: str, occurrence: int = 0) -> tuple[int, int]:
    start = -1
    search_from = 0
    for _ in range(occurrence + 1):
        start = source.index(needle, search_from)
        search_from = start + len(needle)
    prefix = source[:start]
    line = prefix.count("\n")
    last_nl = prefix.rfind("\n")
    col = start if last_nl < 0 else start - last_nl - 1
    return line, col


def run_lsp(session: bytes, cwd: str, extra_env: dict[str, str] | None = None) -> list[dict]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        [COMPILER, "lsp"],
        input=session,
        cwd=cwd,
        env=env,
        capture_output=True,
        timeout=180,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"kova lsp exited with {result.returncode}:\n{result.stderr.decode(errors='replace')[-12000:]}"
        )
    return list(lsp_responses(result.stdout))


def by_id(messages: list[dict], req_id: int) -> dict:
    matches = [m for m in messages if m.get("id") == req_id]
    if len(matches) != 1:
        raise AssertionError(f"expected 1 response for id={req_id}, got {len(matches)}: {matches}")
    return matches[0]


def latest_diagnostics(messages: list[dict], uri: str) -> list[dict]:
    diags: list[dict] = []
    for m in messages:
        if m.get("method") == "textDocument/publishDiagnostics":
            params = m.get("params", {})
            if params.get("uri") == uri:
                diags = params.get("diagnostics", [])
    return diags


def flatten_doc_symbol_names(symbols: list[dict]) -> list[str]:
    names: list[str] = []
    for sym in symbols:
        names.append(sym["name"])
        names.extend(flatten_doc_symbol_names(sym.get("children", [])))
    return names


class LspHirSpanOwnershipTests(unittest.TestCase):
    def test_file0_lib_and_file1_derive_no_synthetic_leak(self):
        lib_src = (
            "package lib\n\n"
            "/// Library scaling factor.\n"
            "pub const LIB_FACTOR: i64 = 7\n\n"
            "pub fn scale(x: i64) -> i64 {\n"
            "    return x * LIB_FACTOR\n"
            "}\n"
        )
        main_src = (
            "package main\n"
            "import lib\n\n"
            "@derive(Json)\n"
            "struct Item {\n"
            "    pub id: i64,\n"
            "}\n\n"
            "fn main() -> i64 {\n"
            "    let item = Item { id: scale(LIB_FACTOR) }\n"
            "    return item.id\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-lsp-span-derive-") as directory:
            lib_path = Path(directory) / "lib.kova"
            main_path = Path(directory) / "main.kova"
            lib_path.write_text(lib_src)
            main_path.write_text(main_src)
            lib_uri = lib_path.as_uri()
            main_uri = main_path.as_uri()

            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                # Open lib first (file_id 0), then main (file_id 1) so asts.len() == 1 would collide.
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": lib_uri, "version": 1, "languageId": "kova", "text": lib_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": main_uri, "version": 1, "languageId": "kova", "text": main_src}})
                + lsp_frame("textDocument/documentSymbol", request_id=2, params={"textDocument": {"uri": main_uri}})
                + lsp_frame("textDocument/documentSymbol", request_id=3, params={"textDocument": {"uri": lib_uri}})
                + lsp_frame("workspace/symbol", request_id=4, params={"query": ""})
                + lsp_frame("textDocument/semanticTokens/full", request_id=5, params={"textDocument": {"uri": main_uri}})
                + lsp_frame("shutdown", request_id=6)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory)

            main_syms = flatten_doc_symbol_names(by_id(messages, 2)["result"])
            self.assertIn("Item", main_syms)
            self.assertIn("main", main_syms)
            for forbidden in ("to_json", "from_json", "LIB_FACTOR"):
                self.assertNotIn(forbidden, main_syms, main_syms)

            lib_syms = flatten_doc_symbol_names(by_id(messages, 3)["result"])
            self.assertIn("LIB_FACTOR", lib_syms)
            self.assertIn("scale", lib_syms)
            self.assertEqual(lib_syms.count("LIB_FACTOR"), 1, lib_syms)

            ws_syms = by_id(messages, 4)["result"]
            ws_names = [s["name"] for s in ws_syms]
            self.assertNotIn("to_json", ws_names)
            self.assertNotIn("from_json", ws_names)
            lib_factor_entries = [s for s in ws_syms if s["name"] == "LIB_FACTOR"]
            self.assertEqual(len(lib_factor_entries), 1, lib_factor_entries)
            self.assertEqual(lib_factor_entries[0]["location"]["uri"], lib_uri)
            expected_line, expected_col = pos_of(lib_src, "LIB_FACTOR")
            self.assertEqual(
                lib_factor_entries[0]["location"]["range"]["start"],
                {"line": expected_line, "character": expected_col},
            )

            tokens = by_id(messages, 5)["result"]["data"]
            self.assertEqual(len(tokens) % 5, 0)
            self.assertGreater(len(tokens), 0)
            self.assertEqual(latest_diagnostics(messages, lib_uri), [])

    def test_file0_lib_and_file1_test_entry_no_synthetic_leak(self):
        lib_src = (
            "package lib\n\n"
            "pub const BASE_VAL: i64 = 11\n"
        )
        app_src = (
            "package app\n"
            "import lib\n\n"
            "@test\n"
            "fn check_base() -> void {\n"
            "    assert(BASE_VAL == 11)\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-lsp-span-test-") as directory:
            lib_path = Path(directory) / "lib.kova"
            app_path = Path(directory) / "app.kova"
            lib_path.write_text(lib_src)
            app_path.write_text(app_src)
            lib_uri = lib_path.as_uri()
            app_uri = app_path.as_uri()

            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": lib_uri, "version": 1, "languageId": "kova", "text": lib_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": app_uri, "version": 1, "languageId": "kova", "text": app_src}})
                + lsp_frame("textDocument/documentSymbol", request_id=2, params={"textDocument": {"uri": app_uri}})
                + lsp_frame("workspace/symbol", request_id=3, params={"query": "main"})
                + lsp_frame("shutdown", request_id=4)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory, extra_env={"KOVA_TEST_PACKAGE": "app"})

            app_syms = flatten_doc_symbol_names(by_id(messages, 2)["result"])
            self.assertIn("check_base", app_syms)
            self.assertNotIn("main", app_syms, app_syms)
            self.assertNotIn("BASE_VAL", app_syms, app_syms)

            ws_main = [s for s in by_id(messages, 3)["result"] if s["name"] == "main"]
            self.assertEqual(ws_main, [], ws_main)
            self.assertEqual(latest_diagnostics(messages, lib_uri), [])

    def test_synthetic_derive_diagnostics_map_to_origin_decl_not_wrong_file(self):
        lib_src = (
            "package lib\n\n"
            "pub const OK_VAL: i64 = 1\n"
        )
        main_src = (
            "package main\n"
            "import lib\n\n"
            "@derive(Error)\n"
            "struct BrokenErr {\n"
            "    pub count: i64,\n"
            "}\n\n"
            "fn main() -> i64 {\n"
            "    return OK_VAL\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-lsp-span-diag-") as directory:
            lib_path = Path(directory) / "lib.kova"
            main_path = Path(directory) / "main.kova"
            lib_path.write_text(lib_src)
            main_path.write_text(main_src)
            lib_uri = lib_path.as_uri()
            main_uri = main_path.as_uri()

            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": lib_uri, "version": 1, "languageId": "kova", "text": lib_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": main_uri, "version": 1, "languageId": "kova", "text": main_src}})
                + lsp_frame("shutdown", request_id=2)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory)

            self.assertEqual(latest_diagnostics(messages, lib_uri), [])
            main_diags = latest_diagnostics(messages, main_uri)
            self.assertGreater(len(main_diags), 0, "expected @derive(Error) diagnostic in main.kova")
            decl_line, _ = pos_of(main_src, "struct BrokenErr")
            derive_line, _ = pos_of(main_src, "@derive(Error)")
            for diag in main_diags:
                start_line = diag["range"]["start"]["line"]
                self.assertIn(start_line, (derive_line, decl_line), main_diags)

    def test_imported_const_definition_references_hover_and_workspace_symbol(self):
        provider_src = (
            "package provider\n\n"
            "pub fn helper() -> i64 { return 1 }\n\n"
            "/// Provider magic constant.\n"
            "pub const MAGIC_NUM: i64 = 123\n"
        )
        main_src = (
            "package main\n"
            "import provider\n\n"
            "fn compute() -> i64 {\n"
            "    let a = MAGIC_NUM\n"
            "    return a + MAGIC_NUM\n"
            "}\n"
        )
        decl_line, decl_col = pos_of(provider_src, "MAGIC_NUM")
        ref0_line, ref0_col = pos_of(main_src, "MAGIC_NUM", 0)
        ref1_line, ref1_col = pos_of(main_src, "MAGIC_NUM", 1)

        for open_main_first in (False, True):
            with self.subTest(open_main_first=open_main_first):
                with tempfile.TemporaryDirectory(prefix="kova-lsp-span-const-") as directory:
                    prov_path = Path(directory) / "provider.kova"
                    main_path = Path(directory) / "main.kova"
                    prov_path.write_text(provider_src)
                    main_path.write_text(main_src)
                    prov_uri = prov_path.as_uri()
                    main_uri = main_path.as_uri()

                    open_prov = lsp_frame("textDocument/didOpen", params={"textDocument": {
                        "uri": prov_uri, "version": 1, "languageId": "kova", "text": provider_src}})
                    open_main = lsp_frame("textDocument/didOpen", params={"textDocument": {
                        "uri": main_uri, "version": 1, "languageId": "kova", "text": main_src}})
                    opens = (open_main + open_prov) if open_main_first else (open_prov + open_main)

                    session = (
                        lsp_frame("initialize", request_id=1, params={})
                        + lsp_frame("initialized", params={})
                        + opens
                        + lsp_frame("textDocument/definition", request_id=2, params={
                            "textDocument": {"uri": main_uri},
                            "position": {"line": ref0_line, "character": ref0_col + 2},
                        })
                        + lsp_frame("textDocument/references", request_id=3, params={
                            "textDocument": {"uri": main_uri},
                            "position": {"line": ref0_line, "character": ref0_col + 2},
                            "context": {"includeDeclaration": True},
                        })
                        + lsp_frame("textDocument/hover", request_id=4, params={
                            "textDocument": {"uri": main_uri},
                            "position": {"line": ref0_line, "character": ref0_col + 2},
                        })
                        + lsp_frame("workspace/symbol", request_id=5, params={"query": "MAGIC_NUM"})
                        + lsp_frame("textDocument/documentSymbol", request_id=6, params={
                            "textDocument": {"uri": main_uri},
                        })
                        + lsp_frame("shutdown", request_id=7)
                        + lsp_frame("exit")
                    )
                    messages = run_lsp(session, directory)

                    defn = by_id(messages, 2)["result"]
                    self.assertIsNotNone(defn)
                    self.assertEqual(defn["uri"], prov_uri)
                    self.assertEqual(defn["range"]["start"], {"line": decl_line, "character": decl_col})

                    refs = by_id(messages, 3)["result"]
                    ref_locs = {(r["uri"], r["range"]["start"]["line"], r["range"]["start"]["character"]) for r in refs}
                    self.assertIn((prov_uri, decl_line, decl_col), ref_locs)
                    self.assertIn((main_uri, ref0_line, ref0_col), ref_locs)
                    self.assertIn((main_uri, ref1_line, ref1_col), ref_locs)

                    hover = by_id(messages, 4)["result"]
                    self.assertIsNotNone(hover)
                    hover_md = hover["contents"]["value"]
                    self.assertIn("pub const MAGIC_NUM: i64", hover_md)
                    self.assertIn("Provider magic constant.", hover_md)

                    ws_syms = [s for s in by_id(messages, 5)["result"] if s["name"] == "MAGIC_NUM"]
                    self.assertEqual(len(ws_syms), 1, ws_syms)
                    self.assertEqual(ws_syms[0]["location"]["uri"], prov_uri)
                    self.assertEqual(
                        ws_syms[0]["location"]["range"]["start"],
                        {"line": decl_line, "character": decl_col},
                    )

                    main_syms = flatten_doc_symbol_names(by_id(messages, 6)["result"])
                    self.assertNotIn("MAGIC_NUM", main_syms)

    def test_multifile_package_and_transitive_dependency_constants(self):
        base_a_src = (
            "package base\n\n"
            "pub const BASE_ALPHA: i64 = 10\n"
        )
        base_b_src = (
            "package base\n\n"
            "pub fn base_tag() -> i64 { return 1 }\n\n"
            "/// Second file constant.\n"
            "pub const BASE_BETA: i64 = 20\n"
        )
        mid_src = (
            "package mid\n"
            "import base\n\n"
            "/// Mid-layer combined constant.\n"
            "pub const MID_SUM: i64 = BASE_ALPHA + BASE_BETA\n\n"
            "pub fn mid_val() -> i64 {\n"
            "    return MID_SUM + BASE_BETA\n"
            "}\n"
        )
        app_src = (
            "package app\n"
            "import mid\n"
            "import base\n\n"
            "@derive(Json)\n"
            "struct Payload {\n"
            "    pub total: i64,\n"
            "}\n\n"
            "fn run() -> i64 {\n"
            "    let p = Payload { total: MID_SUM + BASE_BETA + mid_val() }\n"
            "    return p.total\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-lsp-span-xpkg-") as directory:
            base_a = Path(directory) / "base_a.kova"
            base_b = Path(directory) / "base_b.kova"
            mid_p = Path(directory) / "mid.kova"
            app_p = Path(directory) / "app.kova"
            base_a.write_text(base_a_src)
            base_b.write_text(base_b_src)
            mid_p.write_text(mid_src)
            app_p.write_text(app_src)

            base_a_uri = base_a.as_uri()
            base_b_uri = base_b.as_uri()
            mid_uri = mid_p.as_uri()
            app_uri = app_p.as_uri()

            beta_decl_l, beta_decl_c = pos_of(base_b_src, "BASE_BETA")
            mid_decl_l, mid_decl_c = pos_of(mid_src, "MID_SUM")
            mid_beta_l, mid_beta_c = pos_of(mid_src, "BASE_BETA", 1)
            app_mid_l, app_mid_c = pos_of(app_src, "MID_SUM")
            app_beta_l, app_beta_c = pos_of(app_src, "BASE_BETA")

            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": base_a_uri, "version": 1, "languageId": "kova", "text": base_a_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": base_b_uri, "version": 1, "languageId": "kova", "text": base_b_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": mid_uri, "version": 1, "languageId": "kova", "text": mid_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": app_uri, "version": 1, "languageId": "kova", "text": app_src}})
                + lsp_frame("textDocument/definition", request_id=2, params={
                    "textDocument": {"uri": mid_uri},
                    "position": {"line": mid_beta_l, "character": mid_beta_c + 2},
                })
                + lsp_frame("textDocument/definition", request_id=3, params={
                    "textDocument": {"uri": app_uri},
                    "position": {"line": app_mid_l, "character": app_mid_c + 2},
                })
                + lsp_frame("textDocument/definition", request_id=4, params={
                    "textDocument": {"uri": app_uri},
                    "position": {"line": app_beta_l, "character": app_beta_c + 2},
                })
                + lsp_frame("textDocument/hover", request_id=5, params={
                    "textDocument": {"uri": app_uri},
                    "position": {"line": app_beta_l, "character": app_beta_c + 2},
                })
                + lsp_frame("textDocument/references", request_id=6, params={
                    "textDocument": {"uri": app_uri},
                    "position": {"line": app_beta_l, "character": app_beta_c + 2},
                    "context": {"includeDeclaration": True},
                })
                + lsp_frame("workspace/symbol", request_id=7, params={"query": "BASE_BETA"})
                + lsp_frame("textDocument/documentSymbol", request_id=8, params={
                    "textDocument": {"uri": app_uri},
                })
                + lsp_frame("shutdown", request_id=9)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory)

            def_mid_beta = by_id(messages, 2)["result"]
            self.assertEqual(def_mid_beta["uri"], base_b_uri)
            self.assertEqual(def_mid_beta["range"]["start"], {"line": beta_decl_l, "character": beta_decl_c})

            def_app_mid = by_id(messages, 3)["result"]
            self.assertEqual(def_app_mid["uri"], mid_uri)
            self.assertEqual(def_app_mid["range"]["start"], {"line": mid_decl_l, "character": mid_decl_c})

            def_app_beta = by_id(messages, 4)["result"]
            self.assertEqual(def_app_beta["uri"], base_b_uri)
            self.assertEqual(def_app_beta["range"]["start"], {"line": beta_decl_l, "character": beta_decl_c})

            hover_beta = by_id(messages, 5)["result"]
            self.assertIsNotNone(hover_beta)
            self.assertIn("pub const BASE_BETA: i64", hover_beta["contents"]["value"])
            self.assertIn("Second file constant.", hover_beta["contents"]["value"])

            refs = by_id(messages, 6)["result"]
            ref_locs = {(r["uri"], r["range"]["start"]["line"], r["range"]["start"]["character"]) for r in refs}
            self.assertIn((base_b_uri, beta_decl_l, beta_decl_c), ref_locs)
            self.assertIn((mid_uri, mid_beta_l, mid_beta_c), ref_locs)
            self.assertIn((app_uri, app_beta_l, app_beta_c), ref_locs)

            ws_beta = [s for s in by_id(messages, 7)["result"] if s["name"] == "BASE_BETA"]
            self.assertEqual(len(ws_beta), 1, ws_beta)
            self.assertEqual(ws_beta[0]["location"]["uri"], base_b_uri)
            self.assertEqual(
                ws_beta[0]["location"]["range"]["start"],
                {"line": beta_decl_l, "character": beta_decl_c},
            )

            app_syms = flatten_doc_symbol_names(by_id(messages, 8)["result"])
            self.assertIn("Payload", app_syms)
            self.assertIn("run", app_syms)
            for forbidden in ("to_json", "from_json", "BASE_ALPHA", "BASE_BETA", "MID_SUM"):
                self.assertNotIn(forbidden, app_syms, app_syms)

    def test_synthetic_body_diagnostics_map_or_suppress(self):
        lib_src = (
            "package lib\n\n"
            "pub const OK_VAL: i64 = 1\n"
        )
        single_test_src = (
            "package app\n"
            "import lib\n\n"
            "@test\n"
            "fn bad_arity(x: i64) -> void {\n"
            "    let _ = x + OK_VAL\n"
            "}\n"
        )
        multi_test_src = (
            "package app\n"
            "import lib\n\n"
            "@test\n"
            "fn good_test() -> void {\n"
            "    assert(OK_VAL == 1)\n"
            "}\n\n"
            "@test\n"
            "fn bad_arity(x: i64) -> void {\n"
            "    let _ = x + OK_VAL\n"
            "}\n"
        )
        # 1. Single @test: synthetic main() type error maps back to the @test decl in app.kova, never lib.kova.
        with tempfile.TemporaryDirectory(prefix="kova-lsp-span-syn-map-") as directory:
            lib_path = Path(directory) / "lib.kova"
            app_path = Path(directory) / "app.kova"
            lib_path.write_text(lib_src)
            app_path.write_text(single_test_src)
            lib_uri = lib_path.as_uri()
            app_uri = app_path.as_uri()
            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": lib_uri, "version": 1, "languageId": "kova", "text": lib_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": app_uri, "version": 1, "languageId": "kova", "text": single_test_src}})
                + lsp_frame("shutdown", request_id=2)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory, extra_env={"KOVA_TEST_PACKAGE": "app"})
            self.assertEqual(latest_diagnostics(messages, lib_uri), [])
            app_diags = latest_diagnostics(messages, app_uri)
            self.assertGreater(len(app_diags), 0, "expected mapped synthetic diagnostic on bad_arity")
            test_attr_line, _ = pos_of(single_test_src, "@test")
            fn_decl_line, _ = pos_of(single_test_src, "fn bad_arity")
            for diag in app_diags:
                self.assertIn(diag["range"]["start"]["line"], (test_attr_line, fn_decl_line), app_diags)

        # 2. Multiple @test functions: unmappable synthetic main() diagnostic is suppressed, never leaked to lib.kova.
        with tempfile.TemporaryDirectory(prefix="kova-lsp-span-syn-suppress-") as directory:
            lib_path = Path(directory) / "lib.kova"
            app_path = Path(directory) / "app.kova"
            lib_path.write_text(lib_src)
            app_path.write_text(multi_test_src)
            lib_uri = lib_path.as_uri()
            app_uri = app_path.as_uri()
            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": lib_uri, "version": 1, "languageId": "kova", "text": lib_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": app_uri, "version": 1, "languageId": "kova", "text": multi_test_src}})
                + lsp_frame("shutdown", request_id=2)
                + lsp_frame("exit")
            )
            messages = run_lsp(session, directory, extra_env={"KOVA_TEST_PACKAGE": "app"})
            self.assertEqual(latest_diagnostics(messages, lib_uri), [])
            self.assertEqual(latest_diagnostics(messages, app_uri), [])

    def test_two_hop_unopened_transitive_dep_warming_no_uaf(self):
        # True 2-hop graph: app imports ONLY mid, mid imports base on disk.
        # Only app.kova is opened via didOpen; base.kova stays unopened on disk
        # so query_arena warming must walk transitive deps to avoid caching
        # base's SyntaxTokenStream in ephemeral scratch arena memory.
        base_src = (
            "package base\n\n"
            "/// Base box type.\n"
            "pub struct BaseBox {\n"
            "    /// Stored count.\n"
            "    pub n: i64,\n"
            "}\n"
        )
        mid_src = (
            "package mid\n"
            "import base\n\n"
            "pub fn make_box() -> BaseBox {\n"
            "    return BaseBox { n: 42 }\n"
            "}\n"
        )
        app_src = (
            "package app\n"
            "import mid\n\n"
            "pub fn main() -> i64 {\n"
            "    let b = make_box()\n"
            "    return b.n\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-lsp-two-hop-") as directory:
            root = Path(directory).resolve()
            base_path = root / "base.kova"
            mid_path = root / "mid.kova"
            app_path = root / "app.kova"
            base_path.write_text(base_src)
            mid_path.write_text(mid_src)
            app_path.write_text(app_src)
            base_uri = base_path.as_uri()
            app_uri = app_path.as_uri()

            field_line, field_col = pos_of(app_src, "b.n")
            field_col += 2  # cursor on `n`
            base_field_line, base_field_col = pos_of(base_src, "n: i64")

            # Sequence 1: hover -> documentSymbol -> hover -> shutdown/exit
            session1 = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": app_uri, "version": 1, "languageId": "kova", "text": app_src}})
                + lsp_frame("textDocument/hover", request_id=2, params={
                    "textDocument": {"uri": app_uri},
                    "position": {"line": field_line, "character": field_col},
                })
                + lsp_frame("textDocument/documentSymbol", request_id=3, params={
                    "textDocument": {"uri": app_uri},
                })
                + lsp_frame("textDocument/hover", request_id=4, params={
                    "textDocument": {"uri": app_uri},
                    "position": {"line": field_line, "character": field_col},
                })
                + lsp_frame("shutdown", request_id=5)
                + lsp_frame("exit")
            )
            msgs1 = run_lsp(session1, directory)
            self.assertEqual(latest_diagnostics(msgs1, app_uri), [])
            h1 = by_id(msgs1, 2)["result"]
            h2 = by_id(msgs1, 4)["result"]
            self.assertIsNotNone(h1)
            self.assertEqual(h1, h2)
            self.assertIn("pub n: i64", h1["contents"]["value"])
            app_syms = flatten_doc_symbol_names(by_id(msgs1, 3)["result"])
            self.assertEqual(app_syms, ["main"])

            # Sequence 2: definition -> hover -> shutdown/exit
            session2 = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": app_uri, "version": 1, "languageId": "kova", "text": app_src}})
                + lsp_frame("textDocument/definition", request_id=2, params={
                    "textDocument": {"uri": app_uri},
                    "position": {"line": field_line, "character": field_col},
                })
                + lsp_frame("textDocument/hover", request_id=3, params={
                    "textDocument": {"uri": app_uri},
                    "position": {"line": field_line, "character": field_col},
                })
                + lsp_frame("shutdown", request_id=4)
                + lsp_frame("exit")
            )
            msgs2 = run_lsp(session2, directory)
            self.assertEqual(latest_diagnostics(msgs2, app_uri), [])
            defn = by_id(msgs2, 2)["result"]
            self.assertIsNotNone(defn)
            self.assertEqual(defn["uri"], base_uri)
            self.assertEqual(defn["range"]["start"], {"line": base_field_line, "character": base_field_col})
            h3 = by_id(msgs2, 3)["result"]
            self.assertIsNotNone(h3)
            self.assertIn("pub n: i64", h3["contents"]["value"])


if __name__ == "__main__":
    unittest.main()
