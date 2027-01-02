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
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]
MACOS_TBD_SRC = ROOT / "sdk" / "sysroot" / "macos-aarch64" / "usr" / "lib" / "libSystem.tbd"
EMPTY_AR = b"!<arch>\n"
MAX_COMPRESSED_BYTES = int(1.5 * 1024 * 1024)  # 1.5 MiB hard ceiling

# Runtime archives use these Darwin libSystem/libdispatch/libmalloc entry points
# when the bundled macOS sysroot is used for relocated links.
MACOS_RUNTIME_SYMBOLS = (
    "_clock_gettime_nsec_np", "_closelog", "_dispatch_queue_create",
    "_dispatch_release", "_dispatch_sync_f", "_getcontext", "_getegid", "_getgid",
    "_gethostbyname", "_getpeereid", "_getrusage", "_getsectiondata",
    "_kevent64", "_malloc_default_zone", "_malloc_zone_calloc",
    "_malloc_zone_free", "_malloc_zone_from_ptr", "_malloc_zone_malloc",
    "_malloc_zone_realloc", "_openlog", "_proc_pidinfo", "_pthread_exit",
    "_aio_read", "_aio_write", "_aio_error", "_aio_return", "_aio_suspend",
    "_fgets", "_fdopen$DARWIN_EXTSN", "_fopen$DARWIN_EXTSN", "_fstatvfs", "_futimens",
    "__tlv_atexit",
    "_host_statistics64", "_msync",
    "__dyld_get_image_vmaddr_slide",
    "_posix_spawn_file_actions_addinherit_np", "_posix_spawnattr_setpgroup",
    "_strcspn", "_task_info", "_tcgetattr", "_tcsetattr",
    "___ulock_wait", "___ulock_wake",
    "___strcpy_chk", "___udivti3", "_clock_getres", "_fdopen",
    "_getsegmentdata", "_os_unfair_lock_trylock", "_pthread_mach_thread_np",
    "_rewind", "_setvbuf", "_thread_policy_set", "_waitid",
)

