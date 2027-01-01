"""Run with KOVA_BIN=/path/to/kova python3 -B tests/verify/fv_std_codecs/test_fv_std_codecs.py."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
STD = ROOT / "std"
KOVA = os.environ.get("KOVA_BIN") or next(
    (str(ROOT / name) for name in ("build/kova", "build-mac-rel/kova") if (ROOT / name).is_file()),
    "kova",
)

PROOFS = {
    "utf8": "lead_width valid_scalar scalar_end step walk",
    "matches": "match_end match_source seed_period vector_source",
    "entry_budget": "zip_total tar_total",
    "archives": ("tar_octal pax_digit tar_end tar_base256 zip64_field zip_variable "
                 "zip_central_end zip_local_end zip_directory_end"),
    "hpack": "prefix next_shift add_digit decode_integer",
    "http": "content_digit chunk_digit body_offset frame_end chunk_end",
}
LOOPS = {"walk", "seed_period", "tar_octal", "decode_integer"}
# Require a counterexample for this particular obligation in each function.
MUTANTS = {
    "utf8_mutants": {"split_scalar": "ensures_1_2", "accept_surrogate": "ensures_1"},
    "matches_mutants": {
        "zero_offset": "ensures_1", "beyond_history": "ensures_1", "overrun_match": "ensures_1",
    },
    "zip_budget_mutant": {"subtract_before_check": "overflow_sub"},
    "archives_mutants": {
        "pax_ignore_digit": "overflow_add",
        "zip_omit_extra": "ensures_1",
        "zip_unchecked_narrow": "ensures_1",
    },
    "hpack_mutants": {
        "unchecked_shift": "overflow_mul",
        "unchecked_digit": "overflow_add",
        "stalled_cursor": "loop_termination_decreases",
    },
    "http_mutants": {
        "unchecked_decimal": "overflow_add",
        "unchecked_hex": "overflow_mul",
        "missing_digit_check": "ensures_1",
        "missing_crlf": "ensures_1",
        "missing_body_limit": "ensures_1",
    },
}

# Ordered source anchors flag drift between these scoped models and the
# production routines. They do not establish whole-parser equivalence.
ANCHORS = {
    "unicode/text/utf8.kova": [
        "fn scalar_at(", "decode_utf8_scalar(self.input.as_bytes(), position)",
    ],
    "internal/utf8/utf8.kova": [
        "fn decode_utf8_scalar(", "first < 128", "first < 194 || first > 244",
        "if first < 224 { 2 } else if first < 240 { 3 } else { 4 }",
        "width > size - position", "first & (127 >> width)", "next < 128 || next > 191",
        "code = code * 64 + next - 128",
        "(width == 3 && code < 2048) || (width == 4 && code < 65536) ||",
        "(code >= 55296 && code <= 57343) || code > 1114111",
        "fn count_utf8_scalars(", "if scalar.code < 0", "position += scalar.width",
    ],
    "compress/lz4.kova": [
        "fn lz4_block_decompress_slice(",
        "offset <= 0 || offset > out_pos || offset > limits.max_window_bytes",
        "limits.check_output_step(in_pos, out_pos, match_len)", "match_len > dst.len() - out_pos",
        "let mstart = out_pos - offset", "offset >= 16", "let mut period = offset",
        "while period < 16", "period += offset", "out_pos + m - period", "out_pos += match_len",
    ],
    "compress/deflate/deflate.kova": [
        "MAX_WINDOW: i64 = 32768", "fn inflate_compressed(",
        "back <= 0 || back > output.len() || back > MAX_WINDOW",
        "length > max_output - output.len()", "while copied < length",
        "let source = output.len() - back", "output.at(source)",
    ],
    "compress/tar.kova": [
        "fn tar_parse_octal_or_base256(", "v > (9223372036854775807 >> 8)",
        "ch < 48 || ch > 55", "val = val * 8 + (ch - 48)", "fn tar_parse_pax_records(",
        "parsed_sz > (9223372036854775807 - (d - 48)) / 10", "parsed_sz = parsed_sz * 10 + (d - 48)",
        "fn next_entry(", "tar_parse_octal_or_base256(self.archive, hdr_off + 124, 12)",
        "let data_off = hdr_off + 512", "eff_size > self.archive.len() - data_off",
        "eff_size + ((512 - (eff_size % 512)) % 512)", "padded_size > self.archive.len() - data_off",
        "limits.max_output_bytes < 0 || eff_size > limits.max_output_bytes - self.bytes_unpacked",
        "self.bytes_unpacked += eff_size",
    ],
    "compress/zip_core.kova": [
        "fn fits(", "offset < 0 || offset > limit || size < 0", "return false",
        "return size <= limit - offset",
    ],
    "http/hpack/integer_core.kova": [
        "fn accumulate(", "let addend = digit * weight",
        "if addend > 9223372036854775807 - value { return -1 }", "return value + addend",
        "fn continuation(", "if weight > 562949953421312 { return -1 }", "return weight * 128",
    ],
    "compress/zip.kova": [
        "fn zip64_checked_i64(", "builtin.try_to[i64](value)", "impl ZipReader",
        "buf_read_le(archive, eocd_pos + 16, 4)", "!zip_core.fits(cd_offset, cd_size, eocd_pos)",
        "!zip_core.fits(pos, 46, cd_end)", "let var_total = name_len + extra_len + comment_len",
        "var_total > cd_end - (pos + 46)", "pos += 46 + var_total",
        "!zip_core.fits(m.local_offset, 30, cd_offset)",
        "let data_start = m.local_offset + 30 + lname_len + lextra_len",
        "!zip_core.fits(data_start, m.comp_size, cd_offset)",
        "let span_end = data_start + m.comp_size", "fn next_entry(",
        "if limits.max_output_bytes < self.bytes_unpacked", "return Err(CompressErr.QuotaExceeded)",
        "let rem_budget = limits.max_output_bytes - self.bytes_unpacked",
        "entry_meta.uncomp_size > rem_budget", "out.len() != entry_meta.uncomp_size",
        "self.bytes_unpacked += out.len()",
    ],
    "http/hpack/integer.kova": [
        "prefix_bits >= 1 && prefix_bits <= 8", "fn decode_integer(",
        "if !integer_prefix_check(prefix_bits)", "let mask = (1 << prefix_bits) - 1",
        "let mut value = first & mask", "let mut cursor = offset + 1", "let mut shift = 1",
        "if cursor >= input.len()", "cursor += 1", "let digit = byte & 127", "value = integer_core.accumulate(value, digit, shift)",
        "if value < 0 { return Err(HpackErr.IntegerOverflow) }", "(byte & 128) == 0",
        "shift = integer_core.continuation(shift)", "if shift < 0 { return Err(HpackErr.IntegerOverflow) }",
    ],
    "http/octets.kova": ["fn max_head_bytes() -> i64 { return 32768 }"],
    "http/types.kova": [
        "body_bytes: 8388608", "fn max_message_bytes() -> i64 { return max_head_bytes() + max_body_bytes() }",
        "fn scan_content_length(", "digit < 0 || digit > 9",
        "length > (9223372036854775807 - digit) / 10", "length = length * 10 + digit",
    ],
    "http/parse.kova": [
        "fn scan_find_head_end(", "scan_find(address, pos, limit - 3, 13)",
        "fn check_body_length(", "actual > max_body_bytes()", "fn parse_http_request(",
        "let limit = if size < cap { size } else { cap }", "let body_offset = head_end + 4",
        "let body_len = size - body_offset", "fn read_chunk_size(",
        "digit > available || size > (available - digit) / 16", "size = size * 16 + digit",
        "fn decode_chunks_into(", "max_body_bytes() - output.len()", "count + 2 > size - pos",
        "pos += count + 2",
    ],
    "http/scan.kova": [
        "fn scan_chunked_frame(", "max_body_bytes() - decoded", "let payload_end = pos + count",
        "payload_end + 2 > limit", "decoded += count", "fn scan_frame(",
        "let head_limit = scan_min(limit, max_head_bytes())", "scan_content_length(address, start, stop)",
        "length > max_body_bytes() || length > limit - pos", "let end = pos + length",
    ],
}


class CodecProofs(unittest.TestCase):
    def run_kova(self, command, stem, expected_exit, *options):
        env = dict(os.environ, KOVA_STD_DIR=str(STD), KOVA_SOURCE_ROOT=str(ROOT))
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", newline="\n") as log:
            proc = subprocess.run(
                [KOVA, command, *options, str(HERE / (stem + ".kova"))],
                cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=280,
            )
            log.seek(0)
            output = log.read()
        self.assertEqual(proc.returncode, expected_exit, output[-3000:])
        return output

    def verify(self, stem, names, mutant=False):
        output = self.run_kova("verify", stem, 10 if mutant else 0, "--json")
        report = json.loads(output)
        self.assertEqual(report["schema"], "kova.verify.v1")
        self.assertEqual(report["verdict"], "FAILED" if mutant else "PROVED")
        self.assertIn("Z3", report["solver_version"])
        self.assertFalse(report["skipped_targets"])
        self.assertFalse(report["trusted_premises"])
        self.assertFalse(report["builtin_assumes"])
        self.assertFalse(report["model_divergence"])
        targets = report["targets"]
        self.assertCountEqual([t["function"] for t in targets], names)
        for target in targets:
            name = target["function"]
            self.assertEqual(target["verdict"], "failed" if mutant else "proved", name)
            goals = [g for g in report["results"] if g["function"] == name]
            self.assertEqual(len(goals), target["goals_total"])
            self.assertIn("ensures", {g["kind"] for g in goals})
            for goal in goals:
                failed = mutant and goal["status"] == "failed"
                self.assertEqual(goal["status"], "failed" if failed else "proved", goal["goal"])
                sat = failed or goal["kind"] == "premise_consistency"
                self.assertEqual(goal["raw_solver_verdict"], "sat" if sat else "unsat")
            if mutant:
                self.check_witness(target, goals, MUTANTS[stem][name])
            elif name in LOOPS:
                expected = {"loop_invariant_base", "loop_invariant_step", "loop_termination_nonneg",
                            "loop_termination_nonneg_post", "loop_termination_decreases"}
                self.assertLessEqual(expected, {g["goal"] for g in goals if g["proof_mode"] == "inductive"})

    def check_witness(self, target, goals, obligation):
        failures = [g for g in goals if g["goal"] == obligation and g["status"] == "failed"]
        self.assertTrue(failures, (target["function"], obligation))
        params = {v["name"]: v["value"] for v in failures[0]["counterexample"] if v["kind"] == "param"}
        self.assertTrue(params)
        self.assertEqual(set(params), {p["name"] for p in target["inputs"]})
        for value in params.values():
            self.assertRegex(value, r"^(true|false|-?[0-9]+)$")

    def test_proofs(self):
        for stem, names in PROOFS.items():
            with self.subTest(kernel=stem):
                self.verify(stem, names.split())

    def test_mutants(self):
        for stem, obligations in MUTANTS.items():
            with self.subTest(mutants=stem):
                self.verify(stem, obligations.keys(), mutant=True)

    def test_zip_regression(self):
        output = self.run_kova("test", "zip_regression", 0)
        self.assertEqual(len(re.findall(r"^\[PASS\] ", output, re.M)), 1, output[-3000:])

    def test_source_anchors(self):
        for path, anchors in ANCHORS.items():
            with self.subTest(source=path):
                with (STD / path).open(encoding="utf-8", newline="\n") as source:
                    code = " ".join(line.partition("//")[0] for line in source)
                remaining = " ".join(code.split())
                for anchor in anchors:
                    _, found, remaining = remaining.partition(anchor)
                    self.assertTrue(found, f"Missing or reordered source anchor in {path}: {anchor}")


if __name__ == "__main__":
    unittest.main()
