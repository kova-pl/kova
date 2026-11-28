#!/usr/bin/env python3
"""Acceptance tests for the deterministic static documentation renderer."""

from __future__ import annotations

from dataclasses import replace
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import posixpath
import random
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import unquote, urlsplit


sys.dont_write_bytecode = True

TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[2]
FIXTURES = TEST_DIR / "fixtures"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.doc.site_model import (
    ResolvedLink,
    SiteModel,
    build_site_from_mapping,
)
from tools.doc.site_render import (
    SiteRenderError,
    escape_html,
    load_site_model,
    render_site,
    render_site_bytes,
    render_site_from_mapping,
    safe_href,
    write_site,
    write_site_files,
)


def load_fixture() -> dict:
    return json.loads(
        (FIXTURES / "two_packages.json").read_text(encoding="utf-8")
    )


def permute(values: list, generator: random.Random, *, reverse: bool) -> list:
    result = list(values)
    if reverse:
        result.reverse()
    else:
        generator.shuffle(result)
    return result


def reordered(document: dict, seed: int) -> dict:
    result = json.loads(json.dumps(document, ensure_ascii=False))
    generator = random.Random(seed)
    reverse = seed < 0
    result["packages"] = permute(result["packages"], generator, reverse=reverse)
    for package in result["packages"]:
        package["links"] = permute(
            package.get("links", []),
            generator,
            reverse=reverse,
        )
        package["modules"] = permute(
            package.get("modules", []),
            generator,
            reverse=reverse,
        )
        for module in package["modules"]:
            module["links"] = permute(
                module.get("links", []),
                generator,
                reverse=reverse,
            )
            module["symbols"] = permute(
                module.get("symbols", []),
                generator,
                reverse=reverse,
            )
            imports = list(module.get("imports", {}).items())
            module["imports"] = dict(
                permute(imports, generator, reverse=reverse)
            )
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


def site_bytes(model: SiteModel) -> dict[str, bytes]:
    return render_site_bytes(model)


def directory_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class LinkCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []
        self.id_values: list[str] = []
        self.ids: set[str] = set()

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        values = dict(attrs)
        if values.get("id"):
            self.id_values.append(values["id"])
            self.ids.add(values["id"])
        if values.get("href"):
            self.hrefs.append(values["href"])