WIN32_DEFS = {
    "kernel32": (
        "KERNEL32.dll",
        [
            "AcquireSRWLockExclusive", "AcquireSRWLockShared", "AddVectoredExceptionHandler",
            "CancelIoEx", "CloseHandle", "CompareStringOrdinal", "ConvertFiberToThread",
            "ConvertThreadToFiberEx", "CopyFileW", "CreateDirectoryA", "CreateDirectoryW", "CreateEventW",
            "CreateFiberEx", "CreateFileA", "CreateFileW", "CreateHardLinkA", "CreateIoCompletionPort",
            "CreatePipe", "CreateProcessA", "CreateProcessW", "CreateThread",
            "DeleteCriticalSection", "DeleteFiber", "DeleteFileW",
            "DeleteProcThreadAttributeList", "DuplicateHandle", "EnterCriticalSection",
            "ExitProcess", "ExitThread", "FindClose", "FindFirstFileA", "FindFirstFileExW", "FindFirstFileW",
            "FindNextFileA", "FindNextFileW",
            "FlsAlloc", "FlsFree", "FlsGetValue", "FlsSetValue", "FlushFileBuffers",
            "FormatMessageA", "FormatMessageW", "FreeEnvironmentStringsW", "FreeLibrary",
            "GetCommandLineA", "GetCommandLineW", "GetConsoleMode", "GetConsoleScreenBufferInfo", "GetCurrentDirectoryW",
            "GetCurrentProcess", "GetCurrentProcessId", "GetCurrentThread",
            "GetCurrentThreadId", "GetDiskFreeSpaceExW", "GetEnvironmentStringsW", "GetEnvironmentVariableA",
            "GetEnvironmentVariableW", "GetExitCodeProcess", "GetExitCodeThread",
            "GetFileAttributesExW", "GetFileAttributesW", "GetFileInformationByHandle",
            "GetFileInformationByHandleEx", "GetFileSizeEx", "GetFileTime", "GetFileType",
            "GetFinalPathNameByHandleW", "GetFullPathNameW", "GetLastError",
            "GetModuleFileNameA", "GetModuleFileNameW", "GetModuleHandleA",
            "GetModuleHandleW", "GetProcAddress", "GetProcessHeap", "GetProcessTimes",
            "GetQueuedCompletionStatus", "GetQueuedCompletionStatusEx", "GetStdHandle",
            "GetSystemDirectoryA", "GetSystemDirectoryW", "GetSystemInfo",
            "GetSystemTimeAsFileTime", "GetSystemTimePreciseAsFileTime", "GetTempPathA",
            "GetTempPathW", "GetTickCount64", "HeapAlloc", "HeapFree", "HeapReAlloc", "InitOnceExecuteOnce",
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
            "ResumeThread", "RtlCaptureContext", "RtlCaptureStackBackTrace", "RtlLookupFunctionEntry", "RtlPcToFileHeader",
            "RtlRestoreContext", "RtlUnwindEx", "RtlVirtualUnwind", "SearchPathW",
            "SetConsoleCtrlHandler", "SetConsoleMode", "SetCurrentDirectoryW", "SetEndOfFile",
            "SetEnvironmentVariableA", "SetEnvironmentVariableW", "SetEvent",
            "SetFileAttributesW", "SetFileInformationByHandle", "SetFilePointerEx", "SetFileTime",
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
            "FreeAddrInfoW", "GetAddrInfoW", "GetNameInfoW", "InetNtopW",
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
    "user32": (
        "USER32.dll",
        ["GetProcessWindowStation", "GetUserObjectInformationW", "MessageBoxA", "MessageBoxW"],
    ),
    "crypt32": (
        "CRYPT32.dll",
        [
            "CertOpenStore", "CertCloseStore", "CertEnumCertificatesInStore",
            "CertFreeCertificateContext", "CertOpenSystemStoreA", "CertOpenSystemStoreW",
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
            "__stdio_common_vfprintf", "__stdio_common_vsprintf", "__stdio_common_vsscanf", "__stdio_common_vswprintf",
            "_Exit", "_aligned_free", "_aligned_malloc", "_cexit", "_chdir", "_chmod", "_chsize_s",
            "_close", "_commit", "_configure_narrow_argv", "_crt_atexit", "_dup", "_dup2",
            "_errno", "_exit", "_fclose_nolock", "_fdopen", "_fflush_nolock", "_fileno",
            "_fseeki64", "_fstat64", "_ftelli64", "_fullpath", "_gcvt", "_getcwd",
            "_get_osfhandle", "_getpid", "_initterm", "_initterm_e",
            "_initialize_narrow_environment", "_isatty", "_locking", "_lseeki64",
            "_mkdir", "_mktemp_s", "_open", "_open_osfhandle", "_pipe", "_putenv",
            "_putenv_s", "_read", "_rmdir", "_set_abort_behavior", "_set_app_type",
            "_set_fmode", "_set_invalid_parameter_handler", "_setmode",
            "_stat64", "_strdup", "_stricmp", "_strnicmp", "_time64", "_unlink",
            "_waccess", "_wchdir", "_wchmod", "_wcsicmp", "_wfopen", "_wfullpath",
            "_wgetcwd", "_wgetenv", "_wmkdir", "_wopen", "_wputenv_s", "_wremove", "_wrename",
            "_wrmdir", "_wstat64", "_wunlink", "_write", "abort", "abs", "acos", "acosf", "acosh", "acoshf",
            "asin", "asinf", "asinh", "asinhf", "atan", "atan2", "atan2f", "atanf", "atanh", "atanhf",
            "atof", "atoi", "atoll", "bsearch", "calloc", "cbrt", "cbrtf", "ceil", "ceilf",
            "clearerr", "clock", "copysign", "copysignf", "cos", "cosf", "cosh", "coshf",
            "erf", "erfc", "erfcf", "erff", "exit", "exp", "exp2", "exp2f", "expf", "expm1", "expm1f",
            "fabs", "fclose", "fdim", "fdimf",
            "fegetenv", "feof", "ferror", "fesetenv", "fflush", "fgetc", "fgets", "floor", "floorf",
            "fma", "fmaf", "fmax", "fmaxf", "fmin", "fminf", "fmod", "fmodf",
            "fopen", "fputc", "fputs", "fread", "free", "freopen", "frexp",
            "fseek", "ftell", "fwrite", "getc", "getchar", "getenv", "hypot", "ldexp", "lgamma", "lgammaf",
            "localeconv", "log", "log10", "log10f", "log1p", "log1pf", "log2", "log2f", "logf",
            "malloc", "memchr", "memcmp", "memcpy", "memmove", "memset", "nan",
            "nearbyint", "nearbyintf", "nextafter", "nextafterf", "pow", "powf",
            "putc", "putchar", "puts", "qsort", "raise", "rand", "realloc",
            "remainder", "remainderf", "remove", "rename", "rewind", "rint", "rintf", "round", "roundf",
            "scalbn", "scalbnf", "setbuf", "setlocale", "setvbuf", "signal",
            "sin", "sinf", "sinh", "sinhf", "sqrt", "sqrtf", "srand",
            "strcat", "strchr", "strcmp", "strcoll", "strcpy", "strcspn", "strerror",
            "strftime", "strlen", "strncat", "strncmp", "strncpy", "strnlen", "strpbrk",
            "strrchr", "strspn", "strstr", "strtod", "strtof", "strtol", "strtoll",
            "strtoul", "strtoull", "system", "tan", "tanf", "tanh", "tanhf", "tgamma", "tgammaf",
            "tolower", "toupper", "trunc", "truncf",
            "wcscat", "wcschr", "wcscmp", "wcscpy", "wcslen", "wcsncat", "wcsncmp", "wcsncpy", "wcsrchr",
        ],
    ),
}

WIN_CRT_STARTUP_C = r"""
__declspec(dllimport) int _configure_narrow_argv(int mode);
__declspec(dllimport) int _initialize_narrow_environment(void);
__declspec(dllimport) int* __p___argc(void);
__declspec(dllimport) char*** __p___argv(void);
__declspec(dllimport) void exit(int status);

extern int main(int argc, char** argv);

int mainCRTStartup(void) {
    _configure_narrow_argv(1);
    _initialize_narrow_environment();
    int rc = main(*__p___argc(), *__p___argv());
    exit(rc);
    return rc;
}
"""

WIN_DLL_STARTUP_C = r"""
int _DllMainCRTStartup(void* hinst, unsigned long reason, void* reserved) {
    (void)hinst;
    (void)reason;
    (void)reserved;
    return 1;
}
"""

WIN_CRT_RUNTIME_C = r"""
#include <stdint.h>

int _fltused = 1;
uintptr_t __security_cookie = 0x2B992DDFA232ULL;

void __security_check_cookie(uintptr_t cookie) {
    if (cookie != __security_cookie) __builtin_trap();
}
"""

WIN_CRT_TLS_C = r"""
#include <stdint.h>

unsigned long _tls_index = 0;

__attribute__((section(".tls"), used)) char _tls_start = 0;
__attribute__((section(".tls$ZZZ"), used)) char _tls_end = 0;
__attribute__((section(".CRT$XLA"), used)) void (*const __xl_a)(void*, unsigned long, void*) = 0;
__attribute__((section(".CRT$XLZ"), used)) void (*const __xl_z)(void*, unsigned long, void*) = 0;

typedef struct {
    const void* StartAddressOfRawData;
    const void* EndAddressOfRawData;
    unsigned long* AddressOfIndex;
    void (*const* AddressOfCallBacks)(void*, unsigned long, void*);
    uint32_t SizeOfZeroFill;
    uint32_t Characteristics;
} KovaImageTlsDirectory64;

__attribute__((section(".rdata$T"), used))
const KovaImageTlsDirectory64 _tls_used = {
    &_tls_start,
    &_tls_end,
    &_tls_index,
    &__xl_a,
    0,
    0,
};
"""

WIN_CRT_ATEXIT_C = r"""
__declspec(dllimport) int _crt_atexit(void (*func)(void));

int atexit(void (*func)(void)) {
    return _crt_atexit(func);
}
"""

WIN_CRT_TIME_C = r"""
#include <stdint.h>

__declspec(dllimport) int64_t _time64(int64_t* timer);

__attribute__((used)) __inline int64_t time(int64_t* timer) {
    return _time64(timer);
}
"""

WIN_VCRUNTIME_SHIM_C = r"""
int __C_specific_handler(void) { return 1; }
int __GSHandlerCheck(void) { return 1; }
int _purecall(void) { __builtin_trap(); return 0; }
"""

WIN_LEGACY_STDIO_HEADER = r"""
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>

typedef struct _FILE FILE;
__declspec(dllimport) FILE* __acrt_iob_func(unsigned ix);
__declspec(dllimport) int __stdio_common_vfprintf(uint64_t opts, FILE* stream, const char* fmt, void* locale, va_list args);
__declspec(dllimport) int __stdio_common_vsprintf(uint64_t opts, char* buf, size_t count, const char* fmt, void* locale, va_list args);
"""

# Separate COMDAT SelectAny objects inside legacy_stdio_definitions.lib mirror
# MSVC UCRT linkage: callers compiled with <stdio.h> emit COMDAT SelectAny
# definitions that deduplicate cleanly instead of colliding with crt_startup.obj.
WIN_LEGACY_STDIO_SHIMS = {
    "stdio_vfprintf": WIN_LEGACY_STDIO_HEADER + r"""
__attribute__((used)) __inline int vfprintf(FILE* stream, const char* fmt, va_list args) {
    return __stdio_common_vfprintf(0, stream, fmt, NULL, args);
}
""",
    "stdio_fprintf": WIN_LEGACY_STDIO_HEADER + r"""
__attribute__((used)) __inline int fprintf(FILE* stream, const char* fmt, ...) {
    va_list args;
    va_start(args, fmt);
    int r = __stdio_common_vfprintf(0, stream, fmt, NULL, args);
    va_end(args);
    return r;
}
""",
    "stdio_printf": WIN_LEGACY_STDIO_HEADER + r"""
__attribute__((used)) __inline int printf(const char* fmt, ...) {
    va_list args;
    va_start(args, fmt);
    int r = __stdio_common_vfprintf(0, __acrt_iob_func(1), fmt, NULL, args);
    va_end(args);
    return r;
}
""",
    "stdio_vsnprintf": WIN_LEGACY_STDIO_HEADER + r"""
__attribute__((used)) __inline int vsnprintf(char* buf, size_t count, const char* fmt, va_list args) {
    return __stdio_common_vsprintf(2ULL, buf, count, fmt, NULL, args);
}
""",
    "stdio_snprintf": WIN_LEGACY_STDIO_HEADER + r"""
__attribute__((used)) __inline int snprintf(char* buf, size_t count, const char* fmt, ...) {
    va_list args;
    va_start(args, fmt);
    int r = __stdio_common_vsprintf(2ULL, buf, count, fmt, NULL, args);
    va_end(args);
    return r;
}
""",
    "stdio__vsnprintf": WIN_LEGACY_STDIO_HEADER + r"""
__attribute__((used)) __inline int _vsnprintf(char* buf, size_t count, const char* fmt, va_list args) {
    return __stdio_common_vsprintf(1ULL, buf, count, fmt, NULL, args);
}
""",
    "stdio__snprintf": WIN_LEGACY_STDIO_HEADER + r"""
__attribute__((used)) __inline int _snprintf(char* buf, size_t count, const char* fmt, ...) {
    va_list args;
    va_start(args, fmt);
    int r = __stdio_common_vsprintf(1ULL, buf, count, fmt, NULL, args);
    va_end(args);
    return r;
}
""",
}

WIN_OLDNAMES_SHIMS = {
    "old_mkdir": "__declspec(dllimport) int _mkdir(const char* p);\nint mkdir(const char* p) { return _mkdir(p); }\n",
    "old_chmod": "__declspec(dllimport) int _chmod(const char* p, int m);\nint chmod(const char* p, int m) { return _chmod(p, m); }\n",
    "old_isatty": "__declspec(dllimport) int _isatty(int fd);\nint isatty(int fd) { return _isatty(fd); }\n",
    "old_chdir": "__declspec(dllimport) int _chdir(const char* p);\nint chdir(const char* p) { return _chdir(p); }\n",
    "old_rmdir": "__declspec(dllimport) int _rmdir(const char* p);\nint rmdir(const char* p) { return _rmdir(p); }\n",
    "old_unlink": "__declspec(dllimport) int _unlink(const char* p);\nint unlink(const char* p) { return _unlink(p); }\n",
    "old_getcwd": "__declspec(dllimport) char* _getcwd(char* b, int n);\nchar* getcwd(char* b, int n) { return _getcwd(b, n); }\n",
    "old_dup": "__declspec(dllimport) int _dup(int fd);\nint dup(int fd) { return _dup(fd); }\n",
    "old_dup2": "__declspec(dllimport) int _dup2(int a, int b);\nint dup2(int a, int b) { return _dup2(a, b); }\n",
    "old_fileno": "__declspec(dllimport) int _fileno(void* f);\nint fileno(void* f) { return _fileno(f); }\n",
    "old_fdopen": "__declspec(dllimport) void* _fdopen(int fd, const char* m);\nvoid* fdopen(int fd, const char* m) { return _fdopen(fd, m); }\n",
    "old_read": "__declspec(dllimport) int _read(int fd, void* b, unsigned n);\nint read(int fd, void* b, unsigned n) { return _read(fd, b, n); }\n",
    "old_write": "__declspec(dllimport) int _write(int fd, const void* b, unsigned n);\nint write(int fd, const void* b, unsigned n) { return _write(fd, b, n); }\n",
    "old_close": "__declspec(dllimport) int _close(int fd);\nint close(int fd) { return _close(fd); }\n",
    "old_getpid": "__declspec(dllimport) int _getpid(void);\nint getpid(void) { return _getpid(); }\n",
    "old_strdup": "__declspec(dllimport) char* _strdup(const char* s);\nchar* strdup(const char* s) { return _strdup(s); }\n",
    "old_stricmp": "__declspec(dllimport) int _stricmp(const char* a, const char* b);\nint stricmp(const char* a, const char* b) { return _stricmp(a, b); }\n",
    "old_strnicmp": "__declspec(dllimport) int _strnicmp(const char* a, const char* b, unsigned long long n);\nint strnicmp(const char* a, const char* b, unsigned long long n) { return _strnicmp(a, b, n); }\n",
    "old_putenv": "__declspec(dllimport) int _putenv(const char* s);\nint putenv(const char* s) { return _putenv(s); }\n",
}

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
    symbols = set(re.findall(r"(?<![A-Za-z0-9])(_[A-Za-z0-9_$]+)", text))
    missing = [symbol for symbol in MACOS_RUNTIME_SYMBOLS if symbol not in symbols]
    if missing:
        raise RuntimeError("bundled macOS libSystem.tbd is missing runtime symbols: " + ", ".join(missing))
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
            def compile_c(name, source, extra_flags=()):
                src = work / f"{name}.c"
                obj = work / f"{name}.obj"
                src.write_text(source, encoding="utf-8")
                subprocess.run(
                    [
                        clang, "--target=x86_64-pc-windows-msvc", "-std=c11", "-O2",
                        "-ffreestanding", "-fno-builtin", "-fno-stack-protector",
                        *extra_flags, "-c", str(src), "-o", str(obj),
                    ],
                    check=True,
                )
                return obj

            startup_o = compile_c("crt_startup", WIN_CRT_STARTUP_C)
            dll_startup_o = compile_c("dll_startup", WIN_DLL_STARTUP_C)
            runtime_o = compile_c("crt_runtime", WIN_CRT_RUNTIME_C)
            tls_o = compile_c("crt_tls", WIN_CRT_TLS_C)
            atexit_o = compile_c("crt_atexit", WIN_CRT_ATEXIT_C)
            time_o = compile_c("crt_time", WIN_CRT_TIME_C, extra_flags=("-fms-compatibility",))
            chkstk_s = work / "chkstk.s"
            chkstk_o = work / "chkstk.obj"
            chkstk_s.write_text(CHKSTK_ASM, encoding="utf-8")
            subprocess.run(
                [clang, "--target=x86_64-pc-windows-msvc", "-c", str(chkstk_s), "-o", str(chkstk_o)],
                check=True,
            )
            crt_archive = work / "crt_shim.lib"
            subprocess.run(
                [
                    ar, "rcsD", str(crt_archive),
                    str(startup_o), str(dll_startup_o), str(runtime_o),
                    str(tls_o), str(atexit_o), str(time_o), str(chkstk_o),
                ],
                check=True,
            )
            for alias in ("msvcrt.lib", "libcmt.lib"):
                shutil.copyfile(crt_archive, dest_dir / alias)

            vcrt_o = compile_c("vcruntime_shim", WIN_VCRUNTIME_SHIM_C)
            vcrt_lib = work / "vcruntime_shim.lib"
            subprocess.run([ar, "rcsD", str(vcrt_lib), str(vcrt_o)], check=True)
            for alias in ("vcruntime.lib", "libvcruntime.lib"):
                shutil.copyfile(vcrt_lib, dest_dir / alias)

            stdio_objs = [
                compile_c(name, source, extra_flags=("-fms-compatibility",))
                for name, source in WIN_LEGACY_STDIO_SHIMS.items()
            ]
            subprocess.run(
                [ar, "rcsD", str(dest_dir / "legacy_stdio_definitions.lib"), *(str(o) for o in stdio_objs)],
                check=True,
            )

            oldnames_objs = [
                compile_c(name, source)
                for name, source in WIN_OLDNAMES_SHIMS.items()
            ]
            subprocess.run(
                [ar, "rcsD", str(dest_dir / "oldnames.lib"), *(str(o) for o in oldnames_objs)],
                check=True,
            )

            empty_o = compile_c("empty", "int __kova_win_stub_anchor;\n")
            empty_lib = work / "empty.lib"
            subprocess.run([ar, "rcsD", str(empty_lib), str(empty_o)], check=True)
            shutil.copyfile(empty_lib, dest_dir / "uuid.lib")
        else:
            for alias in (
                "msvcrt.lib", "libcmt.lib", "vcruntime.lib", "libvcruntime.lib",
                "legacy_stdio_definitions.lib", "oldnames.lib", "uuid.lib",
            ):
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
