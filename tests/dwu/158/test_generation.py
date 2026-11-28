"""Deterministic binding generation and artifact tests."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import support

from wit_bindgen.generator import (
    WORLD_ARTIFACTS,
    compare_generation,
    generate_registry,
    generate_world_files,
    write_generation,
)
from wit_bindgen.lowering import WorldPlan
from wit_bindgen.model import InterfaceId
from wit_bindgen.registry import Registry


class GoldenGenerationTests(support.ToolTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = support.fresh_registry()
        cls.files = generate_registry(cls.registry, wit_root=support.WIT_ROOT)
        cls.golden = support.tree_bytes(support.GOLDEN_ROOT)

    def test_generated_tree_matches_checked_in_golden(self) -> None:
        self.assertEqual(self.files, self.golden)
        self.assertEqual(compare_generation(support.GOLDEN_ROOT, self.files), [])

    def test_every_world_has_all_import_export_artifacts(self) -> None:
        generation = json.loads(self.files["generation.json"])
        self.assertEqual(
            {item["id"] for item in generation["worlds"]},
            support.EXPECTED_WORLDS,
        )
        for world in generation["worlds"]:
            slug = world["slug"]
            paths = {
                path.split("/", 1)[1]
                for path in self.files
                if path.startswith(slug + "/")
            }
            self.assertEqual(paths, support.ARTIFACT_NAMES)
            for artifact in support.ARTIFACT_NAMES:
                self.assertTrue(self.files[f"{slug}/{artifact}"], artifact)
            imports = self.files[f"{slug}/imports.keel"].decode("utf-8")
            exports = self.files[f"{slug}/exports.keel"].decode("utf-8")
            package_slug = re.sub(r"[^0-9A-Za-z]+", "_", slug).strip("_").lower()
            self.assertIn(f"package wit.{package_slug}_import", imports)
            self.assertIn(f"package wit.{package_slug}_export", exports)

    def test_sha256sums_are_exact_and_sorted(self) -> None:
        generation = json.loads(self.files["generation.json"])
        for world in generation["worlds"]:
            slug = world["slug"]
            lines = self.files[f"{slug}/SHA256SUMS"].decode("utf-8").splitlines()
            names = [line.split("  ", 1)[1] for line in lines]
            self.assertEqual(names, sorted(WORLD_ARTIFACTS))
            for line in lines:
                digest, name = line.split("  ", 1)
                self.assertEqual(
                    support.sha256_bytes(self.files[f"{slug}/{name}"]),
                    digest,
                )
            descriptors = {
                item["path"]: item["sha256"]
                for item in world["artifacts"]
            }
            self.assertEqual(set(descriptors), support.ARTIFACT_NAMES)
            for name, digest in descriptors.items():
                self.assertEqual(
                    support.sha256_bytes(self.files[f"{slug}/{name}"]),
                    digest,
                )

    def test_generation_is_repeatable_in_process(self) -> None:
        second = generate_registry(self.registry, wit_root=support.WIT_ROOT)
        self.assertEqual(second, self.files)

    def test_registry_file_order_does_not_change_generation(self) -> None:
        reversed_registry = Registry(
            list(reversed(self.registry.files)),
            source_files=tuple(reversed(self.registry.source_files)),
        )
        self.assertEqual(
            generate_registry(reversed_registry, wit_root=support.WIT_ROOT),
            self.files,
        )

    def test_subset_generation_is_self_contained(self) -> None:
        files = generate_registry(
            self.registry,
            wit_root=support.WIT_ROOT,
            world_selectors=("command",),
        )
        generation = json.loads(files["generation.json"])
        self.assertEqual(
            [item["id"] for item in generation["worlds"]],
            ["wasi:cli@0.2.0/command"],
        )
        self.assertNotIn("wasi-http-proxy-0.2.0/bindings.h", files)

    def test_interface_free_world_with_builtin_functions_generates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-world-only-") as temporary:
            root = Path(temporary)
            (root / "world.wit").write_text(
                """
