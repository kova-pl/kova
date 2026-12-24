"""Regression tests for target triple normalization, validation, and host matching (R38 PR-05)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


HARNESS_SOURCE = r"""package kova_stage1

import stage1.build_options.{build_target_parse}
import stage1.host_project_build_link.{hpb_native_target_matches}
import std.mem.{ArenaMgr, ByteSize}

fn check_parse(label: String, triple: String) {
    match build_target_parse(triple) {
        Ok(t) => { println("PARSE:" + label + "=OK:" + t.arch + "|" + t.os + "|" + t.abi) },
        Err(e) => { println("PARSE:" + label + "=ERR:" + e) },
    }
}

fn check_match(label: String, target: String, host: String) {
    let matched = hpb_native_target_matches(target, host)
    println("MATCH:" + label + "=" + (if matched { "1" } else { "0" }))
}

fn run_cases() -> i64 {
    // Valid canonical triples & arm64 -> aarch64 alias normalization
    check_parse("aarch64_apple_darwin", "aarch64-apple-darwin")
    check_parse("arm64_apple_darwin", "arm64-apple-darwin")
    check_parse("aarch64_macos_none", "aarch64-macos-none")
    check_parse("arm64_macos_none", "arm64-macos-none")
    check_parse("aarch64_apple_darwin_ver", "aarch64-apple-darwin23.6.0")
    check_parse("x86_64_unknown_linux_gnu", "x86_64-unknown-linux-gnu")
    check_parse("x86_64_linux_gnu", "x86_64-linux-gnu")
    check_parse("x86_64_unknown_linux_musl", "x86_64-unknown-linux-musl")
    check_parse("x86_64_linux_musl", "x86_64-linux-musl")
    check_parse("arm64_unknown_linux_gnu", "arm64-unknown-linux-gnu")
    check_parse("x86_64_pc_windows_msvc", "x86_64-pc-windows-msvc")
    check_parse("wasm32_wasi", "wasm32-wasi")
    check_parse("wasm32_unknown_unknown", "wasm32-unknown-unknown")

    // Malformed triples: empty components, trailing '-', extra segments, illegal chars
    check_parse("empty", "")
    check_parse("no_dash", "native")
    check_parse("empty_arch", "-linux")
    check_parse("empty_arch_3", "-linux-gnu")
    check_parse("only_dash", "-")
    check_parse("empty_os", "x86_64-")
    check_parse("empty_os_mid", "x86_64--gnu")
    check_parse("empty_os_vendor", "x86_64-unknown-")
    check_parse("empty_os_vendor_mid", "x86_64-unknown--gnu")
    check_parse("empty_os_apple", "aarch64-apple-")
    check_parse("empty_abi_trailing_dash", "x86_64-linux-")
    check_parse("empty_abi_vendor_trailing_dash", "x86_64-unknown-linux-")
    check_parse("trailing_dash_after_abi", "x86_64-linux-gnu-")
    check_parse("trailing_dash_after_vendor_abi", "x86_64-unknown-linux-gnu-")
    check_parse("trailing_dash_apple_darwin", "aarch64-apple-darwin-")
    check_parse("double_dash_before_abi", "x86_64-linux--gnu")
    check_parse("extra_segment_3", "x86_64-linux-gnu-extra")
    check_parse("extra_segment_4", "x86_64-unknown-linux-gnu-extra")
    check_parse("illegal_space", "x86_64-linux gnu")
    check_parse("illegal_slash", "x86_64-linux/gnu")
    check_parse("illegal_backslash", "x86_64-linux\\gnu")
    check_parse("illegal_semicolon", "x86_64;id-linux-gnu")
    check_parse("illegal_newline", "x86_64-linux-gnu\n")
    check_parse("illegal_dotdot", "x86_64-..-gnu")
    check_parse("illegal_leading_dot", "x86_64-linux-.gnu")
    check_parse("illegal_trailing_dot", "x86_64-linux-gnu.")
    check_parse("illegal_double_dot", "x86_64-linux-g..u")

    // Host matching: macOS aarch64 host (hpb_host_target() -> "aarch64-macos-none")
    check_match("mac_empty", "", "aarch64-macos-none")
    check_match("mac_self", "aarch64-macos-none", "aarch64-macos-none")
    check_match("mac_arm64_macos_none", "arm64-macos-none", "aarch64-macos-none")
    check_match("mac_aarch64_apple_darwin", "aarch64-apple-darwin", "aarch64-macos-none")
    check_match("mac_arm64_apple_darwin", "arm64-apple-darwin", "aarch64-macos-none")
    check_match("mac_darwin_versioned", "aarch64-apple-darwin23.6.0", "aarch64-macos-none")
    check_match("mac_arm64_darwin_versioned", "arm64-apple-darwin24", "aarch64-macos-none")
    check_match("mac_darwin_none", "aarch64-apple-darwin-none", "aarch64-macos-none")
    check_match("mac_symmetric_host_darwin", "aarch64-macos-none", "aarch64-apple-darwin")
    check_match("mac_cross_arch_x86_64", "x86_64-apple-darwin", "aarch64-macos-none")
    check_match("mac_cross_os_ios", "aarch64-apple-ios", "aarch64-macos-none")
    check_match("mac_invalid_darwin_suffix", "aarch64-apple-darwinx", "aarch64-macos-none")
    check_match("mac_cross_abi_musl", "aarch64-macos-musl", "aarch64-macos-none")
    check_match("mac_cross_os_linux", "aarch64-unknown-linux-gnu", "aarch64-macos-none")
    check_match("mac_malformed_trailing_dash", "x86_64-linux-", "aarch64-macos-none")

    // Host matching: Linux x86_64 gnu host
    check_match("linux_gnu_empty", "", "x86_64-linux-gnu")
    check_match("linux_gnu_unknown_gnu", "x86_64-unknown-linux-gnu", "x86_64-linux-gnu")
    check_match("linux_gnu_short_gnu", "x86_64-linux-gnu", "x86_64-linux-gnu")
    check_match("linux_gnu_vs_unknown_musl", "x86_64-unknown-linux-musl", "x86_64-linux-gnu")
    check_match("linux_gnu_vs_short_musl", "x86_64-linux-musl", "x86_64-linux-gnu")
    check_match("linux_gnu_vs_trailing_dash", "x86_64-linux-", "x86_64-linux-gnu")
    check_match("linux_gnu_vs_aarch64_linux", "aarch64-unknown-linux-gnu", "x86_64-linux-gnu")
    check_match("linux_gnu_vs_arm64_linux", "arm64-unknown-linux-gnu", "x86_64-linux-gnu")
    check_match("linux_gnu_vs_apple_darwin", "aarch64-apple-darwin", "x86_64-linux-gnu")
    check_match("linux_gnu_vs_macos_none", "aarch64-macos-none", "x86_64-linux-gnu")
    check_match("linux_gnu_vs_windows", "x86_64-pc-windows-msvc", "x86_64-linux-gnu")
    check_match("linux_gnu_vs_wasm", "wasm32-wasi", "x86_64-linux-gnu")

    // Host matching: Linux x86_64 musl host
    check_match("linux_musl_unknown_musl", "x86_64-unknown-linux-musl", "x86_64-linux-musl")
    check_match("linux_musl_short_musl", "x86_64-linux-musl", "x86_64-linux-musl")
    check_match("linux_musl_vs_unknown_gnu", "x86_64-unknown-linux-gnu", "x86_64-linux-musl")
    check_match("linux_musl_vs_short_gnu", "x86_64-linux-gnu", "x86_64-linux-musl")

    // Host matching: Linux aarch64 gnu host with arm64 alias
    check_match("linux_arm64_alias", "arm64-unknown-linux-gnu", "aarch64-linux-gnu")
    check_match("linux_arm64_musl_mismatch", "arm64-unknown-linux-musl", "aarch64-linux-gnu")
    check_match("linux_arm64_x86_mismatch", "x86_64-unknown-linux-gnu", "aarch64-linux-gnu")

    // Host matching: Windows x86_64 msvc host
    check_match("win_msvc_vendor", "x86_64-pc-windows-msvc", "x86_64-windows-msvc")
    check_match("win_msvc_short", "x86_64-windows-msvc", "x86_64-windows-msvc")
    check_match("win_msvc_vs_gnu", "x86_64-pc-windows-gnu", "x86_64-windows-msvc")
    check_match("win_msvc_vs_aarch64", "aarch64-pc-windows-msvc", "x86_64-windows-msvc")

    return 0
}

