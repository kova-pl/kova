#!/usr/bin/env python3
"""Generate compact (< 1.5 MiB compressed) self-contained SDK sysroot/CRT link stubs [KOV-1031].

Layout produced under <output_root> (installed into <sdk>/lib/sysroot/):
  - linux-x86_64-musl/  : rcrt1.o, crt1.o, Scrt1.o, crti.o, crtn.o, libc.a, libunwind.a, optional libcompiler_rt.a, empty lib{m,pthread,dl,rt}.a
  - linux-aarch64-musl/ : rcrt1.o, crt1.o, Scrt1.o, crti.o, crtn.o, libc.a, libunwind.a, optional libcompiler_rt.a, empty lib{m,pthread,dl,rt}.a
  - macos-aarch64/usr/lib/libSystem.tbd (+ macos-aarch64/libSystem.tbd)
  - windows-x86_64/     : kernel32.lib, ntdll.lib, ws2_32.lib, bcrypt.lib, advapi32.lib,
                          synchronization.lib, ucrt.lib, libucrt.lib, vcruntime.lib,
                          libvcruntime.lib, msvcrt.lib, libcmt.lib, legacy_stdio_definitions.lib
"""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]
MACOS_TBD_SRC = ROOT / "sdk" / "sysroot" / "macos-aarch64" / "usr" / "lib" / "libSystem.tbd"
EMPTY_AR = b"!<arch>\n"
MAX_COMPRESSED_BYTES = int(1.5 * 1024 * 1024)  # 1.5 MiB hard ceiling

