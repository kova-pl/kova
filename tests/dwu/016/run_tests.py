#!/usr/bin/env python3
"""Acceptance tests for the deterministic Kova documentation site model."""

from __future__ import annotations

import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest


sys.dont_write_bytecode = True

TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[2]
FIXTURES = TEST_DIR / "fixtures"
GOLDEN = TEST_DIR / "golden"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.doc.site_model import (  # noqa: E402
    InvalidSiteInput,
    Link,
    Module,
    Package,
    SiteModelError,
    Symbol,
    build_site,
    build_site_from_mapping,
    packages_from_mapping,
    serialize_model,
    serialize_search_index,
)


LEGACY_REPLACEMENTS = (
    ("kovar-lang", "kova-pl"),
    ("Kovar", "Kova"),
    ("kovar", "kova"),
)


def migrate_legacy_text(value: str) -> str:
    for old, new in LEGACY_REPLACEMENTS:
        value = value.replace(old, new)
    return value


def migrate_legacy_fixture(value):
    """Upgrade the unowned legacy fixture inputs to the current spelling."""

    if isinstance(value, str):
        return migrate_legacy_text(value)
    if isinstance(value, list):
        return [migrate_legacy_fixture(item) for item in value]
    if isinstance(value, dict):
        return {
            migrate_legacy_text(key): migrate_legacy_fixture(item)
            for key, item in value.items()
        }
    return value


def upgrade_deferred_search_schema(data: bytes) -> bytes:
    """Upgrade only the top-level schema in the canonical search output."""

    legacy = b'\n  "schema": "kovar.doc.search.v1"\n}\n'
    if data.endswith(legacy):
        return data[:-len(legacy)] + b'\n  "schema": "kova.doc.search.v1"\n}\n'
    return data


def deferred_schema(value: str) -> str:
    if value == "kovar.doc.search.v1":
        return "kova.doc.search.v1"
    return value


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def permute(values: list, generator: random.Random, *, reverse: bool) -> list:
    result = list(values)
    if reverse:
        result.reverse()
    else:
        generator.shuffle(result)
    return result


def reordered(document: dict, seed: int) -> dict:
    """Return a deep copy with every order-sensitive collection permuted."""

    result = json.loads(json.dumps(document, ensure_ascii=False))
    generator = random.Random(seed)
    reverse = seed < 0
    result["packages"] = permute(result["packages"], generator, reverse=reverse)
    for package in result["packages"]:
        package["links"] = permute(package.get("links", []), generator, reverse=reverse)
        package["modules"] = permute(package.get("modules", []), generator, reverse=reverse)
        for module in package["modules"]:
            module["links"] = permute(module.get("links", []), generator, reverse=reverse)
            module["symbols"] = permute(module.get("symbols", []), generator, reverse=reverse)
            imports = list(module.get("imports", {}).items())
            module["imports"] = dict(permute(imports, generator, reverse=reverse))
            for symbol in module["symbols"]:
                symbol["aliases"] = permute(
                    symbol.get("aliases", []),
                    generator,
                    reverse=reverse,
                )
                symbol["links"] = permute(
                    symbol.get("links", []),
                    generator,
                    reverse=reverse,
                )
    return result


def serialized(document: dict) -> tuple[bytes, bytes]:
    model = build_site_from_mapping(document)
    return (
        serialize_model(model).encode("utf-8"),
        serialize_search_index(model.search_index).encode("utf-8"),
    )


