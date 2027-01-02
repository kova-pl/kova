#!/usr/bin/env python3
"""Track V3 cutover verification:
- R07 legacy `.bmeta.json` retirement (`bmeta_json == 0`)
- V2 zero-AST `FileOutline` + `DefIndex` in `kova inspect api-surface --syntax-only`
- V2 `DefIndex` + `shape_digest` early cutoff & sound invalidation in `kova query --workspace`
  (body-only cutoff + invalidation on pub type/const/struct/enum/impl/pub-import)
- V2 outline edge cases: dotted trait impls, template interpolation `{...}` with nested strings,
  `pub` enum variants, multiline `where` clauses
- V2 zero-AST / zero-query_arena LSP `textDocument/documentSymbol` & `workspace/symbol`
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

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses


def resolve_compiler() -> Path:
    env_bin = os.environ.get("KOVA_BIN") or os.environ.get("KOVA")
    if env_bin:
        cand = Path(env_bin).resolve()
    else:
        exe = "kova.exe" if os.name == "nt" else "kova"
        cand = (ROOT / "build" / exe).resolve()
    if not cand.is_file():
        raise FileNotFoundError(
            f"Kova compiler executable not found at {cand} "
            "(set KOVA_BIN or KOVA, or build into build/kova)"
        )
    return cand


COMPILER = resolve_compiler()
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
        encoding="utf-8",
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
            f"{proc.stderr.decode('utf-8', errors='replace')[-8000:]}"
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
            encoding="utf-8",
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
            encoding="utf-8",
            check=True,
        )
        report = json.loads(audit.stdout)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["cycles"], [])
        self.assertEqual(report["package_layer_violations"], [])

        # Confirm V2 modules are wired directly into driver & LSP sources
        self.assertIn(
            "stage1.v2.syntax.outline",
            (ROOT / "compiler/driver/driver_query_workspace.kova").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "stage1.v2.sema.def_index",
            (ROOT / "compiler/driver/driver_query_workspace.kova").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "stage1.v2.syntax.outline",
            (ROOT / "compiler/driver/driver_query_reindex.kova").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "stage1.v2.syntax.outline",
            (ROOT / "compiler/driver_lsp_query_nav.kova").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "stage1.v2.sema.def_index",
            (ROOT / "compiler/driver_lsp_query_nav.kova").read_text(encoding="utf-8"),
        )
        lsp_sem = (ROOT / "compiler/driver_lsp_semantic.kova").read_text(encoding="utf-8")
        self.assertIn("stage1.v2.syntax.outline", lsp_sem)
        self.assertIn("lsp_document_symbol_scratch", lsp_sem)
        self.assertIn("lsp_workspace_symbol_scratch", lsp_sem)
        self.assertIn(
            "stage1.v2.diag.diagnostics",
            (ROOT / "compiler/driver_lsp_query.kova").read_text(encoding="utf-8"),
        )

    def test_inspect_api_surface_syntax_only_zero_ast_and_edge_cases(self) -> None:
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
                "    pub Fast,\n"
                "    Safe(i64),\n"
                "}\n"
                "pub trait Scorer {\n"
                "    fn score(self) -> // trailing comment\n"
                "        Score\n"
                "    fn format_it[T](self, v: T) -> String\n"
                "        where T: Display\n"
                "}\n"
                "impl Point {\n"
                "    pub fn sum(self) -> i64 {\n"
                '        let s = "unmatched } { in string"\n'
                '        let tpl = f"prefix {fmt("{")} suffix"\n'
                '        let raw = """raw with } { and trailing \\"""\n'
                "        /* nested { /* } */ } */\n"
                "        return self.x + self.y\n"
                "    }\n"
                "}\n"
                "impl std.fmt.Display for Point {\n"
                "    fn fmt(self) -> String {\n"
                '        return f"Point({fmt("{")})"\n'
                "    }\n"
                "}\n"
                "pub fn after_template() -> i64 { return 1 }\n"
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
            self.assertGreaterEqual(doc["bodies_skipped"], 3)

            syms = {item["symbol"]: item for item in doc["symbols"]}
            for expected in (
                "alpha.LIMIT",
                "alpha.Score",
                "alpha.Point",
                "alpha.Point.x",
                "alpha.Point.sum",
                "alpha.Point.fmt",  # Trait impl method without `pub` must be public!
                "alpha.Mode",
                "alpha.Mode.Fast",  # `pub Fast` enum variant parsed cleanly!
                "alpha.Mode.Safe",
                "alpha.Scorer",
                "alpha.Scorer.score",
                "alpha.Scorer.format_it",
                "alpha.after_template",  # Template literal `f"...{fmt("{")}..."` did not desync braces!
                "beta.compute",
            ):
                self.assertIn(expected, syms, list(syms.keys()))
            self.assertEqual(syms["alpha.Point.fmt"]["trait"], "Display")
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

    def test_workspace_index_v2_surface_digest_early_cutoff_and_sound_invalidation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-v3-ws-cutoff-") as td:
            ws = Path(td)
            (ws / "mod.kova").write_text(
                'Workspace { members: ["alpha", "beta", "gamma"] }\n', encoding="utf-8"
            )
            for pkg in ("alpha", "beta", "gamma"):
                (ws / pkg).mkdir()
                (ws / pkg / "mod.kova").write_text(
                    f'Package {{ name: "{pkg}", version: "0.1.0" }}\n', encoding="utf-8"
                )
            gamma_src = ws / "gamma/lib.kova"
            alpha_src = ws / "alpha/lib.kova"
            beta_src = ws / "beta/app.kova"

            gamma_src.write_text(
                "package gamma\n"
                "pub fn g1() -> i64 { return 1 }\n"
                "pub fn g2() -> i64 { return 2 }\n",
                encoding="utf-8",
            )

            def write_alpha(
                *,
                pub_imp: str = "pub import gamma.{g1}",
                alias_ty: str = "i64",
                const_val: str = "10",
                extra_field: str = "",
                extra_variant: str = "",
                fn_body: str = "return x + 1",
                impl_sig: str = "pub fn bump(self) -> i64",
                impl_body: str = "return self.a + 1",
            ) -> None:
                alpha_src.write_text(
                    "package alpha\n"
                    f"{pub_imp}\n\n"
                    f"pub type Num = {alias_ty}\n"
                    f"pub const FACTOR: i64 = {const_val}\n"
                    "pub struct Boxed {\n"
                    "    pub a: i64,\n"
                    f"{extra_field}"
                    "}\n"
                    "pub enum Flag {\n"
                    "    On,\n"
                    f"{extra_variant}"
                    "}\n"
                    "impl Boxed {\n"
                    f"    {impl_sig} {{\n"
                    f"        {impl_body}\n"
                    "    }\n"
                    "}\n"
                    "pub fn calc(x: i64) -> i64 {\n"
                    f"    {fn_body}\n"
                    "}\n",
                    encoding="utf-8",
                )

            write_alpha()
            beta_src.write_text(
                "package beta\n"
                "import alpha.{calc, Boxed, FACTOR}\n\n"
                "pub fn run_calc(v: i64) -> i64 {\n"
                "    let b = Boxed { a: v }\n"
                "    return calc(b.a) + FACTOR\n"
                "}\n",
                encoding="utf-8",
            )

            # 0. Initial build of workspace index (all 3 packages built)
            q0 = run_kova("query", "--workspace", "run_calc", "--json", "--timings", cwd=ws)
            self.assertIn("beta.run_calc", q0.stdout)
            self.assertIn("workspace-index=rebuilt", q0.stderr)
            self.assertIn("rebuilt-pkgs=3", q0.stderr)
            idx_raw = (ws / "target/.kova/workspace_query.index").read_text(encoding="utf-8")
            self.assertIn('"surface_digest":"', idx_raw)

            # 1. Function body-only edit in alpha -> cutoff-green: ONLY alpha rebuilds (beta & gamma reused!)
            write_alpha(fn_body="return x + 999")
            q_fn_body = run_kova("query", "--workspace", "run_calc", "--json", "--timings", cwd=ws)
            self.assertIn("workspace-index=incremental", q_fn_body.stderr, q_fn_body.stderr)
            self.assertIn("reused-pkgs=2 rebuilt-pkgs=1", q_fn_body.stderr, q_fn_body.stderr)

            # 2. Impl method body-only edit in alpha -> cutoff-green: ONLY alpha rebuilds!
            write_alpha(fn_body="return x + 999", impl_body="return self.a + 777")
            q_impl_body = run_kova("query", "--workspace", "run_calc", "--json", "--timings", cwd=ws)
            self.assertIn("workspace-index=incremental", q_impl_body.stderr, q_impl_body.stderr)
            self.assertIn("reused-pkgs=2 rebuilt-pkgs=1", q_impl_body.stderr, q_impl_body.stderr)

            # 3. `pub type` RHS edit -> MUST invalidate dependent beta (alpha + beta rebuild, gamma reused)!
            write_alpha(fn_body="return x + 999", impl_body="return self.a + 777", alias_ty="u64")
            q_type = run_kova("query", "--workspace", "run_calc", "--json", "--timings", cwd=ws)
            self.assertIn("reused-pkgs=1 rebuilt-pkgs=2", q_type.stderr, q_type.stderr)

            # 4. `pub const` RHS edit -> MUST invalidate dependent beta!
            write_alpha(fn_body="return x + 999", impl_body="return self.a + 777", alias_ty="u64", const_val="20")
            q_const = run_kova("query", "--workspace", "run_calc", "--json", "--timings", cwd=ws)
            self.assertIn("reused-pkgs=1 rebuilt-pkgs=2", q_const.stderr, q_const.stderr)

            # 5. `pub struct` field edit -> MUST invalidate dependent beta!
            write_alpha(
                fn_body="return x + 999", impl_body="return self.a + 777", alias_ty="u64",
                const_val="20", extra_field="    pub b: i64 = 0,\n",
            )
            q_struct = run_kova("query", "--workspace", "run_calc", "--json", "--timings", cwd=ws)
            self.assertIn("reused-pkgs=1 rebuilt-pkgs=2", q_struct.stderr, q_struct.stderr)

            # 6. `pub enum` variant edit -> MUST invalidate dependent beta!
            write_alpha(
                fn_body="return x + 999", impl_body="return self.a + 777", alias_ty="u64",
                const_val="20", extra_field="    pub b: i64 = 0,\n", extra_variant="    Off,\n",
            )
            q_enum = run_kova("query", "--workspace", "run_calc", "--json", "--timings", cwd=ws)
            self.assertIn("reused-pkgs=1 rebuilt-pkgs=2", q_enum.stderr, q_enum.stderr)

            # 7. `impl` method signature edit -> MUST invalidate dependent beta!
            write_alpha(
                fn_body="return x + 999", impl_body="return self.a + d", alias_ty="u64",
                const_val="20", extra_field="    pub b: i64 = 0,\n", extra_variant="    Off,\n",
                impl_sig="pub fn bump(self, d: i64) -> i64",
            )
            q_impl_sig = run_kova("query", "--workspace", "run_calc", "--json", "--timings", cwd=ws)
            self.assertIn("reused-pkgs=1 rebuilt-pkgs=2", q_impl_sig.stderr, q_impl_sig.stderr)

            # 8. `pub import` re-export edit -> MUST invalidate dependent beta!
            write_alpha(
                pub_imp="pub import gamma.{g1, g2}",
                fn_body="return x + 999", impl_body="return self.a + d", alias_ty="u64",
                const_val="20", extra_field="    pub b: i64 = 0,\n", extra_variant="    Off,\n",
                impl_sig="pub fn bump(self, d: i64) -> i64",
            )
            q_pub_imp = run_kova("query", "--workspace", "run_calc", "--json", "--timings", cwd=ws)
            self.assertIn("reused-pkgs=1 rebuilt-pkgs=2", q_pub_imp.stderr, q_pub_imp.stderr)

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
                "    pub Ready,\n"
                "    Busy(i64),\n"
                "}\n\n"
                "pub trait Summarizer {\n"
                "    fn summarize(self) -> i64\n"
                "}\n\n"
                "impl std.fmt.Display for Record {\n"
                "    fn fmt(self) -> String {\n"
                '        return f"Record({fmt("{")})"\n'
                "    }\n"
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
            # File with unresolvable import & type errors: outline/workspace symbol still succeed
            # cleanly via scratch-only zero-AST V2 outline without AST/HIR warm-up!
            bad_src = (
                "package bad\n\n"
                "fn broken() -> i64 {\n"
                '    let a: i64 = "wrong"\n'
                "    let b: i64 = unknown_var\n"
                "    return a + b\n"
                "}\n"
            )
            # Unopened disk file queried BEFORE any semantic request (tests scratch-only zero-engine path)
            unopened_src = (
                "package solo\n"
                "import totally_missing_pkg_that_would_fail_hir\n\n"
                "pub struct SoloItem { pub n: i64 }\n"
                "pub fn solo_fn() -> i64 { return 0 }\n"
            )
            lib_path = root / "lib.kova"
            bad_path = root / "bad.kova"
            unopened_path = root / "solo.kova"
            lib_path.write_text(lib_src, encoding="utf-8")
            bad_path.write_text(bad_src, encoding="utf-8")
            unopened_path.write_text(unopened_src, encoding="utf-8")
            lib_uri = lib_path.as_uri()
            bad_uri = bad_path.as_uri()
            unopened_uri = unopened_path.as_uri()

            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                # Query unopened file BEFORE any didOpen -> zero engine warm-up, pure scratch V2 outline!
                + lsp_frame("textDocument/documentSymbol", request_id=10, params={"textDocument": {"uri": unopened_uri}})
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

            solo_syms = flatten_names(by_id(msgs, 10)["result"])
            self.assertEqual(solo_syms, ["SoloItem", "n", "solo_fn"], solo_syms)

            doc_syms = by_id(msgs, 2)["result"]
            flat = flatten_names(doc_syms)
            for name in (
                "SEED", "Record", "id", "label", "fmt", "summarize",
                "Status", "Ready", "Busy", "Summarizer", "check_seed",
            ):
                self.assertIn(name, flat, flat)
            # Zero synthetic derive or @test main leaks
            for forbidden in ("to_json", "from_json", "main"):
                self.assertNotIn(forbidden, flat, flat)
            # Both dotted trait impl (`impl std.fmt.Display for Record`) and `impl Summarizer for Record`
            # nest their methods cleanly under Record!
            rec_node = next(s for s in doc_syms if s["name"] == "Record")
            rec_children = [c["name"] for c in rec_node["children"]]
            self.assertEqual(rec_children, ["id", "label", "fmt", "summarize"], rec_children)

            # workspace/symbol finds symbols across both open files
            ws_syms = by_id(msgs, 3)["result"]
            ws_names = {s["name"] for s in ws_syms}
            self.assertTrue(
                {"SEED", "Record", "Status", "Summarizer", "check_seed", "broken"}.issubset(ws_names),
                ws_names,
            )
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
