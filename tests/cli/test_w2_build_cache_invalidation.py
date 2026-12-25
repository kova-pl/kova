"""Regression tests for FINDING-2 (external link inputs) & FINDING-3 (compiler identity)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
RT_LIB = Path(os.environ.get("KOVA_RT_LIB", ROOT / "build" / "libkova_rt.a")).resolve()

_STRIP_SUFFIXES = ("_NO_CACHE", "_CACHE_DIR", "_SOURCE_ROOT", "_INSTALLED_ROOT", "_STD_DIR")


def find_cc() -> str:
    for candidate in ("cc", "clang", "gcc"):
        path = shutil.which(candidate)
        if path:
            return path
    raise RuntimeError("No C compiler (cc/clang/gcc) found in PATH")


def find_ar() -> str:
    for candidate in ("ar", "llvm-ar"):
        path = shutil.which(candidate)
        if path:
            return path
    raise RuntimeError("No archiver (ar/llvm-ar) found in PATH")


def base_env(cache_dir: Path, **extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("KOVA_") and not k.endswith(_STRIP_SUFFIXES)
    }
    env.update(
        KOVA_CACHE_DIR=str(cache_dir),
        KOVA_GLOBAL_CACHE_DIR=str(cache_dir),
        KOVA_SOURCE_ROOT=str(ROOT),
        KOVA_STD_DIR=str(ROOT / "std"),
        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
    )
    if RT_LIB.exists():
        env["KOVA_RT_LIB"] = str(RT_LIB)
    env.update(extra)
    return env


def compile_c_obj(cc: str, src: Path, obj: Path, value: int, sym: str = "ext_val") -> None:
    src.write_text(f"#include <stdint.h>\nint64_t {sym}(void) {{ return {value}; }}\n", encoding="utf-8")
    subprocess.run([cc, "-O2", "-c", str(src), "-o", str(obj)], check=True, capture_output=True, text=True)


def list_qdb_files(cache_dir: Path) -> set[str]:
    found: set[str] = set()
    for name in ("m22-qdb", "m22-qdb-local"):
        qdb = cache_dir / name
        if qdb.exists():
            for path in qdb.rglob("*"):
                if path.is_file():
                    found.add(path.relative_to(cache_dir).as_posix())
    return found


class W2BuildCacheInvalidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="kova-w2-cache-")
        self.root = Path(self.tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self.cc = find_cc()
        self.ar = find_ar()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_ext_project(self, name: str) -> tuple[Path, Path]:
        proj = self.root / name
        src = proj / "src"
        src.mkdir(parents=True)
        (proj / "mod.kova").write_text(f'Mod {{ name: "{name}", paths: ["src"] }}\n', encoding="utf-8")
        (src / "main.kova").write_text(
            'package app\n'
            'extern "C" fn ext_val() -> i64\n'
            'pub fn main() -> i32 { return builtin.lossy_to[i32](unsafe { ext_val() }) }\n',
            encoding="utf-8",
        )
        out = proj / "app"
        return proj, out

    def _run_build(
        self,
        compiler: Path,
        proj: Path,
        out: Path,
        extra_args: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        args = [str(compiler), "build", str(proj), "-o", str(out), "--timings"]
        if extra_args:
            args.extend(extra_args)
        env = base_env(self.cache, **(extra_env or {}))
        res = subprocess.run(args, cwd=proj, env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(res.returncode, 0, f"build failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        return res

    def _run_bin(self, binary: Path) -> int:
        res = subprocess.run([str(binary)], capture_output=True, text=True, timeout=30)
        return res.returncode

    def _assert_hot_noop(self, text: str) -> None:
        self.assertRegex(text, r"(?m)^lld_link\s+0$", f"expected hot_noop (lld_link 0):\n{text}")
        self.assertRegex(text, r"CGU cache\s+0/0 hits\s*\|\s*0 misses", f"expected hot_noop CGU 0/0:\n{text}")

    def _assert_relinked(self, text: str) -> None:
        self.assertRegex(text, r"(?m)^lld_link\s+[1-9]\d*$", f"expected re-link (lld_link > 0):\n{text}")

    def test_finding2_link_lib_obj_invalidates_noop_racy_clean_and_m22_link(self) -> None:
        proj, out = self._make_ext_project("ext_obj_proj")
        ext_c = self.root / "ext.c"
        ext_o = self.root / "ext.o"
        compile_c_obj(self.cc, ext_c, ext_o, 11)

        # 1. Cold build -> exit code 11.
        self._run_build(KOVA, proj, out, [f"--link-lib={ext_o}"])
        self.assertEqual(self._run_bin(out), 11)

        # 2. Unmodified rebuild -> must hit hot_noop.
        r_hot = self._run_build(KOVA, proj, out, [f"--link-lib={ext_o}"])
        self._assert_hot_noop(r_hot.stdout + r_hot.stderr)
        self.assertEqual(self._run_bin(out), 11)

        # 3. Same-second in-place rebuild of ext.o (triggers 2s racy-clean guard + binary bytes hash).
        compile_c_obj(self.cc, ext_c, ext_o, 22)
        r_mut = self._run_build(KOVA, proj, out, [f"--link-lib={ext_o}"])
        self._assert_relinked(r_mut.stdout + r_mut.stderr)
        self.assertEqual(self._run_bin(out), 22)

        # 4. Delete m22-noop, rebuild ext.o in place -> m22-link MUST invalidate and re-link.
        noop_dir = self.cache / "m22-noop"
        if noop_dir.exists():
            shutil.rmtree(noop_dir)
        compile_c_obj(self.cc, ext_c, ext_o, 33)
        r_link = self._run_build(KOVA, proj, out, [f"--link-lib={ext_o}"])
        self._assert_relinked(r_link.stdout + r_link.stderr)
        self.assertEqual(self._run_bin(out), 33)

    @unittest.skipUnless(os.name != "nt", "symlink test requires POSIX symlinks")
    def test_finding2_symlink_link_lib_target_replacement_invalidates(self) -> None:
        proj, out = self._make_ext_project("ext_symlink_proj")
        target_dir = self.root / "real_libs"
        target_dir.mkdir()
        ext_c = target_dir / "sym_ext.c"
        real_o = target_dir / "real_ext.o"
        link_o = self.root / "link_ext.o"
        compile_c_obj(self.cc, ext_c, real_o, 51)
        link_o.symlink_to(real_o)

        # Backdate symlink (and initial target) >2s past QBUILD_RACY_CLEAN_NS so
        # post-racy-clean target mutation is genuinely tested (not racy-clean re-hash).
        old_ns = os.lstat(link_o).st_mtime_ns - 10_000_000_000
        os.utime(real_o, ns=(old_ns, old_ns))
        if os.utime in os.supports_follow_symlinks:
            os.utime(link_o, ns=(old_ns, old_ns), follow_symlinks=False)

        # 1. Cold build via symlinked --link-lib -> exit code 51.
        self._run_build(KOVA, proj, out, [f"--link-lib={link_o}"])
        self.assertEqual(self._run_bin(out), 51)

        # 2. Unmodified rebuild -> must hit hot_noop.
        r_hot = self._run_build(KOVA, proj, out, [f"--link-lib={link_o}"])
        self._assert_hot_noop(r_hot.stdout + r_hot.stderr)
        self.assertEqual(self._run_bin(out), 51)

        # 3. Replace symlink target in place while link_o's own lstat mtime stays >2s old
        #    -> must invalidate m22-noop via resolved target stat and re-link (52).
        compile_c_obj(self.cc, ext_c, real_o, 52)
        r_mut = self._run_build(KOVA, proj, out, [f"--link-lib={link_o}"])
        self._assert_relinked(r_mut.stdout + r_mut.stderr)
        self.assertEqual(self._run_bin(out), 52)

        # 4. Retarget symlink to a distinct backdated object -> must invalidate m22-noop (54).
        real_o_2 = target_dir / "real_ext_2.o"
        compile_c_obj(self.cc, ext_c, real_o_2, 54)
        os.utime(real_o_2, ns=(old_ns, old_ns))
        link_o.unlink()
        link_o.symlink_to(real_o_2)
        r_retarget = self._run_build(KOVA, proj, out, [f"--link-lib={link_o}"])
        self._assert_relinked(r_retarget.stdout + r_retarget.stderr)
        self.assertEqual(self._run_bin(out), 54)

        # 5. Delete m22-noop and replace symlink target -> m22-link must invalidate and re-link (53).
        noop_dir = self.cache / "m22-noop"
        if noop_dir.exists():
            shutil.rmtree(noop_dir)
        compile_c_obj(self.cc, ext_c, real_o_2, 53)
        r_link = self._run_build(KOVA, proj, out, [f"--link-lib={link_o}"])
        self._assert_relinked(r_link.stdout + r_link.stderr)
        self.assertEqual(self._run_bin(out), 53)

    def test_finding2_archive_and_kova_rt_lib_invalidation(self) -> None:
        proj, out = self._make_ext_project("ext_ar_proj")
        ext_c = self.root / "ar_ext.c"
        ext_o = self.root / "ar_ext.o"
        ext_a = self.root / "libext.a"
        compile_c_obj(self.cc, ext_c, ext_o, 41)
        subprocess.run([self.ar, "rcs", str(ext_a), str(ext_o)], check=True)

        # 1. Build with external .a archive -> 41.
        self._run_build(KOVA, proj, out, [f"--link-lib={ext_a}"])
        self.assertEqual(self._run_bin(out), 41)

        # 2. Replace .a in place -> must invalidate and return 42.
        compile_c_obj(self.cc, ext_c, ext_o, 42)
        ext_a.unlink()
        subprocess.run([self.ar, "rcs", str(ext_a), str(ext_o)], check=True)
        r_ar = self._run_build(KOVA, proj, out, [f"--link-lib={ext_a}"])
        self._assert_relinked(r_ar.stdout + r_ar.stderr)
        self.assertEqual(self._run_bin(out), 42)

        # 3. KOVA_RT_LIB in-place replacement must invalidate m22-noop and m22-link.
        if RT_LIB.exists():
            rt_dir = self.root / "rt_copy_dir"
            rt_dir.mkdir()
            for sib in RT_LIB.parent.glob("libkova*.a"):
                if sib.name == RT_LIB.name:
                    continue
                dst_sib = rt_dir / sib.name
                if os.name != "nt":
                    dst_sib.symlink_to(sib)
                else:
                    shutil.copy2(sib, dst_sib)
            rt_copy = rt_dir / RT_LIB.name
            shutil.copy2(RT_LIB, rt_copy)
            self._run_build(KOVA, proj, out, [f"--link-lib={ext_a}"], {"KOVA_RT_LIB": str(rt_copy)})
            r_rt_hot = self._run_build(KOVA, proj, out, [f"--link-lib={ext_a}"], {"KOVA_RT_LIB": str(rt_copy)})
            self._assert_hot_noop(r_rt_hot.stdout + r_rt_hot.stderr)

            # Mutate rt_copy in place by appending a harmless extra object file.
            extra_c = self.root / "rt_extra.c"
            extra_o = self.root / "rt_extra.o"
            compile_c_obj(self.cc, extra_c, extra_o, 99, sym="kova_w2_rt_probe_sym")
            subprocess.run([self.ar, "rs", str(rt_copy), str(extra_o)], check=True)

            r_rt_mut = self._run_build(KOVA, proj, out, [f"--link-lib={ext_a}"], {"KOVA_RT_LIB": str(rt_copy)})
            self._assert_relinked(r_rt_mut.stdout + r_rt_mut.stderr)
            self.assertEqual(self._run_bin(out), 42)

    def test_finding3_compiler_identity_invalidates_qdb_and_obj_preserving_layout(self) -> None:
        proj = self.root / "compiler_id_proj"
        src = proj / "src"
        src.mkdir(parents=True)
        (proj / "mod.kova").write_text('Mod { name: "cid_app", paths: ["src"] }\n', encoding="utf-8")
        (src / "main.kova").write_text(
            "package cid_app\npub fn main() -> i32 { return 7 }\n",
            encoding="utf-8",
        )
        out = proj / "cid_app"
        trace_env = {"KOVA_ZERO_KIR_TRACE": "1"}

        # 1. Cold build with original compiler.
        self._run_build(KOVA, proj, out, extra_env=trace_env)
        self.assertEqual(self._run_bin(out), 7)

        # Verify m22-qdb top-level directory layout is preserved (no m22-qdb-<hash> explosion).
        qdb_dirs = sorted(p.name for p in self.cache.iterdir() if p.is_dir() and p.name.startswith("m22-qdb"))
        self.assertTrue(
            all(name in ("m22-qdb", "m22-qdb-local") for name in qdb_dirs),
            f"unexpected m22-qdb directory layout: {qdb_dirs}",
        )
        qdb_before = list_qdb_files(self.cache)
        self.assertTrue(len(qdb_before) > 0, "expected m22-qdb artifacts after cold build")

        # 2. Second build with original compiler (bypassing m22-noop) -> m22-qdb & CGU cache hits.
        noop_dir = self.cache / "m22-noop"
        if noop_dir.exists():
            shutil.rmtree(noop_dir)
        r_same = self._run_build(KOVA, proj, out, extra_env=trace_env)
        combined_same = r_same.stdout + r_same.stderr
        self.assertRegex(
            combined_same,
            r"\[zero-kir\][^\n]*recomputed=0\b",
            f"expected m22-qdb hit (recomputed=0) for same compiler:\n{combined_same}",
        )
        self.assertRegex(
            combined_same,
            r"CGU cache\s+[1-9]\d*/\d+ hits\s*\|\s*0 misses",
            f"expected 100% CGU cache hits for same compiler:\n{combined_same}",
        )

        # 3. Copy compiler binary and bump mtime_ns -> same KOVA_CACHE_DIR must miss m22-qdb & m22-obj.
        kova_copy = self.root / "kova_copy"
        shutil.copy2(KOVA, kova_copy)
        st = kova_copy.stat()
        os.utime(kova_copy, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000_000))
        if noop_dir.exists():
            shutil.rmtree(noop_dir)

        r_diff = self._run_build(kova_copy, proj, out, extra_env=trace_env)
        combined_diff = r_diff.stdout + r_diff.stderr
        self.assertRegex(
            combined_diff,
            r"\[zero-kir\][^\n]*recomputed=[1-9]\d*\b",
            f"expected m22-qdb miss (recomputed > 0) after compiler mtime change:\n{combined_diff}",
        )
        self.assertRegex(
            combined_diff,
            r"CGU cache\s+0/\d+ hits\s*\|\s*[1-9]\d* misses",
            f"expected 0 CGU hits after compiler mtime change:\n{combined_diff}",
        )
        qdb_after = list_qdb_files(self.cache)
        self.assertTrue(
            len(qdb_after - qdb_before) > 0,
            f"expected new m22-qdb digest files after compiler identity change: before={len(qdb_before)}, after={len(qdb_after)}",
        )
        self.assertEqual(self._run_bin(out), 7)


if __name__ == "__main__":
    unittest.main()