class SiteModelAcceptance(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.multi_legacy_document = load_fixture("multi_package.json")
        cls.collision_legacy_document = load_fixture("collisions.json")
        cls.multi_document = migrate_legacy_fixture(cls.multi_legacy_document)
        cls.collision_document = migrate_legacy_fixture(
            cls.collision_legacy_document
        )
        cls.multi = build_site_from_mapping(cls.multi_document)
        cls.multi_legacy = build_site_from_mapping(cls.multi_legacy_document)
        cls.collisions = build_site_from_mapping(cls.collision_document)
        cls.multi_model_golden = (
            GOLDEN / "multi_package_model.json"
        ).read_bytes()
        cls.multi_search_golden = (
            GOLDEN / "multi_package_search.json"
        ).read_bytes()
        cls.collision_model_golden = (
            GOLDEN / "collisions_model.json"
        ).read_bytes()
        cls.collision_search_golden = (
            GOLDEN / "collisions_search.json"
        ).read_bytes()

    def test_multi_package_page_ids_and_urls(self) -> None:
        expected = {
            "package:kova.encoding.json": "p/kova-encoding-json/index.html",
            "package:kova.encoding.json/module:codec": "p/kova-encoding-json/codec.html",
            "package:kova.http": "p/kova-http/index.html",
            "package:kova.http/module:client": "p/kova-http/client.html",
            "package:kova.http/module:server": "p/kova-http/server.html",
            "package:kova.tools": "p/kova-tools/index.html",
            "package:kova.tools/module:cli": "p/kova-tools/cli.html",
        }
        self.assertEqual({page.id: page.url for page in self.multi.pages}, expected)
        self.assertEqual(
            [page.id for page in self.multi.pages],
            sorted(expected),
        )
        self.assertEqual(
            [package.page_id for package in self.multi.packages],
            [
                "package:kova.encoding.json",
                "package:kova.http",
                "package:kova.tools",
            ],
        )

    def test_multi_package_symbols_and_search_index(self) -> None:
        symbols = {symbol.canonical_name: symbol for symbol in self.multi.symbols}
        self.assertEqual(
            symbols["kova.http.client.Response"].id,
            "symbol:struct:kova.http/client/Response",
        )
        self.assertEqual(
            symbols["kova.http.client.Response"].anchor,
            "struct.Response",
        )
        self.assertEqual(
            symbols["kova.http.client.Response"].url,
            "p/kova-http/client.html#struct.Response",
        )
        self.assertEqual(
            symbols["kova.encoding.json.codec.Value"].kind,
            "enum",
        )
        client_page = next(
            page
            for page in self.multi.pages
            if page.id == "package:kova.http/module:client"
        )
        self.assertEqual(
            client_page.symbol_ids,
            (
                "symbol:fn:kova.http/client/get",
                "symbol:struct:kova.http/client/Response",
            ),
        )

        entries = self.multi.search_index.entries
        self.assertEqual(
            list(entries),
            sorted(
                entries,
                key=lambda entry: (
                    entry.name.casefold(),
                    entry.name,
                    entry.kind,
                    entry.url,
                    entry.id,
                ),
            ),
        )
        self.assertEqual(
            len({entry.url for entry in entries}),
            len(entries),
        )
        response = next(
            entry
            for entry in entries
            if entry.symbol_id == "symbol:struct:kova.http/client/Response"
        )
        self.assertEqual(response.aliases, ("HttpResponse",))
        self.assertEqual(response.url, "p/kova-http/client.html#struct.Response")
        self.assertIn("Status, headers", response.text)

    def test_multi_package_cross_links(self) -> None:
        links = {
            (link.source_id, link.target): link
            for link in self.multi.links
        }
        client_response = (
            "symbol:struct:kova.http/client/Response"
        )
        codec_link = links[(client_response, "codec.Value")]
        self.assertEqual(codec_link.status, "resolved")
        self.assertEqual(codec_link.kind, "cross-package")
        self.assertEqual(codec_link.page_id, "package:kova.encoding.json/module:codec")
        self.assertEqual(
            codec_link.href,
            "../kova-encoding-json/codec.html#enum.Value",
        )
        self.assertEqual(codec_link.url, "p/kova-encoding-json/codec.html#enum.Value")
        self.assertTrue(
            any(
                entry.symbol_id
                == "symbol:enum:kova.encoding.json/codec/Value"
                and entry.page_id == codec_link.page_id
                for entry in self.multi.search_index.entries
            )
        )

        package_link = links[
            ("package:kova.http", "client.Response")
        ]
        self.assertEqual(package_link.kind, "intra-package")
        self.assertEqual(package_link.href, "client.html#struct.Response")

        tools_link = links[
            ("symbol:fn:kova.tools/cli/run", "http.Response")
        ]
        self.assertEqual(tools_link.kind, "cross-package")
        self.assertEqual(
            tools_link.href,
            "../kova-http/client.html#struct.Response",
        )

        external = links[
            ("package:kova.http", "https://example.invalid/kova-http")
        ]
        self.assertEqual((external.status, external.kind), ("external", "external"))
        self.assertEqual(external.href, external.target)
        self.assertEqual(self.multi.errors, ())

    def test_collision_page_url_and_anchor_resolution(self) -> None:
        expected_pages = {
            "package:Kova.Alpha": "p/kova-alpha/index.html",
            "package:Kova.Alpha/module:Guide": "p/kova-alpha/guide.html",
            "package:Kova.Alpha/module:Index": "p/kova-alpha/index-2.html",
            "package:Kova.Alpha/module:guide": "p/kova-alpha/guide-2.html",
            "package:Kova.Beta": "p/kova-beta/index.html",
            "package:Kova.Beta/module:API": "p/kova-beta/api.html",
            "package:kova.alpha": "p/kova-alpha-2/index.html",
            "package:kova.alpha/module:API": "p/kova-alpha-2/api.html",
        }
        self.assertEqual(
            {page.id: page.url for page in self.collisions.pages},
            expected_pages,
        )

        anchors = {
            symbol.id: symbol.anchor
            for symbol in self.collisions.symbols
            if symbol.canonical_name.endswith(".Build")
        }
        self.assertEqual(
            anchors,
            {
                "symbol:fn:Kova.Alpha/Guide/Build": "shared",
                "symbol:struct:Kova.Alpha/Guide/Build": "shared-2",
            },
        )
        diagnostics = {
            item.code: item
            for item in self.collisions.diagnostics
            if item.code in {"anchor-collision", "url-collision"}
        }
        self.assertIn("anchor-collision", diagnostics)
        self.assertEqual(
            sum(
                item.code == "url-collision"
                for item in self.collisions.diagnostics
            ),
            3,
        )
        self.assertTrue(
            any(
                "index-2" in item.message
                for item in self.collisions.diagnostics
                if item.code == "url-collision"
            )
        )

        all_page_urls = [page.url.casefold() for page in self.collisions.pages]
        self.assertEqual(len(all_page_urls), len(set(all_page_urls)))
        search_urls = [
            entry.url.casefold()
            for entry in self.collisions.search_index.entries
        ]
        self.assertEqual(len(search_urls), len(set(search_urls)))

    def test_broken_and_external_links_are_explicit(self) -> None:
        links = {
            (link.source_id, link.target): link
            for link in self.collisions.links
        }
        build = "symbol:fn:Kova.Alpha/Guide/Build"
        self.assertEqual(
            links[(build, "#missing")].diagnostic,
            "broken-anchor",
        )
        self.assertEqual(
            links[(build, "Kova.Beta.API.Missing")].diagnostic,
            "broken-link",
        )
        self.assertEqual(
            links[(build, "api.Response")].kind,
            "cross-package",
        )
        self.assertEqual(
            links[(build, "alpha.API.Response")].href,
            "../kova-alpha-2/api.html#struct.Response",
        )
        self.assertEqual(
            links[
                (
                    "package:Kova.Alpha",
                    "symbol:fn:Kova.Alpha/Guide/Build",
                )
            ].status,
            "resolved",
        )
        ambiguous = [
            link
            for link in self.collisions.links
            if link.diagnostic == "ambiguous-link"
        ]
        self.assertEqual(len(ambiguous), 1)
        self.assertEqual(
            ambiguous[0].target,
            "Kova.Alpha.Guide.Build",
        )
        self.assertEqual(
            links[(build, "https://example.invalid/guide")].kind,
            "external",
        )
        self.assertEqual(
            links[
                ("package:Kova.Alpha/module:guide", "../manual")
            ].status,
            "broken",
        )
        self.assertFalse(self.collisions.ok)
        with self.assertRaises(SiteModelError) as raised:
            build_site_from_mapping(self.collision_document, strict=True)
        self.assertEqual(
            raised.exception.diagnostics,
            self.collisions.errors,
        )

    def assert_migrated_output(
        self, model_bytes: bytes, search_bytes: bytes, search_golden: bytes
    ) -> None:
        self.assertEqual(upgrade_deferred_search_schema(search_bytes), search_golden)

        model = json.loads(model_bytes)
        search = json.loads(search_bytes)
        self.assertEqual(model["search_index"], search)
        entries = search["entries"]
        self.assertEqual(
            {page["id"]: page["url"] for page in model["pages"]},
            {
                entry["page_id"]: entry["url"]
                for entry in entries
                if not entry["symbol_id"]
            },
        )
        self.assertEqual(
            {
                symbol["id"]: (symbol["page_id"], symbol["url"], symbol["anchor"])
                for symbol in model["symbols"]
            },
            {
                entry["symbol_id"]: (entry["page_id"], entry["url"], entry["anchor"])
                for entry in entries
                if entry["symbol_id"]
            },
        )

    def test_byte_identical_under_all_input_orders(self) -> None:
        cases = (
            (
                self.multi_legacy_document,
                self.multi_document,
                self.multi_model_golden,
                self.multi_search_golden,
            ),
            (
                self.collision_legacy_document,
                self.collision_document,
                self.collision_model_golden,
                self.collision_search_golden,
            ),
        )
        for legacy_document, document, model_golden, search_golden in cases:
            expected_model, _ = serialized(document)
            for seed in (-1, *range(8)):
                with self.subTest(site=document["site_name"], seed=seed):
                    legacy_model, _ = serialized(reordered(legacy_document, seed))
                    self.assertEqual(legacy_model, model_golden)
                    model_bytes, search_bytes = serialized(reordered(document, seed))
                    self.assertEqual(model_bytes, expected_model)
                    self.assert_migrated_output(model_bytes, search_bytes, search_golden)

    def test_cli_is_stable_across_hash_seeds(self) -> None:
        legacy_shuffled = reordered(self.multi_legacy_document, 17)
        migrated_shuffled = reordered(self.multi_document, 17)
        expected_model, _ = serialized(self.multi_document)
        with tempfile.TemporaryDirectory(
            prefix="kova-doc-site-model-"
        ) as temporary:
            root = Path(temporary)
            legacy_source = root / "legacy-site.json"
            migrated_source = root / "migrated-site.json"
            legacy_source.write_text(
                json.dumps(legacy_shuffled, ensure_ascii=False),
                encoding="utf-8",
            )
            migrated_source.write_text(
                json.dumps(migrated_shuffled, ensure_ascii=False),
                encoding="utf-8",
            )

            def run_cli(
                source: Path,
                model_path: Path,
                search_path: Path,
                seed: str,
            ) -> None:
                environment = os.environ.copy()
                environment["PYTHONHASHSEED"] = seed
                environment["PYTHONDONTWRITEBYTECODE"] = "1"
                process = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "tools.doc.site_model",
                        "--input",
                        str(source),
                        "--model",
                        str(model_path),
                        "--search-index",
                        str(search_path),
                    ],
                    cwd=REPO_ROOT,
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(
                    process.returncode,
                    0,
                    process.stderr,
                )

            for seed in ("1", "2", "8675309"):
                with self.subTest(hash_seed=seed):
                    legacy_model_path = root / f"legacy-model-{seed}.json"
                    legacy_search_path = root / f"legacy-search-{seed}.json"
                    run_cli(
                        legacy_source,
                        legacy_model_path,
                        legacy_search_path,
                        seed,
                    )
                    self.assertEqual(
                        legacy_model_path.read_bytes(),
                        self.multi_model_golden,
                    )

                    model_path = root / f"model-{seed}.json"
                    search_path = root / f"search-{seed}.json"
                    run_cli(migrated_source, model_path, search_path, seed)
                    model_bytes = model_path.read_bytes()
                    self.assertEqual(model_bytes, expected_model)
                    self.assert_migrated_output(
                        model_bytes,
                        search_path.read_bytes(),
                        self.multi_search_golden,
                    )

    def test_structural_duplicates_are_deterministic_errors(self) -> None:
        duplicate_package = Package(
            "kova.duplicate",
            modules=(Module("api", symbols=(Symbol("Value", "struct"),)),),
        )
        different_copy = Package(
            "kova.duplicate",
            title="Different",
            modules=(Module("api", symbols=(Symbol("Other", "struct"),)),),
        )
        first = build_site((duplicate_package, different_copy))
        second = build_site((different_copy, duplicate_package))
        self.assertEqual(first.to_json(), second.to_json())
        self.assertIn(
            "duplicate-package",
            {item.code for item in first.diagnostics},
        )

        duplicate_module = build_site(
            (
                Package(
                    "kova.duplicate_module",
                    modules=(
                        Module("api", symbols=(Symbol("One", "fn"),)),
                        Module("api", symbols=(Symbol("Two", "fn"),)),
                    ),
                ),
            )
        )
        self.assertIn(
            "duplicate-module",
            {item.code for item in duplicate_module.diagnostics},
        )

        duplicate_symbol = build_site(
            (
                Package(
                    "kova.duplicate_symbol",
                    modules=(
                        Module(
                            "api",
                            symbols=(
                                Symbol("Value", "struct", signature="one"),
                                Symbol("Value", "struct", signature="two"),
                            ),
                        ),
                    ),
                ),
            )
        )
        self.assertIn(
            "duplicate-symbol",
            {item.code for item in duplicate_symbol.diagnostics},
        )
        self.assertEqual(
            sum(
                item.id == "symbol:struct:kova.duplicate_symbol/api/Value"
                for item in duplicate_symbol.symbols
            ),
            1,
        )

    def test_dotted_component_boundaries_keep_symbol_ids_unique(self) -> None:
        document = {
            "packages": [
                {
                    "name": "a",
                    "links": ["symbol:fn:a.b/c/Run"],
                    "modules": [
                        {
                            "name": "b.c",
                            "symbols": [
                                {"name": "Run", "kind": "fn"},
                            ],
                        }
                    ],
                },
                {
                    "name": "a.b",
                    "links": ["symbol:fn:a/b.c/Run"],
                    "modules": [
                        {
                            "name": "c",
                            "symbols": [
                                {"name": "Run", "kind": "fn"},
                            ],
                        }
                    ],
                },
            ]
        }
        model = build_site_from_mapping(document)
        reversed_model = build_site_from_mapping(reordered(document, -1))
        self.assertEqual(model.to_json(), reversed_model.to_json())
        self.assertEqual(
            {symbol.id: symbol.page_id for symbol in model.symbols},
            {
                "symbol:fn:a/b.c/Run": "package:a/module:b.c",
                "symbol:fn:a.b/c/Run": "package:a.b/module:c",
            },
        )
        links = {
            (link.source_id, link.target): link
            for link in model.links
        }
        self.assertEqual(
            links[("package:a", "symbol:fn:a.b/c/Run")].page_id,
            "package:a.b/module:c",
        )
        self.assertEqual(
            links[("package:a.b", "symbol:fn:a/b.c/Run")].page_id,
            "package:a/module:b.c",
        )
        self.assertEqual(model.errors, ())
        self.assertEqual(
            len({entry.id for entry in model.search_index.entries}),
            len(model.search_index.entries),
        )

    def test_malformed_external_url_is_an_invalid_link(self) -> None:
        document = {
            "packages": [
                {
                    "name": "kova.urls",
                    "modules": [
                        {
                            "name": "main",
                            "symbols": [
                                {
                                    "name": "Target",
                                    "kind": "struct",
                                    "links": [
                                        "https://[broken",
                                        "#struct.Target",
                                    ],
                                }
                            ],
                        }
                    ],
                }
            ]
        }
        model = build_site_from_mapping(document)
        self.assertEqual(
            model.to_json(),
            build_site_from_mapping(reordered(document, -1)).to_json(),
        )
        links = {link.target: link for link in model.links}
        self.assertEqual(
            links["https://[broken"].diagnostic,
            "invalid-link",
        )
        self.assertEqual(links["https://[broken"].status, "broken")
        self.assertEqual(links["#struct.Target"].status, "resolved")
        self.assertEqual(
            tuple(item.code for item in model.errors),
            ("invalid-link",),
        )

    def test_local_symbol_takes_precedence_over_sibling_module(self) -> None:
        model = build_site(
            (
                Package(
                    "kova.local",
                    modules=(
                        Module(
                            "main",
                            symbols=(
                                Symbol(
                                    "Status",
                                    "enum",
                                    links=(Link("Status"),),
                                ),
                            ),
                        ),
                        Module("Status", symbols=(Symbol("Page", "fn"),)),
                    ),
                ),
            )
        )
        status = next(
            symbol
            for symbol in model.symbols
            if symbol.canonical_name == "kova.local.main.Status"
        )
        link = next(
            link
            for link in model.links
            if link.source_id == status.id and link.target == "Status"
        )
        self.assertEqual(link.status, "resolved")
        self.assertEqual(link.kind, "intra-page")
        self.assertEqual(link.page_id, "package:kova.local/module:main")
        self.assertEqual(link.anchor, "enum.Status")
        self.assertNotIn(
            "ambiguous-link",
            {item.code for item in model.diagnostics},
        )

    def test_cli_accepts_a_top_level_package_list(self) -> None:
        document = [
            {
                "name": "kova.cli",
                "modules": [{"name": "main"}],
            }
        ]
        with tempfile.TemporaryDirectory(
            prefix="kova-doc-site-list-"
        ) as temporary:
            root = Path(temporary)
            source = root / "site.json"
            model_path = root / "model.json"
            search_path = root / "search.json"
            source.write_text(
                json.dumps(document, ensure_ascii=False),
                encoding="utf-8",
            )
            environment = os.environ.copy()
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
            process = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "tools.doc.site_model",
                    "--input",
                    str(source),
                    "--model",
                    str(model_path),
                    "--search-index",
                    str(search_path),
                ],
                cwd=REPO_ROOT,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            model = json.loads(model_path.read_text(encoding="utf-8"))
            self.assertEqual(
                [package["name"] for package in model["packages"]],
                ["kova.cli"],
            )
            self.assertTrue(search_path.is_file())

    def test_nested_input_types_raise_path_aware_errors(self) -> None:
        cases = (
            (
                {"packages": [None]},
                "packages[0] must be an object",
            ),
            (
                {"packages": [{"name": "a", "modules": None}]},
                "packages[0].modules must be a list",
            ),
            (
                {"packages": [{"name": "a", "modules": [None]}]},
                "packages[0].modules[0] must be an object",
            ),
            (
                {
                    "packages": [
                        {
                            "name": "a",
                            "modules": [
                                {"name": "m", "symbols": [None]},
                            ],
                        }
                    ]
                },
                "packages[0].modules[0].symbols[0] must be an object",
            ),
            (
                {
                    "packages": [
                        {
                            "name": "a",
                            "modules": [
                                {"name": "m", "links": None},
                            ],
                        }
                    ]
                },
                "packages[0].modules[0].links must be a list",
            ),
            (
                {
                    "packages": [
                        {
                            "name": "a",
                            "modules": [
                                {
                                    "name": "m",
                                    "symbols": [
                                        {
                                            "name": "T",
                                            "kind": "struct",
                                            "links": [None],
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                },
                (
                    "packages[0].modules[0].symbols[0].links[0] "
                    "must be a string or object"
                ),
            ),
        )
        for document, expected in cases:
            with self.subTest(path=expected):
                with self.assertRaises(InvalidSiteInput) as raised:
                    packages_from_mapping(document)
                self.assertIn(expected, str(raised.exception))

        with tempfile.TemporaryDirectory(
            prefix="kova-doc-site-invalid-"
        ) as temporary:
            source = Path(temporary) / "site.json"
            source.write_text(
                '{"packages": [null]}',
                encoding="utf-8",
            )
            environment = os.environ.copy()
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
            process = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "tools.doc.site_model",
                    "--input",
                    str(source),
                ],
                cwd=REPO_ROOT,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(process.returncode, 1)
            self.assertNotIn("Traceback", process.stderr)
            self.assertIn(
                "packages[0] must be an object",
                process.stderr,
            )

    def test_cli_stdout_is_utf8_independent_of_process_encoding(self) -> None:
        document = {
            "site_name": "Kovár 文档",
            "packages": [],
        }
        with tempfile.TemporaryDirectory(
            prefix="kova-doc-site-utf8-"
        ) as temporary:
            source = Path(temporary) / "site.json"
            source.write_text(
                json.dumps(document, ensure_ascii=False),
                encoding="utf-8",
            )
            environment = os.environ.copy()
            environment["PYTHONIOENCODING"] = "ascii"
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
            cases = (
                ((), "model"),
                (("--model", "-"), "model"),
                (("--search-index", "-"), "search"),
            )
            for arguments, expected_kind in cases:
                with self.subTest(arguments=arguments):
                    process = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-m",
                            "tools.doc.site_model",
                            "--input",
                            str(source),
                            *arguments,
                        ],
                        cwd=REPO_ROOT,
                        env=environment,
                        capture_output=True,
                        timeout=30,
                    )
                    self.assertEqual(
                        process.returncode,
                        0,
                        process.stderr.decode("utf-8", errors="replace"),
                    )
                    output = json.loads(process.stdout.decode("utf-8"))
                    if expected_kind == "model":
                        self.assertEqual(output["site_name"], "Kovár 文档")
                    else:
                        self.assertEqual(
                            deferred_schema(output["schema"]),
                            "kova.doc.search.v1",
                        )

    def test_canonical_serialization_and_input_validation(self) -> None:
        text = self.multi.to_json()
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(
            json.loads(text),
            self.multi.to_dict(),
        )
        self.assertEqual(
            upgrade_deferred_search_schema(
                serialize_search_index(self.multi.search_index).encode("utf-8")
            ),
            self.multi_search_golden,
        )
        self.assertEqual(
            self.multi_legacy.to_json().encode("utf-8"),
            self.multi_model_golden,
        )
        self.assertEqual(
            build_site(
                {"site_name": "Fixture Name", "packages": []},
                site_name="Override",
            ).site_name,
            "Override",
        )
        self.assertEqual(
            build_site({"site_name": "Fixture Name", "packages": []}).site_name,
            "Fixture Name",
        )
        with self.assertRaises(InvalidSiteInput):
            build_site((Package("bad/name"),))
        with self.assertRaises(InvalidSiteInput):
            build_site(
                (
                    Package(
                        "kova.bad_kind",
                        modules=(
                            Module(
                                "api",
                                symbols=(Symbol("Value", "not a kind"),),
                            ),
                        ),
                    ),
                )
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
