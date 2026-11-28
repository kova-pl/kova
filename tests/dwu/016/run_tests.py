#!/usr/bin/env python3
"""Acceptance tests for the deterministic Kovar documentation site model."""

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
        cls.multi_document = load_fixture("multi_package.json")
        cls.collision_document = load_fixture("collisions.json")
        cls.multi = build_site_from_mapping(cls.multi_document)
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
            "package:kovar.encoding.json": "p/kovar-encoding-json/index.html",
            "package:kovar.encoding.json/module:codec": "p/kovar-encoding-json/codec.html",
            "package:kovar.http": "p/kovar-http/index.html",
            "package:kovar.http/module:client": "p/kovar-http/client.html",
            "package:kovar.http/module:server": "p/kovar-http/server.html",
            "package:kovar.tools": "p/kovar-tools/index.html",
            "package:kovar.tools/module:cli": "p/kovar-tools/cli.html",
        }
        self.assertEqual({page.id: page.url for page in self.multi.pages}, expected)
        self.assertEqual(
            [page.id for page in self.multi.pages],
            sorted(expected),
        )
        self.assertEqual(
            [package.page_id for package in self.multi.packages],
            [
                "package:kovar.encoding.json",
                "package:kovar.http",
                "package:kovar.tools",
            ],
        )

    def test_multi_package_symbols_and_search_index(self) -> None:
        symbols = {symbol.canonical_name: symbol for symbol in self.multi.symbols}
        self.assertEqual(
            symbols["kovar.http.client.Response"].id,
            "symbol:struct:kovar.http/client/Response",
        )
        self.assertEqual(
            symbols["kovar.http.client.Response"].anchor,
            "struct.Response",
        )
        self.assertEqual(
            symbols["kovar.http.client.Response"].url,
            "p/kovar-http/client.html#struct.Response",
        )
        self.assertEqual(
            symbols["kovar.encoding.json.codec.Value"].kind,
            "enum",
        )
        client_page = next(
            page
            for page in self.multi.pages
            if page.id == "package:kovar.http/module:client"
        )
        self.assertEqual(
            client_page.symbol_ids,
            (
                "symbol:fn:kovar.http/client/get",
                "symbol:struct:kovar.http/client/Response",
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
            if entry.symbol_id == "symbol:struct:kovar.http/client/Response"
        )
        self.assertEqual(response.aliases, ("HttpResponse",))
        self.assertEqual(response.url, "p/kovar-http/client.html#struct.Response")
        self.assertIn("Status, headers", response.text)

    def test_multi_package_cross_links(self) -> None:
        links = {
            (link.source_id, link.target): link
            for link in self.multi.links
        }
        client_response = (
            "symbol:struct:kovar.http/client/Response"
        )
        codec_link = links[(client_response, "codec.Value")]
        self.assertEqual(codec_link.status, "resolved")
        self.assertEqual(codec_link.kind, "cross-package")
        self.assertEqual(codec_link.page_id, "package:kovar.encoding.json/module:codec")
        self.assertEqual(
            codec_link.href,
            "../kovar-encoding-json/codec.html#enum.Value",
        )
        self.assertEqual(codec_link.url, "p/kovar-encoding-json/codec.html#enum.Value")
        self.assertTrue(
            any(
                entry.symbol_id
                == "symbol:enum:kovar.encoding.json/codec/Value"
                and entry.page_id == codec_link.page_id
                for entry in self.multi.search_index.entries
            )
        )

        package_link = links[
            ("package:kovar.http", "client.Response")
        ]
        self.assertEqual(package_link.kind, "intra-package")
        self.assertEqual(package_link.href, "client.html#struct.Response")

        tools_link = links[
            ("symbol:fn:kovar.tools/cli/run", "http.Response")
        ]
        self.assertEqual(tools_link.kind, "cross-package")
        self.assertEqual(
            tools_link.href,
            "../kovar-http/client.html#struct.Response",
        )

        external = links[
            ("package:kovar.http", "https://example.invalid/kovar-http")
        ]
        self.assertEqual((external.status, external.kind), ("external", "external"))
        self.assertEqual(external.href, external.target)
        self.assertEqual(self.multi.errors, ())

    def test_collision_page_url_and_anchor_resolution(self) -> None:
        expected_pages = {
            "package:Kovar.Alpha": "p/kovar-alpha/index.html",
            "package:Kovar.Alpha/module:Guide": "p/kovar-alpha/guide.html",
            "package:Kovar.Alpha/module:Index": "p/kovar-alpha/index-2.html",
            "package:Kovar.Alpha/module:guide": "p/kovar-alpha/guide-2.html",
            "package:Kovar.Beta": "p/kovar-beta/index.html",
            "package:Kovar.Beta/module:API": "p/kovar-beta/api.html",
            "package:kovar.alpha": "p/kovar-alpha-2/index.html",
            "package:kovar.alpha/module:API": "p/kovar-alpha-2/api.html",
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
                "symbol:fn:Kovar.Alpha/Guide/Build": "shared",
                "symbol:struct:Kovar.Alpha/Guide/Build": "shared-2",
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
        build = "symbol:fn:Kovar.Alpha/Guide/Build"
        self.assertEqual(
            links[(build, "#missing")].diagnostic,
            "broken-anchor",
        )
        self.assertEqual(
            links[(build, "Kovar.Beta.API.Missing")].diagnostic,
            "broken-link",
        )
        self.assertEqual(
            links[(build, "api.Response")].kind,
            "cross-package",
        )
        self.assertEqual(
            links[(build, "alpha.API.Response")].href,
            "../kovar-alpha-2/api.html#struct.Response",
        )
        self.assertEqual(
            links[
                (
                    "package:Kovar.Alpha",
                    "symbol:fn:Kovar.Alpha/Guide/Build",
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
            "Kovar.Alpha.Guide.Build",
        )
        self.assertEqual(
            links[(build, "https://example.invalid/guide")].kind,
            "external",
        )
        self.assertEqual(
            links[
                ("package:Kovar.Alpha/module:guide", "../manual")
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

    def test_byte_identical_under_all_input_orders(self) -> None:
        cases = (
            (
                self.multi_document,
                self.multi_model_golden,
                self.multi_search_golden,
            ),
            (
                self.collision_document,
                self.collision_model_golden,
                self.collision_search_golden,
            ),
        )
        for document, model_golden, search_golden in cases:
            for seed in (-1, *range(8)):
                with self.subTest(site=document["site_name"], seed=seed):
                    model_bytes, search_bytes = serialized(
                        reordered(document, seed)
                    )
                    self.assertEqual(model_bytes, model_golden)
                    self.assertEqual(search_bytes, search_golden)

    def test_cli_is_stable_across_hash_seeds(self) -> None:
        shuffled = reordered(self.multi_document, 17)
        with tempfile.TemporaryDirectory(
            prefix="kovar-doc-site-model-"
        ) as temporary:
            root = Path(temporary)
            source = root / "site.json"
            source.write_text(
                json.dumps(shuffled, ensure_ascii=False),
                encoding="utf-8",
            )
            for seed in ("1", "2", "8675309"):
                with self.subTest(hash_seed=seed):
                    model_path = root / f"model-{seed}.json"
                    search_path = root / f"search-{seed}.json"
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
                    self.assertEqual(
                        model_path.read_bytes(),
                        self.multi_model_golden,
                    )
                    self.assertEqual(
                        search_path.read_bytes(),
                        self.multi_search_golden,
                    )

    def test_structural_duplicates_are_deterministic_errors(self) -> None:
        duplicate_package = Package(
            "kovar.duplicate",
            modules=(Module("api", symbols=(Symbol("Value", "struct"),)),),
        )
        different_copy = Package(
            "kovar.duplicate",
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
                    "kovar.duplicate_module",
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
                    "kovar.duplicate_symbol",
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
                item.id == "symbol:struct:kovar.duplicate_symbol/api/Value"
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
                    "name": "kovar.urls",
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
                    "kovar.local",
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
            if symbol.canonical_name == "kovar.local.main.Status"
        )
        link = next(
            link
            for link in model.links
            if link.source_id == status.id and link.target == "Status"
        )
        self.assertEqual(link.status, "resolved")
        self.assertEqual(link.kind, "intra-page")
        self.assertEqual(link.page_id, "package:kovar.local/module:main")
        self.assertEqual(link.anchor, "enum.Status")
        self.assertNotIn(
            "ambiguous-link",
            {item.code for item in model.diagnostics},
        )

    def test_cli_accepts_a_top_level_package_list(self) -> None:
        document = [
            {
                "name": "kovar.cli",
                "modules": [{"name": "main"}],
            }
        ]
        with tempfile.TemporaryDirectory(
            prefix="kovar-doc-site-list-"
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
                ["kovar.cli"],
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
            prefix="kovar-doc-site-invalid-"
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
            prefix="kovar-doc-site-utf8-"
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
                            output["schema"],
                            "kovar.doc.search.v1",
                        )

    def test_canonical_serialization_and_input_validation(self) -> None:
        text = self.multi.to_json()
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(
            json.loads(text),
            self.multi.to_dict(),
        )
        self.assertEqual(
            serialize_search_index(self.multi.search_index),
            self.multi_search_golden.decode("utf-8"),
        )
        self.assertEqual(
            text.encode("utf-8"),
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
                        "kovar.bad_kind",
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
