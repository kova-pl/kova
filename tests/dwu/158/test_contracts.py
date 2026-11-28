"""Pinned WASI P2 contract and manifest tests."""

from __future__ import annotations

import json
import unittest

import support

from wit_bindgen.model import InterfaceId, TypeExpr, walk_type
from wit_bindgen.manifest import validate_manifest


class PinnedContractTests(support.ToolTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = support.fresh_registry()
        cls.manifest_path = support.WIT_ROOT / "manifest.json"
        cls.manifest = support.load_manifest(cls.manifest_path)

    def test_manifest_matches_every_pinned_source(self) -> None:
        self.assertEqual(
            support.manifest_bytes(support.build_manifest(self.registry, support.WIT_ROOT)),
            self.manifest_path.read_bytes(),
        )
        self.assertEqual(
            validate_manifest(self.registry, support.WIT_ROOT, self.manifest),
            [],
        )

    def test_manifest_records_exact_file_hashes(self) -> None:
        pinned: dict[str, str] = {}
        for package in self.manifest["packages"]:
            for item in package["files"]:
                pinned[item["path"]] = item["sha256"]
        source_paths = {
            path.relative_to(support.WIT_ROOT).as_posix()
            for path in support.WIT_ROOT.rglob("*.wit")
        }
        self.assertEqual(set(pinned), source_paths)
        for relative, digest in pinned.items():
            self.assertEqual(
                support.sha256_bytes((support.WIT_ROOT / relative).read_bytes()),
                digest,
                relative,
            )

    def test_world_set_is_explicit_and_version_pinned(self) -> None:
        self.assertEqual(
            {item["id"] for item in self.manifest["worlds"]},
            support.EXPECTED_WORLDS,
        )
        for item in self.manifest["worlds"]:
            self.assertIn("@0.", item["id"])
            self.assertIn("/", item["component_id"])
            self.assertIn("@", item["component_id"].split("/", 1)[1])
            self.assertTrue(item["path"].endswith(".wit"))
            self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$")
            self.assertEqual(
                sorted(item["component_imports"]),
                item["component_imports"],
            )
            self.assertEqual(
                sorted(item["component_exports"]),
                item["component_exports"],
            )

    def test_every_world_resolves_without_missing_interfaces(self) -> None:
        for world_id in support.EXPECTED_WORLDS:
            with self.subTest(world=world_id):
                world = self.registry.resolve_world(world_id)
                self.assertEqual(str(world.id), world_id)
                for item in (*world.imports, *world.exports):
                    if item.interface is not None:
                        self.assertIn(item.interface, self.registry.interfaces)

    def test_command_world_covers_core_wasi_p2_imports(self) -> None:
        world = self.registry.resolve_world("wasi:cli@0.2.0/command")
        imports = {str(item.interface) for item in world.imports if item.interface}
        expected = {
            "wasi:cli@0.2.0/environment",
            "wasi:cli@0.2.0/exit",
            "wasi:cli@0.2.0/stderr",
            "wasi:cli@0.2.0/stdin",
            "wasi:cli@0.2.0/stdout",
            "wasi:clocks@0.2.0/monotonic-clock",
            "wasi:clocks@0.2.0/wall-clock",
            "wasi:filesystem@0.2.0/preopens",
            "wasi:filesystem@0.2.0/types",
            "wasi:io@0.2.0/error",
            "wasi:io@0.2.0/poll",
            "wasi:io@0.2.0/streams",
        }
        self.assertTrue(expected <= imports)
        self.assertEqual(
            {str(item.interface) for item in world.exports if item.interface},
            {"wasi:cli@0.2.0/run"},
        )

    def test_proxy_world_exports_incoming_handler_and_imports_outgoing_handler(self) -> None:
        world = self.registry.resolve_world("wasi:http@0.2.0/proxy")
        imports = {str(item.interface) for item in world.imports if item.interface}
        exports = {str(item.interface) for item in world.exports if item.interface}
        self.assertIn("wasi:http@0.2.0/outgoing-handler", imports)
        self.assertIn("wasi:http@0.2.0/types", imports)
        self.assertIn("wasi:clocks@0.2.0/monotonic-clock", imports)
        self.assertEqual(exports, {"wasi:http@0.2.0/incoming-handler"})

    def test_lifecycle_world_exercises_own_borrow_and_drop(self) -> None:
        world = self.registry.resolve_world(
            "keel:wit-bindgen-fixtures@0.1.0/lifecycle"
        )
        self.assertIn(
            "keel:wit-bindgen-fixtures@0.1.0/handles",
            {str(item.interface) for item in world.imports if item.interface},
        )
        self.assertIn(
            "keel:wit-bindgen-fixtures@0.1.0/echo",
            {str(item.interface) for item in world.exports if item.interface},
        )
        interface = self.registry.interfaces[
            InterfaceId.parse(
                "keel:wit-bindgen-fixtures@0.1.0/handles"
            )
        ]
        resource = next(
            item for item in interface.types if item.name == "session"
        )
        kinds = {function.kind for function in resource.functions}
        self.assertEqual(kinds, {"constructor", "method"})
        ownership = set()
        for function in resource.functions:
            for expr in (
                *(param.type for param in function.params),
                *((function.result,) if function.result is not None else ()),
            ):
                for node in walk_type(expr):
                    if node.kind in {"own", "borrow"}:
                        ownership.add(node.kind)
        self.assertEqual(ownership, {"borrow"})
        take_input = next(
            item for item in resource.functions if item.name == "take-input"
        )
        self.assertEqual(take_input.result.kind, "named")
        self.assertEqual(take_input.result.name, "input-stream")

    def test_all_requested_wasi_interfaces_are_present(self) -> None:
        interface_ids = {str(interface) for interface in self.registry.interfaces}
        coverage = self.manifest["coverage"]
        for package, names in coverage.items():
            for name in names:
                with self.subTest(package=package, interface=name):
                    self.assertTrue(
                        any(
                            interface.startswith(package + "@")
                            and interface.endswith("/" + name)
                            for interface in interface_ids
                        ),
                        f"{package}/{name} is not pinned",
                    )

        world_ids = {str(world) for world in self.registry.worlds}
        self.assertTrue(
            {
                "wasi:cli@0.2.0/command",
                "wasi:http@0.2.0/proxy",
            }
            <= world_ids
        )

    def test_wit_sources_are_lf_and_newline_terminated(self) -> None:
        for path in sorted(support.WIT_ROOT.rglob("*.wit")):
            data = path.read_bytes()
            relative = path.relative_to(support.WIT_ROOT)
            self.assertNotIn(b"\r", data, str(relative))
            self.assertTrue(data.endswith(b"\n"), str(relative))
            data.decode("utf-8")

    def test_manifest_tampering_is_detected(self) -> None:
        document = json.loads(json.dumps(self.manifest))
        document["worlds"][0]["sha256"] = "0" * 64
        problems = validate_manifest(self.registry, support.WIT_ROOT, document)
        self.assertTrue(any("world pin differs" in item for item in problems))
        document = json.loads(json.dumps(self.manifest))
        document["coverage"]["wasi:io"].remove("streams")
        problems = validate_manifest(self.registry, support.WIT_ROOT, document)
        self.assertTrue(any("coverage" in item for item in problems))


class ParserModelTests(support.ToolTestCase):
    def test_repeated_parse_has_stable_interface_count(self) -> None:
        first = support.fresh_registry()
        second = support.fresh_registry()
        self.assertEqual(
            sorted(str(item) for item in first.interfaces),
            sorted(str(item) for item in second.interfaces),
        )
        self.assertEqual(
            sorted(str(item) for item in first.worlds),
            sorted(str(item) for item in second.worlds),
        )

    def test_type_rendering_is_stable_for_nested_results(self) -> None:
        expression = TypeExpr(
            "result",
            args=(
                TypeExpr.named("incoming-response"),
                TypeExpr.named("error-code"),
            ),
        )
        self.assertEqual(expression.render(), "result<incoming-response, error-code>")

    def test_standard_and_registry_interface_spellings_are_equivalent(self) -> None:
        standard = InterfaceId.parse("wasi:io/streams@0.2.0")
        registry = InterfaceId.parse("wasi:io@0.2.0/streams")
        self.assertEqual(standard, registry)
        self.assertEqual(standard.component_id, "wasi:io/streams@0.2.0")


if __name__ == "__main__":
    unittest.main()
