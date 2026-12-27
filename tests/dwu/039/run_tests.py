#!/usr/bin/env python3
"""Acceptance gate for Unicode 16 grapheme segmentation and bounded NFC."""

from __future__ import annotations

from pathlib import Path
import os
import subprocess
import sys
import tempfile


sys.dont_write_bytecode = True

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parents[2]
TOOLS = ROOT / "tools" / "unicode16"
DATA = TOOLS / "data" / "16.0.0"
GRAPHEME_TEST = DATA / "auxiliary" / "GraphemeBreakTest.txt"
NORMALIZATION_TEST = DATA / "NormalizationTest.txt"
GENERATOR = ROOT / "std" / "unicode" / "text" / "generate_tables.py"
TABLES = ROOT / "std" / "unicode" / "text" / "tables.kova"
KOVA = os.environ.get("KOVA", "")
NFC_SHARD_ROWS = 1000


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def git_status() -> list[str]:
    completed = subprocess.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    check(completed.returncode == 0, f"git status failed: {completed.stderr}")
    return [line for line in completed.stdout.splitlines() if line]


def keel_environment(temporary: Path) -> dict[str, str]:
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["TMPDIR"] = str(temporary)
    return environment


def run_keel(source: Path, temporary: Path, label: str, *options: str) -> None:
    completed = subprocess.run(
        [KOVA, "run", str(source), *options],
        cwd=ROOT,
        env=keel_environment(temporary),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"{label} failed with status {completed.returncode}\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )


def render_array(name: str, values: list[int]) -> str:
    lines = [f"const {name}: [{len(values)}]i64 = ["]
    for start in range(0, len(values), 12):
        lines.append("    " + ", ".join(str(value) for value in values[start : start + 12]) + ",")
    lines.append("]")
    return "\n".join(lines)


def text_encoder(name: str, length: int) -> str:
    return f"""fn {name}(codes: [{length}]i64, offset: i64, count: i64) -> Result[String, BytesErr] {{
    let mut buffer = Bytes.new()
    defer buffer.drop()
    let mut index = 0
    while index < count {{
        let code = codes[offset + index]
        if code < 128 {{
            buffer.push_byte(builtin.lossy_to[u8](code))?
        }} else if code < 2048 {{
            buffer.push_byte(builtin.lossy_to[u8](192 + code / 64))?
            buffer.push_byte(builtin.lossy_to[u8](128 + code % 64))?
        }} else if code < 65536 {{
            buffer.push_byte(builtin.lossy_to[u8](224 + code / 4096))?
            buffer.push_byte(builtin.lossy_to[u8](128 + (code / 64) % 64))?
            buffer.push_byte(builtin.lossy_to[u8](128 + code % 64))?
        }} else {{
            buffer.push_byte(builtin.lossy_to[u8](240 + code / 262144))?
            buffer.push_byte(builtin.lossy_to[u8](128 + (code / 4096) % 64))?
            buffer.push_byte(builtin.lossy_to[u8](128 + (code / 64) % 64))?
            buffer.push_byte(builtin.lossy_to[u8](128 + code % 64))?
        }}
        index += 1
    }}
    return buffer.to_str()
}}
"""


def parse_grapheme_vectors() -> list[tuple[list[int], list[int]]]:
    first_line = GRAPHEME_TEST.read_text(encoding="utf-8").splitlines()[0]
    check("GraphemeBreakTest-16.0.0.txt" in first_line, "grapheme vectors are not Unicode 16")
    cases: list[tuple[list[int], list[int]]] = []
    for raw in GRAPHEME_TEST.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("@"):
            continue
        code_points: list[int] = []
        breaks: list[int] = []
        byte_offset = 0
        marker = ""
        for token in line.split():
            if token in {"÷", "×"}:
                marker = token
                continue
            code_point = int(token, 16)
            check(not 0xD800 <= code_point <= 0xDFFF, "surrogate in grapheme vector")
            if marker == "÷":
                breaks.append(byte_offset)
            code_points.append(code_point)
            byte_offset += len(chr(code_point).encode("utf-8"))
            marker = ""
        if marker == "÷":
            breaks.append(byte_offset)
        check(
            bool(breaks) and breaks[0] == 0 and breaks[-1] == byte_offset,
            f"invalid grapheme vector: {raw}",
        )
        cases.append((code_points, breaks))
    return cases


def grapheme_fixture(cases: list[tuple[list[int], list[int]]]) -> str:
    case_offsets: list[int] = []
    case_counts: list[int] = []
    all_codes: list[int] = []
    break_offsets: list[int] = []
    break_counts: list[int] = []
    all_breaks: list[int] = []
    for code_points, breaks in cases:
        case_offsets.append(len(all_codes))
        case_counts.append(len(code_points))
        all_codes.extend(code_points)
        break_offsets.append(len(all_breaks))
        break_counts.append(len(breaks))
        all_breaks.extend(breaks)

    arrays = "\n".join(
        [
            render_array("CASE_OFFSETS", case_offsets),
            render_array("CASE_COUNTS", case_counts),
            render_array("CODES", all_codes),
            render_array("BREAK_OFFSETS", break_offsets),
            render_array("BREAK_COUNTS", break_counts),
            render_array("BREAKS", all_breaks),
        ]
    )
    return f"""import std.unicode.text.{{graphemes}}
import std.bytes.{{Bytes, BytesErr}}

{arrays}
{text_encoder("build_text", len(all_codes))}
fn main() -> i64 {{
    let mut case = 0
    while case < {len(cases)} {{
        let text = build_text(CODES, CASE_OFFSETS[case], CASE_COUNTS[case]) catch {{ return 15 }}
        let mut cursor = graphemes(text)
        let cluster_count = BREAK_COUNTS[case] - 1
        if cursor.count() != cluster_count {{
            print_str("grapheme count mismatch at case ")
            print_i64(case)
            print_str("\\n")
            return 11
        }}
        let mut cluster = 0
        while cluster < cluster_count {{
            let Some(part) = cursor.next() else {{
                print_str("grapheme exhaustion at case ")
                print_i64(case)
                print_str("\\n")
                return 12
            }}
            let expected_start = BREAKS[BREAK_OFFSETS[case] + cluster]
            let expected_end = BREAKS[BREAK_OFFSETS[case] + cluster + 1]
            if part.cluster.start != expected_start || part.cluster.end != expected_end {{
                print_str("grapheme span mismatch at case ")
                print_i64(case)
                print_str("\\n")
                return 13
            }}
            cursor = part.rest
            cluster += 1
        }}
        match cursor.next() {{
            None => {{}},
            Some(_) => {{
                print_str("grapheme overrun at case ")
                print_i64(case)
                print_str("\\n")
                return 14
            }},
        }}
        case += 1
    }}
    return 0
}}
"""


def parse_normalization_assertions(form: str = "NFC") -> tuple[int, list[tuple[tuple[int, ...], tuple[int, ...]]]]:
    first_line = NORMALIZATION_TEST.read_text(encoding="utf-8").splitlines()[0]
    check("NormalizationTest-16.0.0.txt" in first_line, "normalization vectors are not Unicode 16")
    row_count = 0
    assertions: set[tuple[tuple[int, ...], tuple[int, ...]]] = set()
    for raw in NORMALIZATION_TEST.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("@"):
            continue
        fields = [field.strip() for field in line.split(";")]
        check(len(fields) >= 5, f"short normalization row: {raw}")
        columns = [tuple(int(token, 16) for token in field.split()) for field in fields[:5]]
        c1, c2, c3, c4, c5 = columns
        first = c2 if form == "NFC" else c3
        second = c4 if form == "NFC" else c5
        assertions.update((source, first) for source in (c1, c2, c3))
        assertions.update((source, second) for source in (c4, c5))
        row_count += 1
    return row_count, sorted(assertions)


def normalization_fixture(
    assertions: list[tuple[tuple[int, ...], tuple[int, ...]]], form: str = "NFC"
) -> str:
    input_offsets: list[int] = []
    input_counts: list[int] = []
    input_codes: list[int] = []
    expected_offsets: list[int] = []
    expected_counts: list[int] = []
    expected_codes: list[int] = []
    for source, expected in assertions:
        input_offsets.append(len(input_codes))
        input_counts.append(len(source))
        input_codes.extend(source)
        expected_offsets.append(len(expected_codes))
        expected_counts.append(len(expected))
        expected_codes.extend(expected)

    arrays = "\n".join(
        [
            render_array("INPUT_OFFSETS", input_offsets),
            render_array("INPUT_COUNTS", input_counts),
            render_array("INPUT_CODES", input_codes),
            render_array("EXPECTED_OFFSETS", expected_offsets),
            render_array("EXPECTED_COUNTS", expected_counts),
            render_array("EXPECTED_CODES", expected_codes),
        ]
    )
    return f"""import std.unicode.text.{{{form.lower()}, default_nfc_limits}}
import std.bytes.{{Bytes, BytesErr}}

{arrays}
{text_encoder("build_input", len(input_codes))}
{text_encoder("build_expected", len(expected_codes))}
fn main() -> i64 {{
    let limits = default_nfc_limits()
    let mut case = 0
    while case < {len(assertions)} {{
        let text = build_input(INPUT_CODES, INPUT_OFFSETS[case], INPUT_COUNTS[case]) catch {{ return 23 }}
        let actual = {form.lower()}(text, limits) catch {{
            print_str("{form} failure at case ")
            print_i64(case)
            print_str("\\n")
            return 21
        }}
        let expected = build_expected(
            EXPECTED_CODES,
            EXPECTED_OFFSETS[case],
            EXPECTED_COUNTS[case],
        ) catch {{ return 24 }}
        if actual != expected {{
            print_str("{form} mismatch at case ")
            print_i64(case)
            print_str("\\n")
            return 22
        }}
        case += 1
    }}
    return 0
}}
"""


EDGE_SOURCE = r"""import std.unicode.text.{
    nfc,
    nfc_bounded,
    default_nfc_limits,
    stream_safe_nfc_limits,
    graphemes,
    grapheme_count,
    encode_scalar_utf8,
    UnicodeTextError,
}
import std.text.{byte_slice}
import std.fmt.{Buf}
import std.mem.{ByteSize, ArenaMgr}

extern "C" fn keel_rt_audit_alloc_total() -> i64
extern "C" fn keel_rt_audit_oom_arm(fail_after_allocs: i64) -> void
extern "C" fn keel_rt_audit_oom_disarm() -> void
extern "C" fn keel_rt_audit_oom_hits() -> i64

fn require(ok: bool, message: String) -> void {
    if !ok {
        print_str("FAIL: ")
        print_str(message)
        print_str("\n")
        assert(false)
    }
}

fn scalar(code: i64) -> String {
    return encode_scalar_utf8(code) ?? ""
}

fn repeated(code: i64, count: i64) -> String {
    let mut buffer = Buf.new()
    defer buffer.drop()
    let piece = scalar(code)
    let mut index = 0
    while index < count {
        buffer.append(piece)
        index += 1
    }
    return buffer.finish()
}

fn is_limit(result: Result[String, UnicodeTextError]) -> bool {
    return match result {
        Err(error) => error == UnicodeTextError.LimitExceeded,
        Ok(_) => false,
    }
}

fn is_invalid_graphemes(result: Result[i64, UnicodeTextError]) -> bool {
    return match result {
        Err(error) => error == UnicodeTextError.InvalidUtf8,
        Ok(_) => false,
    }
}

fn is_invalid_nfc(result: Result[String, UnicodeTextError]) -> bool {
    return match result {
        Err(error) => error == UnicodeTextError.InvalidUtf8,
        Ok(_) => false,
    }
}

fn check_scalar_budget() -> void {
    let input = repeated(97, 601)
    let before = unsafe { keel_rt_audit_alloc_total() }
    require(is_limit(nfc_bounded(input, input.len(), 0, 0)), "zero scalar budget")
    assert_eq(unsafe { keel_rt_audit_alloc_total() }, before)
    let empty = nfc_bounded("", 0, 0, 0) catch {
        require(false, "empty input fits zero budget")
        ""
    }
    require(empty == "", "empty NFC")

    let exact = nfc_bounded(input, input.len(), 601, 0) catch {
        require(false, "workspace grows to the exact scalar budget")
        ""
    }
    require(exact == input, "NFC at scalar budget")
    require(is_limit(nfc_bounded(input, input.len(), 600, 0)), "NFC over scalar budget")

    // Non-ASCII input requires a decomposition workspace.
    let decomposes = repeated(233, 601)
    unsafe { keel_rt_audit_oom_arm(0) }
    let failed_workspace = is_limit(nfc_bounded(decomposes, decomposes.len(), 1202, 1))
    unsafe { keel_rt_audit_oom_disarm() }
    assert_eq(unsafe { keel_rt_audit_oom_hits() }, 1)
    require(failed_workspace, "workspace allocation failure")
}

fn main() -> i64 {
    let acute = scalar(769)
    let combined = "e" + acute
    let normalized = nfc(combined, default_nfc_limits()) catch { return 31 }
    require(normalized == scalar(233), "canonical precomposed e-acute")

    let Some(nul) = encode_scalar_utf8(0) else { return 37 }
    require(nul == "\0", "encode U+0000 as one byte")
    let with_nul = nfc("\0" + combined + "\0" + combined + "\0", default_nfc_limits()) catch {
        return 38
    }
    require(with_nul == "\0é\0é\0", "NFC preserves U+0000 and normalizes text after it")

    check_scalar_budget()
    require(is_limit(nfc_bounded("abc", 2, 100, 100)), "input byte limit")
    require(is_limit(nfc_bounded("abc", 100, 2, 100)), "output scalar limit")
    require(is_limit(nfc_bounded("abc", 100, 100, -1)), "negative combining limit")
    require(
        is_limit(nfc_bounded("a" + repeated(769, 64), 1000, 1000, 63)),
        "combining run limit",
    )
    let at_limit = nfc_bounded("a" + repeated(769, 64), 1000, 1000, 64) catch {
        return 32
    }
    require(at_limit != "", "combining run exactly at limit")
    require(
        is_limit(nfc_bounded("a" + repeated(769, 31), 1000, 1000, 30)),
        "stream-safe run limit",
    )
    require(
        is_limit(nfc("a" + repeated(769, 31), stream_safe_nfc_limits(1000, 1000))),
        "stream-safe helper limit",
    )

    let broken = byte_slice("é", 0, 1)
    require(is_invalid_graphemes(grapheme_count(broken)), "grapheme invalid UTF-8")
    require(is_invalid_nfc(nfc(broken, default_nfc_limits())), "NFC invalid UTF-8")

    require((grapheme_count("") catch -1) == 0, "empty grapheme count")
    let empty = graphemes("")
    let mut empty_cursor = empty
    match empty_cursor.next() {
        None => {},
        Some(_) => { require(false, "empty cursor exhausted") },
    }

    require((grapheme_count("a" + acute) catch -1) == 1, "combining cluster")
    let combining = "a" + acute + "b"
    let mut cursor = graphemes(combining)
    let Some(first) = cursor.next() else { return 35 }
    require(first.cluster.start == 0 && first.cluster.end == 3, "first combining span")
    let mut rest = first.rest
    let Some(second) = rest.next() else { return 36 }
    require(second.cluster.start == 3 && second.cluster.end == 4, "second combining span")
    let mut tail = second.rest
    match tail.next() {
        None => {},
        Some(_) => { require(false, "combining cursor exhausted") },
    }
    require(cursor.offset() == 0, "cursor offset stays stable")

    let scratch = ArenaMgr.create(ByteSize.b(65536))
    let evacuated = with (mem: scratch) {
        let island_text = "a" + acute + "b" + acute + "cdefghijklmnopqrstuvwxyz"
        require(scratch.used() > 0, "cursor input lives in scratch arena")
        let mut island_cursor = graphemes(island_text)
        let Some(prefix) = island_cursor.next() else { return 40 }
        scratch.evacuate(prefix.rest)
    }
    scratch.destroy()
    let mut survived = evacuated
    let Some(after_evacuation) = survived.next() else { return 41 }
    require(
        after_evacuation.cluster.start == 3 && after_evacuation.cluster.end == 6,
        "cursor resumes after its source arena is destroyed",
    )

    let zwj = scalar(8205)
    let family = scalar(128104) + zwj + scalar(128105) + zwj + scalar(128103)
    require((grapheme_count(family) catch -1) == 1, "ZWJ family cluster")

    let flags = scalar(127464) + scalar(127475)
    require((grapheme_count(flags) catch -1) == 1, "regional indicator pair")
    let three_flags = flags + scalar(127465)
    require((grapheme_count(three_flags) catch -1) == 2, "regional indicator parity")

    let hangul = scalar(4352) + scalar(4449) + scalar(4519)
    require((grapheme_count(hangul) catch -1) == 1, "Hangul jamo cluster")
    require((grapheme_count(scalar(13) + scalar(10)) catch -1) == 1, "CRLF cluster")
    require((grapheme_count(scalar(13) + scalar(10) + "a") catch -1) == 2, "CRLF break")
    require((grapheme_count(scalar(1536) + "a") catch -1) == 1, "prepend cluster")
    require(
        (grapheme_count(scalar(2325) + scalar(2381) + scalar(2325)) catch -1) == 1,
        "Indic conjunct",
    )
    return 0
}
"""

PRIVATE_HELPERS_SOURCE = """import std.unicode.text

fn main() -> i64 {
    let view = Utf8View { input: "a", size: 1 }
    if push_scalar_utf8(1, 97) {
        return view.scalar_at(0).code
    }
    return 0
}
"""


def test_table_provenance(temporary: Path) -> None:
    generated = temporary / "tables.kova"
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            str(GENERATOR),
            "--repo-root",
            str(ROOT),
            "--output",
            str(generated),
        ],
        cwd=ROOT,
        env=keel_environment(temporary / "tmp"),
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"table generator failed:\n{completed.stdout}\n{completed.stderr}"
        )
    check(generated.read_bytes() == TABLES.read_bytes(), "generated tables are stale")
    document = generated.read_text(encoding="utf-8")
    check('"16.0.0"' in document, "table module is not Unicode 16")
    check("tools/unicode16" in document, "table module omits tooling provenance")
    check("TABLE_DATASET_SHA256" in document, "table module omits dataset digest")


