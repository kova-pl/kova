"""Conformance for the pre-1.0 std.mem ownership and layout contracts."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/conformance/mem_pre10_safety_and_witness.kova"


class MemPre10SafetyAndWitnessTests(unittest.TestCase):
    def setUp(self):
        suffix = ".exe" if os.name == "nt" else ""
        self.compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{suffix}")).resolve(strict=True)
        directory = tempfile.TemporaryDirectory(prefix="kova-mem-pre10-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def invoke(self, command, source, expected_status):
        log = self.directory / "compiler.log"
        with log.open("wb") as output:
            result = subprocess.run(
                [self.compiler, command, source],
                cwd=self.directory,
                env={**os.environ, "KEEL_SOURCE_ROOT": str(ROOT)},
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=120,
                check=False,
            )
        tail = "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-80:])
        self.assertEqual(result.returncode, expected_status, tail)
        return tail

    def reject(self, source, code, message):
        path = self.directory / "main.kova"
        path.write_text("package consumer\n" + source + "\nfn main() {}\n", encoding="utf-8")
        diagnostic = self.invoke("check", path, 1)
        self.assertIn(f"error[{code}]", diagnostic)
        self.assertIn(message, diagnostic)

    def test_buffer_endian_layout_and_island_conformance(self):
        output = self.invoke("run", FIXTURE, 0)
        self.assertIn("std.mem safety and layout witnesses passed", output)

    def test_proof_seals_are_private(self):
        for trait in ("BitwiseCopy", "AnyBitPattern", "NoPadding"):
            with self.subTest(trait=trait):
                proof = f"{trait}Proof"
                self.reject(f"""\
import std.mem.{{{proof}}}

fn forge() -> {proof}[u32] {{
    return {proof}[u32] {{ _seal: 0 }}
}}
""", "E0212", "_seal")

    def test_layout_traits_are_sealed(self):
        for trait in ("BitwiseCopy", "AnyBitPattern", "NoPadding"):
            with self.subTest(trait=trait):
                self.reject(f"""\
import std.mem.{{{trait}}}

@unique
struct Resource {{ handle: i64 }}
impl {trait} for Resource {{}}
""", "E0223", f"`{trait}` is sealed")

    def test_any_bit_pattern_rejects_unstable_and_invalid_representations(self):
        for representation, field, message in (
            ("", "u32", "add `@repr(.c)`"),
            ("@repr(.c)", "bool", "field of type `bool`"),
            ("@repr(.c)", "Tag", "field of type `Tag`"),
        ):
            with self.subTest(field=field):
                self.reject(f"""\
@repr(.c)
enum Tag {{ A, B }}

{representation}
@derive(AnyBitPattern)
struct Wire {{ value: {field} }}
""", "E0946", message)

    def test_no_padding_rejects_internal_trailing_and_nested_padding(self):
        for fields in ("tag: u8, word: u32", "word: u32, tag: u8", "nested: [2]Inner"):
            with self.subTest(fields=fields):
                self.reject(f"""\
@repr(.c)
struct Inner {{ tag: u8, word: u32 }}

@repr(.c)
@derive(NoPadding)
struct Wire {{ {fields} }}
""", "E0946", "contains padding")

    def test_block_and_shared_reads_require_bitwise_copy(self):
        for buffer in ("Block", "SharedBuffer"):
            with self.subTest(buffer=buffer):
                self.reject(f"""\
import std.mem.{{{buffer}, BlockErr}}

struct MissingWitness {{ value: i64 }}

fn read(block: {buffer}[MissingWitness]) -> Result[MissingWitness, BlockErr] {{
    return block.get(0)
}}
""", "E0210", "BitwiseCopy")

    def test_clone_requires_bitwise_copy(self):
        self.reject("""\
import std.mem.{Block, BlockErr, SharedBuffer}

struct MissingWitness { value: i64 }

fn clone(move buffer: SharedBuffer[MissingWitness]) -> Result[Block[MissingWitness], BlockErr] {
    return (move buffer).into_unique_block_or_clone(1)
}
""", "E0210", "BitwiseCopy")

    def test_buffer_metadata_is_private(self):
        for buffer, field in (
            ("BufferBuilder", "initialized_len"),
            ("Block", "len"),
            ("Block", "active_leases"),
            ("Block", "data_ptr"),
            ("SharedBuffer", "slice_offset"),
            ("SharedBuffer", "alignment"),
            ("SharedBuffer", "ctrl_addr"),
        ):
            with self.subTest(buffer=buffer, field=field):
                self.reject(f"""\
import std.mem.{{{buffer}}}

fn edit(mut buffer: {buffer}[u32]) {{
    buffer.{field} = 0
}}
""", "E0212", field)

    def test_bitwise_copy_derive_rejects_nested_unique(self):
        self.reject("""\
@unique
struct Resource { handle: i64 }

@derive(BitwiseCopy)
struct Wrapper { resource: Resource }
""", "E0946", "cannot derive BitwiseCopy")

    def test_island_root_snapshot_rejects_unique_values(self):
        self.reject("""\
import std.mem.{MutIsland}

@unique
struct Resource { handle: i64 }

fn read(island: MutIsland[Resource]) {
    let _ = island.root()
}
""", "E0905", "ModeCrossing")

    def test_manager_island_constructors_reject_any_error(self):
        for constructor in ("new", "create", "create_with_mgr"):
            with self.subTest(constructor=constructor):
                self.reject(f"""\
import std.err.{{AnyError}}
import std.mem.{{ArenaMgr, MutIsland}}

struct Root {{ problem: Option[AnyError] }}

fn store(manager: ArenaMgr) {{
    let island = MutIsland[Root].{constructor}(manager, Root {{ problem: None }})
    island.destroy()
}}
""", "E0907", "AnyError cannot be stored in an arena allocation")


if __name__ == "__main__":
    unittest.main()
