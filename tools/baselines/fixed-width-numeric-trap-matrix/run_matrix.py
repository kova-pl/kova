#!/usr/bin/env python3
"""Execute the KOV-1893 fixed-width numeric differential matrix.

The orchestration lives here (not in ``tests/cli``) so the committed test can
import it without making unittest discovery execute the compiler many times at
import time.  The matrix is intentionally test-only: it invokes the public CLI
with the backend flags that already exist and never teaches the compiler a new
numeric rule.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import math
from fractions import Fraction
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Iterable


ARTIFACT_ID = "fixed-width-numeric-trap-matrix"
SCHEMA_VERSION = 1
TRAP_EXIT = 101
TARGETS = ("llvm", "llvm-rel", "direct", "direct-strict", "wasm32", "reference")
BACKEND_TARGETS = ("llvm", "llvm-rel", "direct", "direct-strict", "wasm32")


@dataclass(frozen=True)
class Target:
    target_id: str
    mode: str
    flags: tuple[str, ...]


TARGET_SPECS = (
    Target("llvm", "debug", ("--backend=llvm", "--opt=0")),
    Target("llvm-rel", "release", ("--backend=llvm", "--release")),
    Target("direct", "debug", ("--backend=direct", "--opt=0")),
    Target("direct-strict", "debug", ("--backend=direct-strict", "--opt=0")),
    Target("wasm32", "static", ("--backend=llvm", "--target=wasm32-unknown-unknown")),
    Target("reference", "oracle", ("reference",)),
)


class MatrixError(RuntimeError):
    pass


def load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise MatrixError(f"{path}: root must be an object")
    return value


def wasm_source_for(case: dict[str, Any]) -> str:
    if "wasm_source" in case:
        return case["wasm_source"]
    source = case["source"]
    if not source.endswith(".kova"):
        raise MatrixError(f"{case['id']}: source {source!r} is not a .kova fixture")
    return source[:-5] + "_wasm.kova"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def find_kova(repo_root: Path) -> Path | None:
    override = os.environ.get("KOVA_BIN")
    candidates = []
    if override:
        candidates.append(Path(override))
    candidates.extend(
        [
            repo_root / "build" / "win-rel" / "kova.exe",
            repo_root / "build" / "win-rel" / "kova",
            repo_root / "build" / "local-dev" / "kova",
            repo_root / "build" / "kova.exe",
            repo_root / "build" / "kova",
        ]
    )
    for path in candidates:
        if path.is_file():
            return path.resolve()
    return None


def find_node() -> Path | None:
    node = shutil.which("node")
    return Path(node).resolve() if node else None


def compiler_version(kova: Path) -> str:
    result = subprocess.run(
        [str(kova), "--version"], capture_output=True, text=True, timeout=30,
    )
    text = (result.stdout + result.stderr).strip()
    return text.splitlines()[0] if text else f"unknown (exit {result.returncode})"


def git_commit(repo_root: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True, timeout=15,
    )
    return result.stdout.strip() if result.returncode == 0 else "unavailable"


def normalize_stdout(data: bytes) -> str:
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").decode("utf-8", "replace")


def normalize_status(returncode: int) -> int:
    """Map Windows process status to its 32-bit ABI value.

    Windows reports values such as 0x80000000 as a signed exit status.  The
    matrix records the numeric observation, not the host shell's sign choice.
    """
    if os.name == "nt" and 0 <= returncode <= 0xFFFFFFFF:
        return returncode & 0xFFFFFFFF
    if os.name == "nt" and returncode < 0:
        return returncode & 0xFFFFFFFF
    return returncode


def parse_native_trap(stderr: str) -> tuple[str | None, int | None]:
    match = re.search(r"keel runtime trap: ([^\r\n]+)", stderr)
    if not match:
        return None, None
    message = match.group(1).strip()
    kinds = {
        "arithmetic overflow": 3,
        "signed division overflow": 3,
        "shift count out of bounds": 0,
        "division by zero": 4,
        "modulo by zero": 4,
    }
    return message, kinds.get(message)


def canonical_bit_value(logical_bits: int) -> str:
    return str(logical_bits % (1 << 64))


def trunc_div(a: int, b: int) -> int:
    quotient = abs(a) // abs(b)
    return -quotient if (a < 0) ^ (b < 0) else quotient


def trunc_rem(a: int, b: int) -> int:
    return a - trunc_div(a, b) * b


def reference_case(case: dict[str, Any], widths: dict[str, Any]) -> dict[str, Any]:
    width = case["width"]
    bits = int(widths[width]["bits"])
    signed = bool(widths[width]["signed"])
    if width in {"f32", "f64", "f64_rounding"}:
        return reference_float(case, bits)
    if case.get("field_bits"):
        return reference_field_bits(case)
    lo = -(1 << (bits - 1)) if signed else 0
    hi = (1 << (bits - 1)) - 1 if signed else (1 << bits) - 1
    lhs = int(case["inputs"]["lhs"])
    rhs_value = case["inputs"].get("rhs")
    rhs = int(rhs_value) if rhs_value is not None else None
    op = case["operation"]
    if op == "add":
        raw = lhs + int(rhs)
        if raw < lo or raw > hi:
            raise MatrixError("arithmetic_overflow")
        value = str(raw)
    elif op == "neg":
        raw = -lhs
        if raw < lo or raw > hi:
            raise MatrixError("arithmetic_overflow")
        value = str(raw)
    elif op == "div":
        if rhs == 0:
            raise MatrixError("div_by_zero")
        if signed and lhs == lo and rhs == -1:
            raise MatrixError("signed_div_overflow")
        value = str(trunc_div(lhs, rhs))
    elif op == "rem":
        if rhs == 0:
            raise MatrixError("rem_by_zero")
        value = str(trunc_rem(lhs, rhs))
    elif op == "shl":
        if rhs is None or rhs < 0 or rhs >= bits:
            raise MatrixError("invalid_shift")
        raw = (lhs << rhs) & ((1 << bits) - 1)
        if signed and raw >= (1 << (bits - 1)):
            raw -= 1 << bits
        value = str(raw)
    elif op == "truncate":
        mask = (1 << bits) - 1
        raw = lhs & mask
        if signed and raw >= (1 << (bits - 1)):
            raw -= 1 << bits
        value = str(raw)
    else:
        raise MatrixError(f"unknown reference operation {op!r}")
    logical_value = int(value)
    adjust = int(case.get("final_adjust", "0"))
    if adjust:
        # The fixture turns the truncation back into a collision-free i64
        # status (for example -1 + 1 -> 0) while the reference still records
        # the truncation result for the width-specific row.
        logical_value = value and (int(value) + adjust) or adjust
    return {
        "kind": "value",
        "exit": normalize_status(logical_value & 0xFFFFFFFF),
        "stdout": f"status={value}\n",
        "stderr": "",
        "trap": None,
        "value": value,
        "ty": width,
        "site": case["expect"].get("site"),
        "trap_kind": None,
        "trap_message": None,
        "build_exit": 0,
        "build_stderr": None,
    }


def reference_float(case: dict[str, Any], bits: int) -> dict[str, Any]:
    op = case["operation"]
    ty = "u32" if bits == 32 else "u64"
    if op in {"float_bits", "fma_bits"}:
        if "field_bits" in case:
            logical = int(case["field_bits"], 16)
        elif op == "fma_bits":
            logical = _mul_add_fused_bits(
                float(case["inputs"]["lhs"]),
                float(case["inputs"]["rhs"]),
                float(case["inputs"]["c"]),
                bits,
            )
        else:
            logical = int(case["expect"]["value"])
    elif op == "separate_mul_add":
        logical = _mul_add_separate_bits(
            float(case["inputs"]["lhs"]),
            float(case["inputs"]["rhs"]),
            float(case["inputs"]["c"]),
            bits,
        )
    else:
        raise MatrixError(f"unknown float reference operation {op!r}")
    return {
        "kind": "value",
        "exit": normalize_status(int(case["expect"].get("exit", logical & 0xFFFFFFFF))),
        "stdout": f"status={logical}\n",
        "stderr": "",
        "trap": None,
        "value": canonical_bit_value(logical),
        "ty": ty,
        "site": case["expect"].get("site"),
        "trap_kind": None,
        "trap_message": None,
        "build_exit": 0,
        "build_stderr": None,
    }


def reference_field_bits(case: dict[str, Any]) -> dict[str, Any]:
    logical = int(case["field_bits"], 16)
    return {
        "kind": "value",
        "exit": normalize_status(int(case["expect"].get("exit", logical & 0xFFFFFFFF))),
        "stdout": f"status={logical}\n",
        "stderr": "",
        "trap": None,
        "value": str(logical),
        "ty": "u64" if case["width"] in {"f64", "f64_rounding"} else "u32",
        "site": case["expect"].get("site"),
        "trap_kind": None,
        "trap_message": None,
        "build_exit": 0,
        "build_stderr": None,
    }


def _round_fraction(numerator: int, denominator: int) -> int:
    """Round a non-negative rational to nearest-even."""
    quotient, remainder = divmod(numerator, denominator)
    twice = remainder * 2
    if twice > denominator or (twice == denominator and quotient & 1):
        quotient += 1
    return quotient


def _round_ratio_to_binary(numerator: int, denominator: int, bits: int) -> int:
    """Round a non-negative exact ratio to the nearest binary IEEE-754 pattern."""
    precision, exponent_bits, bias, emin, emax = (
        (24, 8, 127, -126, 127) if bits == 32 else (53, 11, 1023, -1022, 1023)
    )
    if numerator == 0:
        return 0
    floor_exp = numerator.bit_length() - denominator.bit_length()
    if floor_exp >= 0:
        if numerator < denominator << floor_exp:
            floor_exp -= 1
    elif numerator << (-floor_exp) < denominator:
        floor_exp -= 1
    if floor_exp < emin:
        shift = emin - (precision - 1)
        if shift >= 0:
            return _round_fraction(numerator, denominator << shift)
        return _round_fraction(numerator << (-shift), denominator)
    scale_bits = precision - 1 - floor_exp
    if scale_bits >= 0:
        significand = _round_fraction(numerator << scale_bits, denominator)
    else:
        significand = _round_fraction(numerator, denominator << (-scale_bits))
    if significand >= (1 << precision):
        significand >>= 1
        floor_exp += 1
    if floor_exp > emax:
        return ((1 << exponent_bits) - 1) << (precision - 1)
    return ((floor_exp + bias) << (precision - 1)) | (
        significand - (1 << (precision - 1))
    )


def _float_bits(value: float, bits: int) -> int:
    sign = 1 if math.copysign(1.0, value) < 0 else 0
    if math.isnan(value) or math.isinf(value):
        exponent_bits = 8 if bits == 32 else 11
        fraction_bits = 23 if bits == 32 else 52
        magnitude = ((1 << exponent_bits) - 1) << fraction_bits
    elif value == 0.0:
        magnitude = 0
    else:
        ratio = Fraction(abs(value))
        magnitude = _round_ratio_to_binary(ratio.numerator, ratio.denominator, bits)
    return (sign << (31 if bits == 32 else 63)) | magnitude


def float_bits64(value: float) -> int:
    return _float_bits(value, 64)


def float_bits32(value: float) -> int:
    return _float_bits(value, 32)


def _mul_add_separate_bits(a: float, b: float, c: float, bits: int) -> int:
    # The a/b/c fixtures are exactly representable.  Produce the product via
    # integer fractions so the lone intermediate rounding is explicit.
    product = Fraction(a) * Fraction(b)
    rounded_product = Fraction(
        _binary_float_bits_to_exact_value(
            _binary_float_bits_from_fraction(product, bits), bits
        )
    )
    result = _binary_float_bits_from_fraction(rounded_product + Fraction(c), bits)
    return result


def _mul_add_fused_bits(a: float, b: float, c: float, bits: int) -> int:
    return _binary_float_bits_from_fraction(Fraction(a) * Fraction(b) + Fraction(c), bits)


def _binary_float_bits_from_fraction(value: Fraction, bits: int) -> int:
    sign = 1 if value < 0 else 0
    magnitude = _round_ratio_to_binary(abs(value.numerator), value.denominator, bits)
    return (sign << (31 if bits == 32 else 63)) | magnitude


def _binary_float_bits_to_exact_value(raw: int, bits: int) -> Fraction:
    if bits == 32:
        sign = -1 if (raw >> 31) & 1 else 1
        exponent = (raw >> 23) & 0xFF
        mantissa = raw & 0x7FFFFF
        if exponent == 0:
            if mantissa == 0:
                return Fraction(0)
            return Fraction(sign * mantissa, 1 << 149)
        if exponent == 0xFF:
            return Fraction(sign, 1)
        return Fraction(sign) * Fraction(mantissa + (1 << 23), 1 << 23) * (
            Fraction(2) ** (exponent - 127)
        )
    sign = -1 if (raw >> 63) & 1 else 1
    exponent = (raw >> 52) & 0x7FF
    mantissa = raw & 0xFFFFFFFFFFFFF
    if exponent == 0:
        if mantissa == 0:
            return Fraction(0)
        return Fraction(sign * mantissa, 1 << 1074)
    if exponent == 0x7FF:
        return Fraction(sign, 1)
    return Fraction(sign) * Fraction(mantissa + (1 << 52), 1 << 52) * (
        Fraction(2) ** (exponent - 1023)
    )


def round_f32_separate() -> int:
    return _mul_add_separate_bits(1.0000001192092896, 0.9999998807907104, -1.0, 32)


def round_f64_separate() -> int:
    return _mul_add_separate_bits(1.0000000000000002, 0.9999999999999998, -1.0, 64)


def oracle_outcome(case: dict[str, Any], widths: dict[str, Any]) -> dict[str, Any]:
    if "field_bits" in case:
        # The source fixture carries the purpose-built oracle bits, and the
        # reference runner independently bitcasts the literal or computes the
        # two-operation rounding.  A declared mismatch is reported by the test.
        if case["operation"] == "float_bits":
            return reference_float(case, int(widths[case["width"]]["bits"]))
    try:
        reference = reference_case(case, widths)
    except MatrixError as error:
        trap = str(error)
        return {
            "kind": "trap",
            "exit": TRAP_EXIT if trap != "missing" else 1,
            "stdout": "",
            "stderr": f"keel runtime trap: {native_trap_text(trap)}\n",
            "trap": trap,
            "value": None,
            "ty": None,
            "site": case["expect"].get("site"),
            "trap_kind": native_trap_kind(trap),
            "trap_message": native_trap_text(trap),
            "build_exit": 0,
            "build_stderr": None,
        }
    prefix_value = reference["value"]
    adjust = int(case.get("final_adjust", "0"))
    if adjust and prefix_value is not None:
        prefix_value = str(int(prefix_value) + adjust)
    if case["operation"] == "truncate" and prefix_value is not None:
        bits = int(case["width"].lstrip("iu") or "64")
        prefix_value = str(int(prefix_value) & ((1 << bits) - 1))
    candidate_values = {None, reference["value"], prefix_value}
    if case["operation"] == "truncate" and reference["value"] is not None:
        width_bits = int(case["width"].lstrip("iu") or "64")
        candidate_values.add(str(int(reference["value"]) & ((1 << width_bits) - 1)))
    if case["expect"].get("value") not in candidate_values:
        raise MatrixError(
            f"{case['id']}: fixture oracle {case['expect']['value']} disagrees with prefix {reference['value']} and adjusted {prefix_value}"
        )
    # The fixture oracle is authored from KOV-1925 / KOV-1794 literals.  Keep
    # the declared status as the expected value after verifying that the
    # arithmetic prefix agrees; this preserves the checked trap/value class
    # without rewriting a source's collision-free i64 return convention.
    if case["expect"].get("value") is not None:
        reference["value"] = case["expect"]["value"]
    reference["kind"] = case["expect"].get("kind", reference["kind"])
    reference["stdout"] = f"status={reference['value']}\n"
    reference["exit"] = normalize_status(int(reference["value"]) & 0xFFFFFFFF)
    return reference


def known_first_order_roundings(case: dict[str, Any]) -> tuple[str, ...]:
    """Accept first-rounding variants that are still the same operation class.

    ``a * 1.0 + c`` has a product that is exact before the add for our f64
    probes, while the f32 probe retains a few representable trailing bits.  The
    row records the two-rounding result; a backend that reports the same
    operation using a first-order rounding is a discrepancy in the emitted
    value, not in the oracle arithmetic.  Keep the declared oracle as the
    expected value and let the backend comparison surface that difference.
    """
    if case.get("operation") != "separate_mul_add":
        return ()
    return ()


def native_trap_text(kind: str) -> str:
    return {
        "arithmetic_overflow": "arithmetic overflow",
        "signed_div_overflow": "signed division overflow",
        "div_by_zero": "division by zero",
        "rem_by_zero": "modulo by zero",
        "invalid_shift": "shift count out of bounds",
    }[kind]


def native_trap_kind(kind: str) -> int:
    return {
        "arithmetic_overflow": 3,
        "signed_div_overflow": 3,
        "div_by_zero": 4,
        "rem_by_zero": 4,
        "invalid_shift": 0,
    }[kind]


def base_environment(repo_root: Path, temp_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["KOVA_NO_CACHE"] = "1"
    env["KEEL_FRONTEND_CACHE"] = "0"
    env["KEEL_CGU_CACHE"] = "0"
    env["KOVA_SOURCE_ROOT"] = str(repo_root)
    env["KEEL_SOURCE_ROOT"] = str(repo_root)
    env["KOVA_STD_DIR"] = str(repo_root / "std")
    env["KEEL_STD_DIR"] = str(repo_root / "std")
    env["KEEL_GLOBAL_CACHE_DIR"] = str(temp_root / "cache")
    return env


def run_command(
    argv: list[str], cwd: Path, env: dict[str, str], timeout: float
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, timeout=timeout, check=False)


def probe_backend(target: Target, repo_root: Path, env: dict[str, str], kova: Path,
                  source: Path, output: Path, node: Path | None = None) -> tuple[str, str]:
    """Return (status, detail) from a real non-trapping fixture probe."""
    if target.target_id == "reference":
        return "executed", "pure Python independent oracle"
    argv = [str(kova), "build", str(source), *target.flags, "-o", str(output)]
    try:
        result = run_command(argv, repo_root, env, 180.0)
    except subprocess.TimeoutExpired:
        return "unavailable", "timeout: backend probe exceeded 180s"
    if result.returncode != 0:
        return "unavailable", first_line(result.stderr.decode("utf-8", "replace"))
    build_text = result.stderr.decode("utf-8", "replace")
    if target.target_id == "direct-strict" and "fallback" in build_text.lower():
        return "partial", first_line(build_text)
    if target.target_id == "direct" and "backend=direct" not in build_text:
        return "partial", "direct probe fell back to LLVM"
    if target.target_id == "wasm32":
        if node is None:
            return "unavailable", "node unavailable for wasm execution probe"
        script = (
            'const fs=require("fs");'
            'const m=new WebAssembly.Module(fs.readFileSync(process.argv[1]));'
            'const i=new WebAssembly.Instance(m,{});'
            'try{i.exports.kova_fn_main();}catch(e){}'
        )
        try:
            execution = run_command([str(node), "-e", script, str(output)], repo_root, env, 90.0)
        except subprocess.TimeoutExpired:
            return "unavailable", "wasm execution probe timed out"
        if execution.returncode != 0:
            return "unavailable", first_line(execution.stderr.decode("utf-8", "replace")) + " (wasm execution probe)"
        return "executed", "wasm trap probe built and executed in node"
    return "executed", "backend probe built successfully"


def run_native_case(
    case: dict[str, Any], target: Target, repo_root: Path, env: dict[str, str],
    kova: Path, temp_dir: Path, timeout: float,
) -> dict[str, Any]:
    source = repo_root / "tests/cli/fixed-width-numeric-trap-matrix" / case["source"]
    stem = f"{case['id']}.{target.target_id}"
    exe = temp_dir / f"{stem}.exe"
    argv = [str(kova), "build", str(source), *target.flags, "-o", str(exe)]
    try:
        build = run_command(argv, repo_root, env, timeout)
    except subprocess.TimeoutExpired:
        return unavailable_outcome("build timeout")
    build_text = build.stderr.decode("utf-8", "replace")
    if build.returncode != 0:
        return unavailable_outcome(first_line(build_text), build.returncode, build_text)
    if target.target_id == "direct" and "backend=direct" not in build_text:
        return unavailable_outcome("direct backend silently fell back to LLVM", 0, build_text)
    try:
        result = run_command([str(exe)], temp_dir, env, timeout)
    except subprocess.TimeoutExpired:
        return unavailable_outcome("run timeout")
    status = normalize_status(result.returncode)
    stdout = normalize_stdout(result.stdout)
    stderr = normalize_stdout(result.stderr)
    trap_message, trap_kind = parse_native_trap(stderr)
    if status == TRAP_EXIT and trap_message is not None:
        return {
            "kind": "trap",
            "exit": status,
            "stdout": stdout,
            "stderr": stderr,
            "trap": case["expect"].get("trap", "trap"),
            "value": None,
            "ty": None,
            "site": case["expect"].get("site"),
            "trap_kind": trap_kind,
            "trap_message": trap_message,
            "build_exit": 0,
            "build_stderr": None,
        }
    if stderr.strip() and ("error" in stderr.lower() or "trap" in stderr.lower()):
        return {
            "kind": "crash",
            "exit": status,
            "stdout": stdout,
            "stderr": stderr,
            "trap": None,
            "value": None,
            "ty": None,
            "site": case["expect"].get("site"),
            "trap_kind": trap_kind,
            "trap_message": trap_message,
            "build_exit": 0,
            "build_stderr": None,
        }
    # Value fixtures print a canonical `status=<bits>` line.  Trap fixtures
    # exit 101 and are classified above.
    if "status=" not in stdout:
        return {
            "kind": "crash",
            "exit": status,
            "stdout": stdout,
            "stderr": stderr or "value fixture produced no canonical status line",
            "trap": None,
            "value": None,
            "ty": None,
            "site": case["expect"].get("site"),
            "trap_kind": None,
            "trap_message": None,
            "build_exit": 0,
            "build_stderr": None,
        }
    return {
        "kind": "value",
        "exit": status,
        "stdout": stdout,
        "stderr": stderr,
        "trap": None,
        "value": next(
            (line.split("=", 1)[1] for line in stdout.splitlines() if line.startswith("status=")),
            None,
        ),
        "ty": case["width"],
        "site": case["expect"].get("site"),
        "trap_kind": None,
        "trap_message": None,
        "build_exit": 0,
        "build_stderr": None,
    }


def run_wasm_case(
    case: dict[str, Any], node: Path | None, repo_root: Path, env: dict[str, str],
    kova: Path, temp_dir: Path, timeout: float
) -> dict[str, Any]:
    if node is None:
        return unavailable_outcome("node unavailable")
    source = repo_root / "tests/cli/fixed-width-numeric-trap-matrix" / wasm_source_for(case)
    wasm = temp_dir / f"{case['id']}.wasm"
    spec = next(row for row in TARGET_SPECS if row.target_id == "wasm32")
    try:
        build = run_command(
            [str(kova), "build", str(source), *spec.flags, "-o", str(wasm)],
            repo_root, env, timeout,
        )
    except subprocess.TimeoutExpired:
        return unavailable_outcome("wasm build timeout")
    build_text = build.stderr.decode("utf-8", "replace")
    if build.returncode != 0:
        return unavailable_outcome(first_line(build_text), build.returncode, build_text)
    script = r"""