WIN32_DEFS = {
    "kernel32": (
        "KERNEL32.dll",
        [
            "AcquireSRWLockExclusive", "AcquireSRWLockShared", "AddVectoredExceptionHandler",
            "CancelIoEx", "CaptureStackBackTrace", "CloseHandle", "ConvertFiberToThread",
            "ConvertThreadToFiberEx", "CreateDirectoryA", "CreateDirectoryW", "CreateEventW",
            "CreateFiberEx", "CreateFileA", "CreateFileW", "CreateIoCompletionPort",
            "CreatePipe", "CreateProcessA", "CreateProcessW", "CreateThread",
            "DeleteCriticalSection", "DeleteFiber", "DeleteFileW",
            "DeleteProcThreadAttributeList", "DuplicateHandle", "EnterCriticalSection",
            "ExitProcess", "ExitThread", "FindClose", "FindFirstFileW", "FindNextFileW",
            "FlsAlloc", "FlsFree", "FlsGetValue", "FlsSetValue", "FlushFileBuffers",
            "FormatMessageA", "FormatMessageW", "FreeEnvironmentStringsW", "FreeLibrary",
            "GetCommandLineA", "GetCommandLineW", "GetConsoleMode", "GetCurrentDirectoryW",
            "GetCurrentProcess", "GetCurrentProcessId", "GetCurrentThread",
            "GetCurrentThreadId", "GetEnvironmentStringsW", "GetEnvironmentVariableA",
            "GetEnvironmentVariableW", "GetExitCodeProcess", "GetExitCodeThread",
            "GetFileAttributesExW", "GetFileAttributesW", "GetFileInformationByHandle",
            "GetFileInformationByHandleEx", "GetFileSizeEx", "GetFileType",
            "GetFinalPathNameByHandleW", "GetFullPathNameW", "GetLastError",
            "GetModuleFileNameA", "GetModuleFileNameW", "GetModuleHandleA",
            "GetModuleHandleW", "GetProcAddress", "GetProcessHeap",
            "GetQueuedCompletionStatus", "GetQueuedCompletionStatusEx", "GetStdHandle",
            "GetSystemDirectoryA", "GetSystemDirectoryW", "GetSystemInfo",
            "GetSystemTimeAsFileTime", "GetSystemTimePreciseAsFileTime", "GetTempPathA",
            "GetTempPathW", "HeapAlloc", "HeapFree", "HeapReAlloc", "InitOnceExecuteOnce",
            "InitializeConditionVariable", "InitializeCriticalSection",
            "InitializeCriticalSectionAndSpinCount", "InitializeCriticalSectionEx",
            "InitializeProcThreadAttributeList", "InitializeSListHead", "InitializeSRWLock",
            "IsDebuggerPresent", "IsProcessorFeaturePresent", "IsThreadAFiber",
            "LeaveCriticalSection", "LoadLibraryA", "LoadLibraryExA", "LoadLibraryExW",
            "LoadLibraryW", "LocalFree", "LockFileEx", "MoveFileExW", "MultiByteToWideChar",
            "OpenProcess", "PeekNamedPipe", "PostQueuedCompletionStatus",
            "QueryPerformanceCounter", "QueryPerformanceFrequency", "RaiseException",
            "ReOpenFile", "ReadConsoleW", "ReadFile", "ReleaseSRWLockExclusive",
            "ReleaseSRWLockShared", "RemoveDirectoryW", "RemoveVectoredExceptionHandler",
            "ResumeThread", "RtlCaptureContext", "RtlLookupFunctionEntry", "RtlPcToFileHeader",
            "RtlRestoreContext", "RtlUnwindEx", "RtlVirtualUnwind", "SearchPathW",
            "SetConsoleCtrlHandler", "SetCurrentDirectoryW", "SetEndOfFile",
            "SetEnvironmentVariableA", "SetEnvironmentVariableW", "SetEvent",
            "SetFileAttributesW", "SetFileInformationByHandle", "SetFilePointerEx",
            "SetHandleInformation", "SetLastError", "SetStdHandle",
            "SetUnhandledExceptionFilter", "Sleep", "SleepConditionVariableCS",
            "SleepConditionVariableSRW", "SwitchToFiber", "SwitchToThread",
            "TerminateProcess", "TlsAlloc", "TlsFree", "TlsGetValue", "TlsSetValue",
            "TryAcquireSRWLockExclusive", "TryEnterCriticalSection",
            "UnhandledExceptionFilter", "UnlockFileEx", "UpdateProcThreadAttribute",
            "VirtualAlloc", "VirtualFree", "VirtualProtect", "VirtualQuery",
            "WaitForMultipleObjects", "WaitForSingleObject", "WaitForSingleObjectEx",
            "WakeAllConditionVariable", "WakeConditionVariable", "WideCharToMultiByte",
            "WriteConsoleW", "WriteFile",
        ],
    ),
    "ntdll": (
        "ntdll.dll",
        [
            "NtCancelIoFileEx", "NtClose", "NtCreateFile", "NtOpenFile",
            "NtQueryDirectoryFile", "NtQueryInformationFile", "NtReadFile",
            "NtSetInformationFile", "NtWaitForSingleObject", "NtWriteFile",
            "RtlDosPathNameToNtPathName_U_WithStatus", "RtlFreeUnicodeString",
            "RtlGetVersion", "RtlNtStatusToDosError", "RtlWaitOnAddress",
            "RtlWakeAddressAll", "RtlWakeAddressSingle",
        ],
    ),
    "ws2_32": (
        "WS2_32.dll",
        [
            "FreeAddrInfoW", "GetAddrInfoW", "GetNameInfoW", "InetNtopW", "InetPtonA",
            "InetPtonW", "WSACleanup", "WSAGetLastError", "WSAIoctl", "WSAPoll",
            "WSARecv", "WSARecvFrom", "WSASend", "WSASendTo", "WSASetLastError",
            "WSASocketW", "WSAStartup", "__WSAFDIsSet", "accept", "bind", "closesocket",
            "connect", "freeaddrinfo", "getaddrinfo", "gethostbyname", "gethostname",
            "getnameinfo", "getpeername", "getsockname", "getsockopt", "htonl", "htons",
            "inet_addr", "inet_ntoa", "inet_ntop", "inet_pton", "ioctlsocket", "listen",
            "ntohl", "ntohs", "recv", "recvfrom", "select", "send", "sendto",
            "setsockopt", "shutdown", "socket",
        ],
    ),
    "bcrypt": (
        "bcrypt.dll",
        ["BCryptCloseAlgorithmProvider", "BCryptGenRandom", "BCryptOpenAlgorithmProvider"],
    ),
    "advapi32": (
        "ADVAPI32.dll",
        [
            "CryptAcquireContextW", "CryptGenRandom", "CryptReleaseContext",
            "GetUserNameW", "RegCloseKey", "RegOpenKeyExW", "RegQueryValueExW",
            "SystemFunction036",
        ],
    ),
    "synchronization": (
        "api-ms-win-core-synch-l1-2-0.dll",
        ["WaitOnAddress", "WakeByAddressAll", "WakeByAddressSingle"],
    ),
    "ucrtbase": (
        "ucrtbase.dll",
        [
            "__acrt_iob_func", "__p___argc", "__p___argv", "__p___wargv", "__p__environ",
            "__stdio_common_vfprintf", "__stdio_common_vsprintf", "__stdio_common_vsscanf",
            "_aligned_free", "_aligned_malloc", "_cexit", "_chdir", "_chmod", "_chsize_s",
            "_close", "_commit", "_configure_narrow_argv", "_crt_atexit", "_dup", "_dup2",
            "_errno", "_exit", "_fclose_nolock", "_fdopen", "_fflush_nolock", "_fileno",
            "_fseeki64", "_fstat64", "_ftelli64", "_fullpath", "_gcvt", "_getcwd",
            "_get_osfhandle", "_getpid", "_initterm", "_initterm_e",
            "_initialize_narrow_environment", "_isatty", "_locking", "_lseeki64",
            "_mkdir", "_mktemp_s", "_open", "_open_osfhandle", "_pipe", "_putenv",
            "_putenv_s", "_read", "_rmdir", "_set_abort_behavior", "_set_app_type",
            "_set_fmode", "_set_invalid_parameter_handler", "_setmode", "_snprintf",
            "_stat64", "_strdup", "_stricmp", "_strnicmp", "_unlink", "_vsnprintf",
            "_waccess", "_wchdir", "_wchmod", "_wcsicmp", "_wfopen", "_wfullpath",
            "_wgetcwd", "_wgetenv", "_wmkdir", "_wopen", "_wremove", "_wrename",
            "_wrmdir", "_wstat64", "_wunlink", "abort", "abs", "acos", "asin", "atan",
            "atan2", "atexit", "atof", "atoi", "atoll", "bsearch", "calloc", "ceil",
            "clearerr", "clock", "copysign", "cos", "exit", "exp", "fabs", "fclose",
            "feof", "ferror", "fflush", "fgetc", "fgets", "floor", "fmax", "fmin",
            "fmod", "fopen", "fputc", "fputs", "fread", "free", "freopen", "frexp",
            "fseek", "ftell", "fwrite", "getc", "getchar", "getenv", "ldexp",
            "localeconv", "log", "log10", "log2", "malloc", "memchr", "memcmp",
            "memcpy", "memmove", "memset", "nan", "pow", "putc", "putchar", "puts",
            "qsort", "raise", "rand", "realloc", "remove", "rename", "rewind", "round",
            "scalbn", "setbuf", "setlocale", "setvbuf", "signal", "sin", "sqrt", "srand",
            "strcat", "strchr", "strcmp", "strcoll", "strcpy", "strcspn", "strerror",
            "strftime", "strlen", "strncat", "strncmp", "strncpy", "strnlen", "strpbrk",
            "strrchr", "strspn", "strstr", "strtod", "strtof", "strtol", "strtoll",
            "strtoul", "strtoull", "system", "tan", "time", "tolower", "toupper", "trunc",
        ],
    ),
}

