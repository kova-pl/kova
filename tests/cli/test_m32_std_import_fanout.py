"""CLI regression tests for Opt-3 stdlib dependency untangling and demand-driven std pruning."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


def _clean_env(cache_dir: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
    env.update(
        KOVA_CACHE_DIR=str(cache_dir),
        KEEL_GLOBAL_CACHE_DIR=str(cache_dir),
        KEEL_SOURCE_ROOT=str(ROOT),
        KEEL_INSTALLED_ROOT=str(ROOT),
        KEEL_STD_DIR=str(ROOT / "std"),
        KOVA_STD_DIR=str(ROOT / "std"),
        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        KOVA_ZERO_KIR="1",
        KOVA_ZERO_KIR_TRACE="1",
    )
    env.update(extra)
    return env


def _parse_depfile_std_closure(depfile: Path) -> tuple[set[str], list[Path], int]:
    text = depfile.read_text(encoding="utf-8")
    rhs = text.split(":", 1)[1].replace("\\\n", " ")
    std_root = str((ROOT / "std").resolve())
    files: list[Path] = []
    seen: set[str] = set()
    for token in rhs.split():
        if not token.endswith(".kova"):
            continue
        resolved = str(Path(token).resolve())
        if resolved.startswith(std_root + os.sep) and resolved not in seen:
            seen.add(resolved)
            files.append(Path(resolved))
    files.sort()
    pkgs: set[str] = set()
    total_loc = 0
    for fp in files:
        lines = fp.read_text(encoding="utf-8").splitlines()
        total_loc += len(lines)
        for line in lines:
            if line.startswith("package "):
                pkgs.add(line.split()[1].strip())
                break
    return pkgs, files, total_loc


def _measure_check_rss_mib(cmd: list[str], cwd: Path, env: dict[str, str]) -> float:
    with subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        _, status, usage = os.wait4(proc.pid, 0)
        rc = os.waitstatus_to_exitcode(status)
        out = proc.stdout.read().decode("utf-8", errors="replace") if proc.stdout else ""
        err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        if rc != 0:
            raise AssertionError(f"{cmd} exited {rc}\nstdout:\n{out}\nstderr:\n{err}")
    rss_kib = usage.ru_maxrss // (1024 if sys.platform == "darwin" else 1)
    return rss_kib / 1024.0


class M32StdImportFanoutTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="m32-opt3-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_fmt_and_os_args_prunes_unrelated_std_fanout_and_lowers_rss(self):
        src = self.root / "main.kova"
        src.write_text(
            "package demo\n"
            "import std.fmt.{fmt_i64}\n"
            "import std.os.{args}\n"
            "fn main() {\n"
            "    let argv = args()\n"
            "    println(fmt_i64(argv.len()))\n"
            "}\n",
            encoding="utf-8",
        )

        cache_pruned = self.root / "cache_pruned"
        out_bin = self.root / "app_pruned"
        dep_pruned = self.root / "app_pruned.d"
        env_pruned = _clean_env(cache_pruned)
        res = subprocess.run(
            [str(KOVA), "build", str(src), "-o", str(out_bin), "--emit-depfile", str(dep_pruned),
             "--global-cache-dir", str(cache_pruned)],
            cwd=self.root,
            env=env_pruned,
            text=True,
            capture_output=True,
            timeout=120,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        run_out = subprocess.check_output([str(out_bin), "a", "b"], text=True, timeout=15).strip()
        self.assertEqual(run_out, "3")

        pkgs, files, loc = _parse_depfile_std_closure(dep_pruned)
        forbidden = {
            "std.tls", "std.net", "std.crypto", "std.json", "std.time",
            "std.time.civil", "std.time.tzdb", "std.process", "std.task",
            "std.sync", "std.sync.atomic", "std.io", "std.encoding",
            "std.bytes", "std.text", "std.mem.audit",
        }
        self.assertEqual(pkgs & forbidden, set(), f"unexpected std fanout: {sorted(pkgs)}")
        self.assertLessEqual(len(pkgs), 15, f"too many std packages loaded: {sorted(pkgs)}")
        self.assertLessEqual(len(files), 20, f"too many std files loaded: {len(files)}")
        self.assertLessEqual(loc, 6000, f"too much std LOC loaded: {loc}")

        # Verify KOVA_STD_PRUNE=0 loads strictly more files/LOC than default demand pruning.
        cache_unpruned = self.root / "cache_unpruned"
        out_unpruned = self.root / "app_unpruned"
        dep_unpruned = self.root / "app_unpruned.d"
        env_unpruned = _clean_env(cache_unpruned, KOVA_STD_PRUNE="0")
        res0 = subprocess.run(
            [str(KOVA), "build", str(src), "-o", str(out_unpruned), "--emit-depfile", str(dep_unpruned),
             "--global-cache-dir", str(cache_unpruned)],
            cwd=self.root,
            env=env_unpruned,
            text=True,
            capture_output=True,
            timeout=120,
        )
        self.assertEqual(res0.returncode, 0, res0.stdout + res0.stderr)
        pkgs0, files0, loc0 = _parse_depfile_std_closure(dep_unpruned)
        self.assertLess(len(files), len(files0))
        self.assertLess(loc, loc0)
        self.assertLessEqual(len(pkgs), len(pkgs0))

        # Cold `kova check` Peak RSS should stay well below the ~300 MiB pre-Opt-3 blowup.
        cold_cache = self.root / "cache_cold_check"
        rss_mib = _measure_check_rss_mib(
            [str(KOVA), "check", str(src), "--global-cache-dir", str(cold_cache)],
            cwd=self.root,
            env=_clean_env(cold_cache),
        )
        self.assertLess(rss_mib, 120.0, f"cold-check RSS too high: {rss_mib:.2f} MiB")

    def test_selective_and_wildcard_std_imports_preserve_full_public_api(self):
        cases = [
            (
                "os_signal",
                "package t\nimport std.os.{SignalWatcher}\nimport std.time.{Deadline}\n"
                "fn main() { if let Ok(w) = SignalWatcher.watch_shutdown() { let _ = w.wait(Deadline.at_ns(1)); w.close() } }\n",
                {"std.net", "std.tls", "std.process", "std.time.tzdb", "std.crypto", "std.json"},
            ),
            (
                "os_env",
                "package t\nimport std.os.{EnvPairs, EnvSnapshot}\n"
                "fn main() { let p = EnvPairs.empty().pair(\"K\", \"V\"); if let Ok(s) = EnvSnapshot.from_pairs(p) { assert(s.has(\"K\")) } }\n",
                {"std.net", "std.tls", "std.process", "std.time", "std.crypto", "std.json"},
            ),
            (
                "os_wildcard",
                "package t\nimport std.os\nfn main() { let _ = args(); let _ = pid(); let _ = EnvPairs.empty() }\n",
                {"std.net", "std.tls", "std.process", "std.task", "std.sync"},
            ),
            (
                "fmt_writer_and_buf",
                "package t\nimport std.fmt.{BoundedWriter, Buf, format_to}\nimport std.bytes.bytesize.{ByteSize}\n"
                "fn main() {\n"
                "    let mut w = BoundedWriter.new(ByteSize.b(64)); defer w.close()\n"
                "    let _ = format_to(mut w, \"ok\")\n"
                "    let mut b = Buf.new(); defer b.drop()\n"
                "    let _ = b.push_str(w.finish())\n"
                "}\n",
                {"std.net", "std.tls", "std.os", "std.collections"},
            ),
            (
                "time_deadline_only",
                "package t\nimport std.time.{Deadline, Duration}\n"
                "fn main() { let _ = Deadline.after(Duration.from_ms(1)).as_ns() }\n",
                {"std.time.tzdb", "std.crypto", "std.json", "std.net", "std.tls"},
            ),
            (
                "time_zoned",
                "package t\nimport std.time.{TimeSpan, ZonedDateTime}\nfn main() { let _ = TimeSpan.zero() }\n",
                set(),
            ),
            (
                "io_without_net_or_tls",
                "package t\nimport std.io.{IoErr, MemoryReader, Reader}\n"
                "fn main() {\n"
                "    let data: [2]u8 = [1, 2]\n"
                "    let mut r = MemoryReader.new(data[0..2])\n"
                "    let mut dst: [2]u8 = [0, 0]\n"
                "    let _ = r.read(dst[0..2])\n"
                "}\n",
                {"std.net", "std.tls", "std.process", "std.time.tzdb", "std.crypto", "std.json"},
            ),
            (
                "net_tcp_reader_writer",
                "package t\nimport std.io.{Reader, Writer}\nimport std.net.{TcpStream}\n"
                "fn check_tcp(mut s: TcpStream) { let mut b: [2]u8 = [0, 0]; let _ = s.read(b[0..2]); let _ = s.write(b[0..2]) }\n"
                "fn main() {}\n",
                set(),
            ),
            (
                "crypto_sha256_without_json",
                "package t\nimport std.crypto.sha256.{sha256_hex_bytes}\nimport std.encoding.{ByteString}\n"
                "fn main() { let _ = sha256_hex_bytes(ByteString.from_str(\"ab\")) }\n",
                {"std.json", "std.net", "std.tls"},
            ),
        ]

        for name, source, forbidden in cases:
            with self.subTest(case=name):
                case_dir = self.root / name
                case_dir.mkdir()
                src = case_dir / "main.kova"
                src.write_text(source, encoding="utf-8")
                cache_dir = case_dir / "cache"
                dep = case_dir / "app.d"
                out_bin = case_dir / "app"
                res = subprocess.run(
                    [str(KOVA), "build", str(src), "-o", str(out_bin), "--emit-depfile", str(dep),
                     "--global-cache-dir", str(cache_dir)],
                    cwd=case_dir,
                    env=_clean_env(cache_dir),
                    text=True,
                    capture_output=True,
                    timeout=120,
                )
                self.assertEqual(res.returncode, 0, f"{name} failed:\n{res.stdout}\n{res.stderr}")
                pkgs, _, _ = _parse_depfile_std_closure(dep)
                self.assertEqual(pkgs & forbidden, set(), f"{name} leaked {sorted(pkgs & forbidden)}")


if __name__ == "__main__":
    unittest.main()