class SiteRenderAcceptance(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.document = load_fixture()
        cls.model = build_site_from_mapping(cls.document)
        cls.files = render_site(cls.model)

    def test_expected_artifact_tree_and_package_indices(self) -> None:
        self.assertEqual(
            sorted(self.files),
            [
                "index.html",
                "p/acme-alpha/core.html",
                "p/acme-alpha/index.html",
                "p/acme-beta/api.html",
                "p/acme-beta/index.html",
                "search-index.js",
                "search-index.json",
                "search.js",
                "style.css",
            ],
        )
        for path, text in self.files.items():
            if path.endswith(".html"):
                self.assertTrue(text.startswith("<!doctype html>\n"), path)
                self.assertTrue(text.endswith("</html>\n"), path)
            self.assertNotIn("\r", text)

        root = self.files["index.html"]
        self.assertIn(
            "Acme &lt;Docs&gt; &amp; More – 文档",
            root,
        )
        self.assertIn("p/acme-alpha/index.html", root)
        self.assertIn("p/acme-beta/index.html", root)
        package = self.files["p/acme-alpha/index.html"]
        self.assertIn("Alpha &lt;Tools&gt;", package)
        self.assertIn('href="core.html"', package)
        self.assertIn("Package links", package)
        self.assertIn(
            "Module links",
            self.files["p/acme-alpha/core.html"],
        )

    def test_cross_package_links_use_relative_urls(self) -> None:
        alpha_core = self.files["p/acme-alpha/core.html"]
        beta_api = self.files["p/acme-beta/api.html"]
        alpha_package = self.files["p/acme-alpha/index.html"]
        beta_package = self.files["p/acme-beta/index.html"]

        self.assertIn(
            'href="../acme-beta/api.html#trait.Client"',
            alpha_core,
        )
        self.assertIn(
            'href="../acme-alpha/core.html#struct.Widget"',
            beta_api,
        )
        self.assertIn(
            'href="../acme-beta/api.html#trait.Client"',
            alpha_package,
        )
        self.assertIn(
            'href="../acme-alpha/core.html#struct.Widget"',
            beta_package,
        )
        self.assertIn('href="api.html"', beta_package)
        self.assertIn('href="../../index.html"', alpha_core)
        self.assertIn('href="../../style.css"', alpha_core)
        self.assertIn('src="../../search.js"', alpha_core)

    def test_module_pages_have_symbol_sections_and_anchors(self) -> None:
        core = self.files["p/acme-alpha/core.html"]
        api = self.files["p/acme-beta/api.html"]
        for marker in (
            'id="fn.make"',
            'id="struct.Widget"',
            '<span class="kind">fn</span>',
            '<span class="kind">struct</span>',
            "struct Widget&lt;T: Display&gt;",
            "Aliases: <code>Gadget</code>, <code>WidgetAlias</code>",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, core)
        self.assertIn('id="trait.Client"', api)
        self.assertIn("trait Client", api)
        self.assertIn('href="#trait.Client"', api)

    def test_all_local_links_resolve(self) -> None:
        parsed = {}
        for path, text in self.files.items():
            if path.endswith(".html"):
                collector = LinkCollector()
                collector.feed(text)
                collector.close()
                parsed[path] = collector

        for path, collector in parsed.items():
            for href in collector.hrefs:
                with self.subTest(page=path, href=href):
                    parts = urlsplit(href)
                    if parts.scheme or href.startswith("//"):
                        continue
                    fragment = unquote(parts.fragment)
                    if not parts.path:
                        self.assertIn(fragment, collector.ids)
                        continue
                    target = posixpath.normpath(
                        posixpath.join(
                            posixpath.dirname(path),
                            unquote(parts.path),
                        )
                    )
                    self.assertIn(target, self.files)
                    if fragment:
                        self.assertIn(target, parsed)
                        self.assertIn(fragment, parsed[target].ids)

    def test_search_index_and_client_assets(self) -> None:
        index = json.loads(self.files["search-index.json"])
        self.assertEqual(index["schema"], "kovar.doc.search.v1")
        entries = index["entries"]
        urls = {entry["url"] for entry in entries}
        for expected in (
            "p/acme-alpha/index.html",
            "p/acme-alpha/core.html",
            "p/acme-alpha/core.html#struct.Widget",
            "p/acme-beta/api.html#trait.Client",
        ):
            self.assertIn(expected, urls)
        widget = next(
            entry
            for entry in entries
            if entry["url"] == "p/acme-alpha/core.html#struct.Widget"
        )
        self.assertEqual(widget["kind"], "struct")
        self.assertEqual(widget["aliases"], ["Gadget", "WidgetAlias"])

        self.assertTrue(
            self.files["search-index.json"].endswith("\n")
        )
        self.assertTrue(
            self.files["search-index.js"].startswith(
                "window.KOVAR_SEARCH_INDEX = "
            )
        )
        self.assertNotIn("</script", self.files["search-index.js"])
        self.assertIn("KOVAR_SEARCH_INDEX", self.files["search.js"])
        self.assertIn('id="renderer:search"', self.files["index.html"])
        self.assertIn(
            'id="renderer:search-results"',
            self.files["index.html"],
        )

    def test_escaping_and_unsafe_links(self) -> None:
        core = self.files["p/acme-alpha/core.html"]
        package = self.files["p/acme-alpha/index.html"]
        self.assertIn(
            "&lt;script&gt;alert(&quot;widget&quot;)&lt;/script&gt;",
            core,
        )
        self.assertIn("A &lt;widget&gt; &amp; &#39;thing&#39;.", core)
        self.assertIn(
            "External &lt;link&gt; &amp; &quot;quoted&quot;",
            core,
        )
        self.assertIn(
            'href="https://example.invalid/?q=&lt;tag&gt;&amp;x=&#39;quote&#39;"',
            core,
        )
        self.assertIn(
            "Client &lt;beta&gt; &amp; co",
            package,
        )
        for path, text in self.files.items():
            if not path.endswith(".html"):
                continue
            with self.subTest(path=path):
                self.assertNotIn("<script>alert", text)
                self.assertNotIn('href="javascript:', text)
                self.assertNotIn('href="data:', text)
                self.assertNotIn('href="vbscript:', text)
                self.assertNotIn('href="https://[', text)

        self.assertEqual(
            escape_html("<script>&\"'"),
            "&lt;script&gt;&amp;&quot;&#39;",
        )
        self.assertEqual(safe_href("javascript:alert(1)"), "")
        self.assertEqual(safe_href("JaVaScRiPt:alert(1)"), "")
        self.assertEqual(safe_href("data:text/html,<script>"), "")
        self.assertEqual(safe_href("vbscript:msgbox(1)"), "")
        self.assertEqual(
            safe_href("https://example.invalid/docs"),
            "https://example.invalid/docs",
        )
        self.assertEqual(
            safe_href("mailto:docs@example.invalid"),
            "mailto:docs@example.invalid",
        )
        self.assertEqual(
            safe_href("../api.html#trait.Client"),
            "../api.html#trait.Client",
        )
        for malformed in (
            "https://example.invalid:bad/docs",
            "https://example.invalid:70000/docs",
            "//example.invalid:bad/docs",
            "https://:443/docs",
            "https://exa mple.invalid/docs",
        ):
            with self.subTest(malformed=malformed):
                self.assertEqual(safe_href(malformed), "")

        injected = replace(
            self.model,
            links=self.model.links
            + (
                ResolvedLink(
                    source_id="package:acme.alpha",
                    source_page_id="package:acme.alpha",
                    target="attack",
                    label="Attack",
                    status="external",
                    kind="external",
                    page_id="",
                    anchor="",
                    href="javascript:alert(1)",
                    url="javascript:alert(1)",
                ),
            ),
        )
        injected_html = render_site(injected)["p/acme-alpha/index.html"]
        self.assertNotIn('href="javascript:', injected_html)
        self.assertIn("Attack", injected_html)

        invalid_authority = replace(
            self.model,
            links=self.model.links
            + (
                ResolvedLink(
                    source_id="package:acme.alpha",
                    source_page_id="package:acme.alpha",
                    target="attack",
                    label="Bad port",
                    status="external",
                    kind="external",
                    page_id="",
                    anchor="",
                    href="https://example.invalid:bad/docs",
                    url="https://example.invalid:bad/docs",
                ),
            ),
        )
        invalid_html = render_site(invalid_authority)[
            "p/acme-alpha/index.html"
        ]
        self.assertNotIn(
            'href="https://example.invalid:bad/',
            invalid_html,
        )
        self.assertIn("Bad port", invalid_html)

    def test_search_results_derive_safe_site_urls(self) -> None:
        widget_entry = next(
            entry
            for entry in self.model.search_index.entries
            if entry.url == "p/acme-alpha/core.html#struct.Widget"
        )
        unsafe_url = "javascript:alert(document.domain)"

        serialized = self.model.to_dict()
        for entry in serialized["search_index"]["entries"]:
            if entry["id"] == widget_entry.id:
                entry["url"] = unsafe_url
                entry["anchor"] = "javascript"
                break
        rendered = render_site(serialized)
        for artifact in (
            "index.html",
            "search-index.json",
            "search-index.js",
        ):
            with self.subTest(artifact=artifact):
                self.assertNotIn(unsafe_url, rendered[artifact])
        loaded = load_site_model(serialized)
        loaded_entry = next(
            entry
            for entry in loaded.search_index.entries
            if entry.id == widget_entry.id
        )
        self.assertEqual(
            loaded_entry.url,
            "p/acme-alpha/core.html#struct.Widget",
        )
        self.assertEqual(loaded_entry.anchor, "struct.Widget")

        unsafe_entry = replace(
            widget_entry,
            anchor="javascript",
            url=unsafe_url,
        )
        unsafe_model = replace(
            self.model,
            search_index=replace(
                self.model.search_index,
                entries=tuple(
                    unsafe_entry if entry.id == widget_entry.id else entry
                    for entry in self.model.search_index.entries
                ),
            ),
        )
        direct = render_site(unsafe_model)
        self.assertNotIn(unsafe_url, direct["search-index.json"])
        self.assertNotIn(unsafe_url, direct["search-index.js"])

        search_js = rendered["search.js"]
        self.assertIn("const safeSearchUrl", search_js)
        self.assertIn("link.href = siteRoot + url", search_js)
        self.assertNotIn("link.href = siteRoot + entry.url", search_js)

    def test_renderer_ids_do_not_collide_with_symbol_anchors(self) -> None:
        document = json.loads(json.dumps(self.document))
        symbols = document["packages"][0]["modules"][0]["symbols"]
        symbols[0]["anchor"] = "symbols-title"
        symbols[1]["anchor"] = "main"
        model = build_site_from_mapping(document)
        files = render_site(model)
        core = files["p/acme-alpha/core.html"]

        self.assertIn(
            '<article class="symbol struct" id="symbols-title">',
            core,
        )
        self.assertIn('<article class="symbol fn" id="main">', core)
        self.assertIn('id="renderer:symbols-title"', core)
        self.assertIn('href="#symbols-title"', core)
        self.assertIn('href="#main"', core)
        for path, text in files.items():
            if not path.endswith(".html"):
                continue
            collector = LinkCollector()
            collector.feed(text)
            collector.close()
            with self.subTest(path=path):
                self.assertEqual(
                    len(collector.id_values),
                    len(collector.ids),
                )

    def test_write_site_renders_an_empty_source_document(self) -> None:
        expected = {
            path: text.encode("utf-8")
            for path, text in render_site({}).items()
        }
        with tempfile.TemporaryDirectory(
            prefix="kovar-site-render-empty-"
        ) as temporary:
            root = Path(temporary)
            output = root / "empty"
            written = write_site({}, output)
            self.assertEqual(directory_bytes(output), expected)
            self.assertEqual(
                tuple(path.relative_to(output) for path in written),
                tuple(Path(path) for path in sorted(expected)),
            )
            self.assertIn(
                "No packages were provided.",
                (output / "index.html").read_text(encoding="utf-8"),
            )

            artifacts = root / "artifacts"
            self.assertEqual(write_site_files({}, artifacts), ())
            self.assertFalse(artifacts.exists())
            with self.assertRaises(SiteRenderError):
                write_site(
                    {"index.html": "pre-rendered"},
                    root / "invalid",
                )

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks are unavailable")
    def test_write_site_refuses_symlinked_artifacts(self) -> None:
        with tempfile.TemporaryDirectory(
            prefix="kovar-site-render-symlink-"
        ) as temporary:
            root = Path(temporary)
            output = root / "site"
            output.mkdir()
            outside = root / "outside.html"
            outside.write_text("do not touch\n", encoding="utf-8")
            (output / "index.html").symlink_to(outside)

            with self.assertRaises(SiteRenderError):
                write_site({}, output)
            self.assertEqual(
                outside.read_text(encoding="utf-8"),
                "do not touch\n",
            )
            self.assertTrue((output / "index.html").is_symlink())

            parent_output = root / "site-parent"
            parent_output.mkdir()
            outside_directory = root / "outside"
            outside_directory.mkdir()
            (parent_output / "p").symlink_to(
                outside_directory,
                target_is_directory=True,
            )
            with self.assertRaises(SiteRenderError):
                write_site(self.model, parent_output)
            self.assertEqual(list(outside_directory.iterdir()), [])

    def test_byte_identical_under_shuffled_input(self) -> None:
        expected = site_bytes(self.model)
        for seed in (-1, *range(8)):
            with self.subTest(seed=seed):
                shuffled = build_site_from_mapping(
                    reordered(self.document, seed)
                )
                self.assertEqual(site_bytes(shuffled), expected)

        with tempfile.TemporaryDirectory(
            prefix="kovar-site-render-order-"
        ) as temporary:
            root = Path(temporary)
            first = root / "first"
            second = root / "second"
            write_site(self.model, first)
            write_site(
                build_site_from_mapping(reordered(self.document, 2)),
                second,
            )
            self.assertEqual(
                directory_bytes(first),
                directory_bytes(second),
            )

    def test_serialized_model_renders_identically(self) -> None:
        document = json.loads(self.model.to_json())
        self.assertEqual(render_site(document), self.files)
        self.assertEqual(render_site_from_mapping(document), self.files)
        self.assertEqual(
            render_site_bytes(document),
            site_bytes(self.model),
        )

    def test_cli_is_utf8_and_stable_under_ascii_encoding(self) -> None:
        document = reordered(self.document, 17)
        with tempfile.TemporaryDirectory(
            prefix="kovar-site-render-cli-"
        ) as temporary:
            root = Path(temporary)
            source = root / "site.json"
            source.write_text(
                json.dumps(document, ensure_ascii=False),
                encoding="utf-8",
            )
            outputs = []
            for seed in ("1", "2", "8675309"):
                output = root / f"site-{seed}"
                environment = os.environ.copy()
                environment["PYTHONIOENCODING"] = "ascii"
                environment["PYTHONHASHSEED"] = seed
                environment["PYTHONDONTWRITEBYTECODE"] = "1"
                process = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "tools.doc.site_render",
                        "--input",
                        str(source),
                        "--output",
                        str(output),
                        "--site-name",
                        "Kovár 文档",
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
                rendered = directory_bytes(output)
                self.assertIn(
                    "Kovár 文档",
                    rendered["index.html"].decode("utf-8"),
                )
                outputs.append(rendered)
            self.assertEqual(outputs[0], outputs[1])
            self.assertEqual(outputs[0], outputs[2])

            environment = os.environ.copy()
            environment["PYTHONIOENCODING"] = "ascii"
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
            process = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "tools.doc.site_render",
                    "--input",
                    str(source),
                    "--site-name",
                    "Kovár 文档",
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
            self.assertIn(
                "Kovár 文档",
                process.stdout.decode("utf-8"),
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
