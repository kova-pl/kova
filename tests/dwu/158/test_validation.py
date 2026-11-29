"""Negative WIT validation and pin-integrity tests."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

import support

from wit_bindgen.model import WitError
from wit_bindgen.manifest import validate_manifest
from wit_bindgen.registry import Registry, load_registry


class NegativeWitTests(support.ToolTestCase):
    def load_fixture(self, name: str):
        with tempfile.TemporaryDirectory(prefix="dwu-158-wit-") as temporary:
            directory = Path(temporary)
            shutil.copyfile(support.FIXTURES / name, directory / "input.wit")
            return load_registry(directory)

    def test_unknown_type_is_rejected(self) -> None:
        with self.assertRaisesRegex(WitError, "unknown type 'missing-type'"):
            self.load_fixture("unknown_type.wit")

    def test_own_of_primitive_is_rejected(self) -> None:
        with self.assertRaisesRegex(WitError, "requires a resource type"):
            self.load_fixture("own_primitive.wit")

    def test_duplicate_function_is_rejected(self) -> None:
        with self.assertRaisesRegex(WitError, "duplicate function 'ping'"):
            self.load_fixture("duplicate_function.wit")

    def test_unknown_world_interface_is_rejected(self) -> None:
        with self.assertRaisesRegex(WitError, "unknown interface"):
            self.load_fixture("unknown_world_interface.wit")

    def test_result_arity_is_validated(self) -> None:
        with self.assertRaisesRegex(WitError, "invalid number of type arguments"):
            self.load_fixture("result_arity.wit")

    def test_empty_tuple_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-wit-") as temporary:
            directory = Path(temporary)
            (directory / "input.wit").write_text(
                """
package fixture:tuple@1.0.0;
interface broken {
    empty: func() -> tuple<>;
}
""",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(WitError, "invalid number of type arguments"):
                load_registry(directory)

    def test_cyclic_alias_chain_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-wit-") as temporary:
            directory = Path(temporary)
            (directory / "input.wit").write_text(
                """
package fixture:alias-cycle@1.0.0;
interface broken {
    type first = second;
    type second = first;
}
""",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(WitError, "cyclic alias chain"):
                load_registry(directory)

    def test_syntax_error_is_source_located(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-wit-") as temporary:
            directory = Path(temporary)
            path = directory / "bad.wit"
            path.write_bytes((support.FIXTURES / "bad_syntax.wit").read_bytes())
            registry_path = directory
            with self.assertRaisesRegex(WitError, r"bad\.wit:\d+:\d+:"):
                load_registry(registry_path)

    def test_duplicate_interface_across_files_is_rejected(self) -> None:
        text = """
package fixture:duplicate@1.0.0;
interface same { ping: func(); }
"""
        with tempfile.TemporaryDirectory(prefix="dwu-158-wit-") as temporary:
            directory = Path(temporary)
            (directory / "a.wit").write_text(text, encoding="utf-8")
            (directory / "b.wit").write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(WitError, "duplicate interface"):
                load_registry(directory)

    def test_cyclic_interface_use_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-wit-") as temporary:
            directory = Path(temporary)
            (directory / "a.wit").write_text(
                """
package fixture:cycle@1.0.0;
interface a {
    use b.{kind};
    type first = u32;
}
""",
                encoding="utf-8",
            )
            (directory / "b.wit").write_text(
                """
package fixture:cycle@1.0.0;
interface b {
    use a.{first};
    type kind = string;
}
""",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(WitError, "cyclic interface use"):
                load_registry(directory)

    def test_missing_world_include_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-wit-") as temporary:
            directory = Path(temporary)
            (directory / "input.wit").write_text(
                """
package fixture:include@1.0.0;
world outer {
    include fixture:missing@1.0.0/inner;
}
""",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(WitError, "unknown world"):
                load_registry(directory)

    def test_official_qualified_refs_and_local_world_include(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-wit-") as temporary:
            directory = Path(temporary)
            (directory / "base.wit").write_text(
                """
package fixture:base@1.0.0;
interface types {
    record point { x: u32, y: u32 }
}
""",
                encoding="utf-8",
            )
            (directory / "uses.wit").write_text(
                """
package fixture:uses@1.0.0;
interface consumer {
    use fixture:base/types@1.0.0.{point};
    origin: func() -> point;
}
world inner {
    import fixture:base/types@1.0.0;
}
world outer {
    include inner;
    import consumer;
}
""",
                encoding="utf-8",
            )
            registry = load_registry(directory)
            world = registry.resolve_world("fixture:uses@1.0.0/outer")
            self.assertIn(
                "fixture:base@1.0.0/types",
                {str(item.interface) for item in world.imports if item.interface},
            )
            self.assertIn(
                "fixture:uses@1.0.0/consumer",
                {str(item.interface) for item in world.imports if item.interface},
            )

    def test_conflicting_reference_versions_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-wit-") as temporary:
            directory = Path(temporary)
            (directory / "input.wit").write_text(
                """
package fixture:versions@1.0.0;
interface consumer {
    use fixture:base@1.0.0/types@2.0.0.{point};
    origin: func() -> point;
}
""",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(WitError, "conflicting versions"):
                load_registry(directory)

    def test_malformed_manifest_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dwu-158-wit-") as temporary:
            path = Path(temporary) / "manifest.json"
            path.write_text("[]\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "must be a JSON object"):
                support.load_manifest(path)


class ManifestIntegrityTests(support.ToolTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = support.fresh_registry()
        cls.document = support.load_manifest(support.WIT_ROOT / "manifest.json")

    def test_unknown_package_pin_is_rejected(self) -> None:
        document = json.loads(json.dumps(self.document))
        document["packages"].append(
            {
                "id": "fixture:missing@9.9.9",
                "upstream": "none",
                "interfaces": [],
                "worlds": [],
                "files": [],
            }
        )
        problems = validate_manifest(self.registry, support.WIT_ROOT, document)
        self.assertTrue(any("unknown package" in item for item in problems))

    def test_missing_world_pin_is_rejected(self) -> None:
        document = json.loads(json.dumps(self.document))
        document["worlds"] = document["worlds"][1:]
        problems = validate_manifest(self.registry, support.WIT_ROOT, document)
        self.assertTrue(any("missing world" in item for item in problems))

    def test_reversed_file_order_produces_same_manifest(self) -> None:
        reversed_registry = Registry(
            list(reversed(self.registry.files)),
            source_files=tuple(reversed(self.registry.source_files)),
        )
        self.assertEqual(
            support.manifest_bytes(
                support.build_manifest(reversed_registry, support.WIT_ROOT)
            ),
            support.manifest_bytes(self.document),
        )


if __name__ == "__main__":
    unittest.main()