fn main() -> i64 {
    let arena = ArenaMgr.create(ByteSize.b(4194304))
    defer arena.destroy()
    with (mem: arena) { return run_cases() }
}
"""


def _parse_output(stdout: str) -> tuple[dict[str, str], dict[str, bool]]:
    parsed: dict[str, str] = {}
    matched: dict[str, bool] = {}
    for line in stdout.splitlines():
        if line.startswith("PARSE:"):
            key, val = line[len("PARSE:"):].split("=", 1)
            parsed[key] = val
        elif line.startswith("MATCH:"):
            key, val = line[len("MATCH:"):].split("=", 1)
            matched[key] = val == "1"
    return parsed, matched


class TargetTripleNormalizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not COMPILER.is_file():
            raise AssertionError(f"Set KOVA_BIN to a Stage-1 compiler ({COMPILER})")
        cls._build_dir = tempfile.TemporaryDirectory(prefix="kova-r38-target-triples-")
        cls.build_root = Path(cls._build_dir.name).resolve()
        cls.build_env = dict(
            os.environ,
            KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KEEL_STD_DIR=str(ROOT / "std"),
            KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        )
        build_dir = COMPILER.parent
        rsp = build_dir / "keel_backend_libs.rsp"
        link_args: list[str] = []
        if rsp.is_file():
            cls.build_env["KEEL_BACKEND_RSP"] = str(rsp)
            for line in rsp.read_text(encoding="utf-8").splitlines():
                entry = line.strip()
                if entry:
                    link_args.append(f"--link-lib={entry}")
        obs_stub = build_dir / "libkova_rt_obs_stub.a"
        if obs_stub.is_file():
            link_args.append(f"--link-lib={obs_stub}")

        src = cls.build_root / "r38_target_triples_harness.kova"
        src.write_text(HARNESS_SOURCE, encoding="utf-8")
        cls.harness = cls.build_root / f"r38_target_triples_harness{EXE}"
        result = subprocess.run(
            [str(COMPILER), "build", str(src), "-o", str(cls.harness), "-O0", *link_args],
            cwd=cls.build_root,
            env=cls.build_env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        if result.returncode != 0 or not cls.harness.is_file():
            raise AssertionError(
                f"Failed to build R38 target triple harness:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
        run = subprocess.run(
            [str(cls.harness)],
            cwd=cls.build_root,
            env=cls.build_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if run.returncode != 0:
            raise AssertionError(
                f"R38 target triple harness failed (rc={run.returncode}):\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}"
            )
        cls.parsed, cls.matched = _parse_output(run.stdout)

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "_build_dir"):
            cls._build_dir.cleanup()

    def test_valid_triples_and_arm64_normalization(self) -> None:
        expected = {
            "aarch64_apple_darwin": "OK:aarch64|darwin|gnu",
            "arm64_apple_darwin": "OK:aarch64|darwin|gnu",
            "aarch64_macos_none": "OK:aarch64|macos|none",
            "arm64_macos_none": "OK:aarch64|macos|none",
            "aarch64_apple_darwin_ver": "OK:aarch64|darwin23.6.0|gnu",
            "x86_64_unknown_linux_gnu": "OK:x86_64|linux|gnu",
            "x86_64_linux_gnu": "OK:x86_64|linux|gnu",
            "x86_64_unknown_linux_musl": "OK:x86_64|linux|musl",
            "x86_64_linux_musl": "OK:x86_64|linux|musl",
            "arm64_unknown_linux_gnu": "OK:aarch64|linux|gnu",
            "x86_64_pc_windows_msvc": "OK:x86_64|windows|msvc",
            "wasm32_wasi": "OK:wasm32|wasi|gnu",
            "wasm32_unknown_unknown": "OK:wasm32|unknown|gnu",
        }
        for key, want in expected.items():
            self.assertEqual(self.parsed.get(key), want, f"parse mismatch for {key}")

    def test_malformed_triples_rejected(self) -> None:
        malformed_keys = [
            "empty",
            "no_dash",
            "empty_arch",
            "empty_arch_3",
            "only_dash",
            "empty_os",
            "empty_os_mid",
            "empty_os_vendor",
            "empty_os_vendor_mid",
            "empty_os_apple",
            "empty_abi_trailing_dash",
            "empty_abi_vendor_trailing_dash",
            "trailing_dash_after_abi",
            "trailing_dash_after_vendor_abi",
            "trailing_dash_apple_darwin",
            "double_dash_before_abi",
            "extra_segment_3",
            "extra_segment_4",
            "illegal_space",
            "illegal_slash",
            "illegal_backslash",
            "illegal_semicolon",
            "illegal_newline",
            "illegal_dotdot",
            "illegal_leading_dot",
            "illegal_trailing_dot",
            "illegal_double_dot",
        ]
        for key in malformed_keys:
            val = self.parsed.get(key, "")
            self.assertTrue(val.startswith("ERR:"), f"expected error for {key}, got {val!r}")

    def test_macos_host_matching_unifies_apple_darwin_and_arm64(self) -> None:
        expected = {
            "mac_empty": True,
            "mac_self": True,
            "mac_arm64_macos_none": True,
            "mac_aarch64_apple_darwin": True,
            "mac_arm64_apple_darwin": True,
            "mac_darwin_versioned": True,
            "mac_arm64_darwin_versioned": True,
            "mac_darwin_none": True,
            "mac_symmetric_host_darwin": True,
            "mac_cross_arch_x86_64": False,
            "mac_cross_os_ios": False,
            "mac_invalid_darwin_suffix": False,
            "mac_cross_abi_musl": False,
            "mac_cross_os_linux": False,
            "mac_malformed_trailing_dash": False,
        }
        for key, want in expected.items():
            self.assertEqual(self.matched.get(key), want, f"host match mismatch for {key}")

    def test_linux_host_matching_preserves_gnu_musl_distinction(self) -> None:
        expected = {
            "linux_gnu_empty": True,
            "linux_gnu_unknown_gnu": True,
            "linux_gnu_short_gnu": True,
            "linux_gnu_vs_unknown_musl": False,
            "linux_gnu_vs_short_musl": False,
            "linux_gnu_vs_trailing_dash": False,
            "linux_gnu_vs_aarch64_linux": False,
            "linux_gnu_vs_arm64_linux": False,
            "linux_gnu_vs_apple_darwin": False,
            "linux_gnu_vs_macos_none": False,
            "linux_gnu_vs_windows": False,
            "linux_gnu_vs_wasm": False,
            "linux_musl_unknown_musl": True,
            "linux_musl_short_musl": True,
            "linux_musl_vs_unknown_gnu": False,
            "linux_musl_vs_short_gnu": False,
            "linux_arm64_alias": True,
            "linux_arm64_musl_mismatch": False,
            "linux_arm64_x86_mismatch": False,
        }
        for key, want in expected.items():
            self.assertEqual(self.matched.get(key), want, f"host match mismatch for {key}")

    def test_windows_host_matching(self) -> None:
        expected = {
            "win_msvc_vendor": True,
            "win_msvc_short": True,
            "win_msvc_vs_gnu": False,
            "win_msvc_vs_aarch64": False,
        }
        for key, want in expected.items():
            self.assertEqual(self.matched.get(key), want, f"host match mismatch for {key}")


if __name__ == "__main__":
    unittest.main()
