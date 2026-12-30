"""Run VT-1 against a built native runtime and its matching compiler."""
import argparse
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def run(*args):
    subprocess.run(args, cwd=ROOT, check=True, timeout=240)


def is_static_elf(path):
    try:
        with open(path, "rb") as stream:
            header = stream.read(64)
            if len(header) < 64 or header[:4] != b"\x7fELF" or header[4:6] != b"\x02\x01":
                return False
            offset = struct.unpack_from("<Q", header, 32)[0]
            size, count = struct.unpack_from("<HH", header, 54)
            stream.seek(offset)
            for _ in range(count):
                entry = stream.read(size)
                if len(entry) < 4:
                    return False
                if struct.unpack_from("<I", entry)[0] == 3:
                    return False
            return True
    except OSError:
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("--c-only", action="store_true")
    args = parser.parse_args()
    build = args.build.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="vt-runtime-") as folder:
        for source in (HERE / "executor.c", HERE / "progress.c", HERE / "trap_regs.c",
                       ROOT / "runtime/coro/tests/stackless_affinity.c"):
            binary = Path(folder) / source.stem
            flags = []
            if source.stem == "executor" and sys.platform != "darwin":
                flags = ["-Wl,--wrap=" + name for name in ("malloc", "calloc", "realloc")]
            libraries = [build / "libkova_rt.a", build / "libkova_rt_core.a",
                         build / "libkova_crypto_rt.a"]
            sysroot_flags = []
            if sys.platform == "linux":
                tls = build / "libkova_rt_tls_static.a"
                if tls.exists():
                    libraries.append(tls)
                libraries = ["-Wl,--start-group", *libraries, "-Wl,--end-group", "-lm"]
                sysroot = os.environ.get("KOVA_MUSL_SYSROOT")
                if sysroot:
                    sysroot_flags.append(f"--sysroot={sysroot}")
                    if is_static_elf(build / "kova"):
                        sysroot_flags.append("-static")
            run(os.environ.get("CC", "cc"), "-std=c11", "-O2", "-Wall", "-Wextra",
                "-pthread", *sysroot_flags, "-I", ROOT / "runtime/abi/include", source, *libraries,
                *flags, "-o", binary)
            run(binary)
        if not args.c_only:
            compiler = build / "kova"
            owner = Path(folder) / "owner"
            run(compiler, "build", HERE / "owner.kova", "--coro-mode=stackless",
                "--verify-llvm", "--opt=2", "-o", owner)
            run(owner)


if __name__ == "__main__":
    main()
