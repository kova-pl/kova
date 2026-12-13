"""Verify error guards with native sanitizers, independently of --sanitize=mem.

Enable with -DKEEL_NATIVE_SANITIZER_TESTS=ON in a Unix Clang CMake build.
The generated Keel program and its replacement C runtime both receive ASan;
the C runtime also receives UBSan, and LeakSanitizer runs at process exit.
"""

import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


def main():
    compiler, clang, runtime, runtime_core = (Path(arg).resolve() for arg in sys.argv[1:])
    fixture = Path(__file__).resolve().parent / "issues/071_err_tree/guard_fault.kova"
    flags = ["-fsanitize=address,undefined", "-fno-sanitize-recover=all", "-fno-omit-frame-pointer"]
    with TemporaryDirectory(prefix="keel-err-guard-sanitizers-") as directory:
        work = Path(directory)
        ir = subprocess.run(
            [compiler, "check", fixture, "--emit-llvm", "--opt=0"],
            check=True, capture_output=True, text=True, timeout=120,
        ).stdout
        # Clang's IR input bypasses frontend attribute insertion. Without this,
        # -fsanitize=address would instrument globals but skip function bodies.
        ir, marked = re.subn(
            r"(?m)^(define .*?)( !dbg !\d+)? \{$", r"\1 sanitize_address\2 {", ir,
        )
        assert marked and marked == len(re.findall(r"(?m)^define ", ir)), "unmarked Keel functions"
        source = work / "guard_fault.ll"
        source.write_text(ir)
        obj = work / "guard_fault.o"
        subprocess.run([clang, *flags, "-O1", "-c", source, "-o", obj], check=True, timeout=120)
        assert b"__asan_report_" in obj.read_bytes(), "Keel function bodies lack ASan checks"
        executable = work / "guard_fault"
        if sys.platform.startswith("linux"):
            # The runtime archives have mutual dependencies requiring repeated scans.
            runtime_libraries = ["-Wl,--start-group", runtime, runtime_core, "-Wl,--end-group"]
        else:
            runtime_libraries = [runtime, runtime_core, runtime]
        subprocess.run(
            [clang, *flags, obj, *runtime_libraries, "-pthread", "-ldl", "-o", executable],
            check=True, timeout=120,
        )
        env = {
            **os.environ,
            "ASAN_OPTIONS": "detect_leaks=1:halt_on_error=1",
            "UBSAN_OPTIONS": "halt_on_error=1:print_stacktrace=1",
            "LSAN_OPTIONS": "exitcode=23",
            "KEEL_SANITIZE_MEM": "0",
        }
        for arena_sanitizer in ("0", "1"):
            env["KEEL_SANITIZE_MEM"] = arena_sanitizer
            subprocess.run([executable], check=True, env=env, timeout=120)


if __name__ == "__main__":
    main()