WIN_CRT_SHIM_C = r"""
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>

typedef struct _FILE FILE;
__declspec(dllimport) int _configure_narrow_argv(int mode);
__declspec(dllimport) int _initialize_narrow_environment(void);
__declspec(dllimport) int* __p___argc(void);
__declspec(dllimport) char*** __p___argv(void);
__declspec(dllimport) void exit(int status);
__declspec(dllimport) FILE* __acrt_iob_func(unsigned ix);
__declspec(dllimport) int __stdio_common_vfprintf(uint64_t opts, FILE* stream, const char* fmt, void* locale, va_list args);
__declspec(dllimport) int __stdio_common_vsprintf(uint64_t opts, char* buf, size_t count, const char* fmt, void* locale, va_list args);

extern int main(int argc, char** argv);

int _fltused = 1;
uintptr_t __security_cookie = 0x2B992DDFA232ULL;

void __security_check_cookie(uintptr_t cookie) {
    if (cookie != __security_cookie) __builtin_trap();
}

int __C_specific_handler(void) { return 1; }
int _purecall(void) { __builtin_trap(); return 0; }

int vfprintf(FILE* stream, const char* fmt, va_list args) {
    return __stdio_common_vfprintf(0, stream, fmt, NULL, args);
}

int fprintf(FILE* stream, const char* fmt, ...) {
    va_list args;
    va_start(args, fmt);
    int r = __stdio_common_vfprintf(0, stream, fmt, NULL, args);
    va_end(args);
    return r;
}

int printf(const char* fmt, ...) {
    va_list args;
    va_start(args, fmt);
    int r = __stdio_common_vfprintf(0, __acrt_iob_func(1), fmt, NULL, args);
    va_end(args);
    return r;
}

int vsnprintf(char* buf, size_t count, const char* fmt, va_list args) {
    return __stdio_common_vsprintf(2ULL, buf, count, fmt, NULL, args);
}

int snprintf(char* buf, size_t count, const char* fmt, ...) {
    va_list args;
    va_start(args, fmt);
    int r = __stdio_common_vsprintf(2ULL, buf, count, fmt, NULL, args);
    va_end(args);
    return r;
}

int mainCRTStartup(void) {
    _configure_narrow_argv(1);
    _initialize_narrow_environment();
    int rc = main(*__p___argc(), *__p___argv());
    exit(rc);
    return rc;
}
"""

