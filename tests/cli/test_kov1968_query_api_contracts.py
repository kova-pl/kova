"""End-to-end tests for KOV-1968 ([P0 · 136] Query traceable API contracts).

Verifies:
- Reuse of KOV-1599 offline std/workspace query index and KOV-1961 versioned
  recommended entrypoints & compatibility alias manifest (`contracts/std_api_manifest.json`)
- Intent-based entrypoint recommendations for all curated manifest entries while
  suppressing deprecated/compat alias noise and legacy key noise
- Exact legacy/compat alias lookup surfacing migration guidance and retention
  window (`retain_through: "0.5.x"`, `removal: null`)
- Structured per-entry API contract fields (`receiver`, `return_origin`,
  `invalidation_conditions`, `failure_ownership`, `allocation`, `suspension`,
  `applicable_versions`, `evidence_source` / `evidence_sources`) with explicit
  separation of `static_fact` / `declared` / `measured` / `unknown`
- Strict honesty: NEVER infers constant-time from `@no_alloc` / `@pure`, NEVER
  fabricates `measured` values, and NEVER guesses unknown fields
- Extension hooks & unknown-field tolerance for old clients and downstream tickets
- Negative & edge cases: old client ignoring unknown fields, stale/expired
  offline index rejection, re-exported symbols (stdlib + workspace), and
  non-manifest alias / internal helper exclusion
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BIN = ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova")
BIN = Path(os.environ.get("KOVA_BIN", DEFAULT_BIN)).absolute()
MANIFEST = json.loads((ROOT / "contracts/std_api_manifest.json").read_text(encoding="utf-8"))

CORE_CONTRACT_FIELDS = (
    "receiver",
    "return_origin",
    "invalidation_conditions",
    "failure_ownership",
    "allocation",
    "suspension",
    "applicable_versions",
)
VALID_PROVENANCE = {"static_fact", "declared", "measured", "unknown"}


def find_index_file(name: str) -> Path:
    executable = BIN.resolve()
    for base in (BIN.parent, executable.parent, executable.parent.parent):
        candidate = base / "index" / name
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(name)


def build_stale_index_bytes(version: str) -> bytes:
    """Build a syntactically valid index with a mismatched fingerprint."""
    payload = b'[{"symbol":"std.collections.HashMap.new","kind":"method","module":"std.collections","scope":"std","stability":"stable","file":"std/collections/map.kova","line":1,"signature":"new() -> HashMap[K, V]","import":"import std.collections.{HashMap}","owner":"HashMap","trait":null},\t"new() -> HashMap[K, V]\\n",\t["unique","copy","infallible"]]'
    directory = f'"e:std.collections.hashmap.new":"1:{len(payload) - 2}"\n'.encode("utf-8")
    header = (
        f'{{"schema_version":2,"version":"{version}",'
        f'"sdk_id":"query-v3-{version}","fingerprint":"0000000000000000",'
        f'"directory_bytes":{len(directory)},"payload_bytes":{len(payload)},\n"directory":{{\n'
    ).encode("ascii")
    data = header + directory + b'},\n"records":[\n' + payload + b"\n]}\n"
    checksum = 0xCBF29CE484222325
    end = len(data) & ~7
    for (word,) in struct.iter_unpack("<Q", memoryview(data)[len(header) & ~7 : end]):
        checksum = ((checksum ^ word) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    for byte in data[end:]:
        checksum = ((checksum ^ byte) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return data.replace(b"0000000000000000", f"{checksum:016x}".encode("ascii"), 1)


def legacy_v2_client_parse(payload: dict) -> dict:
    """Simulated pre-KOV-1968 client that strictly ignores unknown fields."""
    assert payload["schema_version"] == 2
    row = payload["results"][0]
    return {
        "symbol": row["symbol"],
        "kind": row["kind"],
        "module": row["module"],
        "scope": row["scope"],
        "stability": row["stability"],
        "file": row["file"],
        "line": row["line"],
    }


def legacy_v3_client_parse(payload: dict) -> dict:
    """Simulated compact v3 client that strictly ignores unknown fields."""
    assert payload["schema_version"] == 3
    row = payload["results"][0]
    return {
        "symbol": row["symbol"],
        "ownership": row["ownership"],
        "data_movement": row["data_movement"],
        "failure": row["failure"],
    }


class QueryApiContractsTests(unittest.TestCase):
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

    def run_query(
        self,
        *args: str,
        status: int = 0,
        binary: Path = BIN,
        cwd: Path = ROOT,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [str(binary), "query", *args],
            cwd=str(cwd),
            env=self.compiler_env() if env is None else env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertEqual(
            res.returncode,
            status,
            f"command failed: kova query {' '.join(args)}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}",
        )
        return res

    def query_json(self, *args: str, **kwargs) -> dict:
        return json.loads(self.run_query(*args, "--json", **kwargs).stdout)

    def assert_valid_contract(self, contract: dict) -> None:
        self.assertEqual(contract["schema_version"], 1)
        self.assertIn(contract["evidence_source"], VALID_PROVENANCE)
        self.assertIn("contracts/std_api_manifest.json", contract["source"])
        sources = contract["evidence_sources"]
        self.assertEqual(set(sources), VALID_PROVENANCE)
        # Offline static query must never fabricate runtime measurements.
        self.assertEqual(sources["measured"], [])
        for field in CORE_CONTRACT_FIELDS:
            entry = contract[field]
            self.assertIsInstance(entry, dict, field)
            self.assertEqual(set(entry), {"value", "evidence_source"}, field)
            src = entry["evidence_source"]
            self.assertIn(src, VALID_PROVENANCE, field)
            self.assertNotEqual(src, "measured", field)
            self.assertIn(field, sources[src], (field, src, sources))
            if src == "unknown":
                self.assertIsNone(entry["value"], field)
            else:
                self.assertIsNotNone(entry["value"], field)
        ext = contract["extensions"]
        self.assertIsInstance(ext, dict)
        self.assertEqual(ext["time_complexity"], {"value": None, "evidence_source": "unknown"})
        self.assertEqual(
            ext["cost_breakdown"],
            {
                "create": {"value": None, "evidence_source": "unknown"},
                "execute": {"value": None, "evidence_source": "unknown"},
                "destroy": {"value": None, "evidence_source": "unknown"},
            },
        )

    def test_old_client_backward_compat_and_unknown_field_tolerance(self) -> None:
        v2 = self.query_json("HashMap.new")
        parsed_v2 = legacy_v2_client_parse(v2)
        self.assertEqual(parsed_v2["symbol"], "std.collections.HashMap.new")
        self.assertEqual(parsed_v2["kind"], "method")
        self.assertEqual(parsed_v2["module"], "std.collections")

        v3 = self.query_json("HashMap.new", "--schema=3")
        parsed_v3 = legacy_v3_client_parse(v3)
        self.assertEqual(parsed_v3["symbol"], "std.collections.HashMap.new")
        self.assertEqual(parsed_v3["ownership"], "unique")
        self.assertEqual(parsed_v3["failure"], "infallible")

        # Simulated future extension fields must remain harmless to old clients.
        augmented = json.loads(json.dumps(v2))
        augmented["results"][0]["api_contract"]["extensions"]["future_downstream_hook"] = {
            "value": "reserved",
            "evidence_source": "declared",
        }
        self.assertEqual(legacy_v2_client_parse(augmented), parsed_v2)

        # Plain text and agent output remain backward compatible (no JSON leakage).
        text_out = self.run_query("HashMap.new").stdout
        self.assertIn("std.collections.HashMap.new", text_out)
        self.assertNotIn("api_contract", text_out)
        agent_out = self.run_query("HashMap.new", "--format=agent").stdout
        self.assertIn("ownership=unique", agent_out)
        self.assertNotIn("api_contract", agent_out)

    def test_intent_recommendations_cover_all_manifest_entries_without_alias_noise(self) -> None:
        all_aliases = {
            alias
            for entry in MANIFEST["entries"]
            for alias in entry.get("aliases", {})
        }
        legacy_keys = set(MANIFEST["legacy_keys"])

        for entry in MANIFEST["entries"]:
            prompt = f"{entry['intent']} {entry['target']}"
            if entry["intent"] == "traverse" and entry["target"] in ("Map", "Set") and entry["ownership"] != "borrow":
                prompt += " " + entry["ownership"]
            with self.subTest(prompt=prompt, primary=entry["primary"]):
                data = self.query_json("--intent", prompt)
                self.assertTrue(data["results"], f"empty results for --intent {prompt!r}")
                syms = [row["symbol"] for row in data["results"]]
                self.assertFalse(all_aliases.intersection(syms), syms)
                self.assertFalse(legacy_keys.intersection(syms), syms)

                row = data["results"][0]
                contract = row["api_contract"]
                self.assert_valid_contract(contract)
                self.assertEqual(contract["primary"], entry["primary"])
                self.assertEqual(contract["declaration_id"], entry["primary"])
                self.assertEqual(contract["role"], "primary")
                self.assertEqual(contract["intent"], entry["intent"])
                self.assertEqual(contract["target"], entry["target"])
                self.assertEqual(contract["ownership"], entry["ownership"])
                self.assertEqual(contract["experts"], entry.get("experts", []))
                self.assertEqual(contract["reexports"], entry.get("reexports", []))
                if "stage" in entry:
                    self.assertEqual(contract["stage"], entry["stage"])
                self.assertNotIn("migration", contract)

    def test_provenance_separation_and_no_constant_time_inference_from_no_alloc(self) -> None:
        # `@pure pub fn byte_len(s: String) -> i64`:
        # static facts from index + declared @pure guarantees, yet time_complexity stays unknown!
        byte_len = self.query_json("std.text.byte_len")["results"][0]["api_contract"]
        self.assert_valid_contract(byte_len)
        self.assertEqual(byte_len["receiver"], {"value": "none", "evidence_source": "static_fact"})
        self.assertEqual(byte_len["return_origin"], {"value": "value", "evidence_source": "static_fact"})
        self.assertEqual(byte_len["failure_ownership"], {"value": "infallible", "evidence_source": "static_fact"})
        self.assertEqual(byte_len["allocation"], {"value": "no_alloc", "evidence_source": "declared"})
        self.assertEqual(byte_len["suspension"], {"value": "no_suspend", "evidence_source": "declared"})
        self.assertEqual(byte_len["applicable_versions"]["evidence_source"], "static_fact")
        self.assertEqual(byte_len["invalidation_conditions"], {"value": None, "evidence_source": "unknown"})
        # Critical rule: NEVER infer constant-time from no_alloc!
        self.assertEqual(byte_len["extensions"]["time_complexity"], {"value": None, "evidence_source": "unknown"})
        self.assertEqual(byte_len["extensions"]["length_unit"], {"value": "bytes", "evidence_source": "declared"})

        # Unicode compatibility lookup retains its declared scalar unit.
        char_count = self.query_json("std.text.char_count")["results"][0]["api_contract"]
        self.assert_valid_contract(char_count)
        self.assertEqual(char_count["allocation"], {"value": None, "evidence_source": "unknown"})
        self.assertEqual(char_count["suspension"], {"value": None, "evidence_source": "unknown"})
        self.assertEqual(char_count["extensions"]["length_unit"], {"value": "unicode_scalar", "evidence_source": "declared"})

        graphemes = self.query_json("std.unicode.text.graphemes")["results"][0]["api_contract"]
        self.assert_valid_contract(graphemes)
        self.assertEqual(graphemes["allocation"], {"value": None, "evidence_source": "unknown"})
        self.assertEqual(graphemes["failure_ownership"], {"value": "infallible", "evidence_source": "static_fact"})
        self.assertEqual(graphemes["extensions"]["length_unit"], {"value": "grapheme_cluster", "evidence_source": "declared"})

        # Method receiver extraction (`HashMap.entry_at` borrows self; `HashMap.new` is static).
        entry_at = self.query_json("std.collections.HashMap.entry_at")["results"][0]["api_contract"]
        self.assert_valid_contract(entry_at)
        self.assertEqual(entry_at["receiver"], {"value": "borrow", "evidence_source": "static_fact"})
        self.assertEqual(entry_at["return_origin"], {"value": "borrowed_view", "evidence_source": "declared"})
        self.assertEqual(entry_at["stage"], "collection")

        map_new = self.query_json("std.collections.HashMap.new")["results"][0]["api_contract"]
        self.assert_valid_contract(map_new)
        self.assertEqual(map_new["receiver"], {"value": "static", "evidence_source": "static_fact"})
        self.assertEqual(map_new["return_origin"], {"value": "owned_new", "evidence_source": "declared"})
        self.assertEqual(map_new["allocation"], {"value": None, "evidence_source": "unknown"})
        self.assertEqual(map_new["suspension"], {"value": None, "evidence_source": "unknown"})

        # Callback parameter `@no_suspend fn(T) -> U` on `std.iter.generic.map` must NOT
        # be misread as a function-level `@no_suspend` guarantee on `map` itself.
        iter_map = self.query_json("std.iter.generic.map")["results"][0]["api_contract"]
        self.assert_valid_contract(iter_map)
        self.assertEqual(iter_map["suspension"], {"value": None, "evidence_source": "unknown"})
        self.assertEqual(iter_map["stage"], "adapter")

        # Struct with `defer .drop()` cleanup surfaces static drop invalidation.
        small_vec = self.query_json("std.collections.SmallVec")["results"][0]["api_contract"]
        self.assert_valid_contract(small_vec)
        self.assertEqual(small_vec["invalidation_conditions"], {"value": ["drop"], "evidence_source": "static_fact"})

    def test_exact_legacy_alias_lookup_vs_ordinary_noise_suppression(self) -> None:
        policy = MANIFEST["alias_policy"]
        for entry in MANIFEST["entries"]:
            for alias, primary in entry.get("aliases", {}).items():
                short_alias = ".".join(alias.split(".")[-2:])
                for query_text in (alias, short_alias):
                    with self.subTest(query=query_text, alias=alias):
                        data = self.query_json(query_text)
                        self.assertEqual(len(data["results"]), 1, data)
                        contract = data["results"][0]["api_contract"]
                        self.assert_valid_contract(contract)
                        self.assertEqual(contract["role"], "compat_alias")
                        self.assertEqual(contract["primary"], primary)
                        migration = contract["migration"]
                        self.assertEqual(migration["alias"], alias)
                        self.assertEqual(migration["replacement"], primary)
                        self.assertEqual(migration["retain_through"], policy["retain_through"])
                        self.assertEqual(migration["removal"], policy["removal"])
                        self.assertTrue(migration["hidden_from_recommendations"])
                        self.assertEqual(migration["evidence_source"], "declared")
                        self.assertIn(primary, migration["guidance"])

        # Ordinary symbol/module queries omit compatibility aliases and migration blocks.
        for ordinary in (("HashMap",), ("HashMap.new",), ("HashSet.new",), ("Watch.new",),
                         ("--module", "std.collections"), ("--module", "std.text")):
            rows = self.query_json(*ordinary)["results"]
            self.assertTrue(rows, ordinary)
            for row in rows:
                self.assertFalse(row["symbol"].endswith(".create"), row["symbol"])
                self.assertNotEqual(row["symbol"], "std.text.char_count")
                if "api_contract" in row:
                    self.assertNotIn("migration", row["api_contract"])

        # Non-manifest `.create` and internal helpers remain absent.
        self.assertEqual(self.query_json("Vec.create")["results"], [])
        self.assertEqual(self.query_json("std.cmp.ordering")["results"], [])

        # `--layer=all` must preserve alias, re-export, and manifest fallback contract resolution.
        for sym in ("std.fmt.BoundedWriter.new", "std.cmp.PartialOrd",
                    "std.collections.HashMap.create", "std.text.char_count"):
            with self.subTest(layer_all_symbol=sym):
                base = self.query_json(sym)
                layered = self.query_json(sym, "--layer=all")
                self.assertEqual(len(layered["results"]), 1, layered)
                self.assertEqual(layered["results"][0]["api_contract"], base["results"][0]["api_contract"])

        # Legacy keys remain resolvable on exact lookup with migration metadata,
        # while excluded from intent recommendations.
        hk = self.query_json("std.collections.StableHashKey")["results"][0]["api_contract"]
        self.assert_valid_contract(hk)
        self.assertEqual(hk["role"], "legacy_key")
        self.assertTrue(hk["migration"]["hidden_from_recommendations"])
        self.assertIsNone(hk["migration"]["replacement"])
        self.assertEqual(hk["migration"]["retain_through"], policy["retain_through"])

    def test_reexports_stdlib_and_workspace(self) -> None:
        # 1. Manifest re-export path resolves to canonical declaration with explicit metadata.
        re_res = self.query_json("std.collections.inline_vec.SmallVec")
        self.assertEqual(len(re_res["results"]), 1, re_res)
        row = re_res["results"][0]
        self.assertEqual(row["symbol"], "std.collections.SmallVec")
        self.assertEqual(row["canonical_symbol"], "std.collections.SmallVec")
        self.assertEqual(row["reexport_of"], "std.collections.SmallVec")
        contract = row["api_contract"]
        self.assert_valid_contract(contract)
        self.assertEqual(contract["primary"], "std.collections.SmallVec")
        self.assertEqual(contract["reexport_of"], "std.collections.SmallVec")
        self.assertEqual(contract["queried_reexport"], "std.collections.inline_vec.SmallVec")

        # 2. Facade path `std.io.WriteBuf.new` resolves cleanly to indexed `WriteBuf.new`.
        wb_res = self.query_json("std.io.WriteBuf.new")
        self.assertEqual(len(wb_res["results"]), 1, wb_res)
        wb_contract = wb_res["results"][0]["api_contract"]
        self.assert_valid_contract(wb_contract)
        self.assertEqual(wb_contract["primary"], "std.io.WriteBuf.new")
        self.assertEqual(wb_contract["return_origin"], {"value": "borrowed_mut_input", "evidence_source": "declared"})

        # 3. Workspace mode preserves KOV-1599 workspace re-exports AND serves stdlib contracts.
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            (ws / "packages" / "core" / "src").mkdir(parents=True)
            (ws / "packages" / "api" / "src").mkdir(parents=True)
            (ws / "mod.kova").write_text(
                'Workspace {\n    members: ["packages/core", "packages/api"],\n}\n',
                encoding="utf-8",
            )
            (ws / "packages" / "core" / "mod.kova").write_text(
                'Mod {\n    name: "core",\n    version: "0.1.0",\n}\n',
                encoding="utf-8",
            )
            (ws / "packages" / "api" / "mod.kova").write_text(
                'Mod {\n    name: "api",\n    version: "0.1.0",\n}\n',
                encoding="utf-8",
            )
            (ws / "packages" / "core" / "src" / "lib.kova").write_text(
                "package core\n\n@unique\npub struct Token {\n    pub id: i64,\n}\n",
                encoding="utf-8",
            )
            (ws / "packages" / "api" / "src" / "lib.kova").write_text(
                "package api\n\nimport core.{Token}\n\npub type PublicToken = core.Token\n",
                encoding="utf-8",
            )

            ws_re = self.query_json("api.PublicToken", "--workspace", cwd=ws)
            self.assertEqual(ws_re["results"][0]["canonical_symbol"], "core.Token")
            self.assertEqual(ws_re["results"][0]["reexport_of"], "core.Token")

            ws_alias = self.query_json("std.collections.HashMap.create", "--workspace", cwd=ws)
            self.assertEqual(
                ws_alias["results"][0]["api_contract"]["migration"]["replacement"],
                "std.collections.HashMap.new",
            )
            ws_alias_all = self.query_json("std.collections.HashMap.create", "--workspace", "--layer=all", cwd=ws)
            self.assertEqual(
                ws_alias_all["results"][0]["api_contract"],
                ws_alias["results"][0]["api_contract"],
            )
            ws_std_re = self.query_json("std.collections.inline_vec.SmallVec", "--workspace", cwd=ws)
            self.assertEqual(ws_std_re["results"][0]["reexport_of"], "std.collections.SmallVec")

    def test_stale_and_expired_offline_index_rejected(self) -> None:
        orig_symbols = find_index_file("std_query.index").read_bytes()
        orig_recipes = find_index_file("std_query_recipes.index").read_bytes()
        version = json.loads(orig_symbols)["version"]

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            binary = root / "bin" / BIN.name
            binary.parent.mkdir(parents=True)
            shutil.copy2(BIN, binary)
            for dep in BIN.resolve().parent.glob("*"):
                if dep.suffix in (".dll", ".dylib", ".so") and dep.is_file():
                    shutil.copy2(dep, binary.parent / dep.name)
            idx_dir = root / "index"
            idx_dir.mkdir(parents=True)
            sym_path = idx_dir / "std_query.index"
            rec_path = idx_dir / "std_query_recipes.index"

            missing = str(root / "missing")
            isolated_env = dict(
                os.environ,
                KOVA_STD_DIR=missing,
                KEEL_STD_DIR=missing,
                KEEL_INSTALLED_ROOT=missing,
            )

            # 1. Stale/mismatched std_query.index must reject symbol, alias, manifest-only, and intent queries.
            sym_path.write_bytes(build_stale_index_bytes(version))
            rec_path.write_bytes(orig_recipes)
            for args in (
                ("HashMap.new",),
                ("std.collections.HashMap.create",),
                ("std.fmt.BoundedWriter.create",),
                ("--intent", "allocate map"),
            ):
                with self.subTest(stale_symbols_args=args):
                    res = self.run_query(*args, "--json", status=1, binary=binary, cwd=root, env=isolated_env)
                    err_obj = json.loads(res.stdout)
                    self.assertIs(err_obj["ok"], False)
                    self.assertIn("incompatible", err_obj["error"])

            # 2. Valid std_query.index + stale/corrupt recipes index must still reject --intent queries.
            sym_path.write_bytes(orig_symbols)
            rec_path.write_bytes(orig_recipes[:-1])
            rec_res = self.run_query("--intent", "allocate map", "--json", status=1, binary=binary, cwd=root, env=isolated_env)
            rec_err = json.loads(rec_res.stdout)
            self.assertIs(rec_err["ok"], False)

            # 3. Restoring valid offline index pair succeeds offline with zero std tree.
            rec_path.write_bytes(orig_recipes)
            ok_res = self.query_json("--intent", "allocate map", binary=binary, cwd=root, env=isolated_env)
            self.assertEqual(ok_res["results"][0]["api_contract"]["primary"], "std.collections.HashMap.new")


if __name__ == "__main__":
    unittest.main()
