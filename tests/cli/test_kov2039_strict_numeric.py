"""KOV-2039 strict float / fixed-width numeric parity matrix via the public CLI.

Three import-free fixtures drive the matrix:

* ``kov2039_strict_numeric_core.kova`` is a single ``main`` body that prints
  strict IEEE-754 identity/ordering, signed-zero bits, subnormals, +/-Infinity,
  separate rounding, fixed-width ordinary arithmetic, division/remainder values,
  and short-circuit results. The monolithic body also runs under strict Direct
  on hosts with native Direct body lowering.
* ``kov2039_strict_numeric.kova`` adds an explicit FMA discriminator and
  argv-selected runtime traps.  It links only where runtime float FMA and argv
  support exist (LLVM and the Direct fallback). Strict Direct rejects those
  runtime calls, and the coverage report records the rejection.
* ``kov2039_strict_numeric_wasm.kova`` exposes the same value vectors through an
  exported ``numeric_case`` accessor for a Node/Wasm run.

Compile-time constant folding is checked through ``kova check --format=json``
without building.  Builds are cached per (fixture, backend, opt) so each unit
case is compiled once per backend rather than once per selector.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
CORE_FIXTURE = ROOT / "tests/cli/kov2039_strict_numeric_core.kova"
ARGV_FIXTURE = ROOT / "tests/cli/kov2039_strict_numeric.kova"
WASM_FIXTURE = ROOT / "tests/cli/kov2039_strict_numeric_wasm.kova"
WASM_TARGET = ("--target=wasm32-unknown-unknown",)
DIRECT_BACKENDS = {"direct-aarch64", "direct-x86_64"}
EMITTED_BACKEND = re.compile(r"^kova cgu emit (?:pkg|cgu)=(\S+) backend=([\w-]+)", re.MULTILINE)
DIRECT_UNAVAILABLE = (
    "CBPIR body lowering pending on target host",
    "direct-strict requires Debug (-O0), non-shared, supported direct target",
)

TRAP_EXIT = 101
TRAP_TEXT = {
    "arithmetic_overflow": "arithmetic overflow",
    "signed_div_overflow": "signed division overflow",
    "div_by_zero": "division by zero",
    "rem_by_zero": "modulo by zero",
    "invalid_shift": "shift count out of bounds",
}

# Every core line, keyed by position, with the exact expected value.
CORE_EXPECTED = (
    ("nan_class", "62"),
    ("zero_class", "13"),
    ("f64_neg_zero_bits", "-9223372036854775808"),
    ("f64_pos_zero_bits", "0"),
    ("f32_neg_zero_bits", "2147483648"),
    ("f64_min_subnormal", "1"),
    ("f32_min_subnormal", "1"),
    ("separate_f64", "0"),
    ("separate_f32", "0"),
    ("infinity_class", "15"),
    ("i8_min_plus_one", "-128"),
    ("u8_shl7", "128"),
    ("i32_shl31", "-2147483648"),
    ("u8_shr1", "127"),
    ("i8_shr1", "-1"),
    ("i8_min_rem_minus_one", "0"),
    ("i32_div_neg", "-3"),
    ("i32_rem_neg", "-1"),
    ("i16_neg", "32767"),
    ("short_circuit", "37"),
)
CORE_VALUES = tuple(value for _name, value in CORE_EXPECTED)

# Direct can emit at -O0. The permissive flag uses LLVM for optimized builds.
BACKEND_FLAGS = {"llvm": "--backend=llvm", "direct": "--backend=direct",
                 "direct-strict": "--backend=direct-strict"}
OPT_LEVELS = {"dev": "--opt=0", "opt2": "--opt=2", "release": "--release"}

# Wasm companion cases (`numeric_case(index)`), expected 64-bit observations.
WASM_EXPECTED = (
    ("nan_class", "62"),
    ("zero_class", "13"),
    ("f64_neg_zero_bits", "-9223372036854775808"),
    ("f64_pos_zero_bits", "0"),
    ("f32_neg_zero_bits", "2147483648"),
    ("f64_min_subnormal", "1"),
    ("f32_min_subnormal", "1"),
    ("separate_f64", "0"),
    ("separate_f32", "0"),
    ("infinity_class", "15"),
    ("fixed_values_grid", "511"),
)

# For each selector, change one operand to exercise both sides of the guard.
TRAP_CASES = {
    "trap_add": ((127, 1), "arithmetic_overflow", (127, 0), "127"),
    "trap_div": ((-128, -1), "signed_div_overflow", (-128, 1), "-128"),
    "trap_rem": ((5, 0), "rem_by_zero", (5, 2), "1"),
    "trap_shl": ((1, 8), "invalid_shift", (1, 7), "128"),
    "trap_shr": ((2, 64), "invalid_shift", (2, 1), "1"),
}
# Separate-rounding product+add must be 0; explicit FMA retains the residual.
F64_OPERANDS = (0x3FF0000000000001, 0x3FEFFFFFFFFFFFFE, -0x4010000000000000)
F32_OPERANDS = (0x3F800001, 0x3F7FFFFE, 0xBF800000)
FMA_SELECTORS = {
    "separate_f64": (F64_OPERANDS, "0"),
    "separate_f32": (F32_OPERANDS, "0"),
    "fused_f64": (F64_OPERANDS, "-5084563979301289984"),
    "fused_f32": (F32_OPERANDS, "2826960896"),
}


def find_kova() -> Path | None:
    for raw in (
        os.environ.get("KOVA2039_BIN"),
        os.environ.get("KOVA_BIN"),
        str(ROOT / "build/kov2039/kova.exe"),
        str(ROOT / "build/win-rel/kova.exe"),
    ):
        if raw and Path(raw).is_file():
            return Path(raw)
    return None


def build_env(temp: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["KOVA_NO_CACHE"] = "1"
    env["KEEL_FRONTEND_CACHE"] = "0"
    env["KEEL_CGU_CACHE"] = "0"
    env["KOVA_DIRECT_TRACE"] = "1"
    env["KOVA_CGU_TIMINGS"] = "1"
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_SOURCE_ROOT"] = str(ROOT)
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    env["KEEL_GLOBAL_CACHE_DIR"] = str(temp / "cache")
    return env


def normalize_status(returncode: int) -> int:
    if os.name == "nt" and -0xFFFFFFFF <= returncode < 0:
        return returncode & 0xFFFFFFFF
    return returncode


def trap_kind(text: str) -> str | None:
    match = re.search(r"keel runtime trap: ([^\r\n]+)", text)
    if not match:
        return None
    observed = match.group(1).strip()
    for kind, message in TRAP_TEXT.items():
        if observed == message:
            return kind
    return None


class StrictNumericParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova()
        cls.tempdir = tempfile.TemporaryDirectory(prefix="kov2039-")
        cls.temp = Path(cls.tempdir.name)
        cls.builds: dict[tuple[str, str], dict] = {}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tempdir.cleanup()

    def setUp(self) -> None:
        if self.kova is None:
            message = "set KOVA_BIN or build build/kov2039/kova.exe"
            if os.environ.get("KOV2039_LIVE"):
                self.fail(message)
            self.skipTest(message)

    def require_live(self) -> None:
        if not os.environ.get("KOV2039_LIVE"):
            self.skipTest("set KOV2039_LIVE=1 for the compiler execution matrix")

    # -- cached build per (fixture, backend, opt) ----------------------------
    def build(self, fixture: Path, backend: str, opt: str, extra: tuple[str, ...] = ()) -> dict:
        key = (fixture.stem, f"{backend}-{opt}" + ("-wasm" if extra else ""))
        if key not in self.builds:
            flags = (BACKEND_FLAGS[backend], OPT_LEVELS[opt], *extra)
            if any("--target=wasm32" in flag for flag in extra):
                suffix = ".wasm"
            elif os.name == "nt":
                suffix = ".exe"
            else:
                suffix = ""
            exe = self.temp / (fixture.stem + "_" + f"{backend}-{opt}".replace("-", "_") + suffix)
            result = subprocess.run(
                [str(self.kova), "build", str(fixture), *flags, "-o", str(exe)],
                cwd=ROOT, env=build_env(self.temp), capture_output=True, text=True, timeout=180,
            )
            output = result.stdout + result.stderr
            self.builds[key] = {
                "kind": "build_error" if result.returncode else "built",
                "exe": exe if result.returncode == 0 else None,
                "text": output,
                "backends": {
                    emitted for package, emitted in EMITTED_BACKEND.findall(output)
                    if package == fixture.stem
                },
            }
        return self.builds[key]

    def assert_emission(self, built: dict, expected: set[str]) -> None:
        self.assertEqual(built["kind"], "built", built["text"])
        self.assertEqual(built["backends"], expected, built["text"])

    def direct_unavailable(self, built: dict) -> str | None:
        if built["kind"] == "build_error":
            return next((reason for reason in DIRECT_UNAVAILABLE if reason in built["text"]), None)
        return None

    def run_exe(self, exe: Path, args: tuple[str, ...] = ()) -> dict:
        result = subprocess.run(
            [str(exe), *args], cwd=self.temp, env=build_env(self.temp),
            capture_output=True, text=True, timeout=60,
        )
        combined = result.stdout + result.stderr
        observed = trap_kind(combined)
        return {
            "kind": "trap" if observed else "value",
            "exit": normalize_status(result.returncode),
            "stdout": result.stdout, "stderr": result.stderr, "trap": observed,
        }

    def core_lines(self, backend: str, opt: str) -> list[str]:
        built = self.build(CORE_FIXTURE, backend, opt)
        if backend == "direct-strict":
            reason = self.direct_unavailable(built)
            if reason:
                self.skipTest(reason)
        self.assertEqual(built["kind"], "built", built["text"])
        result = self.run_exe(built["exe"])
        self.assertEqual(result["kind"], "value", result)
        self.assertEqual(result["exit"], 0, result)
        return [line.strip() for line in result["stdout"].splitlines() if line.strip()]

    # -- strict float + fixed-width vectors per backend ----------------------
    def test_core_values_per_backend(self) -> None:
        self.require_live()
        for backend in BACKEND_FLAGS:
            with self.subTest(backend=backend):
                observed = self.core_lines(backend, "dev")
                self.assertEqual(len(observed), len(CORE_VALUES), (backend, observed))
                self.assertEqual(observed, list(CORE_VALUES), (backend, observed))

    def test_core_values_dev_opt2_release_invariant(self) -> None:
        self.require_live()
        for backend in ("llvm", "direct"):
            with self.subTest(backend=backend):
                dev = self.core_lines(backend, "dev")
                opt2 = self.core_lines(backend, "opt2")
                release = self.core_lines(backend, "release")
                self.assertEqual(dev, list(CORE_VALUES), f"{backend} dev")
                self.assertEqual(dev, opt2, f"{backend} opt2")
                self.assertEqual(dev, release, f"{backend} release")
        self.assertEqual(
            self.core_lines("llvm", "release"),
            self.core_lines("direct", "release"),
            "LLVM vs Direct-requested LLVM fallback at Release",
        )
        # direct-strict has no release mode; its debug values were pinned above.

    # -- argv fixture: FMA discriminator + runtime traps ---------------------
    def test_separate_rounding_is_not_a_fused_multiply_add(self) -> None:
        self.require_live()
        for backend in ("llvm", "direct"):
            for opt in OPT_LEVELS:
                built = self.build(ARGV_FIXTURE, backend, opt)
                with self.subTest(backend=backend, opt=opt):
                    self.assert_emission(built, {"llvm"})
                    for selector, (operands, expected) in FMA_SELECTORS.items():
                        self.assert_value(built["exe"], selector, operands, expected)

    def assert_value(self, exe: Path, selector: str, operands: tuple[int, ...], expected: str) -> None:
        result = self.run_exe(exe, (selector, *map(str, operands)))
        self.assertEqual(result["kind"], "value", result)
        self.assertEqual(result["exit"], 0, result)
        self.assertEqual(result["stdout"].strip(), expected, result)

    def test_runtime_traps_match_constant_semantics(self) -> None:
        self.require_live()
        for backend in ("llvm", "direct"):
            for opt in OPT_LEVELS:
                built = self.build(ARGV_FIXTURE, backend, opt)
                with self.subTest(backend=backend, opt=opt):
                    self.assert_emission(built, {"llvm"})
                    for selector, (operands, kind, safe_operands, expected) in TRAP_CASES.items():
                        result = self.run_exe(built["exe"], (selector, *map(str, operands)))
                        self.assertEqual(result["kind"], "trap", result)
                        self.assertEqual(result["exit"], TRAP_EXIT, result)
                        self.assertEqual(result["trap"], kind, result)
                        self.assert_value(built["exe"], selector, safe_operands, expected)

    # -- compile-time constant folding trap parity --------------------------
    def check_constant(self, decl: str) -> tuple[int, str]:
        source = f"package kov2039_const\n\n{decl}\n\nfn main() -> i64 {{ return 0 }}\n"
        path = self.temp / "const.kova"
        path.write_text(source, encoding="utf-8", newline="\n")
        result = subprocess.run(
            [str(self.kova), "check", str(path), "--format=json"],
            cwd=ROOT, env=build_env(self.temp), capture_output=True, text=True, timeout=120,
        )
        return result.returncode, result.stdout + result.stderr

    def test_constant_folding_traps(self) -> None:
        self.require_live()
        cases = {
            "u8_add": ("const VALUE: u8 = 255u8 + 1u8", "integer overflow in constant addition"),
            "i8_mul": ("const VALUE: i8 = -128i8 * -1i8", "integer overflow in constant multiplication"),
            "i8_neg": ("const VALUE: i8 = -(-128i8)", "integer overflow in constant negation"),
            "i8_div": ("const VALUE: i8 = -128i8 / -1i8", "integer overflow in constant division"),
            "u8_div0": ("const VALUE: u8 = 5u8 / 0u8", "division by zero in constant expression"),
            "u8_rem0": ("const VALUE: u8 = 5u8 % 0u8", "remainder by zero in constant expression"),
            "u8_shl": ("const VALUE: u8 = 1u8 << 8u8", "shift count out of range in constant expression"),
        }
        for name, (decl, expected_text) in cases.items():
            with self.subTest(case=name):
                returncode, output = self.check_constant(decl)
                self.assertNotEqual(returncode, 0, output)
                self.assertIn(expected_text, output)

    def test_constant_folding_valid_boundaries(self) -> None:
        self.require_live()
        valid = {
            "u8_ok": "const VALUE: u8 = 200u8 + 55u8",
            "i8_min": "const VALUE: i8 = -128i8",
            "i8_shift_max": "const VALUE: i8 = 1i8 << 6i8",
        }
        for name, decl in valid.items():
            with self.subTest(case=name):
                returncode, output = self.check_constant(decl)
                self.assertEqual(returncode, 0, output)

    # -- Wasm value/ordering parity through exported accessor ---------------
    def wasm_prerequisites(self) -> tuple[str | None, str | None]:
        node = shutil.which("node")
        if node is None:
            return None, "node unavailable for Wasm parity"

        probe = self.temp / "kov2039_wasm_probe.kova"
        probe.write_text("package kov2039_wasm_probe\nfn main() -> i64 { return 0 }\n",
                         encoding="utf-8", newline="\n")
        built = self.build(probe, "llvm", "dev", WASM_TARGET)
        if built["kind"] == "build_error":
            for missing in (
                "standalone Wasm runtime not found",
                "wasm-ld.exe not found on PATH",
                "No available targets are compatible with triple",
            ):
                if missing in built["text"]:
                    return None, missing
        self.assertEqual(built["kind"], "built", built["text"])
        return node, None

    def test_wasm_value_and_ordering_parity(self) -> None:
        self.require_live()
        node, reason = self.wasm_prerequisites()
        if reason:
            self.skipTest(reason)
        self.assert_wasm_values(node, self.build(WASM_FIXTURE, "llvm", "dev", WASM_TARGET))

    # -- coverage honesty --------------------------------------------------
    def test_backend_coverage_report(self) -> None:
        self.require_live()
        summary: dict[str, str] = {}
        strict_core = self.build(CORE_FIXTURE, "direct-strict", "dev")
        reason = self.direct_unavailable(strict_core)
        if reason:
            summary["core-direct-strict-dev"] = f"uncovered({reason})"
            core_dev_backend = {"llvm"}
        else:
            self.assertEqual(strict_core["kind"], "built", strict_core["text"])
            core_dev_backend = strict_core["backends"]
            self.assertEqual(len(core_dev_backend), 1, strict_core["text"])
            self.assertTrue(core_dev_backend <= DIRECT_BACKENDS, strict_core["text"])
            summary["core-direct-strict-dev"] = f"native(backend={next(iter(core_dev_backend))})"

        for fixture, name in ((CORE_FIXTURE, "core"), (ARGV_FIXTURE, "argv")):
            for backend in ("llvm", "direct"):
                for opt in OPT_LEVELS:
                    built = self.build(fixture, backend, opt)
                    expected = {"llvm"}
                    if fixture == CORE_FIXTURE and backend == "direct" and opt == "dev":
                        expected = core_dev_backend
                    self.assert_emission(built, expected)
                    emitted = next(iter(built["backends"]))
                    status = "fallback" if backend == "direct" and emitted == "llvm" else "emitted"
                    summary[f"{name}-{backend}-{opt}"] = f"{status}(backend={emitted})"

        strict_argv = self.build(ARGV_FIXTURE, "direct-strict", "dev")
        self.assertEqual(strict_argv["kind"], "build_error", strict_argv["text"])
        reason = self.direct_unavailable(strict_argv)
        if not reason:
            rejection = re.search(r"direct_\w+_fallback: [^\r\n]*keel_(?:argv|math_fma)[^\r\n]*",
                                  strict_argv["text"])
            self.assertIsNotNone(rejection, strict_argv["text"])
            reason = rejection.group(0)
        summary["argv-direct-strict-dev"] = f"uncovered({reason})"

        node, reason = self.wasm_prerequisites()
        if reason:
            summary["wasm32"] = f"uncovered({reason})"
        else:
            wasm = self.build(WASM_FIXTURE, "llvm", "dev", WASM_TARGET)
            self.assert_wasm_values(node, wasm)
            summary["wasm32"] = f"executed-match(backend={next(iter(wasm['backends']))})"
        print("\nKOV-2039 coverage: " + "; ".join(f"{k}={v}" for k, v in sorted(summary.items())))

    def assert_wasm_values(self, node: str, built: dict) -> None:
        self.assert_emission(built, {"llvm"})
        expected = [value for _name, value in WASM_EXPECTED]
        result = subprocess.run(
            [node, "--input-type=commonjs", "-e", self.wasm_script()],
            cwd=self.temp, env=dict(os.environ, WASM_PATH=str(built["exe"])),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        observed = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        self.assertEqual(observed, expected, result.stdout)

    def wasm_script(self) -> str:
        return (
            "const fs=require('fs');"
            "const m=new WebAssembly.Module(fs.readFileSync(process.env.WASM_PATH));"
            "const i=new WebAssembly.Instance(m,{});const e=i.exports;"
            "const out=[];for(let k=0;k<" + str(len(WASM_EXPECTED)) + ";k++){"
            "out.push(String(e.numeric_case(k)));}process.stdout.write(out.join('\\n'));"
        )


if __name__ == "__main__":
    unittest.main()
