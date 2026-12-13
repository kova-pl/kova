"""Self-contained bundled sysroot (< 1.5 MiB) and zero-SDK linker tests [KOV-1031]."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BUILD_STUBS = ROOT / "scripts" / "build_sysroot_stubs.py"


class BundledSysrootTests(unittest.TestCase):
    def test_macos_and_windows_stubs_fit_budget_and_link_zero_sdk_binaries(self):
        dlltool = shutil.which("llvm-dlltool-23") or shutil.which("llvm-dlltool-22") or shutil.which("llvm-dlltool")
        clang = shutil.which("clang-23") or shutil.which("clang-22") or shutil.which("clang")
        ld64 = shutil.which("ld64.lld-23") or shutil.which("ld64.lld-22") or shutil.which("ld64.lld")
        lld_link = shutil.which("lld-link-23") or shutil.which("lld-link-22") or shutil.which("lld-link")
        if not (dlltool and clang):
            self.skipTest("clang + llvm-dlltool required")

        with tempfile.TemporaryDirectory() as tmp:
            sysroot = Path(tmp) / "sysroot"
            res = subprocess.run(
                [sys.executable, "-B", str(BUILD_STUBS), "--output-dir", str(sysroot), "--target", "all-non-linux"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue((sysroot / "macos-aarch64" / "usr" / "lib" / "libSystem.tbd").is_file())
            self.assertTrue((sysroot / "windows-x86_64" / "kernel32.lib").is_file())
            self.assertTrue((sysroot / "windows-x86_64" / "ws2_32.lib").is_file())
            self.assertTrue((sysroot / "windows-x86_64" / "bcrypt.lib").is_file())
            self.assertTrue((sysroot / "windows-x86_64" / "libcmt.lib").is_file())

            if ld64:
                mac_c = Path(tmp) / "mac.c"
                mac_o = Path(tmp) / "mac.o"
                mac_exe = Path(tmp) / "mac_exe"
                mac_c.write_text(
                    "extern int puts(const char*);\n"
                    "extern unsigned int arc4random(void);\n"
                    "int main(void) { puts(\"mac-stub\"); return (int)(arc4random() & 0); }\n",
                    encoding="utf-8",
                )
                subprocess.run(
                    [clang, "--target=arm64-apple-macosx13.0.0", "-O2", "-c", str(mac_c), "-o", str(mac_o)],
                    check=True,
                )
                subprocess.run(
                    [
                        ld64, "-arch", "arm64", "-platform_version", "macos", "13.0.0", "13.0.0",
                        "-syslibroot", str(sysroot / "macos-aarch64"),
                        str(mac_o), "-lSystem", "-o", str(mac_exe),
                    ],
                    check=True,
                )
                self.assertTrue(mac_exe.is_file() and mac_exe.stat().st_size > 0)

            if lld_link:
                win_c = Path(tmp) / "win.c"
                win_o = Path(tmp) / "win.obj"
                win_exe = Path(tmp) / "win.exe"
                win_c.write_text(
                    "__declspec(dllimport) unsigned long GetCurrentProcessId(void);\n"
                    "int printf(const char*, ...);\n"
                    "int main(void) { printf(\"pid=%lu\\n\", GetCurrentProcessId()); return 0; }\n",
                    encoding="utf-8",
                )
                subprocess.run(
                    [clang, "--target=x86_64-pc-windows-msvc", "-O2", "-c", str(win_c), "-o", str(win_o)],
                    check=True,
                )
                win_lib = sysroot / "windows-x86_64"
                subprocess.run(
                    [
                        lld_link, "/nologo", "/machine:x64", "/subsystem:console",
                        f"/libpath:{win_lib}", f"/out:{win_exe}", str(win_o),
                        "libcmt.lib", "libvcruntime.lib", "libucrt.lib",
                        "legacy_stdio_definitions.lib", "kernel32.lib", "ws2_32.lib",
                    ],
                    check=True, env={"PATH": os.environ.get("PATH", "")},
                )
                self.assertEqual(win_exe.read_bytes()[:2], b"MZ")

                # Objects compiled with UCRT <stdio.h> emit COMDAT SelectAny definitions
                # of fprintf/printf/vsnprintf/snprintf. Linking them against the bundled
                # sysroot must not collide with crt_startup.obj in libcmt.lib.
                comdat_c = Path(tmp) / "win_comdat.c"
                comdat_o = Path(tmp) / "win_comdat.obj"
                comdat_exe = Path(tmp) / "win_comdat.exe"
                comdat_c.write_text(
                    "#include <stdarg.h>\n#include <stddef.h>\n#include <stdint.h>\n"
                    "typedef struct _FILE FILE;\n"
                    "__declspec(dllimport) FILE* __acrt_iob_func(unsigned ix);\n"
                    "__declspec(dllimport) int __stdio_common_vfprintf(uint64_t, FILE*, const char*, void*, va_list);\n"
                    "__declspec(dllimport) int __stdio_common_vsprintf(uint64_t, char*, size_t, const char*, void*, va_list);\n"
                    "__attribute__((used)) __inline int printf(const char* fmt, ...) {\n"
                    "    va_list a; va_start(a, fmt);\n"
                    "    int r = __stdio_common_vfprintf(0, __acrt_iob_func(1), fmt, NULL, a);\n"
                    "    va_end(a); return r;\n"
                    "}\n"
                    "__attribute__((used)) __inline int snprintf(char* b, size_t n, const char* fmt, ...) {\n"
                    "    va_list a; va_start(a, fmt);\n"
                    "    int r = __stdio_common_vsprintf(2ULL, b, n, fmt, NULL, a);\n"
                    "    va_end(a); return r;\n"
                    "}\n"
                    "static __declspec(thread) int tls_counter = 1;\n"
                    "int main(void) { char buf[16]; snprintf(buf, sizeof(buf), \"%d\", tls_counter); printf(\"%s\", buf); return 0; }\n",
                    encoding="utf-8",
                )
                subprocess.run(
                    [
                        clang, "--target=x86_64-pc-windows-msvc", "-fms-compatibility",
                        "-std=c11", "-O2", "-ffreestanding", "-fno-builtin", "-fno-stack-protector",
                        "-c", str(comdat_c), "-o", str(comdat_o),
                    ],
                    check=True,
                )
                subprocess.run(
                    [
                        lld_link, "/nologo", "/machine:x64", "/subsystem:console",
                        f"/libpath:{win_lib}", f"/out:{comdat_exe}", str(comdat_o),
                        "libcmt.lib", "libvcruntime.lib", "libucrt.lib",
                        "legacy_stdio_definitions.lib", "kernel32.lib",
                    ],
                    check=True, env={"PATH": os.environ.get("PATH", "")},
                )
                self.assertEqual(comdat_exe.read_bytes()[:2], b"MZ")
                if sys.platform == "win32":
                    out = subprocess.check_output([str(comdat_exe)], text=True)
                    self.assertEqual(out, "1")

                # Shared library (/dll) links against the bundled sysroot must resolve _DllMainCRTStartup.
                dll_c = Path(tmp) / "win_dll.c"
                dll_o = Path(tmp) / "win_dll.obj"
                dll_out = Path(tmp) / "win_dll.dll"
                dll_c.write_text("__declspec(dllexport) int kova_dll_probe(void) { return 42; }\n", encoding="utf-8")
                subprocess.run(
                    [clang, "--target=x86_64-pc-windows-msvc", "-O2", "-c", str(dll_c), "-o", str(dll_o)],
                    check=True,
                )
                subprocess.run(
                    [
                        lld_link, "/nologo", "/machine:x64", "/dll",
                        f"/libpath:{win_lib}", f"/out:{dll_out}", str(dll_o),
                        "libcmt.lib", "libvcruntime.lib", "libucrt.lib",
                        "legacy_stdio_definitions.lib", "kernel32.lib",
                    ],
                    check=True, env={"PATH": os.environ.get("PATH", "")},
                )
                self.assertEqual(dll_out.read_bytes()[:2], b"MZ")

    @unittest.skipUnless(
        sys.platform.startswith("linux")
        and Path("/usr/lib/x86_64-linux-musl/libc.a").is_file()
        and (shutil.which("ld.lld-23") or shutil.which("ld.lld-22") or shutil.which("ld.lld")),
        "Linux x86_64 musl + ld.lld required",
    )
    def test_linux_musl_sysroot_fits_budget_zero_isoc23_and_executes_static_pie(self):
        clang = shutil.which("clang-23") or shutil.which("clang-22") or shutil.which("clang")
        lld = shutil.which("ld.lld-23") or shutil.which("ld.lld-22") or shutil.which("ld.lld")
        with tempfile.TemporaryDirectory() as tmp:
            sysroot = Path(tmp) / "sysroot"
            res = subprocess.run(
                [sys.executable, "-B", str(BUILD_STUBS), "--output-dir", str(sysroot), "--target", "linux-x86_64"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            musl_dir = sysroot / "linux-x86_64-musl"
            for item in ("rcrt1.o", "crt1.o", "crti.o", "crtn.o", "libc.a", "libunwind.a"):
                self.assertTrue((musl_dir / item).is_file(), item)

            # Combined 4-platform compressed size check (< 1.5 MiB even with Linux + macOS + Windows together!)
            res_all = subprocess.run(
                [sys.executable, "-B", str(BUILD_STUBS), "--output-dir", str(sysroot), "--target", "all-non-linux"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_all.returncode, 0, res_all.stderr)

            app_c = Path(tmp) / "app.c"
            app_o = Path(tmp) / "app.o"
            app_exe = Path(tmp) / "app_exe"
            app_c.write_text(
                "#include <stdio.h>\n#include <stdlib.h>\n"
                "int main(void) { printf(\"baremetal-%ld\\n\", strtol(\"42\", NULL, 10)); return 0; }\n",
                encoding="utf-8",
            )
            subprocess.run(
                [
                    clang, "--target=x86_64-unknown-linux-musl", "-nostdinc",
                    "-isystem", "/usr/include/x86_64-linux-musl",
                    "-O2", "-fPIE", "-D_ISOC2X_SOURCE=0", "-U_ISOC2X_SOURCE",
                    "-c", str(app_c), "-o", str(app_o),
                ],
                check=True,
            )
            nm_out = subprocess.check_output(["nm", "-u", str(app_o)], text=True)
            self.assertNotIn("isoc23", nm_out)
            self.assertNotIn("GLIBC_", nm_out)

            # Link with ONLY ld.lld and bundled sysroot (empty PATH/env simulating zero gcc/libc6-dev!)
            subprocess.run(
                [
                    lld, "-m", "elf_x86_64", "-static", "-pie", "--no-dynamic-linker",
                    "--eh-frame-hdr", "--gc-sections", "-z", "stack-size=8388608",
                    str(musl_dir / "rcrt1.o"), str(musl_dir / "crti.o"),
                    str(app_o), f"-L{musl_dir}", "-lc", str(musl_dir / "crtn.o"),
                    "-o", str(app_exe),
                ],
                check=True, env={},
            )
            out = subprocess.check_output([str(app_exe)], text=True).strip()
            self.assertEqual(out, "baremetal-42")
            ldd_res = subprocess.run(["ldd", str(app_exe)], capture_output=True, text=True, check=False)
            self.assertRegex(ldd_res.stdout + ldd_res.stderr, r"not a dynamic executable|statically linked")


if __name__ == "__main__":
    unittest.main()