def test_graphemes(temporary: Path) -> int:
    cases = parse_grapheme_vectors()
    fixture = temporary / "grapheme_conformance.kova"
    fixture.write_text(grapheme_fixture(cases), encoding="utf-8")
    run_keel(fixture, temporary / "tmp", "grapheme conformance")
    return len(cases)


def test_normalization(temporary: Path, form: str = "NFC") -> tuple[int, int]:
    row_count, assertions = parse_normalization_assertions(form)
    fixture_dir = temporary / "normalization"
    fixture_dir.mkdir()
    shard_count = (len(assertions) + NFC_SHARD_ROWS - 1) // NFC_SHARD_ROWS
    for shard in range(shard_count):
        start = shard * NFC_SHARD_ROWS
        chunk = assertions[start : start + NFC_SHARD_ROWS]
        fixture = fixture_dir / f"shard_{shard:02d}.kova"
        fixture.write_text(normalization_fixture(chunk, form), encoding="utf-8")
        run_keel(fixture, temporary / "tmp", f"{form} shard {shard + 1}/{shard_count}")
    return row_count, len(assertions)


def test_edges(temporary: Path) -> None:
    fixture = temporary / "edges.kova"
    fixture.write_text(EDGE_SOURCE, encoding="utf-8")
    run_keel(fixture, temporary / "tmp", "bounded edge cases", "--sanitize=mem")


