#!/usr/bin/env python3
"""Tests for single-source C/Kova ABI layout generator and drift guard."""

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
GEN_SCRIPT = ROOT / "scripts/gen_abi_layouts.py"
SPEC_PATH = ROOT / "runtime/abi/abi_layout_spec.json"
C_TEST = ROOT / "tests/wave053/tier_b5/abi_layout_static_assert_test.c"
KOVA_OUT = ROOT / "runtime/abi/layout_consts.kova"
C_OUT = ROOT / "runtime/abi/include/kova/runtime/abi_layout_asserts.h"


def _extract_c_typedef(src: str, name: str) -> str:
    """Extract a verbatim `typedef struct ... { ... } <name>;` block from C source."""
    pattern = re.compile(rf"typedef struct\s*(?:\w+\s*)?\{{.*?\}}\s*{re.escape(name)}\s*;", re.S)
    # Walk all typedef struct endings matching `name;` and pick the innermost matching block.
    target = f"}} {name};"
    end_idx = src.find(target)
    if end_idx == -1:
        raise AssertionError(f"could not find typedef ending with {target!r}")
    # Scan backwards for matching `typedef struct` brace depth 0.
    depth = 0
    pos = end_idx
    while pos >= 0:
        ch = src[pos]
        if ch == "}":
            depth += 1
        elif ch == "{":
            depth -= 1
            if depth == 0:
                start = src.rfind("typedef struct", 0, pos)
                if start == -1:
                    raise AssertionError(f"missing `typedef struct` before {name}")
                return src[start : end_idx + len(target)]
        pos -= 1
    raise AssertionError(f"unbalanced braces extracting {name}")


def _extract_c_struct_body(src: str, name: str) -> str:
    """Extract a verbatim `struct <name> { ... };` definition from C source."""
    marker = f"struct {name} {{"
    start = src.find(marker)
    if start == -1:
        raise AssertionError(f"could not find {marker!r}")
    depth = 0
    for idx in range(start, len(src)):
        if src[idx] == "{":
            depth += 1
        elif src[idx] == "}":
            depth -= 1
            if depth == 0:
                semi = src.find(";", idx)
                return src[start : semi + 1]
    raise AssertionError(f"unbalanced braces extracting struct {name}")


