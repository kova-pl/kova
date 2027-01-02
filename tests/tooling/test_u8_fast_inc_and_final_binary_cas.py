#!/usr/bin/env python3
"""End-to-end correctness & invalidation tests for U8 Final-Binary CAS and fast incremental builds."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
B10_DIR = REPO_ROOT / "benchmarks" / "b10_monorepo_incremental"
sys.path.insert(0, str(B10_DIR))
import generators  # type: ignore  # noqa: E402


def find_kova() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    candidates = [Path(env_bin)] if env_bin else [
        Path("/tmp/bld-053-u8/kova"),
        REPO_ROOT / "build" / "kova",
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    raise FileNotFoundError(f"kova binary not found (tried {candidates})")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_timings(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "total_wall_us" in data:
            return data
    raise AssertionError(f"no JSON timings record in stdout:\n{stdout}")


def run_build(
    kova: Path,
    src: Path,
    out: Path,
    env: dict[str, str],
    extra: list[str] | None = None,
) -> dict:
    cmd = [
        str(kova),
        "build",
        str(src),
        "-o",
        str(out),
        "--timings",
        "--format=json",
        *(extra or []),
    ]
    res = subprocess.run(cmd, cwd=src if src.is_dir() else src.parent, env=env, capture_output=True, text=True)
    if res.returncode != 0:
        raise AssertionError(
            f"command failed ({res.returncode}): {' '.join(cmd)}\n"
            f"stdout:\n{res.stdout[-2000:]}\nstderr:\n{res.stderr[-2000:]}"
        )
    return parse_timings(res.stdout)


def run_exe(exe: Path, cwd: Path, env: dict[str, str]) -> str:
    res = subprocess.run([str(exe)], cwd=cwd if cwd.is_dir() else cwd.parent, env=env, capture_output=True, text=True)
    if res.returncode != 0:
        raise AssertionError(f"{exe} exited {res.returncode}\n{res.stderr}")
    return res.stdout.strip()


class TestU8FastIncAndFinalBinaryCas(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova()

    def _base_env(self, cache_dir: Path) -> dict[str, str]:
        env = dict(os.environ)
        for key in (
            "KOVA_NO_CACHE",
            "KEEL_NO_CACHE",
            "KOVA_NOOP_FASTPATH",
            "KEEL_LOCAL_CACHE_DIR",
            "KEEL_FRONTEND_CACHE",
            "KEEL_CGU_CACHE",
            "KOVA_RT_LIB",
        ):
            env.pop(key, None)
        env["LC_ALL"] = "C"
        env["KEEL_CACHE_DIR"] = str(cache_dir)
        env["KEEL_GLOBAL_CACHE_DIR"] = str(cache_dir)
        return env

    def _make_b10(self, base: Path, name: str = "wt1"):
        graph = generators.package_graph(20)
        leaf = generators.leaf_packages(graph)[-1]
        ws = generators.write_workspace("keel", base / name, graph)
        expected_orig = generators.expected_checksum(graph)
        expected_edited = generators.expected_checksum(graph, edited_leaf=leaf)
        return graph, leaf, ws, expected_orig, expected_edited

    def test_worktree2_cold_restores_relocatable_final_binary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="u8-wt2-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            _, _, ws, expected_orig, _ = self._make_b10(base, "wt1")

            out1 = base / "app1"
            t1 = run_build(self.kova, ws.root, out1, env, ["--backend=direct"])
            self.assertEqual(t1.get("noop_restored"), False)
            self.assertEqual(int(run_exe(out1, ws.root, env)), expected_orig)

            # Worktree 2 at a different path with a non-existent output path
            wt2 = shutil.copytree(
                ws.root, base / "wt2", ignore=shutil.ignore_patterns(".kova-cache"),
            )
            out2 = base / "nested" / "app2"
            t2 = run_build(self.kova, wt2, out2, env, ["--backend=direct"])
            self.assertEqual(t2.get("noop_fastpath"), True)
            self.assertEqual(t2.get("noop_restored"), True)
            self.assertEqual(t2.get("cgu_misses"), 0)
            self.assertEqual(t2.get("lld_link_us"), 0)
            self.assertEqual(t2.get("llvm_lower_us"), 0)
            self.assertTrue(os.access(out2, os.X_OK))
            self.assertEqual(sha256_file(out1), sha256_file(out2))
            self.assertEqual(int(run_exe(out2, wt2, env)), expected_orig)

            if sys.platform == "darwin":
                cs = subprocess.run(
                    ["codesign", "--verify", "--strict", str(out2)],
                    capture_output=True, text=True,
                )
                self.assertEqual(cs.returncode, 0, f"codesign verify failed: {cs.stderr}")

            # Ensure subsequent rebuild at wt2 hits same-path noop fastpath
            t2b = run_build(self.kova, wt2, out2, env, ["--backend=direct"])
            self.assertEqual(t2b.get("noop_fastpath"), True)
            self.assertEqual(t2b.get("noop_restored"), False)

            # Ensure bridge dylib is NOT loaded on worktree2_cold final-bin restore
            if sys.platform == "darwin":
                out3 = base / "app3"
                dyld_env = dict(env, DYLD_PRINT_LIBRARIES="1")
                r = subprocess.run(
                    [str(self.kova), "build", str(wt2), "-o", str(out3), "--backend=direct"],
                    cwd=wt2, env=dyld_env, capture_output=True, text=True,
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn("libkova_llvm_bridge.dylib", r.stderr)
                self.assertEqual(int(run_exe(out3, wt2, env)), expected_orig)

    def test_invalidation_leaf_edit_and_root_interface_edit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="u8-inv-edit-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            graph, leaf, ws, expected_orig, expected_edited = self._make_b10(base, "wt1")

            out1 = base / "app"
            run_build(self.kova, ws.root, out1, env, ["--backend=direct"])
            self.assertEqual(int(run_exe(out1, ws.root, env)), expected_orig)

            # 1. Leaf body edit MUST invalidate Final-Binary CAS and update value
            generators.edit_leaf_body(ws, leaf)
            t_leaf = run_build(self.kova, ws.root, out1, env, ["--backend=direct"])
            self.assertEqual(t_leaf.get("noop_restored"), False)
            self.assertEqual(int(run_exe(out1, ws.root, env)), expected_edited)

            # Worktree 2 copy after leaf edit must restore the EDITED binary
            wt2 = shutil.copytree(
                ws.root, base / "wt2", ignore=shutil.ignore_patterns(".kova-cache"),
            )
            out2 = base / "app2"
            t_wt2 = run_build(self.kova, wt2, out2, env, ["--backend=direct"])
            self.assertEqual(t_wt2.get("noop_restored"), True)
            self.assertEqual(int(run_exe(out2, wt2, env)), expected_edited)

            # 2. Root interface edit MUST invalidate Final-Binary CAS
            generators.edit_root_interface(ws)
            expected_root = generators.expected_checksum(graph, edited_leaf=leaf, edited_root=True)
            t_root = run_build(self.kova, ws.root, out1, env, ["--backend=direct"])
            self.assertEqual(t_root.get("noop_restored"), False)
            self.assertGreater(t_root.get("frontend_package_misses", 0), 0)
            self.assertEqual(int(run_exe(out1, ws.root, env)), expected_root)

    def test_invalidation_flags_backend_opt_link_lib_and_env(self) -> None:
        with tempfile.TemporaryDirectory(prefix="u8-inv-flags-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            src_dir = base / "app"
            src_dir.mkdir()
            src = src_dir / "main.kova"
            src.write_text("fn main() -> i64 { return 7 }\n", encoding="utf-8")

            out_direct = base / "out_direct"
            t1 = run_build(self.kova, src, out_direct, env, ["--backend=direct"])
            self.assertEqual(t1.get("noop_restored"), False)

            # Switching --backend=direct <-> --backend=llvm MUST NOT reuse direct binary
            out_llvm = base / "out_llvm"
            t_llvm = run_build(self.kova, src, out_llvm, env, ["--backend=llvm"])
            self.assertEqual(t_llvm.get("noop_restored"), False)
            self.assertGreater(t_llvm.get("cgu_misses", 0), 0)

            # Switching --opt=0 <-> --release MUST NOT reuse debug binary
            out_rel = base / "out_rel"
            t_rel = run_build(self.kova, src, out_rel, env, ["--release"])
            self.assertEqual(t_rel.get("noop_restored"), False)

            # Changing --link-lib MUST invalidate (create a tiny C object/archive)
            c_src = base / "extra.c"
            c_src.write_text("int u8_extra_marker(void) { return 99; }\n", encoding="utf-8")
            obj = base / "extra.o"
            lib = base / "libu8extra.a"
            cc = shutil.which("cc")
            ar = shutil.which("ar")
            if cc and ar:
                subprocess.run([cc, "-c", str(c_src), "-o", str(obj)], check=True)
                subprocess.run([ar, "rcs", str(lib), str(obj)], check=True)
                out_lib = base / "out_lib"
                t_lib = run_build(
                    self.kova, src, out_lib, env,
                    ["--backend=direct", f"--link-lib={lib}"],
                )
                self.assertEqual(t_lib.get("noop_restored"), False)
                self.assertGreater(t_lib.get("lld_link_us", 0), 0)

            # KOVA_NO_CACHE=1 MUST bypass Final-Binary CAS
            out_nc = base / "out_nc"
            env_nc = dict(env, KOVA_NO_CACHE="1")
            t_nc = run_build(self.kova, src, out_nc, env_nc, ["--backend=direct"])
            self.assertEqual(t_nc.get("noop_fastpath"), False)
            self.assertEqual(t_nc.get("noop_restored"), False)

            # KOVA_NOOP_FASTPATH=0 MUST bypass Final-Binary CAS restore
            out_nf = base / "out_nf"
            env_nf = dict(env, KOVA_NOOP_FASTPATH="0")
            t_nf = run_build(self.kova, src, out_nf, env_nf, ["--backend=direct"])
            self.assertEqual(t_nf.get("noop_restored"), False)

    def test_corrupt_final_binary_cas_fails_closed_and_rebuilds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="u8-corrupt-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            _, _, ws, expected_orig, _ = self._make_b10(base, "wt1")

            out1 = base / "app1"
            run_build(self.kova, ws.root, out1, env, ["--backend=direct"])
            good_hash = sha256_file(out1)
            self.assertEqual(int(run_exe(out1, ws.root, env)), expected_orig)

            # Corrupt every cached .bin file in m22-final-bin/ (same size, flipped byte!)
            fb_dir = cache / "m22-final-bin"
            bins = list(fb_dir.rglob("*.bin"))
            self.assertGreaterEqual(len(bins), 1, "expected at least one cached final binary")
            for bpath in bins:
                raw = bytearray(bpath.read_bytes())
                raw[len(raw) // 2] ^= 0xFF
                bpath.write_bytes(raw)

            wt2 = shutil.copytree(
                ws.root, base / "wt2", ignore=shutil.ignore_patterns(".kova-cache"),
            )
            out2 = base / "app2"
            t2 = run_build(self.kova, wt2, out2, env, ["--backend=direct"])
            self.assertEqual(t2.get("noop_restored"), False)
            self.assertEqual(int(run_exe(out2, wt2, env)), expected_orig)

            # Truncate cached .bin files and verify fail-closed rebuild again
            for bpath in fb_dir.rglob("*.bin"):
                bpath.write_bytes(b"corrupt")
            out3 = base / "app3"
            t3 = run_build(self.kova, wt2, out3, env, ["--backend=direct"])
            self.assertEqual(t3.get("noop_restored"), False)
            self.assertEqual(int(run_exe(out3, wt2, env)), expected_orig)
            # And after the self-healing rebuild, a new restore succeeds cleanly
            out4 = base / "app4"
            t4 = run_build(self.kova, wt2, out4, env, ["--backend=direct"])
            self.assertEqual(t4.get("noop_restored"), True)
            self.assertEqual(int(run_exe(out4, wt2, env)), expected_orig)
            self.assertEqual(sha256_file(out4), sha256_file(out3))
            self.assertGreater(len(good_hash), 0)

    def test_comment_edit_hits_second_tier_relocatable_link_cas(self) -> None:
        with tempfile.TemporaryDirectory(prefix="u8-tier2-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            src_dir = base / "pkg"
            src_dir.mkdir()
            src = src_dir / "main.kova"
            src.write_text("fn main() -> i64 { return 123 }\n", encoding="utf-8")

            out1 = base / "app1"
            run_build(self.kova, src, out1, env, ["--backend=direct"])
            # Adding a comment changes source hash (so Key A misses), while CGU obj digest stays identical (Key B hits!)
            src.write_text("// harmless comment\nfn main() -> i64 { return 123 }\n", encoding="utf-8")
            out2 = base / "app2"
            t2 = run_build(self.kova, src, out2, env, ["--backend=direct"])
            self.assertEqual(t2.get("cgu_misses"), 0)
            self.assertEqual(t2.get("frontend_whole_hits"), 0)
            self.assertEqual(t2.get("noop_restored"), True)
            self.assertEqual(t2.get("lld_link_us"), 0)
            self.assertEqual(sha256_file(out1), sha256_file(out2))

    def test_stale_sidecars_removed_on_final_binary_restore(self) -> None:
        with tempfile.TemporaryDirectory(prefix="u8-sidecar-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            _, _, ws, expected_orig, _ = self._make_b10(base, "wt1")

            out1 = base / "app1"
            run_build(self.kova, ws.root, out1, env, ["--backend=direct"])
            wt2 = shutil.copytree(
                ws.root, base / "wt2", ignore=shutil.ignore_patterns(".kova-cache"),
            )
            out2 = base / "app2"
            stale_ev = Path(str(out2) + ".kova.opt-evidence.json")
            stale_sym = Path(str(out2) + ".kova_sym")
            stale_kprb = Path(str(out2) + ".kprb")
            stale_ev.write_text('{"stale":true}\n', encoding="utf-8")
            stale_sym.write_bytes(b"STALE_SYM_DATA")
            stale_kprb.write_bytes(b"STALE_PROBE_DATA")

            t2 = run_build(self.kova, wt2, out2, env, ["--backend=direct"])
            self.assertEqual(t2.get("noop_restored"), True)
            self.assertEqual(int(run_exe(out2, wt2, env)), expected_orig)
            self.assertFalse(stale_ev.exists(), "stale .kova.opt-evidence.json must be removed on restore")
            self.assertFalse(stale_kprb.exists(), "stale .kprb must be removed on restore")
            if stale_sym.exists():
                self.assertNotEqual(stale_sym.read_bytes(), b"STALE_SYM_DATA")

    def test_self_link_and_compiler_digest_malformed_sidecar_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="u8-p0-r1-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            src_dir = base / "pkg"
            src_dir.mkdir()
            src = src_dir / "main.kova"
            src.write_text("fn main() -> i64 { return 11 }\n", encoding="utf-8")

            # Seed normal build + corrupt compiler-id sidecar to non-hex
            out1 = base / "app1"
            run_build(self.kova, src, out1, env, ["--backend=direct"])
            arch_dir = cache / "m22-arch-dig"
            comp_files = list(arch_dir.glob("compiler-*.v1"))
            self.assertGreaterEqual(len(comp_files), 1)
            for cf in comp_files:
                txt = cf.read_text(encoding="utf-8")
                prefix, _old = txt.rsplit("\t", 1)
                cf.write_text(prefix + "\t" + ("Z" * 32) + "\n", encoding="utf-8")
            # Malformed sidecar must NOT be trusted; rebuild must still succeed and heal
            out2 = base / "app2"
            t2 = run_build(self.kova, src, out2, env, ["--backend=direct"])
            self.assertEqual(t2.get("noop_restored"), True)
            self.assertTrue(all(
                all(c in "0123456789abcdef" for c in cf.read_text(encoding="utf-8").rsplit("\t", 1)[1].strip())
                for cf in arch_dir.glob("compiler-*.v1")
            ))

            # --self-link must be excluded from Final-Binary CAS restore
            out_sl = base / "app_sl"
            t_sl = run_build(self.kova, src, out_sl, env, ["--backend=direct", "--self-link"])
            self.assertEqual(t_sl.get("noop_restored"), False)
            out_sl2 = base / "app_sl2"
            t_sl2 = run_build(self.kova, src, out_sl2, env, ["--backend=direct", "--self-link"])
            self.assertEqual(t_sl2.get("noop_restored"), False)

    def test_r2_unreadable_rsp_and_unremovable_sidecar_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="u8-r2-fc-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            src_dir = base / "pkg"
            src_dir.mkdir()
            src = src_dir / "main.kova"
            src.write_text("fn main() -> i64 { return 19 }\n", encoding="utf-8")

            # Seed cache with a readable response file
            rsp = base / "extra.rsp"
            rsp.write_text("", encoding="utf-8")
            env_rsp = dict(env, KOVA_BACKEND_RSP=str(rsp))
            out1 = base / "app1"
            run_build(self.kova, src, out1, env_rsp, ["--backend=direct"])
            out2 = base / "app2"
            t2 = run_build(self.kova, src, out2, env_rsp, ["--backend=direct"])
            self.assertEqual(t2.get("noop_restored"), True)

            # Unreadable response file MUST fail closed (never served from digest cache)
            if os.geteuid() != 0:
                try:
                    os.chmod(rsp, 0o000)
                    out3 = base / "app3"
                    t3 = run_build(self.kova, src, out3, env_rsp, ["--backend=direct"])
                    self.assertEqual(t3.get("noop_restored"), False)
                finally:
                    os.chmod(rsp, 0o644)

            # Seed a normal (non-rsp) cache entry so the sidecar check hits a real matching entry
            out_seed = base / "app_seed"
            run_build(self.kova, src, out_seed, env, ["--backend=direct"])
            # Unremovable stale sidecar (non-empty directory; POSIX remove() deletes empty dirs)
            # MUST block Final-Binary CAS restore
            out4 = base / "app4"
            blocking_kprb = Path(str(out4) + ".kprb")
            blocking_kprb.mkdir()
            (blocking_kprb / "keep").write_text("x", encoding="utf-8")
            t4 = run_build(self.kova, src, out4, env, ["--backend=direct"])
            self.assertEqual(t4.get("noop_restored"), False)
            self.assertTrue(blocking_kprb.is_dir())


if __name__ == "__main__":
    unittest.main()