def test_private_helpers(temporary: Path) -> None:
    fixture = temporary / "private_helpers.kova"
    fixture.write_text(PRIVATE_HELPERS_SOURCE, encoding="utf-8")
    completed = subprocess.run(
        [KOVA, "check", str(fixture)],
        cwd=ROOT,
        env=keel_environment(temporary / "tmp"),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    check(
        completed.returncode == 1
        and any(message in completed.stderr for message in (
            "cannot use private struct `Utf8View`", "unknown struct `Utf8View`"
        ))
        and any(message in completed.stderr for message in (
            "cannot call private function `push_scalar_utf8`", "unresolved identifier `push_scalar_utf8`"
        )),
        f"expected package-privacy diagnostics:\n{completed.stdout}\n{completed.stderr}",
    )


def main(argv: list[str]) -> int:
    if argv:
        print(f"error: unexpected arguments: {' '.join(argv)}", file=sys.stderr)
        return 2
    if not KOVA:
        print("error: KOVA is not set; run through run_tests.sh", file=sys.stderr)
        return 2
    if not Path(KOVA).is_file() or not os.access(KOVA, os.X_OK):
        print(f"error: KOVA is not executable: {KOVA}", file=sys.stderr)
        return 2

    before = git_status()
    temporary_path: Path | None = None
    failure: BaseException | None = None
    new_dirt: list[str] = []
    try:
        with tempfile.TemporaryDirectory(prefix="keel-dwu-039-") as directory:
            temporary_path = Path(directory)
            (temporary_path / "tmp").mkdir()

            test_table_provenance(temporary_path)
            print("tables: Unicode 16 regenerated byte-for-byte")

            grapheme_count = test_graphemes(temporary_path)
            print(f"graphemes: {grapheme_count} conformance vectors")

            row_count, assertion_count = test_normalization(temporary_path)
            print(
                "normalization: "
                f"{row_count} rows, {assertion_count} unique NFC assertions"
            )

            test_edges(temporary_path)
            test_private_helpers(temporary_path)
            print("edge cases: NFC limits, embedded NUL, cursor evacuation, and package privacy")

        check(temporary_path is not None and not temporary_path.exists(),
              "temporary build directory was not removed")
        temporary_path = None
    except BaseException as error:
        failure = error
    finally:
        after = git_status()
        new_dirt = sorted(set(after) - set(before))
    if new_dirt:
        print("error: tests changed the worktree:", file=sys.stderr)
        for line in new_dirt:
            print(f"  {line}", file=sys.stderr)
        return 1
    if failure is not None:
        raise failure

    print("dwu/039: all fixtures passed")
    print("dirty_files=0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
