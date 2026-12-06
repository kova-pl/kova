#!/usr/bin/env python3
"""Extract the native inputs for Keel's embedded linker from a CMake target."""

import argparse
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


ENTRY_OBJECTS = {"boot_from_kir.c.o", "boot_from_kir.c.obj", "main.cpp.o", "main.cpp.obj"}
INPUT_FILE = re.compile(r"\.(?:a|lib|o|obj|dylib|tbd|dll|so(?:\.\d+)*)$", re.IGNORECASE)
LINK_DEPFILE = re.compile(r"\.d$", re.IGNORECASE)
LINK_OPTION_ARGS = {"-L", "-l", "-F", "-framework", "-weak_framework", "-rpath", "-Xlinker"}
EXECUTABLE_OPTION_ARGS = {
    "-o", "--output", "-arch", "-isysroot", "-syslibroot", "-dynamic-linker",
    "--dynamic-linker", "-install_name", "--out-implib", "-Map", "-e", "--entry",
    "-m", "--emulation", "--subsystem", "--dependency-file", "-dependency_info",
}
EXECUTABLE_FLAGS = {
    "-pie", "-no-pie", "--no-pie", "-shared", "-dynamiclib", "-static", "-rdynamic",
    "-headerpad_max_install_names", "-search_paths_first", "-s", "--strip-all", "--strip-debug",
    "--export-dynamic", "-dead_strip", "-execute",
}
DIRECTORY_OPTIONS = {"-L", "-F", "--library-path"}


def split_command(command):
    if sys.platform == "win32":
        command = command.replace("\\", "/")
    return shlex.split(command)


def driver_link_inputs(arguments):
    """Keep compiler-driver options that pass link inputs through to lld."""
    arguments = iter(arguments)
    for arg in arguments:
        if arg in EXECUTABLE_OPTION_ARGS:
            next(arguments, None)
        elif arg in LINK_OPTION_ARGS:
            yield arg
            yield next(arguments)
        elif arg.startswith(("-Wl,", "-l", "-L", "-F", "@")) or INPUT_FILE.search(arg):
            yield arg


def ninja_link_inputs(ninja, target):
    target_edge = re.compile(rf"^build {re.escape(target)}(?:\.exe)?: [^\n]+")
    found = False
    values = {}
    with ninja.open(encoding="utf-8") as stream:
        for line in stream:
            if target_edge.match(line):
                found = True
                continue
            if not found:
                continue
            if not line.startswith(" "):
                break
            key, sep, value = line.strip().partition(" = ")
            if sep and key in {"LINK_FLAGS", "LINK_PATH", "LINK_LIBRARIES"}:
                while value.endswith("$") and not value.endswith("$$"):
                    value = value[:-1] + next(stream).lstrip().rstrip("\n")
                value = re.sub(r"\$([$ :])", r"\1", value)
                values[key] = split_command(value)
    if "LINK_LIBRARIES" not in values:
        return None
    return [
        *driver_link_inputs(values.get("LINK_FLAGS", [])),
        *values.get("LINK_PATH", []),
        *values["LINK_LIBRARIES"],
    ]


def target_link_inputs(build_dir, target):
    link_txt = build_dir / "CMakeFiles" / f"{target}.dir" / "link.txt"
    if link_txt.is_file():
        command = split_command(link_txt.read_text(encoding="utf-8"))
        return list(driver_link_inputs(command[1:]))
    ninja = build_dir / "build.ninja"
    if ninja.is_file():
        return ninja_link_inputs(ninja, target)
    return None