CHKSTK_ASM = """
.text
.globl __chkstk
__chkstk:
    subq $16, %rsp
    movq %rcx, (%rsp)
    movq %rax, 8(%rsp)
    xorq %rcx, %rcx
    leaq 24(%rsp), %rcx
    cmpq $4096, %rax
    jb .Ldone
.Lloop:
    subq $4096, %rcx
    orl $0, (%rcx)
    subq $4096, %rax
    cmpq $4096, %rax
    jae .Lloop
.Ldone:
    subq %rax, %rcx
    orl $0, (%rcx)
    movq 8(%rsp), %rax
    movq (%rsp), %rcx
    addq $16, %rsp
    retq
"""


def find_tool(*names):
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def strip_debug(path, strip_tool):
    if strip_tool and path.suffix in {".a", ".o"}:
        subprocess.run([strip_tool, "--strip-debug", str(path)], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def build_linux_musl_sysroot(dest_dir, arch, musl_lib_dir=None, unwind_archive=None):
    dest_dir.mkdir(parents=True, exist_ok=True)
    candidates = []
    if musl_lib_dir:
        candidates.append(Path(musl_lib_dir))
    env_musl = os.environ.get("KOVA_MUSL_SYSROOT", "")
    if env_musl:
        candidates.append(Path(env_musl) / "lib")
    candidates.extend([
        Path(f"/usr/lib/{arch}-linux-musl"),
        Path("/usr/local/musl/lib"),
        Path("/lib"),
    ])
    selected = next((d for d in candidates if (d / "libc.a").is_file() and (d / "crt1.o").is_file()), None)
    if selected is None:
        raise FileNotFoundError(
            f"could not locate musl static CRT (libc.a + crt1.o) for {arch}; searched {candidates}"
        )

    strip_tool = find_tool("llvm-strip-23", "llvm-strip-22", "llvm-strip", "strip")
    for obj in ("rcrt1.o", "crt1.o", "Scrt1.o", "crti.o", "crtn.o", "libc.a"):
        src = selected / obj
        if not src.is_file() and obj in {"rcrt1.o", "Scrt1.o"}:
            src = selected / "crt1.o"
        target = dest_dir / obj
        shutil.copyfile(src, target)
        strip_debug(target, strip_tool)

    builtins = selected / "libcompiler_rt.a"
    if builtins.is_file():
        target = dest_dir / builtins.name
        shutil.copyfile(builtins, target)
        strip_debug(target, strip_tool)

    for empty_lib in ("libm.a", "libpthread.a", "libdl.a", "librt.a", "libxnet.a"):
        (dest_dir / empty_lib).write_bytes(EMPTY_AR)

    if unwind_archive and Path(unwind_archive).is_file():
        shutil.copyfile(unwind_archive, dest_dir / "libunwind.a")
        strip_debug(dest_dir / "libunwind.a", strip_tool)
    elif (selected / "libunwind.a").is_file():
        shutil.copyfile(selected / "libunwind.a", dest_dir / "libunwind.a")
        strip_debug(dest_dir / "libunwind.a", strip_tool)
    else:
        (dest_dir / "libunwind.a").write_bytes(EMPTY_AR)


def build_macos_sysroot(dest_dir):
    usr_lib = dest_dir / "usr" / "lib"
    usr_lib.mkdir(parents=True, exist_ok=True)
    text = MACOS_TBD_SRC.read_text(encoding="utf-8").replace("_ sscanf", "_sscanf")
    (usr_lib / "libSystem.tbd").write_text(text, encoding="utf-8")
    (usr_lib / "libSystem.B.tbd").write_text(text, encoding="utf-8")
    (dest_dir / "libSystem.tbd").write_text(text, encoding="utf-8")


def build_windows_sysroot(dest_dir, dlltool=None, clang=None, ar=None):
    dest_dir.mkdir(parents=True, exist_ok=True)
    dlltool = dlltool or find_tool("llvm-dlltool-23", "llvm-dlltool-22", "llvm-dlltool")
    if not dlltool:
        raise FileNotFoundError("llvm-dlltool is required to synthesize Windows import libraries")
    clang = clang or find_tool("clang-23", "clang-22", "clang", "clang-cl")
    ar = ar or find_tool("llvm-ar-23", "llvm-ar-22", "llvm-ar", "lib")

    with tempfile.TemporaryDirectory(prefix="kova-win-stubs-") as tmp:
        work = Path(tmp)
        for lib_name, (dll_name, exports) in WIN32_DEFS.items():
            def_path = work / f"{lib_name}.def"
            lines = [f"LIBRARY {dll_name}", "EXPORTS"] + [f"  {sym}" for sym in exports]
            def_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            out_lib = dest_dir / ("ucrt.lib" if lib_name == "ucrtbase" else f"{lib_name}.lib")
            subprocess.run(
                [dlltool, "-m", "i386:x86-64", "-d", str(def_path), "-l", str(out_lib)],
                check=True,
            )

        shutil.copyfile(dest_dir / "ucrt.lib", dest_dir / "libucrt.lib")

        if clang and ar and "lib" != Path(ar).stem.lower():
            shim_c = work / "crt_startup.c"
            shim_o = work / "crt_startup.obj"
            chkstk_s = work / "chkstk.s"
            chkstk_o = work / "chkstk.obj"
            shim_c.write_text(WIN_CRT_SHIM_C, encoding="utf-8")
            chkstk_s.write_text(CHKSTK_ASM, encoding="utf-8")
            subprocess.run(
                [
                    clang, "--target=x86_64-pc-windows-msvc", "-std=c11", "-O2",
                    "-ffreestanding", "-fno-builtin", "-fno-stack-protector",
                    "-c", str(shim_c), "-o", str(shim_o),
                ],
                check=True,
            )
            subprocess.run(
                [clang, "--target=x86_64-pc-windows-msvc", "-c", str(chkstk_s), "-o", str(chkstk_o)],
                check=True,
            )
            crt_archive = work / "crt_shim.lib"
            subprocess.run([ar, "rcsD", str(crt_archive), str(shim_o), str(chkstk_o)], check=True)
            for alias in ("msvcrt.lib", "libcmt.lib"):
                shutil.copyfile(crt_archive, dest_dir / alias)
            empty_c = work / "empty.c"
            empty_o = work / "empty.obj"
            empty_c.write_text("int __kova_win_stub_anchor;\n", encoding="utf-8")
            subprocess.run(
                [clang, "--target=x86_64-pc-windows-msvc", "-O2", "-c", str(empty_c), "-o", str(empty_o)],
                check=True,
            )
            empty_lib = work / "empty.lib"
            subprocess.run([ar, "rcsD", str(empty_lib), str(empty_o)], check=True)
            for alias in ("vcruntime.lib", "libvcruntime.lib", "legacy_stdio_definitions.lib"):
                shutil.copyfile(empty_lib, dest_dir / alias)
        else:
            for alias in ("msvcrt.lib", "libcmt.lib", "vcruntime.lib", "libvcruntime.lib", "legacy_stdio_definitions.lib"):
                shutil.copyfile(dest_dir / "ucrt.lib", dest_dir / alias)


def compressed_size_bytes(directory):
    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tmp:
        archive_path = Path(tmp.name)
    try:
        with tarfile.open(archive_path, "w:gz", compresslevel=9) as tar:
            tar.add(directory, arcname="sysroot")
        return archive_path.stat().st_size
    finally:
        archive_path.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True,
                        help="Destination sysroot directory (e.g. <pkg>/lib/sysroot)")
    parser.add_argument("--target", required=True,
                        choices=("linux-x86_64", "linux-aarch64", "macos-arm64", "macos-aarch64", "windows-x86_64", "all-non-linux"),
                        help="Target platform sysroot to populate")
    parser.add_argument("--musl-lib-dir", default="",
                        help="Explicit directory containing musl libc.a and crt1.o")
    parser.add_argument("--unwind-archive", default="",
                        help="Optional static libunwind.a to include in Linux sysroot")
    args = parser.parse_args(argv)

    out = args.output_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)
    target = "macos-aarch64" if args.target == "macos-arm64" else args.target

    if target == "linux-x86_64":
        build_linux_musl_sysroot(out / "linux-x86_64-musl", "x86_64", args.musl_lib_dir or None, args.unwind_archive or None)
    elif target == "linux-aarch64":
        build_linux_musl_sysroot(out / "linux-aarch64-musl", "aarch64", args.musl_lib_dir or None, args.unwind_archive or None)
    elif target == "macos-aarch64":
        build_macos_sysroot(out / "macos-aarch64")
    elif target == "windows-x86_64":
        build_windows_sysroot(out / "windows-x86_64")
    elif target == "all-non-linux":
        build_macos_sysroot(out / "macos-aarch64")
        build_windows_sysroot(out / "windows-x86_64")

    comp_bytes = compressed_size_bytes(out)
    if comp_bytes >= MAX_COMPRESSED_BYTES:
        raise SystemExit(
            f"error: bundled sysroot compressed size {comp_bytes} bytes exceeds 1.5 MiB ceiling ({MAX_COMPRESSED_BYTES} bytes)"
        )
    print(f"Populated sysroot {out} for {args.target} (compressed={comp_bytes / 1024:.1f} KiB < 1536.0 KiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
