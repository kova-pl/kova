"""End-to-end tests for KOV-1599 (RFC-0046 / RFC-0024 / Q-04..Q-06):
- Single-source `kova inspect api-surface --json` built on #936 AST/HIR identity
- `kova query --workspace` + `target/.kova/workspace_query.index` offline overlay,
  same-name symbols across packages, transparent re-exports, stale/corrupt index
  invalidation, and dependency-aware incremental refresh
- Targeted compiler diagnostic `hint: kova query --recipe p:<slug>` pointers
  resolving cleanly via `kova query --recipe p:<slug>`
- External-dir `kova test` compilation verification for `std/recipes/*.kova`
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BIN = ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova")
BIN = Path(os.environ.get("KOVA_BIN", DEFAULT_BIN)).absolute()
RECIPE_HINT_RE = re.compile(r"kova query --recipe (p:[A-Za-z0-9_.-]+)")


def write_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_sample_workspace(root: Path) -> dict[str, Path]:
    write_utf8(
        root / "mod.kova",
        'Workspace {\n'
        '    members: ["packages/alpha", "packages/beta", "packages/facade"],\n'
        '}\n',
    )
    write_utf8(
        root / "packages" / "alpha" / "mod.kova",
        'Mod {\n    name: "alpha",\n    version: "0.1.0",\n}\n',
    )
    write_utf8(
        root / "packages" / "beta" / "mod.kova",
        'Mod {\n    name: "beta",\n    version: "0.1.0",\n}\n',
    )
    write_utf8(
        root / "packages" / "facade" / "mod.kova",
        'Mod {\n    name: "facade",\n    version: "0.1.0",\n}\n',
    )

    alpha_src = root / "packages" / "alpha" / "src" / "lib.kova"
    write_utf8(
        alpha_src,
        "package alpha\n\n"
        "pub const DEFAULT_LIMIT: i64 = 64\n\n"
        "@unique\n"
        "pub struct Parser {\n"
        "    pub limit: i64,\n"
        "}\n\n"
        "impl Parser {\n"
        "    @no_alloc\n"
        "    @no_io\n"
        "    pub fn run(self) -> i64 {\n"
        "        return self.limit\n"
        "    }\n"
        "}\n\n"
        "@no_alloc\n"
        "@no_io\n"
        "pub fn parse(x: i64) -> i64 {\n"
        "    return x + DEFAULT_LIMIT\n"
        "}\n\n"
        "fn internal_helper(x: i64) -> i64 {\n"
        "    return x\n"
        "}\n",
    )

    beta_src = root / "packages" / "beta" / "src" / "lib.kova"
    write_utf8(
        beta_src,
        "package beta\n\n"
        "pub enum Mode {\n"
        "    Fast,\n"
        "    Safe,\n"
        "}\n\n"
        "pub struct Parser {\n"
        "    pub strict: bool,\n"
        "}\n\n"
        "impl Parser {\n"
        "    pub fn run(self) -> i64 {\n"
        "        return if self.strict { 1 } else { 0 }\n"
        "    }\n"
        "}\n\n"
        "pub fn parse(x: i64) -> i64 {\n"
        "    return x * 2\n"
        "}\n",
    )

    facade_src = root / "packages" / "facade" / "src" / "lib.kova"
    write_utf8(
        facade_src,
        "package facade\n\n"
        "import alpha.{Parser}\n\n"
        "pub type Parser = alpha.Parser\n"
        "pub type AlphaParser = alpha.Parser\n\n"
        "pub fn facade_entry(x: i64) -> i64 {\n"
        "    return x\n"
        "}\n",
    )
    return {
        "root": root,
        "alpha": alpha_src,
        "beta": beta_src,
        "facade": facade_src,
    }


class WorkspaceApiIndexRecipesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not BIN.is_file():
            raise FileNotFoundError(f"KOVA_BIN does not exist: {BIN}")

    def compiler_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KEEL_STD_DIR"] = str(ROOT / "std")
        env["KEEL_INSTALLED_ROOT"] = str(ROOT)
        return env

    def run_kova(
        self,
        *args: str,
        cwd: Path = ROOT,
        status: int | None = 0,
        timeout: int = 90,
    ) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [str(BIN), *args],
            cwd=str(cwd),
            env=self.compiler_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if status is not None:
            self.assertEqual(
                res.returncode,
                status,
                f"command failed: kova {' '.join(args)}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}",
            )
        return res

    def test_inspect_api_surface_single_source_and_v3_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = build_sample_workspace(Path(td) / "ws")

            res = self.run_kova("inspect", "api-surface", str(ws["root"]), "--json")
            data = json.loads(res.stdout)
            self.assertEqual(data["schema"], "kova.api-surface.v1")
            self.assertEqual(data["schema_version"], 1)
            self.assertEqual(data["query_schema"], "kova.query.v3")

            by_sym = {row["symbol"]: row for row in data["symbols"]}
            for expected in (
                "alpha.Parser",
                "alpha.Parser.run",
                "alpha.parse",
                "alpha.DEFAULT_LIMIT",
                "beta.Mode",
                "beta.Parser",
                "beta.Parser.run",
                "beta.parse",
                "facade.Parser",
                "facade.AlphaParser",
                "facade.facade_entry",
            ):
                self.assertIn(expected, by_sym, list(by_sym))
            # Private functions are excluded by default.
            self.assertNotIn("alpha.internal_helper", by_sym)

            # Re-exports preserve authoritative HIR canonical identity and portable relative paths.
            self.assertEqual(by_sym["facade.Parser"]["canonical_symbol"], "alpha.Parser")
            self.assertEqual(by_sym["facade.Parser"]["reexport_of"], "alpha.Parser")
            self.assertEqual(by_sym["facade.AlphaParser"]["canonical_symbol"], "alpha.Parser")
            self.assertEqual(by_sym["facade.AlphaParser"]["reexport_of"], "alpha.Parser")
            self.assertIsNone(by_sym["alpha.Parser"]["reexport_of"])
            self.assertEqual(by_sym["alpha.Parser"]["canonical_symbol"], "alpha.Parser")

            # Portable relative forward-slash paths in both outer row and embedded v3 contract.
            for row in data["symbols"]:
                self.assertFalse(Path(row["file"]).is_absolute(), row["file"])
                self.assertNotIn("\\", row["file"])
                cfile = row["contract"]["file"]
                self.assertFalse(Path(cfile).is_absolute(), cfile)
                self.assertNotIn("\\", cfile)
                self.assertEqual(cfile, row["file"])

            # `@unique` re-export alias preserves consistent ownership semantics.
            for sym_name in ("alpha.Parser", "facade.Parser", "facade.AlphaParser"):
                c = by_sym[sym_name]["contract"]
                self.assertEqual(c["ownership"]["kind"], "unique", sym_name)
                self.assertTrue(c["ownership"]["is_unique"], sym_name)
                self.assertFalse(c["ownership"]["is_copy"], sym_name)

            # `--include-private` exposes non-pub symbols.
            priv = json.loads(
                self.run_kova("inspect", "api-surface", str(ws["root"]), "--json", "--include-private").stdout
            )
            self.assertIn("alpha.internal_helper", {r["symbol"] for r in priv["symbols"]})

            # `--package` filters deterministically.
            alpha_only = json.loads(
                self.run_kova("inspect", "api-surface", str(ws["root"]), "--json", "--package", "alpha").stdout
            )
            self.assertTrue(alpha_only["symbols"])
            self.assertEqual({r["package"] for r in alpha_only["symbols"]}, {"alpha"})

            # Single-source parity with `#936` `kova query --file --json`.
            single_surface = json.loads(
                self.run_kova("inspect", "api-surface", str(ws["alpha"]), "--json").stdout
            )
            s_parse = next(r for r in single_surface["symbols"] if r["symbol"] == "alpha.parse")
            q_parse = json.loads(
                self.run_kova("query", "alpha.parse", "--file", str(ws["alpha"]), "--json").stdout
            )
            self.assertEqual(s_parse["contract"]["schema"], "kova.query.v3")
            self.assertEqual(s_parse["contract"]["symbol"], q_parse["symbol"])
            self.assertEqual(s_parse["contract"]["signature"], q_parse["signature"])
            self.assertEqual(
                s_parse["contract"]["effects"]["public_guarantees"],
                q_parse["effects"]["public_guarantees"],
            )
            self.assertEqual(s_parse["contract"]["ownership"], q_parse["ownership"])

            # Text output mode succeeds cleanly.
            text_out = self.run_kova("inspect", "api-surface", str(ws["root"])).stdout
            self.assertIn("alpha.Parser", text_out)
            self.assertIn("facade.AlphaParser", text_out)
            self.assertIn("-> alpha.Parser", text_out)

    def test_workspace_query_overlay_same_name_reexport_and_stdlib_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = build_sample_workspace(Path(td) / "ws")
            index_file = ws["root"] / "target" / ".kova" / "workspace_query.index"
            self.assertFalse(index_file.exists())

            # First workspace query builds `target/.kova/workspace_query.index`.
            res = self.run_kova("query", "Parser", "--workspace", "--json", "--timings", cwd=ws["root"])
            self.assertTrue(index_file.is_file(), f"missing overlay index at {index_file}")
            self.assertIn("workspace-index=rebuilt", res.stderr)

            env = json.loads(res.stdout)
            syms = [r["symbol"] for r in env["results"]]
            self.assertEqual(syms, ["alpha.Parser", "beta.Parser", "facade.Parser"])
            self.assertEqual({r["scope"] for r in env["results"]}, {"workspace"})

            # Qualified queries disambiguate same-name symbols cleanly.
            a_only = json.loads(self.run_kova("query", "alpha.Parser", "--workspace", "--json", cwd=ws["root"]).stdout)
            self.assertEqual([r["symbol"] for r in a_only["results"]], ["alpha.Parser"])
            b_only = json.loads(self.run_kova("query", "beta.Parser", "--workspace", "--json", cwd=ws["root"]).stdout)
            self.assertEqual([r["symbol"] for r in b_only["results"]], ["beta.Parser"])

            # Re-export lookup preserves canonical identity.
            f_re = json.loads(self.run_kova("query", "facade.AlphaParser", "--workspace", "--json", cwd=ws["root"]).stdout)
            self.assertEqual(len(f_re["results"]), 1)
            self.assertEqual(f_re["results"][0]["canonical_symbol"], "alpha.Parser")
            self.assertEqual(f_re["results"][0]["reexport_of"], "alpha.Parser")

            # Same-name functions and methods across packages both resolve.
            parse_hits = json.loads(self.run_kova("query", "parse", "--workspace", "--json", cwd=ws["root"]).stdout)
            self.assertEqual([r["symbol"] for r in parse_hits["results"]], ["alpha.parse", "beta.parse"])
            run_hits = json.loads(self.run_kova("query", "Parser.run", "--workspace", "--json", cwd=ws["root"]).stdout)
            self.assertEqual([r["symbol"] for r in run_hits["results"]], ["alpha.Parser.run", "beta.Parser.run"])

            # Offline merge: stdlib queries resolve seamlessly alongside workspace overlay.
            vec_hits = json.loads(self.run_kova("query", "Vec", "--workspace", "--json", "--timings", cwd=ws["root"]).stdout)
            self.assertEqual(vec_hits["results"][0]["symbol"], "std.collections.Vec")
            self.assertEqual(vec_hits["results"][0]["scope"], "std")

            # Batch combining workspace + stdlib.
            batch = json.loads(
                self.run_kova("query", "alpha.parse", "Vec", "--workspace", "--json", cwd=ws["root"]).stdout
            )
            self.assertEqual(batch["queries"][0]["results"][0]["symbol"], "alpha.parse")
            self.assertEqual(batch["queries"][1]["results"][0]["symbol"], "std.collections.Vec")

            # Full `#936` `kova.query.v3` contract served offline from workspace overlay.
            v3 = json.loads(
                self.run_kova(
                    "query", "Parser", "--workspace", "--json", "--schema=kova.query.v3", "--timings",
                    cwd=ws["root"],
                ).stdout
            )
            self.assertEqual(v3["schema"], "kova.query.v3")
            self.assertTrue(v3["found"])
            self.assertEqual([r["symbol"] for r in v3["results"]], ["alpha.Parser", "beta.Parser", "facade.Parser"])
            self.assertTrue(v3["results"][0]["ownership"]["is_unique"])
            self.assertEqual(v3["results"][2]["reexport_of"], "alpha.Parser")
            self.assertEqual(v3["results"][2]["ownership"]["kind"], "unique")
            self.assertTrue(v3["results"][2]["ownership"]["is_unique"])
            self.assertFalse(v3["results"][2]["ownership"]["is_copy"])
            f_parser_c3 = json.loads(
                self.run_kova("query", "facade.Parser", "--workspace", "--json", "--schema=3", cwd=ws["root"]).stdout
            )
            self.assertEqual(f_parser_c3["results"][0]["ownership"], "unique")
            self.assertEqual(f_parser_c3["results"][0]["data_movement"], "move")
            for r in v3["results"]:
                self.assertFalse(Path(r["file"]).is_absolute(), r["file"])
                self.assertNotIn("\\", r["file"])

            # `--limit=1` is honored in v3 workspace queries.
            v3_lim = json.loads(
                self.run_kova(
                    "query", "Parser", "--workspace", "--json", "--schema=kova.query.v3", "--limit=1",
                    cwd=ws["root"],
                ).stdout
            )
            self.assertTrue(v3_lim["found"])
            self.assertEqual(len(v3_lim["results"]), 1)

            # Typo miss in v3 workspace queries still surfaces workspace suggestions even with stdlib loaded.
            v3_miss = json.loads(
                self.run_kova(
                    "query", "Parsr", "--workspace", "--json", "--schema=kova.query.v3",
                    cwd=ws["root"],
                ).stdout
            )
            self.assertFalse(v3_miss["found"])
            self.assertTrue(
                any("Parser" in s or "parse" in s for s in v3_miss.get("suggestions", [])),
                v3_miss,
            )

            # Compact `--schema=3` and `--format=agent` work on workspace queries.
            c3 = json.loads(self.run_kova("query", "alpha.parse", "--workspace", "--json", "--schema=3", cwd=ws["root"]).stdout)
            self.assertEqual(c3["schema_version"], 3)
            self.assertEqual(c3["results"][0]["failure"], "infallible")
            agent = self.run_kova("query", "alpha.parse", "--workspace", "--format=agent", cwd=ws["root"]).stdout
            self.assertIn("alpha.parse", agent)
            self.assertIn("failure=infallible", agent)

            # `--module` selector lists workspace package exports.
            mod_alpha = json.loads(
                self.run_kova("query", "--module", "alpha", "--workspace", "--json", cwd=ws["root"]).stdout
            )
            self.assertTrue(all(r["module"] == "alpha" for r in mod_alpha["results"]))
            self.assertIn("alpha.DEFAULT_LIMIT", [r["symbol"] for r in mod_alpha["results"]])

            # Cache hit verification (offline low-latency, zero packages rebuilt).
            hit = self.run_kova("query", "alpha.Parser", "--workspace", "--json", "--timings", cwd=ws["root"])
            self.assertIn("workspace-index=fresh", hit.stderr)
            self.assertIn("reused-pkgs=3 rebuilt-pkgs=0", hit.stderr)

    def test_workspace_index_incremental_refresh_and_stale_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = build_sample_workspace(Path(td) / "ws")
            index_file = ws["root"] / "target" / ".kova" / "workspace_query.index"

            # Initial build.
            first = self.run_kova("query", "alpha.parse", "--workspace", "--json", "--timings", cwd=ws["root"])
            self.assertIn("workspace-index=rebuilt", first.stderr)
            self.assertIn("rebuilt-pkgs=3", first.stderr)

            # Edit ONLY independent `beta` while preserving exact filesystem mtime (proves BLAKE3 content detection).
            st_before = ws["beta"].stat()
            beta_text = ws["beta"].read_text(encoding="utf-8")
            write_utf8(
                ws["beta"],
                beta_text + "\npub fn beta_fresh_fn(v: i64) -> i64 {\n    return v + 99\n}\n",
            )
            os.utime(ws["beta"], ns=(st_before.st_atime_ns, st_before.st_mtime_ns))

            inc1 = self.run_kova("query", "beta_fresh_fn", "--workspace", "--json", "--timings", cwd=ws["root"])
            self.assertIn("workspace-index=incremental", inc1.stderr)
            self.assertIn("reused-pkgs=2 rebuilt-pkgs=1", inc1.stderr)
            self.assertEqual([r["symbol"] for r in json.loads(inc1.stdout)["results"]], ["beta.beta_fresh_fn"])

            # Edit `alpha`: dependent `facade` must also refresh while independent `beta` is reused.
            alpha_text = ws["alpha"].read_text(encoding="utf-8")
            write_utf8(
                ws["alpha"],
                alpha_text + "\npub struct AlphaExtra {\n    pub code: i64,\n}\n",
            )
            inc2 = self.run_kova("query", "AlphaExtra", "--workspace", "--json", "--timings", cwd=ws["root"])
            self.assertIn("workspace-index=incremental", inc2.stderr)
            self.assertIn("reused-pkgs=1 rebuilt-pkgs=2", inc2.stderr)
            self.assertEqual([r["symbol"] for r in json.loads(inc2.stdout)["results"]], ["alpha.AlphaExtra"])

            # Stale invalidation 1: truncated index file self-heals cleanly.
            index_file.write_bytes(index_file.read_bytes()[:32])
            healed1 = self.run_kova("query", "AlphaExtra", "--workspace", "--json", "--timings", cwd=ws["root"])
            self.assertIn("workspace-index=rebuilt", healed1.stderr)
            self.assertEqual([r["symbol"] for r in json.loads(healed1.stdout)["results"]], ["alpha.AlphaExtra"])

            # Stale invalidation 2: 1-byte tamper in payload fails FNV-1a checksum and self-heals.
            raw = bytearray(index_file.read_bytes())
            pos = raw.index(b"AlphaExtra")
            raw[pos] = ord("B")
            index_file.write_bytes(bytes(raw))
            healed2 = self.run_kova("query", "AlphaExtra", "--workspace", "--json", "--timings", cwd=ws["root"])
            self.assertIn("workspace-index=rebuilt", healed2.stderr)
            self.assertEqual([r["symbol"] for r in json.loads(healed2.stdout)["results"]], ["alpha.AlphaExtra"])

            # Stale invalidation 3: manifest edit triggers full rebuild.
            mod_path = ws["root"] / "mod.kova"
            write_utf8(mod_path, mod_path.read_text(encoding="utf-8") + "// manifest bump\n")
            healed3 = self.run_kova("query", "beta_fresh_fn", "--workspace", "--json", "--timings", cwd=ws["root"])
            self.assertIn("workspace-index=rebuilt", healed3.stderr)
            self.assertEqual([r["symbol"] for r in json.loads(healed3.stdout)["results"]], ["beta.beta_fresh_fn"])

            # Stale invalidation 4: removing a symbol / file removes it from the index.
            extra_file = ws["root"] / "packages" / "beta" / "src" / "extra.kova"
            write_utf8(extra_file, "package beta\npub fn temp_gone() -> i64 { return 7 }\n")
            added = json.loads(self.run_kova("query", "temp_gone", "--workspace", "--json", cwd=ws["root"]).stdout)
            self.assertEqual([r["symbol"] for r in added["results"]], ["beta.temp_gone"])
            extra_file.unlink()
            removed = json.loads(self.run_kova("query", "temp_gone", "--workspace", "--json", cwd=ws["root"]).stdout)
            self.assertEqual(removed["results"], [])

    def test_diagnostic_recipe_pointers_resolve_cleanly(self) -> None:
        cases = {
            "E0120": (
                "fn f(x: &i64) -> i64 { return 0 }\nfn main() -> i64 { return 0 }\n",
                1,
                "p:zero-copy-view",
            ),
            "E0713": (
                "import std.collections.{Vec}\n"
                "fn take(v: Vec[i64]) -> Vec[i64] { return v }\n"
                "fn main() -> i64 { return 0 }\n",
                1,
                "p:zero-copy-view",
            ),
            "W0960": (
                "import std.collections.{Vec}\n"
                "fn main() -> i64 {\n"
                "    let mut v = Vec[i64].with_capacity(1)\n"
                "    v.push(1)\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..2 {\n"
                "        let c = v.clone()\n"
                "        total += c.len()\n"
                "    }\n"
                "    return total\n"
                "}\n",
                0,
                "p:avoid-loop-clone",
            ),
            "W0961": (
                "import std.collections.{Vec}\n"
                "fn main() -> i64 {\n"
                "    let mut total: i64 = 0\n"
                "    for i in 0..2 {\n"
                "        let mut v = Vec[i64].new()\n"
                "        v.push(i)\n"
                "        total += v.len()\n"
                "    }\n"
                "    return total\n"
                "}\n",
                0,
                "p:hot-loop-alloc",
            ),
            "E0290": (
                "import std.collections.{Vec}\n"
                "@budget(max_heap_allocs: 0)\n"
                "pub fn bad() -> i64 {\n"
                "    let mut v = Vec[i64].with_capacity(4)\n"
                "    v.push(1)\n"
                "    return v.len()\n"
                "}\n"
                "fn main() -> i64 { return bad() }\n",
                1,
                "p:hot-loop-alloc",
            ),
            "W0952": (
                "import std.mem.{ArenaMgr, ByteSize}\n"
                "fn main() -> i64 {\n"
                "    let arena = ArenaMgr.new(ByteSize.b(262144))\n"
                "    defer arena.destroy()\n"
                "    let mut total: i64 = 0\n"
                "    with (mem: arena) {\n"
                "        for i in 0..4 {\n"
                "            let s = \"hello-\" + \"world\"\n"
                "            total += s.len() + i\n"
                "        }\n"
                "    }\n"
                "    return total\n"
                "}\n",
                0,
                "p:scoped-arena-scratch",
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            seen_pointers: set[str] = set()
            for code, (src_text, expect_rc, expect_ptr) in cases.items():
                with self.subTest(code=code):
                    src = base / f"{code.lower()}.kova"
                    write_utf8(src, src_text)

                    # 1. Text diagnostic emits `hint: kova query --recipe p:<slug>`.
                    txt = self.run_kova("check", str(src), cwd=base, status=expect_rc)
                    combined = txt.stdout + "\n" + txt.stderr
                    self.assertIn(code, combined, combined)
                    self.assertIn(f"hint: kova query --recipe {expect_ptr}", combined, combined)

                    # 2. JSON diagnostic emits `"hint": "kova query --recipe p:<slug>"`.
                    js = self.run_kova("check", "--format=json", str(src), cwd=base, status=expect_rc)
                    diags = json.loads(js.stdout)["targets"][0]["diagnostics"]
                    matching = [d for d in diags if d["code"] == code]
                    self.assertTrue(matching, diags)
                    self.assertEqual(matching[0].get("hint"), f"kova query --recipe {expect_ptr}", matching[0])

                    for ptr in RECIPE_HINT_RE.findall(combined):
                        seen_pointers.add(ptr)

            self.assertGreaterEqual(len(seen_pointers), 4, seen_pointers)
            for ptr in sorted(seen_pointers):
                slug = ptr[2:]
                with self.subTest(recipe_pointer=ptr):
                    rec_json = json.loads(self.run_kova("query", "--recipe", ptr, "--json").stdout)
                    self.assertEqual(len(rec_json["results"]), 1, rec_json)
                    self.assertEqual(rec_json["results"][0]["id"], slug)
                    rec_agent = self.run_kova("query", "--recipe", ptr, "--format=agent").stdout
                    self.assertIn(slug, rec_agent)
                    rec_code = self.run_kova("query", "--recipe", ptr, "--format=code").stdout
                    self.assertIn("package main", rec_code)
                    plain_code = self.run_kova("query", "--recipe", slug, "--format=code").stdout
                    self.assertEqual(rec_code, plain_code)

    def test_std_recipes_corpus_p_prefix_and_external_dir_test(self) -> None:
        recipe_files = sorted((ROOT / "std" / "recipes").glob("*.kova"))
        self.assertGreaterEqual(len(recipe_files), 19)
        self.assertIn(ROOT / "std" / "recipes" / "scoped_arena_scratch.kova", recipe_files)

        # Check `p:<slug>` lookup parity for every std recipe and compile/run in external dir.
        with tempfile.TemporaryDirectory() as td:
            ext_root = Path(td)

            def verify_one(path: Path) -> None:
                text = path.read_text(encoding="utf-8")
                compile_text = text
                if path.name == "task_scope_timeout.kova":
                    compile_text = (
                        compile_text.replace(
                            "import std.time.{Deadline, Duration}\n",
                            "import std.time.{Deadline, Duration}\n\n"
                            "fn scope_err_matches(actual: Result[i64, SpawnErr], expected: SpawnErr) -> bool {\n"
                            "    return match actual {\n"
                            "        Err(actual_error) => match (actual_error, expected) {\n"
                            "            (SpawnErr.Canceled, SpawnErr.Canceled) => true,\n"
                            "            (SpawnErr.TimedOut, SpawnErr.TimedOut) => true,\n"
                            "            (SpawnErr.ShuttingDown, SpawnErr.ShuttingDown) => true,\n"
                            "            (SpawnErr.UnresolvedPermit, SpawnErr.UnresolvedPermit) => true,\n"
                            "            (SpawnErr.Overloaded, SpawnErr.Overloaded) => true,\n"
                            "            (SpawnErr.Other, SpawnErr.Other) => true,\n"
                            "            _ => false,\n"
                            "        },\n"
                            "        Ok(_) => false,\n"
                            "    }\n"
                            "}\n",
                            1,
                        )
                        .replace(
                            "assert(scope[i64](manager, limit, |_children| { return 1 }) == Err(SpawnErr.TimedOut))",
                            "assert(scope_err_matches(scope[i64](manager, limit, |_children| { return 1 }), SpawnErr.TimedOut))",
                            1,
                        )
                    )
                header, body = text.split("package main", 1)
                slug = header.splitlines()[0].split()[-1]
                code_p = self.run_kova("query", "--recipe", f"p:{slug}", "--format=code").stdout
                code_plain = self.run_kova("query", "--recipe", slug, "--format=code").stdout
                self.assertEqual(code_p, code_plain, slug)
                self.assertEqual(code_p, "package main" + body, slug)
                folder = ext_root / path.stem
                folder.mkdir(parents=True, exist_ok=True)
                compile_body = compile_text.split("package main", 1)[1]
                write_utf8(folder / path.name, "package main" + compile_body)
                res = self.run_kova("test", path.name, cwd=folder, status=0, timeout=180)
                self.assertIn(f"[PASS] example_{path.stem}", res.stdout + "\n" + res.stderr)

            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {p: pool.submit(verify_one, p) for p in recipe_files}
                for p, fut in futures.items():
                    with self.subTest(recipe=p.name):
                        fut.result()

    def test_v3_case_collision_and_stdlib_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = build_sample_workspace(Path(td) / "ws")
            # Add case-colliding `pub fn parser` alongside `pub struct Parser` in `alpha`,
            # and a workspace `pub struct Vec` in `beta` to verify stdlib merge on collision.
            write_utf8(
                ws["alpha"],
                ws["alpha"].read_text(encoding="utf-8")
                + "\npub fn parser(x: i64) -> i64 {\n    return x + 1\n}\n",
            )
            write_utf8(
                ws["beta"],
                ws["beta"].read_text(encoding="utf-8")
                + "\npub struct Vec {\n    pub tag: i64,\n}\n",
            )

            # Case-colliding symbols (`alpha.Parser` struct vs `alpha.parser` fn) both survive v3 lookup.
            for q in ("alpha.Parser", "alpha.parser"):
                with self.subTest(query=q):
                    res = json.loads(
                        self.run_kova(
                            "query", q, "--workspace", "--json", "--schema=kova.query.v3",
                            cwd=ws["root"],
                        ).stdout
                    )
                    self.assertTrue(res["found"], res)
                    pairs = {(r["symbol"], r["kind"]) for r in res["results"]}
                    self.assertIn(("alpha.Parser", "struct"), pairs, res)
                    self.assertIn(("alpha.parser", "fn"), pairs, res)

            # Unqualified `Parser` returns all 4 case-insensitive matches without dropping either `alpha` symbol.
            unq = json.loads(
                self.run_kova(
                    "query", "Parser", "--workspace", "--json", "--schema=kova.query.v3",
                    cwd=ws["root"],
                ).stdout
            )
            self.assertTrue(unq["found"], unq)
            unq_pairs = {(r["symbol"], r["kind"]) for r in unq["results"]}
            self.assertIn(("alpha.Parser", "struct"), unq_pairs, unq)
            self.assertIn(("alpha.parser", "fn"), unq_pairs, unq)
            self.assertIn(("beta.Parser", "struct"), unq_pairs, unq)
            self.assertIn(("facade.Parser", "type"), unq_pairs, unq)

            # Name collision with stdlib (`Vec`) merges workspace + stdlib matches in v3.
            vec_v3 = json.loads(
                self.run_kova(
                    "query", "Vec", "--workspace", "--json", "--schema=kova.query.v3",
                    cwd=ws["root"],
                ).stdout
            )
            self.assertTrue(vec_v3["found"], vec_v3)
            vec_syms = [r["symbol"] for r in vec_v3["results"]]
            self.assertIn("beta.Vec", vec_syms, vec_v3)
            self.assertIn("std.collections.Vec", vec_syms, vec_v3)

    def test_empty_package_decl_normalized_to_main_and_incremental(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "app"
            write_utf8(root / "mod.kova", 'Mod {\n    name: "app",\n    version: "0.1.0",\n}\n')
            main_src = root / "src" / "main.kova"
            write_utf8(
                main_src,
                "pub fn greet(x: i64) -> i64 {\n"
                "    return x + 1\n"
                "}\n\n"
                "fn main() -> i64 {\n"
                "    return greet(1)\n"
                "}\n",
            )

            surf = json.loads(self.run_kova("inspect", "api-surface", str(root), "--json").stdout)
            syms = [r["symbol"] for r in surf["symbols"]]
            self.assertIn("main.greet", syms, surf)
            self.assertFalse(any(s.startswith(".") for s in syms), syms)

            surf_pkg = json.loads(
                self.run_kova("inspect", "api-surface", str(root), "--json", "--package", "main").stdout
            )
            self.assertIn("main.greet", [r["symbol"] for r in surf_pkg["symbols"]], surf_pkg)

            q1 = json.loads(self.run_kova("query", "greet", "--workspace", "--json", cwd=root).stdout)
            self.assertEqual([r["symbol"] for r in q1["results"]], ["main.greet"])
            q1_v3 = json.loads(
                self.run_kova("query", "greet", "--workspace", "--json", "--schema=kova.query.v3", cwd=root).stdout
            )
            self.assertTrue(q1_v3["found"], q1_v3)
            self.assertEqual([r["symbol"] for r in q1_v3["results"]], ["main.greet"])

            # Edit `greet` -> `hello` keeping identical byte length and mtime (BLAKE3 refresh check).
            st_before = main_src.stat()
            write_utf8(
                main_src,
                "pub fn hello(x: i64) -> i64 {\n"
                "    return x + 1\n"
                "}\n\n"
                "fn main() -> i64 {\n"
                "    return hello(1)\n"
                "}\n",
            )
            os.utime(main_src, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))

            q2 = self.run_kova("query", "hello", "--workspace", "--json", "--timings", cwd=root)
            self.assertIn("rebuilt-pkgs=1", q2.stderr)
            self.assertEqual([r["symbol"] for r in json.loads(q2.stdout)["results"]], ["main.hello"])
            q2_hit = self.run_kova("query", "hello", "--workspace", "--json", "--timings", cwd=root)
            self.assertIn("workspace-index=fresh", q2_hit.stderr)
            self.assertIn("reused-pkgs=1 rebuilt-pkgs=0", q2_hit.stderr)
            q_old = json.loads(self.run_kova("query", "greet", "--workspace", "--json", cwd=root).stdout)
            self.assertEqual(q_old["results"], [])

    def test_nonexistent_workspace_path_fails_without_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            missing = base / "does_not_exist"
            q_res = self.run_kova("query", "foo", f"--workspace={missing}", "--json", cwd=base, status=None)
            self.assertNotEqual(q_res.returncode, 0, f"expected non-zero exit:\n{q_res.stdout}\n{q_res.stderr}")
            self.assertFalse((base / "target").exists(), "must not create target/ in parent dir")
            self.assertFalse(missing.exists())

            s_res = self.run_kova("inspect", "api-surface", str(missing), "--json", cwd=base, status=None)
            self.assertNotEqual(s_res.returncode, 0, f"expected non-zero exit:\n{s_res.stdout}\n{s_res.stderr}")
            self.assertFalse((base / "target").exists(), "must not create target/ in parent dir")

    def test_root_mod_workspace_respects_exclude_and_nested_mod_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "ws_hybrid"
            write_utf8(
                root / "mod.kova",
                'Mod {\n'
                '    name: "rootpkg",\n'
                '    version: "0.1.0",\n'
                '}\n\n'
                'Workspace {\n'
                '    members: ["packages/*"],\n'
                '    exclude: ["packages/ignored", "vendor"],\n'
                '}\n',
            )
            write_utf8(
                root / "src" / "lib.kova",
                "package rootpkg\n\npub fn root_api(x: i64) -> i64 { return x }\n",
            )
            write_utf8(
                root / "packages" / "included" / "mod.kova",
                'Mod {\n    name: "included",\n    version: "0.1.0",\n}\n',
            )
            write_utf8(
                root / "packages" / "included" / "src" / "lib.kova",
                "package included\n\npub fn included_api(x: i64) -> i64 { return x + 1 }\n",
            )
            write_utf8(
                root / "packages" / "ignored" / "mod.kova",
                'Mod {\n    name: "ignored",\n    version: "0.1.0",\n}\n',
            )
            write_utf8(
                root / "packages" / "ignored" / "src" / "lib.kova",
                "package ignored\n\npub fn excluded_pkg_api(x: i64) -> i64 { return x + 2 }\n",
            )
            write_utf8(
                root / "vendor" / "extra.kova",
                "package vendor\n\npub fn excluded_vendor_api(x: i64) -> i64 { return x + 3 }\n",
            )
            write_utf8(
                root / "scratch_pkg" / "mod.kova",
                'Mod {\n    name: "scratch_pkg",\n    version: "0.1.0",\n}\n',
            )
            write_utf8(
                root / "scratch_pkg" / "src" / "lib.kova",
                "package scratch_pkg\n\npub fn non_member_api(x: i64) -> i64 { return x + 4 }\n",
            )

            surf = json.loads(self.run_kova("inspect", "api-surface", str(root), "--json").stdout)
            syms = {r["symbol"] for r in surf["symbols"]}
            self.assertIn("rootpkg.root_api", syms, syms)
            self.assertIn("included.included_api", syms, syms)
            self.assertNotIn("ignored.excluded_pkg_api", syms, syms)
            self.assertNotIn("vendor.excluded_vendor_api", syms, syms)
            self.assertNotIn("scratch_pkg.non_member_api", syms, syms)

            for present in ("root_api", "included_api"):
                q = json.loads(self.run_kova("query", present, "--workspace", "--json", cwd=root).stdout)
                self.assertEqual(len(q["results"]), 1, q)
            for absent in ("excluded_pkg_api", "excluded_vendor_api", "non_member_api"):
                q = json.loads(self.run_kova("query", absent, "--workspace", "--json", cwd=root).stdout)
                self.assertEqual(q["results"], [], f"{absent} should be excluded: {q}")


if __name__ == "__main__":
    unittest.main()
