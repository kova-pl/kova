"""Black-box migration of tests/test_wasm_size_timings.cpp.

The source test links ``keel_build`` and calls the size and timing helpers
directly.  This migration uses the public compiler and its supported JSON
reporting surfaces:

* ``keelc wasm size <file|dir> --json`` for WASM artifacts and import maps;
* ``keelc build ... --timings --json`` for phase, CGU and wall timing;
* ``keelc build ... --timings --timings-chrome`` for Chrome trace output.

Run from the repository root after building keelc:

    python3 tests/migrated_l3/test_wasm_size_timings.py [compiler]

The compiler argument may also be supplied through ``KEELC``.  Every case
uses a private temporary directory for project sources, caches and artifacts.
Assertions below cite the corresponding source line.  Cases that require an
internal C++ API with no CLI-observable equivalent are reported as coverage gaps.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
MKDIR_SOURCE = ROOT / "examples/wasm_split_demo"
EMPTY_WASM = b"\0asm\x01\0\0\0"
HEADER_BYTES = 8
SOURCE_TOP_N = 5
CLI_TOP_N = 10
SOURCE = "tests/test_wasm_size_timings.cpp"


def source_ref(line: int, note: str = "") -> str:
    text = f"{SOURCE}:{line}"
    return f"{text}: {note}" if note else text


COVERAGE_GAPS = (
    source_ref(
        102,
        "The JSON report exposes section and function byte totals but not absolute "
        "section/body offsets; framing is independently parsed from the artifact and "
        "cross-checked against those totals.",
    ),
    source_ref(
        156,
        "The exact synthetic matching sidecar and BLAKE3 fingerprint are internal; "
        "the migration instead builds a real traced sidecar, checks automatic and "
        "explicit attribution, then appends to a copied artifact and checks rejection.",
    ),
    source_ref(
        219,
        "The source injects a size + 23 gzip callback. The CLI uses its exact gzip "
        "compressor for local chunks, so the synthetic callback result and size-only "
        "quantity are not observable.",
    ),
    source_ref(
        253,
        "The source requests top_n=5 and gzip unmeasured; the CLI has no top-n or "
        "gzip-disable option, so it reports 10 functions and always measures gzip. "
        "The first 5 entries are checked against independently sorted module bodies.",
    ),
    source_ref(
        293,
        "The source disables top-N with top_n=0 and rejects a stale sidecar from the "
        "real-trace path. The CLI has no top-n override; stale-sidecar rejection is "
        "covered by the dedicated sidecar case.",
    ),
    source_ref(
        300,
        "Human headers and table rows are checked. Exact column padding is an "
        "ostringstream detail rather than a public format guarantee.",
    ),
    source_ref(
        306,
        "The source injects a stored-DEFLATE gzip callback and compares each layered "
        "chunk to it. The CLI uses its own exact gzip compressor, so per-chunk "
        "callback equality is not observable; aggregate CLI gzip sums are checked.",
    ),
    source_ref(
        390,
        "The source only asserts that four malformed inputs throw; CLI rejection with a "
        "nonempty diagnostic is the observable equivalent. Exception identity and parser "
        "internals are not exposed.",
    ),
    source_ref(
        401,
        "BuildTimingsReport::now_us, finish_at validation, exact synthetic phase "
        "totals, span ordering, and recording overflow are C++ API behavior with no "
        "CLI observation; real telemetry is checked structurally.",
    ),
    source_ref(
        438,
        "The CLI does not expose the round-trip identity of a constructed C++ "
        "BuildTimingsReport or reconstructed span ordering.",
    ),
    source_ref(
        456,
        "Chrome event count, wall duration, pid/thread, span fields and containment are "
        "checked against the same invocation. Equality with a restored synthetic report "
        "remains internal.",
    ),
    source_ref(
        475,
        "Default empty-report wall clock, cache_hit_pct for 0/0 and overflow rejection of "
        "record_cgus/record_span cannot be injected through the build CLI.",
    ),
)


def keelc_candidates():
    override = os.environ.get("KEELC")
    if override:
        yield Path(override)
    for name in ("keelc", "keelc.exe"):
        for base in (
            ROOT / "build/macos-arm64-release",
            ROOT / "build/macos-arm64-debug",
            ROOT / "build/linux-x64-release",
            ROOT / "build/linux-x64-debug",
            ROOT / "build",
        ):
            yield base / name
    yield Path(shutil.which("keelc") or "")


def locate_keelc(explicit: Path | None = None) -> Path:
    candidates = [explicit] if explicit else []
    candidates.extend(keelc_candidates())
    for candidate in candidates:
        if candidate and candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    raise FileNotFoundError(
        "keelc was not found; pass the compiler path or set KEELC to the "
        "macos-arm64-release build output"
    )


def run(compiler: Path, work: Path, *args: str, timeout: int = 300):
    env = {
        **os.environ,
        "LC_ALL": "C",
        "TMPDIR": str(work / "tmp"),
        "TMP": str(work / "tmp"),
        "TEMP": str(work / "tmp"),
        "KEEL_GLOBAL_CACHE_DIR": str(work / "keel-cache"),
        "KEEL_LOCAL_CACHE_DIR": str(work / "keel-local-cache"),
    }
    (work / "tmp").mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [str(compiler), *args],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def checked(compiler: Path, work: Path, *args: str, timeout: int = 300):
    result = run(compiler, work, *args, timeout=timeout)
    if result.returncode:
        raise AssertionError(
            f"keelc {' '.join(args)} exited {result.returncode}\n"
            f"{result.stdout[-4000:]}{result.stderr[-8000:]}"
        )
    return result


def size_report(compiler: Path, work: Path, target: Path, *extra: str) -> dict:
    result = checked(
        compiler,
        work,
        "wasm",
        "size",
        str(target),
        "--json",
        *extra,
        timeout=120,
    )
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise AssertionError(f"invalid size JSON: {result.stdout[-2000:]}") from error
    if not isinstance(report, dict):
        raise AssertionError("size report is not a JSON object")
    return report


def read_counts(value: object, label: str) -> dict[str, int]:
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and type(count) is int and count >= 0
        for key, count in value.items()
    ):
        raise AssertionError(f"{label} is not a byte-count object: {value!r}")
    return value


def require_report_shape(testcase: unittest.TestCase, report: dict) -> None:
    testcase.assertEqual(report.get("schema"), "keel.wasm-size.v1")
    for key in ("raw_bytes", "initial_raw_bytes"):
        testcase.assertIs(type(report.get(key)), int, report)
        testcase.assertGreaterEqual(report[key], 0, report)
    testcase.assertIn("gzip_bytes", report)
    testcase.assertIsInstance(report.get("chunks"), list, report)
    testcase.assertIsInstance(report.get("external_urls"), list, report)
    testcase.assertIsInstance(report.get("largest_functions"), list, report)
    for key in ("sections", "layers", "packages"):
        read_counts(report.get(key), key)


def wasm_sections(data: bytes) -> list[tuple[int, int, int, int]]:
    """Return ``(id, payload offset, payload size, raw size)`` for core sections."""
    if not data.startswith(EMPTY_WASM):
        raise AssertionError("invalid WASM preamble")

    def leb(position: int) -> tuple[int, int]:
        value = 0
        for shift in range(0, 29, 7):
            if position >= len(data):
                raise AssertionError("truncated LEB128")
            byte = data[position]
            position += 1
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value, position
        raise AssertionError("LEB128 overflow")

    sections = []
    position = len(EMPTY_WASM)
    while position < len(data):
        start = position
        section_id = data[position]
        position += 1
        size, payload_start = leb(position)
        if payload_start + size > len(data):
            raise AssertionError("section extends past the module")
        end = payload_start + size
        sections.append((section_id, payload_start, size, end - start))
        position = payload_start + size
    return sections


def section_by_id(data: bytes, wanted: int) -> tuple[int, int, int, int]:
    for section in wasm_sections(data):
        if section[0] == wanted:
            return section
    raise AssertionError(f"missing core section {wanted}")


def function_bodies(data: bytes, imported_functions: int) -> list[tuple[int, int, int, int]]:
    """Independently walk the code section and return index/body-offset/size/type."""
    _, payload_start, size, _ = section_by_id(data, 10)
    end = payload_start + size

    def leb(position: int) -> tuple[int, int]:
        value = 0
        for shift in range(0, 29, 7):
            byte = data[position]
            position += 1
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value, position
        raise AssertionError("LEB128 overflow")

    count, position = leb(payload_start)
    bodies = []
    for ordinal in range(count):
        body_size, position = leb(position)
        body_offset = position
        if body_offset + body_size > end:
            raise AssertionError("function body extends past the code section")
        bodies.append((imported_functions + ordinal, body_offset, body_size, body_offset + body_size))
        position += body_size
    if position != end:
        raise AssertionError("trailing bytes in the code section")
    return bodies


class WasmReader:
    """Small mirror of keel::build::wasm_size_detail::Reader for CLI verification."""

    def __init__(self, data: bytes, offset: int = 0, base: int = 0):
        self.data = data
        self.offset = offset
        self.base = base

    def empty(self) -> bool:
        return self.offset >= len(self.data)

    def take(self, count: int) -> bytes:
        if count > len(self.data) - self.offset:
            raise AssertionError("truncated field")
        result = self.data[self.offset:self.offset + count]
        self.offset += count
        return result

    def byte(self) -> int:
        return self.take(1)[0]

    def next_is(self, value: int) -> bool:
        return not self.empty() and self.data[self.offset] == value

    def leb(self, bits: int, signed: bool = False) -> int:
        value = 0
        for shift in range(0, bits, 7):
            digit = self.byte()
            if bits - shift <= 7:
                used = (1 << (bits - shift)) - 1
                excess = 0x7F & ~used
                sign = signed and bool(digit & ((used + 1) >> 1))
                if digit & 0x80 or digit & excess != (excess if sign else 0):
                    raise AssertionError("LEB128 overflow")
            value |= (digit & 0x7F) << shift
            if not digit & 0x80:
                return value
        raise AssertionError("unterminated LEB128")

    def u32(self) -> int:
        return self.leb(32)

    def name(self) -> str:
        raw = self.take(self.u32())
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise AssertionError(f"invalid UTF-8 name: {error}") from error

    def finish(self) -> None:
        if not self.empty():
            raise AssertionError("unexpected trailing section bytes")

    def skip(self) -> None:
        self.offset = len(self.data)

    def slice(self, count: int) -> "WasmReader":
        start = self.offset
        payload = self.take(count)
        return WasmReader(payload, 0, self.base + start)


def ref_type(reader: WasmReader, kind: int) -> None:
    if kind in (0x63, 0x64):
        reader.leb(33, True)
    elif kind < 0x69 or kind > 0x74:
        raise AssertionError("invalid reference type")


def value_type(reader: WasmReader) -> None:
    kind = reader.byte()
    if kind < 0x7B or kind > 0x7F:
        ref_type(reader, kind)


def limits(reader: WasmReader, memory: bool) -> None:
    flags = reader.byte()
    if flags & ~(0xF if memory else 0x5):
        raise AssertionError("unsupported limits flags")
    bits = 64 if flags & 4 else 32
    reader.leb(bits)
    if flags & 1:
        reader.leb(bits)
    if flags & 8:
        reader.u32()


def constant_expression(reader: WasmReader) -> None:
    while True:
        opcode = reader.byte()
        if opcode == 0x0B:
            return
        if opcode in (0x23, 0xD2):
            reader.u32()
        elif opcode == 0x41:
            reader.leb(32, True)
        elif opcode == 0x42:
            reader.leb(64, True)
        elif opcode == 0x43:
            reader.take(4)
        elif opcode == 0x44:
            reader.take(8)
        elif opcode in (0x6A, 0x6B, 0x6C, 0x7C, 0x7D, 0x7E):
            pass
        elif opcode == 0xD0:
            reader.leb(33, True)
        elif opcode == 0xFD:
            if reader.u32() != 12:
                raise AssertionError("unsupported SIMD initializer")
            reader.take(16)
        elif opcode == 0xFB:
            code = reader.u32()
            if code in (0, 1, 6, 7):
                reader.u32()
            elif code == 8:
                reader.u32()
                reader.u32()
            elif code not in (26, 27, 28):
                raise AssertionError("unsupported GC initializer")
        else:
            raise AssertionError("unsupported initializer instruction")


def parse_wasm_structure(data: bytes) -> dict:
    """Return the structural fields the source assertions need."""
    if data[:8] != EMPTY_WASM:
        raise AssertionError("invalid magic or core version")
    reader = WasmReader(data, 8)
    result = {
        "raw_bytes": len(data),
        "sections": [],
        "imported_functions": 0,
        "exports": [],
        "function_names": {},
        "functions": [],
        "dylink_memory": None,
        "dylink_needed": [],
        "start_function": None,
    }
    function_types = []
    data_count = None
    data_segments = 0
    previous = 0

    def names(section):
        while not section.empty():
            subsection_id = section.byte()
            size = section.u32()
            subsection = section.slice(size)
            if subsection_id == 1:
                for _ in range(subsection.u32()):
                    index = subsection.u32()
                    result["function_names"].setdefault(index, subsection.name())
            else:
                subsection.skip()
            subsection.finish()

    def dylink(section):
        while not section.empty():
            subsection_id = section.byte()
            size = section.u32()
            subsection = section.slice(size)
            if subsection_id == 1:
                result["dylink_memory"] = tuple(subsection.u32() for _ in range(4))
            elif subsection_id == 2:
                for _ in range(subsection.u32()):
                    result["dylink_needed"].append(subsection.name())
            else:
                subsection.skip()
            subsection.finish()

    while not reader.empty():
        start = reader.offset
        section_id = reader.byte()
        if section_id >= 14:
            raise AssertionError("unknown core section ID")
        order = (0, 1, 2, 3, 4, 5, 7, 8, 9, 10, 12, 13, 11, 6)
        if section_id:
            if order[section_id] <= previous:
                raise AssertionError("out-of-order or duplicate section")
            previous = order[section_id]
        size = reader.u32()
        section = reader.slice(size)
        names_list = ("custom", "type", "import", "function", "table", "memory", "global", "export",
                      "start", "element", "code", "data", "data_count", "tag")
        section_name = names_list[section_id]
        if section_id == 0:
            custom_name = section.name()
            section_name += ":" + custom_name
            if custom_name == "name":
                names(section)
            elif custom_name == "dylink.0":
                dylink(section)
            else:
                section.skip()
        elif section_id == 1:
            parse_type_section(section)
        elif section_id == 2:
            for _ in range(section.u32()):
                section.name()
                section.name()
                kind = section.byte()
                if kind == 0:
                    section.u32()
                    result["imported_functions"] += 1
                elif kind == 1:
                    ref_type(section, section.byte())
                    limits(section, False)
                elif kind == 2:
                    limits(section, True)
                elif kind == 3:
                    value_type(section)
                    section.byte()
                elif kind == 4:
                    if section.byte() != 0:
                        raise AssertionError("unsupported tag attribute")
                    section.u32()
                else:
                    raise AssertionError("invalid import kind")
        elif section_id == 3:
            for _ in range(section.u32()):
                function_types.append(section.u32())
        elif section_id == 4:
            for _ in range(section.u32()):
                initialized = section.next_is(0x40)
                if initialized:
                    section.byte()
                    if section.byte() != 0:
                        raise AssertionError("invalid table initializer prefix")
                ref_type(section, section.byte())
                limits(section, False)
                if initialized:
                    constant_expression(section)
        elif section_id == 5:
            for _ in range(section.u32()):
                limits(section, True)
        elif section_id == 6:
            for _ in range(section.u32()):
                value_type(section)
                section.byte()
                constant_expression(section)
        elif section_id == 7:
            for _ in range(section.u32()):
                name = section.name()
                kind = section.byte()
                if kind > 4:
                    raise AssertionError("invalid export kind")
                result["exports"].append((name, kind, section.u32()))
        elif section_id == 8:
            result["start_function"] = section.u32()
        elif section_id == 9:
            for _ in range(section.u32()):
                flags = section.u32()
                if flags > 7:
                    raise AssertionError("invalid element segment flags")
                active = not (flags & 1)
                explicit_table = active and (flags & 2)
                if explicit_table:
                    section.u32()
                if active:
                    constant_expression(section)
                if flags & 4:
                    if flags != 4:
                        ref_type(section, section.byte())
                    for _ in range(section.u32()):
                        constant_expression(section)
                else:
                    if flags != 0 and section.byte() != 0:
                        raise AssertionError("invalid element kind")
                    for _ in range(section.u32()):
                        section.u32()
        elif section_id == 10:
            for _ in range(section.u32()):
                ordinal = len(result["functions"])
                if ordinal >= len(function_types):
                    raise AssertionError("code body has no function declaration")
                count = section.u32()
                body = section.slice(count)
                body_start = body.base
                for _ in range(body.u32()):
                    body.u32()
                    value_type(body)
                instructions = body.take(len(body.data) - body.offset)
                if not instructions or instructions[-1] != 0x0B:
                    raise AssertionError("missing function end")
                index = ordinal + result["imported_functions"]
                result["functions"].append((index, function_types[ordinal], body_start, count))
        elif section_id == 11:
            for _ in range(section.u32()):
                data_segments += 1
                flags = section.u32()
                if flags > 2:
                    raise AssertionError("invalid data segment flags")
                if flags == 2:
                    section.u32()
                if flags != 1:
                    constant_expression(section)
                section.take(section.u32())
        elif section_id == 12:
            data_count = section.u32()
        elif section_id == 13:
            for _ in range(section.u32()):
                if section.byte() != 0:
                    raise AssertionError("unsupported tag attribute")
                section.u32()
        section.finish()
        result["sections"].append((section_id, section_name, start, size, reader.offset - start))
    if len(result["functions"]) != len(function_types):
        raise AssertionError("function and code counts differ")
    if data_count is not None and data_count != data_segments:
        raise AssertionError("data count and data section differ")
    export_names = {
        index: name for name, kind, index in result["exports"] if kind == 0
    }
    result["functions"] = [
        (index, kind, offset, size,
         result["function_names"].get(index) or export_names.get(index) or f"func[{index}]")
        for index, kind, offset, size in result["functions"]
    ]
    return result


def parse_type_section(reader: WasmReader) -> None:
    def field():
        if reader.next_is(0x77) or reader.next_is(0x78):
            reader.byte()
        else:
            value_type(reader)
        if reader.byte() > 1:
            raise AssertionError("invalid mutability")

    def subtype():
        if reader.next_is(0x4F) or reader.next_is(0x50):
            reader.byte()
            for _ in range(reader.u32()):
                reader.u32()
        kind = reader.byte()
        if kind == 0x5E:
            field()
        elif kind == 0x5F:
            for _ in range(reader.u32()):
                field()
        elif kind == 0x60:
            for _ in range(2):
                for _ in range(reader.u32()):
                    value_type(reader)
        else:
            raise AssertionError("unsupported type definition")

    for _ in range(reader.u32()):
        if reader.next_is(0x4E):
            reader.byte()
            for _ in range(reader.u32()):
                subtype()
        else:
            subtype()


def read_source_metadata(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise AssertionError(f"cannot read trace symbols {path}: {error}") from error


class WasmSizeTimingsTests(unittest.TestCase):
    compiler: Path
    work: Path
    _directory = None

    @classmethod
    def setUpClass(cls):
        cls._directory = tempfile.TemporaryDirectory(prefix="keel-wasm-size-timings-")
        cls.work = Path(cls._directory.name)
        cls.compiler = locate_keelc(getattr(cls, "compiler", None))

    @classmethod
    def tearDownClass(cls):
        if cls._directory:
            cls._directory.cleanup()
            cls._directory = None

    def new_work(self, name: str) -> Path:
        directory = self.work / name
        directory.mkdir(parents=True)
        (directory / "tmp").mkdir()
        return directory

    def assert_sections(self, testcase, data: bytes, *, file_size: int | None = None) -> list[tuple[int, int, int, int]]:
        # tests/test_wasm_size_timings.cpp:102-110.
        if file_size is None:
            file_size = len(data)
        sections = wasm_sections(data)
        previous = HEADER_BYTES
        for section in sections:
            start = section[1] - (section[3] - section[2])
            testcase.assertEqual(start, previous, "section offsets are not contiguous")
            testcase.assertGreater(section[3], section[2], "section header must count toward raw bytes")
            previous += section[3]
        testcase.assertEqual(previous, file_size, "raw sections plus preamble should equal file size")
        testcase.assertEqual(len(data), file_size, "module bytes differ from the artifact size")
        return sections

    def test_section_framing_name_fallback_and_malformed_input(self):
        """Mirror tests/test_wasm_size_timings.cpp:102-110 and 119-154, 379-399."""
        work = self.new_work("framing")
        edge = work / "edge.wasm"

        data = bytearray(EMPTY_WASM)

        def section(section_id: int, payload: bytes):
            self.assertLess(len(payload), 128)
            data.append(section_id)
            data.append(len(payload))
            data.extend(payload)

        section(0, bytes([8, *b"dylink.0", 1, 4, 2, 1, 0, 0, 2, 5, 1, 3, *b"dep"]))
        section(1, bytes([1, 0x60, 0, 0]))
        section(2, bytes([1, 1, ord("m"), 1, ord("i"), 0, 0]))
        section(3, bytes([2, 0, 0]))
        section(4, bytes([1, 0x70, 0, 2]))
        section(5, bytes([1, 0, 1]))
        section(6, bytes([1, 0x7F, 0, 0x41, 0x0B, 0x0B]))
        section(7, bytes([1, 4, *b"show", 0, 2]))
        section(8, bytes([1]))
        section(9, bytes([1, 0, 0x41, 0, 0x0B, 2, 0, 1]))
        section(12, bytes([2]))
        section(10, bytes([2, 0x82, 0, 0, 0x0B, 5, 0, 0x41, 0x0B, 0x1A, 0x0B]))
        section(11, bytes([2, 0, 0x41, 0, 0x0B, 2, 0xAB, 0xCD, 1, 1, 0xEF]))
        section(0, bytes([4, *b"name", 1, 8, 1, 1, 5, *b"boot!"]))
        edge.write_bytes(data)

        report = size_report(self.compiler, work, edge)
        require_report_shape(self, report)
        structure = parse_wasm_structure(bytes(data))
        self.assert_sections(self, bytes(data))
        self.assertEqual(sum(report["sections"].values()), len(data))
        self.assertEqual(report["sections"].get("header"), HEADER_BYTES)
        data_count = section_by_id(bytes(data), 12)
        self.assertEqual(report["sections"].get("data_count"), data_count[3])
        code = section_by_id(bytes(data), 10)
        self.assertEqual(report["sections"].get("code"), code[3])

        # tests/test_wasm_size_timings.cpp:119-154: dylink, start and padded bodies.
        self.assertEqual(structure["dylink_needed"], ["dep"])
        self.assertIsNotNone(structure["dylink_memory"])
        self.assertEqual(structure["dylink_memory"][0], 2)
        self.assertEqual(structure["start_function"], 1)
        bodies = function_bodies(bytes(data), structure["imported_functions"])
        self.assertEqual(
            [(body[0], body[1], body[2]) for body in bodies],
            [(fn[0], fn[2], fn[3]) for fn in structure["functions"]],
        )
        self.assertEqual(
            [(fn[0], fn[3], fn[4]) for fn in structure["functions"]],
            [(1, 2, "boot!"), (2, 5, "show")],
        )
        self.assertEqual([item["name"] for item in report["largest_functions"]], ["show", "boot!"])
        self.assertEqual([item["index"] for item in report["largest_functions"]], [2, 1])
        self.assertEqual([item["raw_bytes"] for item in report["largest_functions"]], [5, 2])
        self.assertEqual(report["layers"], {"L2": len(data)})
        self.assertEqual(report["packages"], {"edge": len(data)})
        self.assertEqual(report["raw_bytes"], len(data))
        self.assertEqual(report["initial_raw_bytes"], len(data))

        malformed = {
            "version": bytes(data[:4]) + b"\x02" + bytes(data[5:]),
            "opcode": bytes(data[:-1]) + b"\xFF",
            "truncated": bytes(data[:-1]),
            "leb": EMPTY_WASM + b"\x01\x80\x80\x80\x80\x10",
        }
        for name, payload in malformed.items():
            with self.subTest(name=name):
                path = work / f"malformed-{name}.wasm"
                path.write_bytes(payload)
                result = run(self.compiler, work, "wasm", "size", str(path), "--json", timeout=60)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertTrue(result.stderr.strip(), "parser rejection has no diagnostic")

    def test_build_timings_json_table_and_chrome_trace_round_trip(self):
        """Mirror tests/test_wasm_size_timings.cpp:401-483 through build telemetry."""
        work = self.new_work("timings")
        source = work / "timings.keel"
        source.write_text("fn main() -> i64 { return 42 }\n", encoding="utf-8")
        output = work / "timings.wasm"
        trace = work / "timings-trace.json"
        phases = ("parse", "sema", "hir", "ir_lower", "kir_deserialize", "llvm_lower", "llvm_codegen", "lld_link")

        result = checked(
            self.compiler,
            work,
            "build",
            str(source),
            "--target=wasm32-unknown-unknown",
            "--timings",
            "--json",
            "--timings-chrome",
            str(trace),
            "-o",
            str(output),
        )
        try:
            timing = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise AssertionError(f"invalid timing JSON: {result.stdout[-2000:]}") from error

        self.assertEqual(timing.get("schema"), "keel.build-timings.v1")
        for name in phases:
            value = timing.get(f"{name}_us")
            self.assertIs(type(value), int, f"{name}_us")
            self.assertGreaterEqual(value, 0)
        for name in ("total_wall_us", "cgu_total", "cgu_hits", "cgu_misses"):
            value = timing.get(name)
            self.assertIs(type(value), int, name)
            self.assertGreaterEqual(value, 0)
        self.assertEqual(timing["cgu_total"], timing["cgu_hits"] + timing["cgu_misses"])
        self.assertEqual(timing["cache_hit_pct"], 0.0 if not timing["cgu_total"] else
                         timing["cgu_hits"] / timing["cgu_total"] * 100.0)
        self.assertIsInstance(timing.get("spans"), list)

        # tests/test_wasm_size_timings.cpp:441-454: headings, phase rows and cache summary.
        human = checked(
            self.compiler,
            work,
            "build",
            str(source),
            "--target=wasm32-unknown-unknown",
            "--timings",
            "-o",
            str(work / "timings-human.wasm"),
        ).stderr
        lines = human.splitlines()
        self.assertTrue(lines, human)
        self.assertIn("Compiler phase", lines[0])
        self.assertIn("Time (us)", lines[0])
        human_phases = {}
        for index, name in enumerate(phases, 1):
            row = lines[index].split()
            self.assertGreaterEqual(len(row), 2, human)
            self.assertEqual(row[0], name)
            human_phases[name] = int(row[1])
        for name in phases:
            self.assertIs(type(human_phases[name]), int)
            self.assertGreaterEqual(human_phases[name], 0)
        wall_row = lines[len(phases) + 1].split()
        self.assertEqual(wall_row[0], "Total")
        self.assertEqual(wall_row[1], "wall")
        self.assertTrue(wall_row[2].isdigit())
        cache_row = lines[len(phases) + 2]
        match = re.fullmatch(
            r"CGU cache  (\d+)/(\d+) hits  \|  (\d+) misses  \|  ([0-9.]+)% hit",
            cache_row,
        )
        self.assertIsNotNone(match, cache_row)
        hits, total, misses, percent = match.groups()
        self.assertEqual(int(hits), int(total) - int(misses))
        expected = 0.0 if int(total) == 0 else int(hits) / int(total) * 100.0
        self.assertEqual(percent, f"{expected:.1f}")

        # tests/test_wasm_size_timings.cpp:456-472: one wall event then every span.
        try:
            chrome = json.loads(trace.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise AssertionError(f"cannot read Chrome trace: {error}") from error
        events = chrome.get("traceEvents")
        self.assertIsInstance(events, list)
        self.assertEqual(len(events), len(timing["spans"]) + 1)
        wall = events[0]
        self.assertEqual(wall.get("cat"), "build")
        self.assertEqual(wall.get("ts"), 0)
        self.assertEqual(wall.get("dur"), timing["total_wall_us"])
        for event, span in zip(events[1:], timing["spans"]):
            self.assertEqual(event.get("ph"), "X")
            self.assertEqual(event.get("pid"), 1)
            self.assertEqual(event.get("tid"), span["thread_id"])
            self.assertEqual(event.get("name"), span["name"])
            self.assertEqual(event.get("cat"), span["cat"])
            self.assertEqual(event.get("ts"), span["ts_us"])
            self.assertEqual(event.get("dur"), span["dur_us"])
            self.assertLessEqual(event["ts"] + event["dur"], wall["dur"])

        self.assertGreater(timing["total_wall_us"], 0)
        self.assertTrue(output.is_file(), "timings run did not retain its build artifact")

    def test_matching_and_stale_wasm_trace_sidecars(self):
        """Mirror tests/test_wasm_size_timings.cpp:156-181 and 182-189."""
        work = self.new_work("sidecars")
        wasm = work / "trace.wasm"
        demo = work / "demo"
        shutil.copytree(MKDIR_SOURCE, demo, dirs_exist_ok=True)

        checked(
            self.compiler,
            demo,
            "build",
            "src/main.keel",
            "--target=wasm32-unknown-unknown",
            "-Oz",
            "--wasm-trace",
            "--wasm-debug",
            "-o",
            str(wasm),
        )
        sidecar = Path(str(wasm) + ".symbols.json")
        self.assertTrue(sidecar.is_file(), "traced build did not emit its sidecar")

        metadata = read_source_metadata(sidecar)
        self.assertEqual(metadata.get("schema"), "keel.wasm-trace-symbols.v1")
        self.assertEqual(metadata.get("entry"), "split_demo")
        self.assertTrue(metadata.get("build_id"))

        report = size_report(self.compiler, work, wasm)
        require_report_shape(self, report)
        self.assertEqual(report["chunks"][0]["package"], "split_demo")
        self.assertGreater(report["packages"].get("editor", 0), 0)
        self.assertEqual(report["raw_bytes"], wasm.stat().st_size)

        # The CLI's automatic sidecar lookup must also accept an explicit --symbols.
        explicit = size_report(self.compiler, work, wasm, "--symbols", str(sidecar))
        self.assertEqual(explicit, report)

        # tests/test_wasm_size_timings.cpp:143-164: a copy whose artifact no longer
        # matches the sidecar is rejected, both by automatic and explicit lookup.
        stale_work = self.new_work("stale-sidecar")
        stale_wasm = stale_work / wasm.name
        stale_sidecar = Path(str(stale_wasm) + ".symbols.json")
        shutil.copyfile(wasm, stale_wasm)
        shutil.copyfile(sidecar, stale_sidecar)
        with stale_wasm.open("ab") as artifact:
            artifact.write(b"\x00\x01\x00")
        for extra in ((), ("--symbols", str(stale_sidecar))):
            result = run(
                self.compiler,
                stale_work,
                "wasm",
                "size",
                str(stale_wasm),
                "--json",
                *extra,
            )
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("WASM trace sidecar build_id mismatch", result.stderr)

    def test_mapped_eager_and_lazy_wasm_chunk_layers(self):
        """Mirror tests/test_wasm_size_timings.cpp:191-217."""
        work = self.new_work("layers")
        for name in (
            "entry.0123456789abcdef.wasm",
            "chunk_helpers.0123456789abcdef.wasm",
            "chunk_tools_preview.0123456789abcdef.wasm",
        ):
            (work / name).write_bytes(EMPTY_WASM)
        (work / "importmap.json").write_text(json.dumps({
            "entry": "keel:app@1",
            "imports": {
                "keel:app@1": "entry.0123456789abcdef.wasm",
                "keel:chunk_helpers@2": "chunk_helpers.0123456789abcdef.wasm",
                "keel:tools.preview@3": "chunk_tools_preview.0123456789abcdef.wasm",
            },
            "preload": {"keel:app@1": ["keel:chunk_helpers@2"]},
        }), encoding="utf-8")

        report = size_report(self.compiler, work, work)
        require_report_shape(self, report)
        chunks = {chunk["package"]: chunk for chunk in report["chunks"]}
        expected = {
            "app": ("L2", True),
            "chunk_helpers": ("L1", True),
            "tools.preview": ("L2", False),
        }
        for package, (layer, initial) in expected.items():
            self.assertIn(package, chunks, report)
            self.assertEqual(chunks[package]["layer"], layer)
            self.assertEqual(chunks[package]["initial"], initial)
        self.assertEqual(report["raw_bytes"], 3 * len(EMPTY_WASM))
        self.assertEqual(report["initial_raw_bytes"], 2 * len(EMPTY_WASM))

    def test_external_wasm_chunk_urls_and_local_size_totals(self):
        """Mirror tests/test_wasm_size_timings.cpp:219-250."""
        work = self.new_work("external")
        (work / "entry.wasm").write_bytes(EMPTY_WASM)
        urls = (
            "/assets/base/runtime.wasm",
            "../assets/base/runtime.wasm",
            "nested/../../assets/base/runtime.wasm",
            "//example.org/runtime.wasm",
            "https://example.org/runtime.wasm",
            "git+ssh://example.org/runtime.wasm",
            "data:application/wasm;base64,AGFzbQEAAAA=",
        )
        for url in urls:
            with self.subTest(url=url):
                (work / "importmap.json").write_text(json.dumps({
                    "entry": "keel:app@1",
                    "imports": {
                        "keel:app@1": "nested/../entry.wasm",
                        "keel:keel_rt_core@2": url,
                    },
                    "preload": {"keel:app@1": ["keel:keel_rt_core@2"]},
                }), encoding="utf-8")
                report = size_report(self.compiler, work, work)
                require_report_shape(self, report)
                self.assertEqual(report["external_urls"], [url])
                self.assertEqual(len(report["chunks"]), 1)
                self.assertEqual(report["chunks"][0]["logical_id"], "keel:app@1")
                self.assertEqual(report["raw_bytes"], len(EMPTY_WASM))
                self.assertEqual(report["initial_raw_bytes"], len(EMPTY_WASM))
                self.assertEqual(len(report["chunks"][0]["sections"]), 1)
                self.assertEqual(report["chunks"][0]["sections"]["header"], HEADER_BYTES)
                # The CLI's gzip callback measures the actual local artifact; aggregate
                # gzip is deliberately None whenever any URL is external. The source's
                # injected size + 23 callback is a documented gap.
                self.assertIsNone(report["gzip_bytes"])
                self.assertIs(type(report["chunks"][0]["gzip_bytes"]), int)
                self.assertGreater(report["chunks"][0]["gzip_bytes"], len(EMPTY_WASM))

    def test_real_traced_webassembly_and_size_reports(self):
        """Mirror tests/test_wasm_size_timings.cpp:253-304 against the demo project."""
        work = self.new_work("real-trace")
        demo = work / "demo"
        shutil.copytree(MKDIR_SOURCE, demo, dirs_exist_ok=True)
        wasm = work / "demo.wasm"
        checked(
            self.compiler,
            demo,
            "build",
            "src/main.keel",
            "--target=wasm32-unknown-unknown",
            "-Oz",
            "--wasm-trace",
            "--wasm-debug",
            "-o",
            str(wasm),
        )
        data = wasm.read_bytes()
        report = size_report(self.compiler, work, wasm)
        require_report_shape(self, report)

        sections = self.assert_sections(self, data)
        structure = parse_wasm_structure(data)
        bodies = function_bodies(data, structure["imported_functions"])

        # tests/test_wasm_size_timings.cpp:245-259: framing, recorder hook and entry names.
        code_section = next(section for section in sections if section[0] == 10)
        code_payload = data[code_section[1]:code_section[1] + code_section[2]]
        code_reader = WasmReader(code_payload)
        self.assertEqual(code_reader.u32(), len(structure["functions"]))
        first_body_size = code_reader.u32()
        self.assertEqual(first_body_size, bodies[0][2])
        self.assertEqual(bodies[0][1], code_section[1] + code_reader.offset)
        self.assertEqual(len(bodies), len(structure["functions"]))
        self.assertEqual(bodies[-1][3], code_section[1] + code_section[2])
        self.assertEqual(
            [(body[0], body[1], body[2]) for body in bodies],
            [(fn[0], fn[2], fn[3]) for fn in structure["functions"]],
        )
        self.assertGreaterEqual(structure["imported_functions"], 1)
        self.assertTrue(
            any(name == "keel_wasm_trace_reset" and kind == 0
                for name, kind, _ in structure["exports"])
        )
        main = next((item for item in structure["exports"] if item[0] == "keel_fn_main"), None)
        self.assertIsNotNone(main, "missing exported Keel entry")
        self.assertEqual(main[1], 0)
        self.assertEqual(structure["function_names"].get(main[2]), "keel_fn_main")
        self.assertTrue(
            any(name == "keel_fn_open_editor" and size > 0
                for _, _, _, size, name in structure["functions"])
        )
        def ranked_functions():
            return sorted(structure["functions"], key=lambda fn: -fn[3])

        # tests/test_wasm_size_timings.cpp:261-270: named entry and internal functions.
        largest = report["largest_functions"]
        expected = ranked_functions()[:min(CLI_TOP_N, len(structure["functions"]))]
        self.assertEqual(len(largest), min(CLI_TOP_N, len(structure["functions"])))
        self.assertEqual(
            [(entry["index"], entry["raw_bytes"], entry["name"]) for entry in largest],
            [(fn[0], fn[3], fn[4]) for fn in expected],
        )
        self.assertGreater(report["packages"]["editor"], 0)
        self.assertGreater(report["packages"]["exporter"], 0)
        self.assertGreater(report["packages"]["split_demo"], 0)
        self.assertGreater(report["packages"]["<unattributed>"], 0)
        self.assertEqual(report["raw_bytes"], len(data))
        self.assertEqual(report["initial_raw_bytes"], len(data))
        self.assertEqual(report["layers"], {"L2": len(data)})
        self.assertEqual(sum(report["sections"].values()), len(data))
        self.assertEqual(sum(report["layers"].values()), len(data))
        self.assertEqual(sum(report["packages"].values()), len(data))
        for entry in largest:
            self.assertGreater(entry["raw_bytes"], 0)
            self.assertEqual({"path", "package", "name", "index", "raw_bytes"}, set(entry))
            self.assertLessEqual(entry["index"], 1000000)
        for left, right in zip(largest, largest[1:]):
            self.assertGreaterEqual(left["raw_bytes"], right["raw_bytes"])

        # tests/test_wasm_size_timings.cpp:261-263: source top_n=5 has no CLI option.
        self.assertEqual(SOURCE_TOP_N, 5)
        source_expected = ranked_functions()[:SOURCE_TOP_N]
        self.assertTrue(source_expected)
        self.assertEqual(
            [(entry["index"], entry["raw_bytes"], entry["name"]) for entry in largest[:SOURCE_TOP_N]],
            [(fn[0], fn[3], fn[4]) for fn in source_expected],
        )

        # tests/test_wasm_size_timings.cpp:272-287: deterministic JSON and schema.
        again = size_report(self.compiler, work, wasm)
        self.assertEqual(again, report)
        self.assertEqual(report["schema"], "keel.wasm-size.v1")
        self.assertEqual(report["sections"]["header"], HEADER_BYTES)
        self.assertIs(type(report["gzip_bytes"]), int)  # source left gzip unmeasured

        human = checked(
            self.compiler,
            work,
            "wasm",
            "size",
            str(wasm),
        ).stdout
        for label in ("Section", "Layer", "Package", "Largest functions"):
            self.assertIn(label, human)

        # tests/test_wasm_size_timings.cpp:295-298: symbols override remains loadable.
        explicit = size_report(self.compiler, work, wasm,
                               "--symbols", str(Path(str(wasm) + ".symbols.json")))
        self.assertEqual(explicit, report)

    def test_real_layered_webassembly_and_import_map(self):
        """Mirror tests/test_wasm_size_timings.cpp:306-350 against the demo project."""
        work = self.new_work("real-layered")
        demo = work / "demo"
        shutil.copytree(MKDIR_SOURCE, demo, dirs_exist_ok=True)
        output = work / "layered"
        checked(
            self.compiler,
            demo,
            "build",
            "src/main.keel",
            "--target=wasm32-unknown-unknown",
            "-Oz",
            "--wasm-chunks=layered",
            "-o",
            str(output),
        )
        map_path = output / "importmap.json"
        mapping = json.loads(map_path.read_text(encoding="utf-8"))
        entry_id = mapping["entry"]
        self.assertTrue(entry_id.startswith("keel:split_demo@"), entry_id)

        expected_startup = (output / mapping["imports"][entry_id]).stat().st_size
        for dependency in mapping["preload"][entry_id]:
            expected_startup += (output / mapping["imports"][dependency]).stat().st_size

        direct = size_report(self.compiler, work, map_path)
        directory = size_report(self.compiler, work, output)
        self.assertEqual(direct, directory)
        require_report_shape(self, directory)
        self.assertEqual(directory["initial_raw_bytes"], expected_startup)

        raw = 0
        gzip_bytes = 0
        for chunk in directory["chunks"]:
            path = output / chunk["path"]
            data = path.read_bytes()
            self.assert_sections(self, data, file_size=path.stat().st_size)
            structure = parse_wasm_structure(data)
            self.assertIsNotNone(structure["dylink_memory"])
            section_names = {
                name for _, name, _, _, _ in structure["sections"]
            }
            self.assertIn("custom:dylink.0", section_names)
            self.assertEqual(chunk["raw_bytes"], len(data))
            self.assertEqual(sum(chunk["sections"].values()), len(data))
            self.assertIn("custom:dylink.0", chunk["sections"])
            self.assertIs(type(chunk["gzip_bytes"]), int)
            self.assertGreater(chunk["gzip_bytes"], 0)
            raw += chunk["raw_bytes"]
            gzip_bytes += chunk["gzip_bytes"]
        self.assertGreater(raw, 0)
        self.assertEqual(directory["raw_bytes"], raw)
        self.assertEqual(directory["gzip_bytes"], gzip_bytes)
        self.assertEqual(sum(directory["sections"].values()), raw)
        self.assertEqual(sum(directory["layers"].values()), raw)
        self.assertEqual(sum(directory["packages"].values()), raw)
        for layer in ("L0", "L0Std", "L1", "L2"):
            self.assertGreater(directory["layers"].get(layer, 0), 0, layer)
        for package in ("split_demo", "editor", "exporter"):
            self.assertGreater(directory["packages"].get(package, 0), 0, package)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", nargs="?", type=Path)
    args, remaining = parser.parse_known_args()
    WasmSizeTimingsTests.compiler = locate_keelc(args.compiler)
    for gap in COVERAGE_GAPS:
        print(f"Coverage gap: {gap}", file=sys.stderr)
    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)