package fixture:world-only@1.0.0;
world only {
    import tick: func();
    export ping: func(value: u32) -> u32;
}
""",
                encoding="utf-8",
            )
            registry = support.load_registry(root)
            files = generate_registry(registry, wit_root=root)
            self.assertIn("fixture-world-only-only-1.0.0/bindings.h", files)
            header = files["fixture-world-only-only-1.0.0/bindings.h"].decode()
            self.assertIn("keel_wit_export_only_ping", header)
            self.assertIn("keel_wit_import_only_tick", header)

    def test_generation_uses_only_relative_provenance(self) -> None:
        generation = json.loads(self.files["generation.json"])
        for item in generation["pinned_wit"]["files"]:
            self.assertFalse(Path(item["path"]).is_absolute())
            self.assertNotIn("\\", item["path"])
        text = json.dumps(generation)
        self.assertNotIn(str(support.REPO_ROOT), text)
        self.assertNotIn(str(support.WIT_ROOT), text)

    def test_write_generation_rolls_back_on_stale_unlink_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-rollback-") as temporary:
            root = Path(temporary)
            wit = root / "wit"
            wit.mkdir()
            source = wit / "worlds.wit"
            source.write_text(
                "package fixture:rollback@1.0.0;\n"
                "world active { export before: func(); }\n"
                "world stale { export old: func(); }\n",
                encoding="utf-8",
            )
            previous = generate_registry(support.load_registry(wit), wit_root=wit)
            output = root / "output"
            write_generation(output, previous)

            source.write_text(
                "package fixture:rollback@1.0.0;\n"
                "world active { export after: func(); }\n"
                "world added { export new: func(); }\n",
                encoding="utf-8",
            )
            updated = generate_registry(support.load_registry(wit), wit_root=wit)
            header = "fixture-rollback-active-1.0.0/bindings.h"
            self.assertNotEqual(previous[header], updated[header])
            stale = output / "fixture-rollback-stale-1.0.0" / "bindings.h"
            unlink = Path.unlink

            def fail_stale_unlink(path: Path, missing_ok: bool = False) -> None:
                if path == stale:
                    raise OSError("injected stale unlink failure")
                unlink(path, missing_ok=missing_ok)

            with patch.object(Path, "unlink", fail_stale_unlink):
                with self.assertRaisesRegex(OSError, "injected stale unlink failure"):
                    write_generation(output, updated)

            self.assertEqual(support.tree_bytes(output), previous)
            self.assertFalse((output / "fixture-rollback-added-1.0.0").exists())
            generation = json.loads((output / "generation.json").read_bytes())
            for world in generation["worlds"]:
                for artifact in world["artifacts"]:
                    path = output / world["slug"] / artifact["path"]
                    self.assertEqual(
                        support.sha256_bytes(path.read_bytes()),
                        artifact["sha256"],
                        path,
                    )


class BindingContentTests(support.ToolTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = support.fresh_registry()
        cls.files = generate_registry(cls.registry, wit_root=support.WIT_ROOT)

    def handles(self, slug: str) -> dict:
        return json.loads(
            self.files[f"{slug}/handles.json"].decode("utf-8")
        )

    def test_command_world_has_expected_imports_and_export(self) -> None:
        document = self.handles("wasi-cli-command-0.2.0")
        self.assertEqual(
            document["world"]["component_id"],
            "wasi:cli/command@0.2.0",
        )
        functions = {item["id"]: item for item in document["functions"]}
        self.assertIn("wasi:cli@0.2.0/run#run", functions)
        self.assertEqual(functions["wasi:cli@0.2.0/run#run"]["direction"], "export")
        self.assertIn("wasi:cli@0.2.0/stdout#get-stdout", functions)
        self.assertIn(
            "wasi:io@0.2.0/streams#[method]output-stream.write",
            functions,
        )
        self.assertIn(
            "wasi:filesystem@0.2.0/types#[method]descriptor.open-at",
            functions,
        )
        self.assertEqual(
            functions["wasi:cli@0.2.0/stdout#get-stdout"]["module"],
            "wasi:cli/stdout@0.2.0",
        )
        self.assertEqual(
            functions["wasi:cli@0.2.0/stdout#get-stdout"]["component_id"],
            "wasi:cli/stdout@0.2.0#get-stdout",
        )

    def test_command_terminal_imports_match_wasi_0_2_0(self) -> None:
        slug = "wasi-cli-command-0.2.0"
        document = self.handles(slug)
        resources = {item["id"]: item for item in document["resources"]}
        functions = {item["component_id"]: item for item in document["functions"]}
        header = self.files[f"{slug}/bindings.h"].decode("utf-8")
        imports = self.files[f"{slug}/imports.keel"].decode("utf-8")

        for name in ("terminal-input", "terminal-output"):
            interface_id = InterfaceId.parse(f"wasi:cli/{name}@0.2.0")
            interface = self.registry.interfaces[interface_id]
            self.assertEqual([(item.name, item.kind) for item in interface.types], [(name, "resource")])
            self.assertFalse(interface.functions)
            resource = resources[f"{interface_id}#{name}"]
            self.assertEqual(resource["methods"], [])
            self.assertIn(resource["own"]["drop"], header)

        for stream, resource in (
            ("stdin", "terminal-input"),
            ("stdout", "terminal-output"),
            ("stderr", "terminal-output"),
        ):
            getter = functions[f"wasi:cli/terminal-{stream}@0.2.0#get-terminal-{stream}"]
            self.assertEqual(getter["wit_result"], f"option<{resource}>")
            self.assertIn(getter["c_symbol"], header)
            self.assertIn(getter["c_symbol"], imports)

        for method in ("set_raw_mode", "get_terminal_size"):
            self.assertNotIn(method, header)
            self.assertNotIn(method, imports)

    def test_filesystem_bindings_match_wasi_0_2_0(self) -> None:
        slug = "wasi-cli-command-0.2.0"
        functions = {item["id"]: item for item in self.handles(slug)["functions"]}
        header = self.files[f"{slug}/bindings.h"].decode("utf-8")
        imports = self.files[f"{slug}/imports.keel"].decode("utf-8")
        types = "keel_wit_wasi_filesystem_types_0_2_0"

        preopens = functions["wasi:filesystem@0.2.0/preopens#get-directories"]
        self.assertEqual(preopens["wit_result"], "list<tuple<descriptor, string>>")
        self.assertIn(
            "fn get_directories() -> [](WasiFilesystemTypesDescriptorOwn, String)",
            imports,
        )
        self.assertIn(f"    {types}_descriptor_own _0;\n    keel_wit_string _1;", header)

        open_at = functions["wasi:filesystem@0.2.0/types#[method]descriptor.open-at"]
        self.assertEqual(open_at["wit_result"], "result<descriptor, error-code>")
        self.assertIn(
            f'{open_at["c_symbol"]}({types}_descriptor_borrow p0_self, '
            f"{types}_path_flags p1_path_flags, const keel_wit_string *p2_path, "
            f"{types}_open_flags p3_open_flags, {types}_descriptor_flags p4_flags, "
            f"{types}_descriptor_own *out_ok, {types}_error_code *out_err);",
            header,
        )
        self.assertIn(
            f'{open_at["c_symbol"]}(p0_self: u32, p1_path_flags: u32, '
            "p2_path: *mut u8, p3_open_flags: u32, p4_flags: u32, "
            "out_ok: *mut u8, out_err: *mut u8) -> i32",
            imports,
        )

    def test_proxy_world_generates_http_resource_bindings(self) -> None:
        document = self.handles("wasi-http-proxy-0.2.0")
        resources = {item["id"] for item in document["resources"]}
        self.assertIn("wasi:http@0.2.0/types#incoming-request", resources)
        self.assertIn("wasi:http@0.2.0/types#outgoing-response", resources)
        functions = {item["id"]: item for item in document["functions"]}
        handler = functions[
            "wasi:http@0.2.0/incoming-handler#handle"
        ]
        self.assertEqual(handler["direction"], "export")
        self.assertEqual(
            [item["ownership"] for item in handler["params"]],
            ["own", "own"],
        )

    def test_http_error_codes_keep_wasi_0_2_0_tags_and_payloads(self) -> None:
        interface = InterfaceId.parse("wasi:http/types@0.2.0")
        error_code = self.registry.lookup_type(interface, "error-code").definition
        cases = [
            case.name if case.payload is None else f"{case.name}({case.payload.render()})"
            for case in error_code.cases
        ]
        self.assertEqual(cases, """
            DNS-timeout
            DNS-error(DNS-error-payload)
            destination-not-found
            destination-unavailable
            destination-IP-prohibited
            destination-IP-unroutable
            connection-refused
            connection-terminated
            connection-timeout
            connection-read-timeout
            connection-write-timeout
            connection-limit-reached
            TLS-protocol-error
            TLS-certificate-error
            TLS-alert-received(TLS-alert-received-payload)
            HTTP-request-denied
            HTTP-request-length-required
            HTTP-request-body-size(option<u64>)
            HTTP-request-method-invalid
            HTTP-request-URI-invalid
            HTTP-request-URI-too-long
            HTTP-request-header-section-size(option<u32>)
            HTTP-request-header-size(option<field-size-payload>)
            HTTP-request-trailer-section-size(option<u32>)
            HTTP-request-trailer-size(field-size-payload)
            HTTP-response-incomplete
            HTTP-response-header-section-size(option<u32>)
            HTTP-response-header-size(field-size-payload)
            HTTP-response-body-size(option<u64>)
            HTTP-response-trailer-section-size(option<u32>)
            HTTP-response-trailer-size(field-size-payload)
            HTTP-response-transfer-coding(option<string>)
            HTTP-response-content-coding(option<string>)
            HTTP-response-timeout
            HTTP-upgrade-failed
            HTTP-protocol-error
            loop-detected
            configuration-error
            internal-error(option<string>)
        """.split())
        payloads = {
            "DNS-error-payload": [("rcode", "option<string>"), ("info-code", "option<u16>")],
            "TLS-alert-received-payload": [
                ("alert-id", "option<u8>"), ("alert-message", "option<string>"),
            ],
            "field-size-payload": [
                ("field-name", "option<string>"), ("field-size", "option<u32>"),
            ],
        }
        for name, fields in payloads.items():
            record = self.registry.lookup_type(interface, name).definition
            self.assertEqual([(field.name, field.type.render()) for field in record.fields], fields)

        header = self.files["wasi-http-proxy-0.2.0/bindings.h"].decode("utf-8")
        tags = re.findall(
            r"#define KEEL_WIT_WASI_HTTP_TYPES_0_2_0_ERROR_CODE_(\w+) \(\(uint8_t\)(\d+)\)",
            header,
        )
        self.assertEqual(tags, [
            (case.name.replace("-", "_").upper(), str(index))
            for index, case in enumerate(error_code.cases)
        ])

    def test_http_outgoing_body_finish_accepts_trailers_and_can_fail(self) -> None:
        slug = "wasi-http-proxy-0.2.0"
        function = next(
            item for item in self.handles(slug)["functions"]
            if item["id"] == "wasi:http@0.2.0/types#[static]outgoing-body.finish"
        )
        self.assertEqual(
            [(param["name"], param["wit"], param["ownership"]) for param in function["params"]],
            [("this", "outgoing-body", "own"), ("trailers", "option<trailers>", None)],
        )
        self.assertEqual(function["wit_result"], "result<_, error-code>")
        self.assertEqual([output["role"] for output in function["outputs"]], ["out_err"])

        types = "keel_wit_wasi_http_types_0_2_0"
        trailers_option = function["params"][1]["c_type"]
        header = self.files[f"{slug}/bindings.h"].decode("utf-8")
        self.assertIn(
            f"struct {trailers_option} {{\n"
            f"    uint8_t is_some;\n    {types}_trailers_own value;\n}};",
            header,
        )
        self.assertIn(
            f'keel_wit_status {function["c_symbol"]}({types}_outgoing_body_own p0_this, '
            f"const {trailers_option} *p1_trailers, {types}_error_code *out_err);",
            header,
        )
        imports = self.files[f"{slug}/imports.keel"].decode("utf-8")
        self.assertIn(
            f'{function["c_symbol"]}(p0_this: u32, p1_trailers: *mut u8, out_err: *mut u8) -> i32',
            imports,
        )

    def test_stream_error_lowering_uses_status_and_out_parameters(self) -> None:
        document = self.handles("wasi-cli-command-0.2.0")
        function = next(
            item
            for item in document["functions"]
            if item["id"]
            == "wasi:io@0.2.0/streams#[method]input-stream.read"
        )
        self.assertEqual(function["return_c_type"], "keel_wit_status")
        self.assertEqual(function["result"]["abi"], "status")
        self.assertEqual(function["result"]["status"]["ok"], "KEEL_WIT_STATUS_OK")
        self.assertEqual(function["result"]["status"]["err"], "KEEL_WIT_STATUS_ERR")
        self.assertTrue(function["result"]["ok"]["present"])
        self.assertTrue(function["result"]["err"]["present"])
        self.assertEqual(
            [item["role"] for item in function["outputs"]],
            ["out_ok", "out_err"],
        )
        header = self.files[
            "wasi-cli-command-0.2.0/bindings.h"
        ].decode("utf-8")
        self.assertIn("KEEL_WIT_STATUS_OK = 0", header)
        self.assertIn("KEEL_WIT_STATUS_ERR = 1", header)
        self.assertIn(
            function["c_symbol"] + "(keel_wit_wasi_io_streams_0_2_0_input_stream_borrow p0_self",
            header,
        )

    def test_result_ownership_is_recorded_for_resource_arms(self) -> None:
        document = self.handles("wasi-http-proxy-0.2.0")
        outgoing = next(
            item
            for item in document["functions"]
            if item["id"] == "wasi:http@0.2.0/outgoing-handler#handle"
        )
        self.assertEqual(outgoing["result"]["ok"]["ownership"], "own")
        self.assertEqual(
            outgoing["result"]["ok"]["resource"],
            "wasi:http@0.2.0/types#future-incoming-response",
        )
        get_stdout = next(
            item
            for item in self.handles("wasi-cli-command-0.2.0")["functions"]
            if item["id"] == "wasi:cli@0.2.0/stdout#get-stdout"
        )
        self.assertEqual(get_stdout["result"]["value"]["ownership"], "own")
        self.assertEqual(
            get_stdout["result"]["value"]["resource"],
            "wasi:io@0.2.0/streams#output-stream",
        )

    def test_owned_handles_have_drop_and_borrows_never_do(self) -> None:
        for slug in (
            "keel-wit-bindgen-fixtures-lifecycle-0.1.0",
            "wasi-cli-command-0.2.0",
            "wasi-http-proxy-0.2.0",
        ):
            with self.subTest(world=slug):
                document = self.handles(slug)
                header = self.files[f"{slug}/bindings.h"].decode("utf-8")
                for resource in document["resources"]:
                    own = resource["own"]
                    borrow = resource["borrow"]
                    self.assertTrue(own["drop"])
                    self.assertIsNone(borrow["drop"])
                    self.assertIn(f"void {own['drop']}({own['c_type']} handle);", header)
                    self.assertNotIn(borrow["c_type"] + " handle", header)

    def test_handles_are_canonically_ordered(self) -> None:
        for slug in (
            "wasi-cli-command-0.2.0",
            "wasi-http-proxy-0.2.0",
        ):
            document = self.handles(slug)
            self.assertEqual(
                [item["id"] for item in document["resources"]],
                sorted(item["id"] for item in document["resources"]),
            )
            direction_rank = {"import": 0, "export": 1}
            keys = [
                (
                    direction_rank[item["direction"]],
                    item["module"],
                    item["id"],
                )
                for item in document["functions"]
            ]
            self.assertEqual(keys, sorted(keys))

    def test_resource_aliases_preserve_borrow_and_own_identity(self) -> None:
        document = self.handles("wasi-http-proxy-0.2.0")
        aliases = {item["alias"]: item for item in document["aliases"]}
        self.assertIn("wasi:http@0.2.0/types#headers", aliases)
        alias = aliases["wasi:http@0.2.0/types#headers"]
        self.assertEqual(alias["resource"], "wasi:http@0.2.0/types#fields")
        self.assertEqual(
            alias["component_id"],
            "wasi:http/types@0.2.0#headers",
        )
        header = self.files["wasi-http-proxy-0.2.0/bindings.h"].decode("utf-8")
        self.assertIn(
            "typedef keel_wit_wasi_http_types_0_2_0_fields_own "
            "keel_wit_wasi_http_types_0_2_0_headers_own;",
            header,
        )

    def test_keel_and_c_surfaces_agree_on_symbols(self) -> None:
        for world in (
            self.registry.resolve_world(world_id)
            for world_id in sorted(self.registry.worlds, key=str)
        ):
            plan = WorldPlan(self.registry, world)
            files = generate_world_files(plan)
            header = files["bindings.h"].decode("utf-8")
            imports = files["imports.keel"].decode("utf-8")
            exports = files["exports.keel"].decode("utf-8")
            for function in plan.function_plans:
                self.assertIn(function.c_symbol, header)
                target = imports if function.direction == "import" else exports
                self.assertIn(function.c_symbol, target)
            self.assertNotIn("\r", imports)
            self.assertNotIn("\r", exports)

    def test_scalar_alias_parameter_widths_match_in_c_and_keel(self) -> None:
        cases = (
            ("wasi-clocks-imports", "clocks_monotonic_clock", "subscribe_instant",
             "instant", "p0_when", 64),
            ("wasi-clocks-imports", "clocks_monotonic_clock", "subscribe_duration",
             "duration", "p0_when", 64),
            ("wasi-cli-command", "filesystem_types", "method_descriptor_read",
             "filesize", "p1_offset", 64),
            ("wasi-cli-command", "filesystem_types", "method_descriptor_read",
             "filesize", "p2_length", 64),
            ("wasi-http-proxy", "http_types", "method_outgoing_response_set_status_code",
             "status_code", "p1_status_code", 16),
        )
        for world, interface, function, alias, param, bits in cases:
            with self.subTest(world=world, function=function, param=param):
                slug = f"{world}-0.2.0"
                header = self.files[f"{slug}/bindings.h"].decode("utf-8")
                imports = self.files[f"{slug}/imports.keel"].decode("utf-8")
                c_alias = f"keel_wit_wasi_{interface}_0_2_0_{alias}"
                symbol = f"keel_wit_import_wasi_{interface}_0_2_0_{function}"
                self.assertIn(f"typedef uint{bits}_t {c_alias};", header)
                self.assertRegex(header, rf"{symbol}\([^\n]*\b{c_alias} {param}\b")
                self.assertRegex(imports, rf"{symbol}\([^\n]*\b{param}: u{bits}\b")

    def test_keel_record_fields_do_not_collide_with_keywords(self) -> None:
        imports = self.files[
            "wasi-cli-command-0.2.0/imports.keel"
        ].decode("utf-8")
        self.assertIn("pub type_: WasiFilesystemTypesDescriptorType,", imports)
        self.assertNotIn("pub type: WasiFilesystemTypesDescriptorType,", imports)

    def test_generated_c_is_strict_c11(self) -> None:
        compiler = shutil.which("cc") or shutil.which("clang")
        for slug in (
            "keel-wit-bindgen-fixtures-lifecycle-0.1.0",
            "wasi-cli-command-0.2.0",
            "wasi-clocks-imports-0.2.0",
            "wasi-http-proxy-0.2.0",
        ):
            source = self.files[f"{slug}/bindings.c"]
            header = self.files[f"{slug}/bindings.h"]
            with self.subTest(world=slug):
                self.assertIn(b'#include "bindings.h"', source)
                self.assertIn(b"keel_wit_status", header)
                self.assertIn(b"keel_wit_resource_drop", source)
                self.assertNotIn(b"borrow) {\n", source)
                if compiler is None:
                    continue
                with tempfile.TemporaryDirectory(prefix="dwu-158-c-") as temporary:
                    directory = Path(temporary)
                    (directory / "bindings.c").write_bytes(source)
                    (directory / "bindings.h").write_bytes(header)
                    result = subprocess.run(
                        [
                            compiler,
                            "-std=c11",
                            "-Wall",
                            "-Wextra",
                            "-Werror",
                            "-fsyntax-only",
                            "-I",
                            str(directory),
                            str(directory / "bindings.c"),
                        ],
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(
                        result.returncode,
                        0,
                        result.stdout + result.stderr,
                    )


class ProcessDeterminismTests(support.ToolTestCase):
    def _generate(self, directory: Path, seed: str) -> subprocess.CompletedProcess[str]:
        result = support.run_cli(
            [
                "generate",
                "--wit",
                str(support.WIT_ROOT),
                "--out",
                str(directory),
            ],
            env={"PYTHONHASHSEED": seed},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_hash_seed_and_process_are_irrelevant_to_bytes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-a-") as first:
            with tempfile.TemporaryDirectory(prefix="dwu-158-b-") as second:
                self._generate(Path(first), "1")
                self._generate(Path(second), "9999")
                self.assertEqual(
                    support.tree_bytes(Path(first)),
                    support.tree_bytes(Path(second)),
                )

    def test_cli_check_detects_tampering(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-check-") as temporary:
            directory = Path(temporary)
            self._generate(directory, "42")
            result = support.run_cli(
                [
                    "generate",
                    "--wit",
                    str(support.WIT_ROOT),
                    "--out",
                    str(directory),
                    "--check",
                ]
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            path = directory / "wasi-cli-command-0.2.0" / "bindings.h"
            path.write_bytes(path.read_bytes() + b"\n/* tampered */\n")
            result = support.run_cli(
                [
                    "generate",
                    "--wit",
                    str(support.WIT_ROOT),
                    "--out",
                    str(directory),
                    "--check",
                ]
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("bindings.h", result.stderr)

    def test_generated_hex_constants_are_stable(self) -> None:
        text = support.tree_bytes(support.GOLDEN_ROOT)[
            "wasi-http-proxy-0.2.0/bindings.c"
        ].decode("utf-8")
        values = re.findall(r"0x([0-9a-f]{8})u", text)
        document = json.loads(
            support.tree_bytes(support.GOLDEN_ROOT)[
                "wasi-http-proxy-0.2.0/handles.json"
            ]
        )
        self.assertEqual(
            values,
            [f"{item['type_id']:08x}" for item in document["resources"]],
        )


if __name__ == "__main__":
    unittest.main()
