"""Byte-level KPIR v1 contract using a file emitted by the Kova fixture."""

import os
from pathlib import Path
import shlex
import shutil
import struct
import subprocess
import tempfile
import unittest

from pir_whitebox import stage_pir, stage_fixture


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/conformance/pir_roundtrip_and_hash.kova"
NONE = 0xFFFFFFFF
HEADER = struct.Struct("<4sHHQQII32s")
SECTION = struct.Struct("<IIQQ")
POD = struct.Struct("<12IQ32s")
INST = struct.Struct("<HH7I")
OPERAND = struct.Struct("<4I")
SPAN = struct.Struct("<IHH")
PAIR = struct.Struct("<II")
U32 = struct.Struct("<I")
STRIDES = (88, 32, 16, 8, 8, 8, 4, 8, 1)

# Test-only BLAKE3-256 oracle. It uses fixed little-endian word packing
# and recursive chunk-tree reduction, with no dependency on the Kova codec
# or a Python extension. Known-answer vectors below guard the oracle.
IV = (0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A,
      0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19)
PERMUTATION = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)
LANES = ((0, 4, 8, 12), (1, 5, 9, 13), (2, 6, 10, 14), (3, 7, 11, 15),
         (0, 5, 10, 15), (1, 6, 11, 12), (2, 7, 8, 13), (3, 4, 9, 14))
BLOCK = struct.Struct("<16I")


def ror32(word, shift):
    return (word >> shift) | ((word << (32 - shift)) & NONE)


def blake3_compress(cv, block, counter, size, flags):
    state = [*cv, *IV[:4], counter & NONE, counter >> 32, size, flags]
    message = BLOCK.unpack(block.ljust(BLOCK.size, b"\0"))
    for _ in range(7):
        for i, (a, b, c, d) in enumerate(LANES):
            for word, first, second in ((message[2 * i], 16, 12), (message[2 * i + 1], 8, 7)):
                state[a] = (state[a] + state[b] + word) & NONE
                state[d] = ror32(state[d] ^ state[a], first)
                state[c] = (state[c] + state[d]) & NONE
                state[b] = ror32(state[b] ^ state[c], second)
        message = tuple(message[i] for i in PERMUTATION)
    return tuple(a ^ b for a, b in zip(state[:8], state[8:]))