def linker_arguments(raw, build_dir):
    unwrapped = []
    raw = iter(raw)
    for arg in raw:
        if arg == "-Xlinker":
            unwrapped.append(next(raw))
        elif arg.startswith("-Wl,"):
            unwrapped.extend(part for part in arg[4:].split(",") if part)
        else:
            unwrapped.append(arg)

    arguments = iter(unwrapped)
    for arg in arguments:
        if arg in EXECUTABLE_OPTION_ARGS:
            next(arguments)
        elif arg == "-platform_version":
            for _ in range(3):
                next(arguments)
        elif arg in EXECUTABLE_FLAGS or arg.lower().startswith((
            "/out:", "/pdb:", "/implib:", "/entry:", "/subsystem:", "/machine:",
            "/dependentloadflag:",
        )) or arg.startswith((
            "--output=", "--dynamic-linker=", "--out-implib=", "-Map=", "--entry=",
            "--emulation=", "--subsystem=", "--dependency-file=", "-dependency_info=",
        )) or (not arg.startswith("-") and LINK_DEPFILE.search(arg)):
            continue
        elif arg in DIRECTORY_OPTIONS:
            yield arg
            yield str(build_dir / next(arguments))
        elif arg.startswith(("-L", "-F")):
            yield arg[:2] + str(build_dir / arg[2:])
        elif arg.startswith("--library-path="):
            yield "--library-path=" + str(build_dir / arg.split("=", 1)[1])
        elif arg in LINK_OPTION_ARGS:
            yield arg
            yield next(arguments)
        elif Path(arg).name in ENTRY_OBJECTS:
            continue
        else:
            if INPUT_FILE.search(arg) and not arg.startswith("-") and not Path(arg).is_absolute():
                path = build_dir / arg
                # Bare COFF system library names are resolved by lld-link's search path.
                if path.exists() or not arg.lower().endswith(".lib") or "/" in arg:
                    arg = str(path)
            yield arg


def host_libraries(compiler, msvc_runtime):
    # Direct LLD calls need the host C++ runtime normally added by the compiler driver.
    if sys.platform == "darwin":
        return ["-lc++"]
    if sys.platform == "win32":
        crt = {
            "MultiThreaded": "libcpmt.lib",
            "MultiThreadedDebug": "libcpmtd.lib",
            "MultiThreadedDebugDLL": "msvcprtd.lib",
        }.get(msvc_runtime, "msvcprt.lib")
        # Retain the COFF symbol table on self-linked compilers for the Stage-0 audit.
        # Older bootstrap compilers also need the stack reserve for Stage-1.
        return ["/debug:dwarf", "/Brepro", "/STACK:33554432", crt]
    libraries = []
    # Static LLVM can call outlined ARM64 atomic helpers from libgcc.a.
    for library in ("libstdc++.so", "libgcc.a", "libgcc_s.so.1"):
        path = subprocess.check_output([compiler, f"-print-file-name={library}"], text=True).strip()
        if not Path(path).is_file():
            raise ValueError(f"{compiler} could not locate {library}")
        libraries.append(str(Path(path).absolute()))
    return libraries + ["-lpthread", "-lm", "-ldl"]


def quote_argument(arg):
    if any(char in arg for char in "\r\n"):
        raise ValueError("link arguments cannot contain newlines")
    if any(char.isspace() or char in "\"'\\" for char in arg):
        return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return arg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build_dir", type=Path, nargs="?", default=Path("build"))
    parser.add_argument("compiler", nargs="?", default=os.environ.get("CC", "cc"))
    parser.add_argument("--msvc-runtime", default="")
    args = parser.parse_args()
    build_dir = args.build_dir.resolve()
    target = "keelc-seed-boot"
    try:
        raw = target_link_inputs(build_dir, target)
        if raw is None:
            raise ValueError(f"cannot find a native link line for {target} in {build_dir}")
        entries = list(linker_arguments(raw, build_dir))
        if not entries:
            raise ValueError(f"no native link inputs for {target} in {build_dir}")
        # Link order and repeated archives can be significant for static linking.
        entries.extend(lib for lib in host_libraries(args.compiler, args.msvc_runtime) if lib not in entries)
        rsp = build_dir / "keel_backend_libs.rsp"
        rsp.write_text("".join(quote_argument(arg) + "\n" for arg in entries), encoding="utf-8")
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"gen_backend_rsp: {error}\n")
    print(f"Wrote {len(entries)} linker entries for {target} to {rsp}")


if __name__ == "__main__":
    main()