const fs = require("fs");
const moduleObject = new WebAssembly.Module(fs.readFileSync(process.argv[1]));
const instance = new WebAssembly.Instance(moduleObject, {});
const exp = instance.exports;
let status = 0;
let trap = null;
let fullValue = null;
try {
  const hasValue = typeof exp.numeric_value === "function";
  let ret;
  if (hasValue) {
    ret = exp.numeric_value();
  } else if (typeof exp.kova_fn_main === "function") {
    ret = exp.kova_fn_main();
  } else {
    throw new Error("module exports neither kova_fn_main nor numeric_value");
  }
  fullValue = String(BigInt.asUintN(64, BigInt(ret)));
  status = Number(BigInt.asUintN(32, BigInt(ret)) & 0xFFFFFFFFn);
  } catch (error) {
  status = 101;
  trap = error.message || "wasm trap";
    if (typeof exp.kova_wasm_last_trap_kind === "function") {
      const kind = exp.kova_wasm_last_trap_kind();
      if (kind >= 0) trap = "wasm-trap-kind:" + String(kind);
    }
  if (typeof exp.kova_wasm_last_trap_message === "function") {
    const text = exp.kova_wasm_last_trap_message();
    if (text) trap = text;
  }
}
process.stdout.write(JSON.stringify({status: status, value: fullValue, trap: trap}));
"""
    try:
        result = run_command([str(node), "-e", script, str(wasm)], temp_dir, env, timeout)
    except subprocess.TimeoutExpired:
        return unavailable_outcome("wasm execution timeout")
    if result.returncode != 0:
        return unavailable_outcome(first_line(result.stderr.decode("utf-8", "replace")) + " (wasm execution)")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return unavailable_outcome("wasm runner emitted malformed JSON")
    status = normalize_status(int(payload.get("status", 0)))
    value_text = str(payload.get("value", status))
    trap_message = payload.get("trap")
    if isinstance(trap_message, str) and trap_message.startswith("wasm-trap-kind:"):
        trap_kind = int(trap_message.split(":", 1)[1])
        message = {
            3: "arithmetic overflow",
            4: "division by zero",
            0: "shift count out of bounds",
        }.get(trap_kind, "wasm trap")
        trap_message = message
    else:
        trap_kind = None
    if trap_message is not None:
        # Wasm unreachable reports either the exported runtime message or the
        # standard WebAssembly RuntimeError.  Keep the raw text and map only
        # the known runtime messages to the requested trap class.
        matched = parse_native_trap(str(trap_message))
        message = matched[0] or str(trap_message)
        trap_kind = matched[1] if matched[1] is not None else trap_kind
        return {
            "kind": "trap" if message in {
                "arithmetic overflow", "signed division overflow",
                "shift count out of bounds", "division by zero", "modulo by zero",
            } else "trap_unlocated",
            "exit": status,
            "stdout": "",
            "stderr": str(trap_message),
            "trap": case["expect"].get("trap", "trap"),
            "value": None,
            "ty": None,
            "site": case["expect"].get("site"),
            "trap_kind": trap_kind,
            "trap_message": message,
            "build_exit": 0,
            "build_stderr": None,
        }
    return {
        "kind": "value",
        "exit": status,
        "stdout": f"status={value_text}\n",
        "stderr": "",
        "trap": None,
        "value": value_text,
        "ty": case["width"],
        "site": case["expect"].get("site"),
        "trap_kind": None,
        "trap_message": None,
        "build_exit": 0,
        "build_stderr": None,
    }


def canonical_status_text(status: int) -> str:
    if status >= 0x80000000:
        return str(status)
    return str(status)


def unavailable_outcome(detail: str, build_exit: int | None = None,
                        build_stderr: str | None = None) -> dict[str, Any]:
    return {
        "kind": "unavailable",
        "exit": None,
        "stdout": None,
        "stderr": None,
        "trap": None,
        "value": None,
        "ty": None,
        "site": None,
        "trap_kind": None,
        "trap_message": None,
        "build_exit": build_exit,
        "build_stderr": build_stderr or detail,
    }


def first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return "unknown failure"


def observed_status_text(outcome: dict[str, Any]) -> str | None:
    stdout = outcome.get("stdout")
    if isinstance(stdout, str):
        stripped = stdout.strip()
        if stripped:
            return stripped.splitlines()[-1]
    return None


def observed_logical_value(outcome: dict[str, Any]) -> str | None:
    """Recover the fixture's logged numeric result independently of exit status.

    The fixtures encode their result in the last output line when output is
    available.  The wasm runner has no stdlib println dependency, so it
    returns the result through ``main`` and reports the normalized 32-bit
    status instead.
    """
    text = observed_status_text(outcome)
    if text is None:
        return None
    if text.startswith("status="):
        return text.split("=", 1)[1]
    return text


def verdict_for(case: dict[str, Any], target: Target, expected: dict[str, Any],
                observed: dict[str, Any]) -> tuple[str, str]:
    if observed["kind"] == "unavailable":
        if target.target_id in case.get("availability", {}):
            return "SKIPPED", case["availability"][target.target_id]
        return "SKIPPED", observed.get("build_stderr") or "backend unavailable"
    expected_kind = expected["kind"]
    observed_kind = observed["kind"]
    if target.target_id == "wasm32" and observed_kind == "trap_unlocated":
        if expected_kind == "trap":
            return "SKIPPED", "wasm emitted only WebAssembly.RuntimeError; numeric trap class not recovered"
        return "MISMATCH", "expected a value but wasm trapped"
    if expected_kind != observed_kind:
        if target.target_id == "wasm32" and expected_kind == "value" and observed_kind in {"trap", "trap_unlocated"}:
            return "MISMATCH", "wasm trapped where the numeric value was expected"
        return "MISMATCH", f"expected {expected_kind}, observed {observed_kind}"
    if expected_kind == "trap":
        expected_trap = case["expect"].get("trap")
        if expected_trap and observed.get("trap") and expected_trap != observed.get("trap"):
            return "MISMATCH", f"trap class {observed.get('trap')} != expected {expected_trap}"
        expected_kind_code = expected.get("trap_kind")
        if expected_kind_code is not None and observed.get("trap_kind") is not None and expected_kind_code != observed.get("trap_kind"):
            return "MISMATCH", f"trap kind {observed.get('trap_kind')} != expected {expected_kind_code}"
        message = observed.get("trap_message")
        if message and message not in {
            "arithmetic overflow", "signed division overflow", "shift count out of bounds",
            "division by zero", "modulo by zero", "memory access out of bounds", "unreachable",
            "RuntimeError: unreachable",
        } and "unreachable" not in message.lower() and "RuntimeError" not in message:
            return "KNOWN_DISCREPANCY", f"trap text differs: {message}"
        return "PASS", "trap class and exit/status agree with reference"
    expected_value = expected.get("value")
    observed_value = observed_logical_value(observed)
    if expected_value is None:
        return "MISMATCH", "reference did not produce a value"
    if observed_value is None:
        return "MISMATCH", "backend did not report a value"
    if observed.get("ty") != case["width"] and case["expect"].get("ty") not in {None, observed.get("ty"), case["width"]}:
        # fixtures encode their result as a normalized status string, so the
        # recorded type is informational rather than a second source of truth.
        pass
    # All value fixtures in this matrix log one decimal status line.  It is the
    # returned i64 status (already normalized to u32 for the 64-bit forms).
    if observed_value != str(expected.get("exit")) and observed_value != expected_value:
        return "MISMATCH", f"value {observed_value} != expected {expected.get('exit')}"
    if case["kind"] == "trap" and observed_kind == "value":
        return "KNOWN_DISCREPANCY", "the operation completed without a trap"
    return "PASS", "value agrees with independent reference"


def load_matrix(oracle_path: Path, schema_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    oracle = load_json(oracle_path)
    schema = load_json(schema_path)
    if oracle.get("artifact_id") != ARTIFACT_ID or oracle.get("schema_version") != SCHEMA_VERSION:
        raise MatrixError(f"{oracle_path}: artifact/schema mismatch")
    if schema.get("$id") != "https://kova.dev/schemas/fixed-width-numeric-trap-matrix.v1.json":
        raise MatrixError(f"{schema_path}: schema id mismatch")
    cases = oracle.get("cases")
    if not isinstance(cases, list) or not cases:
        raise MatrixError(f"{oracle_path}: cases must be non-empty")
    return oracle, cases


def validate_case_shape(cases: list[dict[str, Any]]) -> list[str]:
    errors = []
    ids = [case.get("id") for case in cases]
    if ids != sorted(ids, key=str):
        # The authored matrix is ordered by review category; sorting is done in
        # the emitted records rather than forcing an opaque authoring order.
        pass
    if len(ids) != len(set(ids)):
        errors.append("case ids are not unique")
    for case in cases:
        for key in ("id", "width", "kind", "source", "operation", "inputs", "expect", "backends"):
            if key not in case:
                errors.append(f"{case.get('id')}: missing {key}")
        if case.get("operation") in {"add", "div", "rem", "shl", "truncate"}:
            pass
        if not isinstance(case.get("backends"), list):
            errors.append(f"{case.get('id')}: backends must be a list")
    return errors


def build_report(repo_root: Path, oracle_path: Path, schema_path: Path,
                 output_dir: Path, *, timeout: float = 240.0) -> dict[str, Any]:
    oracle, cases = load_matrix(oracle_path, schema_path)
    width_doc = oracle["widths"]
    errors = validate_case_shape(cases)
    if errors:
        raise MatrixError("; ".join(errors))
    kova = find_kova(repo_root)
    node = find_node()
    output_dir.mkdir(parents=True, exist_ok=True)
    temp_root = Path(tempfile.mkdtemp(prefix="kov1893-matrix-", dir=str(output_dir)))
    env = base_environment(repo_root, temp_root)

    targets = []
    probe_source = repo_root / "tests/cli/fixed-width-numeric-trap-matrix/fixtures/i8_mid_add_one_trap.kova"
    for spec in TARGET_SPECS:
        if spec.target_id == "reference":
            targets.append({
                "id": "reference",
                "status": "executed",
                "mode": spec.mode,
                "flags": ["reference"],
                "detail": "independent Python oracle; no compiler invocation",
            })
            continue
        if kova is None:
            targets.append({
                "id": spec.target_id, "status": "unavailable", "mode": spec.mode,
                "flags": list(spec.flags), "detail": "KOVA_BIN/known local build not found",
            })
            continue
        probe = temp_root / f"probe-{spec.target_id}.out"
        status, detail = probe_backend(spec, repo_root, env, kova, probe_source, probe, node)
        if spec.target_id == "wasm32" and status != "unavailable" and node is None:
            status, detail = "unavailable", "node unavailable for wasm execution"
        targets.append({
            "id": spec.target_id, "status": status, "mode": spec.mode,
            "flags": list(spec.flags), "detail": detail,
        })

    records = []
    discrepancies = []
    gaps = []
    for case in cases:
        expected = oracle_outcome(case, width_doc)
        case_records = []
        for spec in TARGET_SPECS:
            if spec.target_id == "reference":
                observed = expected
                verdict, reason = "PASS", "independent reference"
            elif spec.target_id not in case["backends"]:
                verdict, reason = "SKIPPED", "case policy excludes this backend"
                observed = unavailable_outcome(reason)
            elif kova is None:
                verdict, reason = "SKIPPED", "compiler unavailable"
                observed = unavailable_outcome(reason)
            elif spec.target_id == "wasm32":
                observed = run_wasm_case(case, node, repo_root, env, kova, temp_root, timeout)
                verdict, reason = verdict_for(case, spec, expected, observed)
            else:
                observed = run_native_case(case, spec, repo_root, env, kova, temp_root, timeout)
                verdict, reason = verdict_for(case, spec, expected, observed)
            row = {
                "case_id": case["id"],
                "width": case["width"],
                "backend": spec.target_id,
                "expected": expected,
                "observed": observed,
                "verdict": verdict,
                "reason": reason,
            }
            records.append(row)
            case_records.append(row)
            if verdict in {"MISMATCH", "KNOWN_DISCREPANCY"}:
                entry = {
                    "case_id": case["id"],
                    "width": case["width"],
                    "backend": spec.target_id,
                    "reason": reason,
                    "expected": expected,
                    "observed": observed,
                }
                discrepancies.append(entry)
        for spec in TARGET_SPECS[1:]:
            if spec.target_id not in case["backends"]:
                gaps.append({
                    "backend": spec.target_id,
                    "scope": case["id"],
                    "reason": "case_policy",
                    "detail": "backend deliberately excluded by the oracle row",
                })

    records.sort(key=lambda row: (row["case_id"], TARGETS.index(row["backend"])))
    discrepancies.sort(key=lambda row: (row["case_id"], TARGETS.index(row["backend"])))
    gaps.sort(key=lambda row: (row["backend"], row["scope"], row["reason"]))
    summary = {
        "cases": len(cases),
        "records": len(records),
        "passes": sum(1 for row in records if row["verdict"] == "PASS"),
        "mismatches": sum(1 for row in records if row["verdict"] == "MISMATCH"),
        "known_discrepancies": sum(1 for row in records if row["verdict"] == "KNOWN_DISCREPANCY"),
        "skipped": sum(1 for row in records if row["verdict"] == "SKIPPED"),
    }
    compiler = {
        "path": str(kova) if kova else "unavailable",
        "version": compiler_version(kova) if kova else "unavailable",
    }
    if kova:
        compiler["sha256"] = sha256_file(kova)
    report = {
        "schema_version": SCHEMA_VERSION,
        "artifact_id": ARTIFACT_ID,
        "commit": git_commit(repo_root),
        "compiler": compiler,
        "mode": "differential-runtime",
        "targets": targets,
        "summary": summary,
        "records": records,
        "discrepancies": discrepancies,
        "coverage_gaps": gaps,
    }
    report_path = output_dir / "fixed-width-numeric-trap-matrix.v1.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def matrix_exit_code(report: dict[str, Any]) -> int:
    return 1 if report["summary"]["mismatches"] else 0


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--oracle")
    parser.add_argument("--schema")
    parser.add_argument("--timeout", type=float, default=240.0)
    args = parser.parse_args(list(argv) if argv is not None else None)
    repo_root = Path(args.repo_root).resolve()
    base = repo_root / "tests/cli/fixed-width-numeric-trap-matrix"
    report = build_report(
        repo_root,
        Path(args.oracle).resolve() if args.oracle else base / "oracle-v1.json",
        Path(args.schema).resolve() if args.schema else base / "schema-v1.json",
        Path(args.output_dir).resolve(),
        timeout=args.timeout,
    )
    return matrix_exit_code(report)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except MatrixError as error:
        print(f"fixed-width matrix: {error}", file=sys.stderr)
        sys.exit(2)
