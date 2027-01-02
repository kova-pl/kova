#!/usr/bin/env python3
"""Track V3 cutover verification:
- R07 legacy `.bmeta.json` retirement (`bmeta_json == 0`)
- V2 zero-AST `FileOutline` + `DefIndex` in `kova inspect api-surface --syntax-only`
- V2 `DefIndex` + `shape_digest` early cutoff in `kova query --workspace`
- V2 zero-AST LSP `textDocument/documentSymbol` & `workspace/symbol`
- V2 `DiagnosticBag.seal()` deterministic LSP diagnostics
- 5-package DAG & V2 boundary compliance
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses

ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", "/tmp/bld-v3/kova")).resolve()
STD_DIR = Path(os.environ.get("KOVA_STD_DIR", str(ROOT / "std"))).resolve()


def kova_env() -> dict[str, str]:
    env = os.environ.copy()
    env["KOVA_STD_DIR"] = str(STD_DIR)
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    return env


def run_kova(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [str(COMPILER), *args],
        cwd=str(cwd),
        env=kova_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"kova {' '.join(args)} failed (rc={proc.returncode}):\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    return proc


def run_lsp(session: bytes, cwd: Path) -> list[dict]:
    proc = subprocess.run(
        [str(COMPILER), "lsp"],
        input=session,
        cwd=str(cwd),
        env=kova_env(),
        capture_output=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"kova lsp failed (rc={proc.returncode}):\n"
            f"{proc.stderr.decode(errors='replace')[-8000:]}"
        )
    return list(lsp_responses(proc.stdout))


def by_id(messages: list[dict], req_id: int) -> dict:
    hits = [m for m in messages if m.get("id") == req_id]
    assert len(hits) == 1, f"expected 1 message for id={req_id}, got {hits}"
    return hits[0]


def flatten_names(symbols: list[dict]) -> list[str]:
    out: list[str] = []
    for s in symbols:
        out.append(s["name"])
        out.extend(flatten_names(s.get("children", [])))
    return out


class TestV3SyntaxOutlineCutover(unittest.TestCase):
    def test_r07_bmeta_json_retired_and_boundaries_clean(self) -> None:
        ratchet = subprocess.run(
            [sys.executable, "-B", "scripts/check_v2_ratchets.py", "--mode", "baseline", "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(ratchet.stdout)
        self.assertEqual(payload["summary"]["failed"], 0, payload)
        r07 = next(r for r in payload["ratchets"] if r["id"] == "R07")
        self.assertEqual(r07["metrics"]["bmeta_json"], 0, r07)

        audit = subprocess.run(
            [sys.executable, "-B", "scripts/audit_stage1_boundaries.py", "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        report = json.loads(audit.stdout)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["cycles"], [])
        self.assertEqual(report["package_layer_violations"], [])

        # Confirm V2 modules are wired directly into driver & LSP sources
        self.assertIn("stage1.v2.syntax.outline", (ROOT / "compiler/driver/driver_query_workspace.kova").read_text())
        self.assertIn("stage1.v2.sema.def_index", (ROOT / "compiler/driver/driver_query_workspace.kova").read_text())
        self.assertIn("stage1.v2.syntax.outline", (ROOT / "compiler/driver/driver_query_reindex.kova").read_text())
        self.assertIn("stage1.v2.syntax.outline", (ROOT / "compiler/driver_lsp_query_nav.kova").read_text())
        self.assertIn("stage1.v2.sema.def_index", (ROOT / "compiler/driver_lsp_query_nav.kova").read_text())
        self.assertIn("stage1.v2.syntax.outline", (ROOT / "compiler/driver_lsp_semantic.kova").read_text())
        self.assertIn("stage1.v2.diag.diagnostics", (ROOT / "compiler/driver_lsp_query.kova").read_text())

    def test_inspect_api_surface_syntax_only_zero_ast(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-v3-api-surface-") as td:
            ws = Path(td)
            (ws / "mod.kova").write_text(
                'Workspace { members: ["alpha", "beta"] }\n', encoding="utf-8"
            )
            alpha_dir = ws / "alpha"
            beta_dir = ws / "beta"
            alpha_dir.mkdir()
            beta_dir.mkdir()
            (alpha_dir / "mod.kova").write_text(
                'Package { name: "alpha", version: "0.1.0" }\n', encoding="utf-8"
            )
            (beta_dir / "mod.kova").write_text(
                'Package { name: "beta", version: "0.1.0" }\n', encoding="utf-8"
            )
            (alpha_dir / "lib.kova").write_text(
                "package alpha\n\n"
                "pub const LIMIT: i64 = 42\n"
                "pub type Score = i64\n"
                "pub struct Point {\n"
                "    pub x: i64,\n"
                "    y: i64,\n"
                "}\n"
                "pub enum Mode {\n"
                "    Fast,\n"
                "    Safe(i64),\n"
                "}\n"
                "pub trait Scorer {\n"
                "    fn score(self) -> Score\n"
                "}\n"
                "impl Point {\n"
                "    pub fn sum(self) -> i64 {\n"
                "        let s = \"unmatched } { in string\"\n"
                "        /* nested { /* } */ } */\n"
                "        return self.x + self.y\n"
                "    }\n"
                "}\n"
                "fn internal_helper() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            # Even with an intentionally broken function body, --syntax-only succeeds via zero-AST FileOutline!
            (beta_dir / "app.kova").write_text(
                "package beta\n"
                "import alpha.{Point}\n\n"
                "pub fn compute(p: Point) -> i64 {\n"
                "    return definitely_undefined_symbol + 1\n"
                "}\n",
                encoding="utf-8",
            )

            res = run_kova("inspect", "api-surface", str(ws), "--syntax-only", "--json", cwd=ws)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["schema"], "kova.api-surface.v1")
            self.assertTrue(doc["syntax_only"])
            self.assertEqual(doc["ast_nodes_allocated"], 0)
            self.assertGreaterEqual(doc["bodies_skipped"], 2)

            syms = {item["symbol"]: item for item in doc["symbols"]}
            for expected in (
                "alpha.LIMIT",
                "alpha.Score",
                "alpha.Point",
                "alpha.Point.x",
                "alpha.Point.sum",
                "alpha.Mode",
                "alpha.Mode.Fast",
                "alpha.Mode.Safe",
                "alpha.Scorer",
                "alpha.Scorer.score",
                "beta.compute",
            ):
                self.assertIn(expected, syms, list(syms.keys()))
            self.assertNotIn("alpha.internal_helper", syms)
            self.assertNotIn("alpha.Point.y", syms)

            # --include-private exposes private decls & fields
            res_priv = run_kova(
                "inspect", "api-surface", str(ws), "--syntax-only", "--include-private", "--json", cwd=ws
            )
            priv_syms = {item["symbol"] for item in json.loads(res_priv.stdout)["symbols"]}
            self.assertIn("alpha.internal_helper", priv_syms)
            self.assertIn("alpha.Point.y", priv_syms)

            # --package filters cleanly
            res_pkg = run_kova(
                "inspect", "api-surface", str(ws), "--syntax-only", "--package", "beta", "--json", cwd=ws
            )
            pkg_syms = {item["symbol"] for item in json.loads(res_pkg.stdout)["symbols"]}
            self.assertEqual(pkg_syms, {"beta.compute"})

    def test_workspace_index_v2_surface_digest_early_cutoff(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-v3-ws-cutoff-") as td:
            ws = Path(td)
            (ws / "mod.kova").write_text(
                'Workspace { members: ["alpha", "beta"] }\n', encoding="utf-8"
            )
            (ws / "alpha").mkdir()
            (ws / "beta").mkdir()
            (ws / "alpha/mod.kova").write_text(
                'Package { name: "alpha", version: "0.1.0" }\n', encoding="utf-8"
            )
            (ws / "beta/mod.kova").write_text(
                'Package { name: "beta", version: "0.1.0" }\n', encoding="utf-8"
            )
            alpha_src = ws / "alpha/lib.kova"
            beta_src = ws / "beta/app.kova"
            alpha_src.write_text(
                "package alpha\n\n"
                "pub fn calc(x: i64) -> i64 {\n"
                "    return x + 1\n"
                "}\n",
                encoding="utf-8",
            )
            beta_src.write_text(
                "package beta\n"
                "import alpha.{calc}\n\n"
                "pub fn run_calc(v: i64) -> i64 {\n"
                "    return calc(v) * 2\n"
                "}\n",
                encoding="utf-8",
            )

            # Initial build of workspace index
            q1 = run_kova("query", "--workspace", "run_calc", "--json", "--timings", cwd=ws)
            self.assertIn("beta.run_calc", q1.stdout)
            self.assertIn("workspace-index=rebuilt", q1.stderr)
            self.assertIn("rebuilt-pkgs=2", q1.stderr)
            idx_path = ws / "target/.kova/workspace_query.index"
            self.assertTrue(idx_path.is_file())
            idx_raw_1 = idx_path.read_text(encoding="utf-8")
            self.assertIn('"surface_digest":"', idx_raw_1)

            # Edit ONLY the body of alpha.calc (signature/shape identical) ->
            # alpha refreshes, beta is cut off and reused!
            alpha_src.write_text(
                "package alpha\n\n"
                "pub fn calc(x: i64) -> i64 {\n"
                "    return x + 999\n"
                "}\n",
                encoding="utf-8",
            )
            q2 = run_kova("query", "--workspace", "run_calc", "--json", "--timings", cwd=ws)
            self.assertIn("beta.run_calc", q2.stdout)
            self.assertIn("workspace-index=incremental", q2.stderr, q2.stderr)
            self.assertIn("reused-pkgs=1 rebuilt-pkgs=1", q2.stderr, q2.stderr)

            # Now change alpha's public signature -> surface_digest changes ->
            # dirty propagates to dependent beta (both packages rebuild)!
            alpha_src.write_text(
                "package alpha\n\n"
                "pub fn calc(x: i64, y: i64) -> i64 {\n"
                "    return x + y\n"
                "}\n",
                encoding="utf-8",
            )
            beta_src.write_text(
                "package beta\n"
                "import alpha.{calc}\n\n"
                "pub fn run_calc(v: i64) -> i64 {\n"
                "    return calc(v, 1) * 2\n"
                "}\n",
                encoding="utf-8",
            )
            q3 = run_kova("query", "--workspace", "calc", "--json", "--timings", cwd=ws)
            self.assertIn("calc(x: i64, y: i64)", q3.stdout)
            self.assertIn("rebuilt-pkgs=2", q3.stderr, q3.stderr)

    def test_lsp_v2_zero_ast_outline_workspace_symbol_and_diag_seal(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-v3-lsp-") as td:
            root = Path(td)
            lib_src = (
                "package lib\n\n"
                "pub const SEED: i64 = 7\n\n"
                "@derive(Json)\n"
                "pub struct Record {\n"
                "    pub id: i64,\n"
                "    label: String,\n"
                "}\n\n"
                "pub enum Status {\n"
                "    Ready,\n"
                "    Busy(i64),\n"
                "}\n\n"
                "pub trait Summarizer {\n"
                "    fn summarize(self) -> i64\n"
                "}\n\n"
                "impl Summarizer for Record {\n"
                "    fn summarize(self) -> i64 {\n"
                "        return self.id + SEED\n"
                "    }\n"
                "}\n\n"
                "@test\n"
                "fn check_seed() -> void {\n"
                "    assert(SEED == 7)\n"
                "}\n"
            )
            bad_src = (
                "package bad\n\n"
                "fn broken() -> i64 {\n"
                "    let a: i64 = \"wrong\"\n"
                "    let b: i64 = unknown_var\n"
                "    return a + b\n"
                "}\n"
            )
            lib_path = root / "lib.kova"
            bad_path = root / "bad.kova"
            lib_path.write_text(lib_src, encoding="utf-8")
            bad_path.write_text(bad_src, encoding="utf-8")
            lib_uri = lib_path.as_uri()
            bad_uri = bad_path.as_uri()

            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": lib_uri, "version": 1, "languageId": "kova", "text": lib_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    "uri": bad_uri, "version": 1, "languageId": "kova", "text": bad_src}})
                + lsp_frame("textDocument/documentSymbol", request_id=2, params={"textDocument": {"uri": lib_uri}})
                + lsp_frame("workspace/symbol", request_id=3, params={"query": ""})
                + lsp_frame("shutdown", request_id=4)
                + lsp_frame("exit")
            )
            msgs = run_lsp(session, root)

            doc_syms = by_id(msgs, 2)["result"]
            flat = flatten_names(doc_syms)
            for name in ("SEED", "Record", "id", "label", "summarize", "Status", "Ready", "Busy", "Summarizer", "check_seed"):
                self.assertIn(name, flat, flat)
            # Zero synthetic derive or @test main leaks
            for forbidden in ("to_json", "from_json", "main"):
                self.assertNotIn(forbidden, flat, flat)
            # Impl method nested under Record struct
            rec_node = next(s for s in doc_syms if s["name"] == "Record")
            rec_children = [c["name"] for c in rec_node["children"]]
            self.assertEqual(rec_children, ["id", "label", "summarize"], rec_children)

            # workspace/symbol finds symbols across both open files
            ws_syms = by_id(msgs, 3)["result"]
            ws_names = {s["name"] for s in ws_syms}
            self.assertTrue({"SEED", "Record", "Status", "Summarizer", "check_seed", "broken"}.issubset(ws_names), ws_names)
            self.assertNotIn("to_json", ws_names)

            # Diagnostics for bad.kova are canonically ordered by (line, character) with no duplicates
            bad_diags = []
            for m in msgs:
                if m.get("method") == "textDocument/publishDiagnostics" and m["params"]["uri"] == bad_uri:
                    bad_diags = m["params"]["diagnostics"]
            self.assertGreaterEqual(len(bad_diags), 2, bad_diags)
            positions = [
                (d["range"]["start"]["line"], d["range"]["start"]["character"])
                for d in bad_diags
            ]
            self.assertEqual(positions, sorted(positions), f"diagnostics not canonically sorted: {bad_diags}")
            dedup_keys = [
                (d["range"]["start"]["line"], d["range"]["start"]["character"], d["code"], d["message"])
                for d in bad_diags
            ]
            self.assertEqual(len(dedup_keys), len(set(dedup_keys)), f"duplicate diagnostics found: {bad_diags}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