def blake3_node(data, chunk):
    if len(data) > 1024:
        # Split at the largest power-of-two chunk count with a right subtree.
        left = 1024 << (((len(data) - 1) // 1024).bit_length() - 1)
        children = (blake3_compress(*blake3_node(data[:left], chunk)) +
                    blake3_compress(*blake3_node(data[left:], chunk + left // 1024)))
        return IV, BLOCK.pack(*children), 0, BLOCK.size, 4  # PARENT

    cv = IV
    last = max(0, (len(data) - 1) // BLOCK.size)
    for i in range(last):
        block = data[i * BLOCK.size:(i + 1) * BLOCK.size]
        cv = blake3_compress(cv, block, chunk, BLOCK.size, int(i == 0))  # CHUNK_START
    block = data[last * BLOCK.size:]
    return cv, block, chunk, len(block), 2 | int(last == 0)  # CHUNK_END


def blake3_256(data):
    cv, block, counter, size, flags = blake3_node(data, 0)
    return struct.pack("<8I", *blake3_compress(cv, block, counter, size, flags | 8))  # ROOT


def read_kpir(data):
    magic, version, header_size, size, directory, count, reserved, checksum = HEADER.unpack_from(data)
    if (magic, version, header_size, size, directory, count, reserved) != (
        b"KPIR", 1, 64, len(data), 64, 9, 0
    ):
        raise ValueError("KPIR header")
    if checksum != blake3_256(data[directory:]):
        raise ValueError("KPIR checksum")

    sections = []
    end = directory + count * SECTION.size
    for i, expected_stride in enumerate(STRIDES):
        kind, stride, offset, rows = SECTION.unpack_from(data, directory + i * SECTION.size)
        aligned = (end + 7) // 8 * 8
        if (kind, stride, offset) != (i + 1, expected_stride, aligned):
            raise ValueError("KPIR section directory")
        if any(data[end:offset]):
            raise ValueError("KPIR section padding")
        end = offset + rows * stride
        if end > len(data):
            raise ValueError("KPIR section extent")
        sections.append((offset, data[offset:end]))
    if len(data) != (end + 7) // 8 * 8 or any(data[end:]):
        raise ValueError("KPIR final padding")
    return sections


def body_digest(pod, instructions, operands, extra, edges, content):
    def sized(data):
        return U32.pack(len(data)) + data

    def identity(operand_id):
        _, _, start, length = operands[operand_id]
        return sized(content[start:start + length])

    def dereference(operand_id):
        if operand_id == NONE:
            return U32.pack(NONE)
        kind, type_id, value, _ = operands[operand_id]
        payload = U32.pack(value) if kind == 4 else identity(operand_id)
        return U32.pack(kind) + (identity(type_id) if kind != 2 else b"") + payload

    # Physical operand shapes for the opcodes present in this fixture.
    fixed = {1: "i", 3: "o", 20: "o"}
    variable = {13: "o", 14: "oi", 15: "o"}
    _, signature, first, count, _, _, edge_start, edge_count, *_, effects, _ = pod
    stream = bytearray(b"kova.pir.body.v1" + dereference(signature) + struct.pack("<QI", effects, count))
    for opcode, flags, result, ty, a, b, _, _, _ in instructions[first:first + count]:
        stream += struct.pack("<HHI", opcode, flags, result) + dereference(ty)
        if opcode in variable:
            shape = variable[opcode]
            fields = extra[a:a + b]
            stream += U32.pack(b)
        else:
            shape = fixed[opcode]
            fields = (a,)
        for i, word in enumerate(fields):
            stream += dereference(word) if shape[i % len(shape)] == "o" else U32.pack(word)
    stream += U32.pack(edge_count)
    for source, target in edges[edge_start:edge_start + edge_count]:
        stream += PAIR.pack(source, target)
    return blake3_256(stream)


class KpirBinaryProtocol(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix="kova-kpir-")
        cls.addClassCleanup(temporary.cleanup)
        cls.directory = Path(temporary.name).resolve()
        suffix = ".exe" if os.name == "nt" else ""
        cls.compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{suffix}")).resolve(strict=True)
        cls.fixture = cls.directory / f"pir-fixture{suffix}"
        cls.env = dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KOVA_KPIR_FIXTURE_DIR=str(cls.directory))
        cls.env.pop("KOVA_KPIR_FIXTURE_MODE", None)
        cls.compiler, root, cls.env = stage_pir(cls.compiler, cls.directory, cls.env)
        cls.source = stage_fixture(root, FIXTURE)
        cls.command(cls.compiler, "build", cls.source, "-o", cls.fixture)
        cls.command(cls.fixture)
        cls.data = (cls.directory / "fixture.kpir").read_bytes()

    @classmethod
    def command(cls, *args, status=0, env=None):
        log = cls.directory / "command.log"
        with log.open("wb") as output:
            result = subprocess.run(
                args, cwd=cls.directory, env=cls.env if env is None else env,
                stdout=output, stderr=subprocess.STDOUT, timeout=240, check=False,
            )
        if result.returncode != status:
            tail = "\n".join(log.read_text(errors="replace").splitlines()[-80:])
            raise AssertionError(f"{args} exited {result.returncode}, expected {status}\n{tail}")

    def test_publication_requires_matching_kir(self):
        self.command(self.fixture, env=dict(self.env, KOVA_KPIR_FIXTURE_MODE="publication"))

    def test_wire_records_and_hashes(self):
        self.assertEqual(
            blake3_256(b"").hex(), "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"
        )
        self.assertEqual(
            blake3_256(b"abc").hex(), "6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85"
        )
        self.assertEqual(
            blake3_256(bytes(i % 251 for i in range(8193))).hex(),
            "bab6c09cb8ce8cf459261398d2e7aef35700bf488116ceb94a36d0f5f1b7bc3b",
        )
        sections = read_kpir(self.data)
        pod_data, inst_data, operands, spans, edges, scopes, extra, files, content = (s[1] for s in sections)
        self.assertEqual(len(pod_data), 2 * POD.size)
        pods = tuple(POD.iter_unpack(pod_data))
        self.assertEqual(pods[0][:-1], (71, 33, 0, 14, 0, 9, 0, 2, 0, 1, 0, 0, 0))
        self.assertEqual(pods[1][:-1], (120, 34, 14, 15, 9, 14, 2, 0, 1, 1, 0, 0, 0x0102030405060709))
        self.assertEqual(pod_data[44:48], b"\0" * 4)
        self.assertEqual(tuple(SPAN.iter_unpack(spans)), ((4, 1, 0),) + ((5, 3, 0),) * 8 + (
            (10, 1, 1), (11, 5, 1), (12, 5, 1), (13, 5, 1), (14, 5, 1),
            (11, 5, 1), (12, 5, 1), (13, 5, 1), (14, 5, 1),
            (11, 5, 1), (13, 5, 1), (13, 5, 1), (14, 5, 1), (14, 5, 1),
        ))
        self.assertEqual(tuple(PAIR.iter_unpack(scopes)), ((NONE, 0), (NONE, 0)))
        edge_rows = tuple(PAIR.iter_unpack(edges))
        self.assertEqual(edge_rows, ((0, 1), (0, 2)))

        operand_rows = tuple(OPERAND.iter_unpack(operands))
        for operand_id, tag, type_id, payload in (
            (0, 2, NONE, b"lkp.intrinsic"),
            (36, 3, 14, struct.pack("<Q", 0)),
            (57, 3, 14, struct.pack("<Q", 1)),
            (71, 1, 33, b"demo.helper"),
            (120, 1, 34, b"demo.entry"),
        ):
            kind, ty, start, size = operand_rows[operand_id]
            self.assertEqual((kind, ty, content[start:start + size]), (tag, type_id, payload))
        self.assertEqual(operand_rows[95], (4, 32, 9, 0))
        self.assertEqual(tuple(content[start:start + size] for start, size in PAIR.iter_unpack(files)),
                         (b"helper.kova", b"entry.kova"))

        insts = tuple(INST.iter_unpack(inst_data))
        self.assertEqual(len(insts), 29)
        self.assertEqual(insts[0], (14, 0, NONE, NONE, 0, 4, 0, 1, 0))
        self.assertEqual(insts[6], (3, 0, 6, 14, 57, 0, 0, 7, 0))
        self.assertEqual(insts[18], (13, 0, 4, 14, 56, 2, 0, 5, 0))
        self.assertEqual(insts[20], (13, 0, 6, 14, 63, 2, 0, 7, 0))
        self.assertEqual(insts[21], (15, 0, 7, 31, 65, 2, 0, 8, 0))
        words = tuple(value for value, in U32.iter_unpack(extra))
        self.assertEqual(words[:4], (35, 2, 36, 1))  # Switch selector, default, case and block.
        self.assertEqual(words[56:58], (71, 89))     # Direct call.
        self.assertEqual(words[63:65], (95, 96))   # Indirect call.
        self.assertEqual(words[65:67], (97, 98))   # Aggregate fields.
        for pod in pods:
            self.assertEqual(pod[-1], body_digest(pod, insts, operand_rows, words, edge_rows, content))

    def test_decoder_rejects_malformed_files(self):
        sections = read_kpir(self.data)
        pod_offset, inst_offset, extra_offset = (sections[i][0] for i in (0, 1, 6))
        content_offset, content = sections[8]
        padding = content_offset + len(content)
        cases = (
            ("magic", 0, b"X", False, 10),
            ("version", 4, b"\xff", False, 11),
            ("size", 8, b"\0" * 8, False, 12),
            ("reserved", 28, b"\x01", False, 12),
            ("unaligned section", 72, struct.pack("<Q", pod_offset + 1), True, 12),
            ("section count overflow", 80, b"\xff" * 8, True, 12),
            ("nonzero alignment padding", padding, b"\xff", True, 12),
            ("checksum", extra_offset, b"\xfe", False, 13),
            ("out-of-bounds operand", extra_offset, U32.pack(NONE), True, 14),
            ("invalid opcode", inst_offset, b"\xff\xff", True, 14),
            ("decl span", pod_offset + POD.size + 40, U32.pack(NONE - 1), True, 14),
            ("body digest", pod_offset + 56, b"\0" * 32, True, 15),
        )
        env = dict(self.env, KOVA_KPIR_FIXTURE_MODE="decode")
        input_file = self.directory / "input.kpir"
        input_file.write_bytes(self.data)
        self.command(self.fixture, env=env)
        for name, offset, replacement, repair_checksum, status in cases:
            with self.subTest(name=name):
                data = bytearray(self.data)
                data[offset:offset + len(replacement)] = replacement
                if repair_checksum:
                    data[32:64] = blake3_256(data[64:])
                input_file.write_bytes(data)
                self.command(self.fixture, env=env, status=status)
        input_file.write_bytes(self.data[:-1])
        self.command(self.fixture, env=env, status=12)

    def test_decoder_bounds_aliased_extra_and_hash_expansion(self):
        sections = [bytearray(data) for _, data in read_kpir(self.data)]
        env = dict(self.env, KOVA_KPIR_FIXTURE_MODE="decode")
        input_file = self.directory / "input.kpir"

        def make_file(parts):
            offset = HEADER.size + SECTION.size * len(parts)
            directory = bytearray()
            payload = bytearray()
            for i, (stride, part) in enumerate(zip(STRIDES, parts)):
                directory += SECTION.pack(i + 1, stride, offset, len(part) // stride)
                padded = part + bytes(-len(part) % 8)
                payload += padded
                offset += len(padded)
            covered = directory + payload
            return HEADER.pack(b"KPIR", 1, HEADER.size, offset, HEADER.size, 9, 0,
                               blake3_256(covered)) + covered

        # Preserve the first pod and its extra words. The second pod's
        # aggregates all reference the same appended range of literal operands.
        operand_rows = tuple(OPERAND.iter_unpack(sections[2]))
        literal_id = next(i for i, row in enumerate(operand_rows) if row[0] == 3)
        literal_type = operand_rows[literal_id][1]

        def repeated(count, words):
            parts = [bytearray(part) for part in sections]
            pod = list(POD.unpack_from(parts[0], POD.size))
            start = pod[2]
            pod[3] = count
            POD.pack_into(parts[0], POD.size, *pod)
            extra_start = len(parts[6]) // U32.size
            aggregate = INST.pack(15, 0, 0, literal_type, extra_start, words, 0, NONE, 0)
            parts[1] = parts[1][:start * INST.size] + aggregate * count
            parts[6] += U32.pack(literal_id) * words
            return parts

        input_file.write_bytes(make_file(repeated(1, 1000)))
        self.command(self.fixture, env=env, status=15)
        parts = repeated(1050, 1000)
        input_file.write_bytes(make_file(parts))
        self.command(self.fixture, env=env, status=17)

        # Stay below the extra-word budget while repeatedly expanding a large
        # type identity. This exercises the independent cumulative byte cap.
        parts = repeated(800, 3)
        OPERAND.pack_into(parts[2], literal_type * OPERAND.size, 2, NONE, len(parts[8]), 30000)
        parts[8] += bytes(30000)
        input_file.write_bytes(make_file(parts))
        self.command(self.fixture, env=env, status=17)

    def test_static_c_layout(self):
        header = self.directory / "pir-layout.h"
        self.command(self.compiler, "emit-header", self.source, "-o", header)
        layouts = {
            "PirSpan8": (8, {"line": 0, "column": 4, "file_id": 6}),
            "PirOperand": (16, dict(zip("kind type_id lo hi".split(), range(0, 16, 4)))),
            "PirInst": (32, {"opcode": 0, "flags": 2, **dict(zip(
                "result_id type_id op0 op1 op2 span_id scope_id".split(), range(4, 32, 4)
            ))}),
            "PirEdge": (8, {"from_block": 0, "to_block": 4}),
            "PirScope": (8, {"parent_id": 0, "span_id": 4}),
            "PirFile": (8, {"start": 0, "len": 4}),
            "PirDigest": (32, {"word0": 0, "word1": 8, "word2": 16, "word3": 24}),
            "PirPod": (88, {**dict(zip(
                ("symbol_id signature_id insts_start insts_len spans_start spans_len edges_start edges_len "
                 "scopes_start scopes_len decl_span_id scope_id").split(), range(0, 48, 4)
            )), "effect_mask": 48, "body_blake3": 56}),
            "PirModule": (8, {"storage": 0}),
        }
        source = ['#include "pir-layout.h"']
        for name, (size, fields) in layouts.items():
            source.append(f'_Static_assert(sizeof({name}) == {size}, "{name} size");')
            for field, offset in fields.items():
                source.append(f'_Static_assert(offsetof({name}, {field}) == {offset}, "{name}.{field}");')
        layout = self.directory / "layout.c"
        layout.write_text("\n".join(source) + "\n", encoding="utf-8")
        configured = os.environ.get("KOVA_TEST_CC")
        if configured:
            c_compiler = [configured]
        elif os.environ.get("CC"):
            c_compiler = shlex.split(os.environ["CC"], posix=os.name != "nt")
        else:
            c_compiler = [shutil.which("cc") or shutil.which("clang") or shutil.which("cl") or "cc"]
        if Path(c_compiler[0]).stem.lower() in {"cl", "clang-cl"}:
            self.command(*c_compiler, "/nologo", "/std:c11", "/Zs", layout)
        else:
            self.command(*c_compiler, "-std=c11", "-fsyntax-only", layout)


if __name__ == "__main__":
    unittest.main()