class AbiLayoutGenTest(unittest.TestCase):
    def test_check_passes_on_repo(self):
        proc = subprocess.run(
            [sys.executable, "-B", str(GEN_SCRIPT), "--check"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("ABI layouts OK", proc.stdout)

    def test_c_kova_generated_parity_and_pure_lf(self):
        c_bytes = C_OUT.read_bytes()
        k_bytes = KOVA_OUT.read_bytes()
        self.assertNotIn(b"\r", c_bytes)
        self.assertNotIn(b"\r", k_bytes)
        self.assertIn(b"KOVA_ABI_LAYOUT_FINGERPRINT_U64", c_bytes)
        self.assertIn(b"ABI_LAYOUT_FINGERPRINT", k_bytes)
        self.assertIn(b"sizeof(((TYPE *)0)->", c_bytes)

    def _copy_mirrors(self, dst_root: Path) -> None:
        for rel in (
            "runtime/coro/stackless.kova",
            "runtime/sched/manager.kova",
            "runtime/sync/task_groups.kova",
            "runtime/io/watch.kova",
        ):
            dst = dst_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel, dst)

    def test_drift_detection_fails_on_mutated_mirror(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
            self._copy_mirrors(root)

            sl = root / "runtime/coro/stackless.kova"
            sl.write_text(
                sl.read_text(encoding="utf-8").replace(
                    "const SL_SCOPE_CHILD_ARG: usize = 16",
                    "const SL_SCOPE_CHILD_ARG: usize = 24",
                    1,
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-B", str(GEN_SCRIPT), "--check", "--root", str(root)],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("SL_SCOPE_CHILD_ARG", proc.stderr)
            self.assertEqual(len(spec["records"]), 18)

    def test_missing_or_non_decimal_mirror_const_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._copy_mirrors(root)

            sl = root / "runtime/coro/stackless.kova"
            text = sl.read_text(encoding="utf-8")
            text = text.replace("const S_READY_HEAD: usize = 32\n", "", 1)
            text = text.replace("const T_SLAB: usize = 40", "const T_SLAB: usize = 32 + 8", 1)
            sl.write_text(text, encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, "-B", str(GEN_SCRIPT), "--check", "--root", str(root)],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("missing required constant S_READY_HEAD", proc.stderr)
            self.assertIn("non-decimal/unrecognized expression for T_SLAB", proc.stderr)

    def test_overlap_validation_rejects_bad_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
            bad["records"][0]["fields"][1]["offset"] = 4
            bad_path = Path(tmp) / "bad.json"
            bad_path.write_text(json.dumps(bad), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", str(GEN_SCRIPT), "--spec", str(bad_path), "--check", "--skip-mirrors"],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("overlaps", proc.stderr)

    def test_c11_static_assert_parity_compiles_and_runs(self):
        cc = shutil.which("cc") or shutil.which("clang")
        if not cc:
            self.skipTest("no C compiler on PATH")
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "abi_layout_static_assert_test"
            build = subprocess.run(
                [
                    cc, "-std=c11", "-Wall", "-Wextra", "-Werror",
                    f"-I{ROOT / 'runtime/abi/include'}",
                    f"-I{ROOT / 'runtime/native'}",
                    str(C_TEST),
                    "-o", str(exe),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(build.returncode, 0, msg=build.stderr + build.stdout)
            run = subprocess.run([str(exe)], capture_output=True, text=True, check=True)
            self.assertIn("ABI layout static_assert parity OK", run.stdout)
            self.assertIn("task_alloc=1024B", run.stdout)

    def test_private_c_structs_match_verbatim_runtime_defs(self):
        cc = shutil.which("cc") or shutil.which("clang")
        if not cc:
            self.skipTest("no C compiler on PATH")
        pal_src = (ROOT / "runtime/native/rt_stackless_pal.c").read_text(encoding="utf-8")
        park_src = (ROOT / "runtime/native/rt_stackless_park.c").read_text(encoding="utf-8")

        wait_target_def = _extract_c_typedef(pal_src, "sl_wait_target_t")
        task_plat_def = _extract_c_typedef(pal_src, "sl_task_platform_t")
        manager_def = _extract_c_typedef(pal_src, "sl_manager_view_t")
        tw_sleep_def = _extract_c_struct_body(pal_src, "sl_tw_sleep_entry")
        scope_child_def = _extract_c_typedef(park_src, "sl_scope_child_desc_t")

        harness = f"""
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "kova/runtime/abi_layout_asserts.h"
#include "rt_stackless_internal.h"
#include "rt_sched_internal.h"
#include "task_envelope.h"

struct sl_tw_sleep_pool;
typedef struct sl_tw_sleep_pool sl_tw_sleep_pool_t;
typedef struct sl_tw_sleep_entry sl_tw_sleep_entry_t;

{wait_target_def}
{task_plat_def}
{manager_def}
{tw_sleep_def}
{scope_child_def}

KOVA_ABI_ASSERT_SL_TASK_PLATFORM_T(sl_task_platform_t)
KOVA_ABI_ASSERT_SL_MANAGER_VIEW_T(sl_manager_view_t)
KOVA_ABI_ASSERT_SL_TW_SLEEP_ENTRY_T(sl_tw_sleep_entry_t)
KOVA_ABI_ASSERT_SL_SCOPE_CHILD_DESC_T(sl_scope_child_desc_t)

int main(void) {{ return 0; }}
"""
        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / "verbatim_private_abi_test.c"
            exe_path = Path(tmp) / "verbatim_private_abi_test"
            src_path.write_text(harness, encoding="utf-8")
            build = subprocess.run(
                [
                    cc, "-std=c11", "-Wall", "-Wextra", "-Werror",
                    f"-I{ROOT / 'runtime/abi/include'}",
                    f"-I{ROOT / 'runtime/native'}",
                    str(src_path),
                    "-o", str(exe_path),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(build.returncode, 0, msg=build.stderr + build.stdout)

    def test_field_width_narrowing_fails_c11_assert(self):
        cc = shutil.which("cc") or shutil.which("clang")
        if not cc:
            self.skipTest("no C compiler on PATH")
        # Narrow `desc` from 8 bytes to 4 bytes while keeping overall size/alignment via pad.
        narrowed = """
#include <stdint.h>
#include "kova/runtime/abi_layout_asserts.h"
typedef struct {
    uint64_t task;
    uint32_t desc;
    uint32_t _pad;
    uint64_t done;
} narrowed_permit_t;
KOVA_ABI_ASSERT_SL_PERMIT_JOB_PREFIX_T(narrowed_permit_t)
int main(void) { return 0; }
"""
        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / "narrow.c"
            obj_path = Path(tmp) / "narrow.o"
            src_path.write_text(narrowed, encoding="utf-8")
            proc = subprocess.run(
                [
                    cc, "-std=c11", "-c",
                    f"-I{ROOT / 'runtime/abi/include'}",
                    str(src_path), "-o", str(obj_path),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("size mismatch", proc.stderr)


if __name__ == "__main__":
    unittest.main()
