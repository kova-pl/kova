#!/usr/bin/env python3
"""Extract the native inputs for Kova's embedded linker from a CMake target."""

import argparse
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


ENTRY_OBJECTS = {
    "boot_from_bc.c.o", "boot_from_bc.c.obj",
    "seed_wait_stubs.c.o", "seed_wait_stubs.c.obj",
    "seed_carrier_wait_stubs.c.o", "seed_carrier_wait_stubs.c.obj",
    "seed_udp_stubs.c.o", "seed_udp_stubs.c.obj",
    "seed_causal_stubs.c.o", "seed_causal_stubs.c.obj",
    "seed_obs_stubs.c.o", "seed_obs_stubs.c.obj",
    "seed_cold_stubs.c.o", "seed_cold_stubs.c.obj",
    "seed_cancel_stubs.c.o", "seed_cancel_stubs.c.obj",
    "seed_mem_stubs.c.o", "seed_mem_stubs.c.obj",
    "seed_types_stubs.c.o", "seed_types_stubs.c.obj",
    "seed_flight_compat.c.o", "seed_flight_compat.c.obj",
    "seed_sched_stubs.c.o", "seed_sched_stubs.c.obj",
    "seed_fs_cache_stubs.c.o", "seed_fs_cache_stubs.c.obj",
    "seed_debug_os_stubs.c.o", "seed_debug_os_stubs.c.obj",
    "seed_core_compat.c.o", "seed_core_compat.c.obj",
    "seed_sim_stubs.c.o", "seed_sim_stubs.c.obj",
    "seed_io_stubs.c.o", "seed_io_stubs.c.obj",
    "main.cpp.o", "main.cpp.obj",
}
INPUT_FILE = re.compile(r"\.(?:a|lib|o|obj|dylib|tbd|dll|so(?:\.\d+)*)$", re.IGNORECASE)
SHARED_LIB_FILE = re.compile(r"\.(?:dylib|dll|so(?:\.\d+)*)$", re.IGNORECASE)
LINK_DEPFILE = re.compile(r"\.d$", re.IGNORECASE)
LINK_OPTION_ARGS = {"-L", "-l", "-F", "-framework", "-weak_framework", "-rpath", "-Xlinker"}
EXECUTABLE_OPTION_ARGS = {
    "-o", "--output", "-arch", "-isysroot", "-syslibroot", "-dynamic-linker",
    "--dynamic-linker", "-install_name", "--out-implib", "-Map", "-e", "--entry",
    "-m", "--emulation", "--subsystem", "--dependency-file", "-dependency_info", "-z", "-stack_size",
}
EXECUTABLE_FLAGS = {
    "-pie", "-no-pie", "--no-pie", "-shared", "-dynamiclib", "-static", "-Bstatic",
    "--no-dynamic-linker", "-nostdlib++", "-rdynamic", "-headerpad_max_install_names",
    "-search_paths_first", "-s", "--strip-all", "--strip-debug", "--export-dynamic",
    "-dead_strip", "--gc-sections", "-execute",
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
            "/dependentloadflag:", "/opt:",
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


def find_static_archive(name, search_dirs, compiler=None):
    for directory in search_dirs:
        if not directory:
            continue
        candidate = Path(directory) / name
        if candidate.is_file():
            return str(candidate.resolve())
        for sub in Path(directory).glob(f"*/{name}"):
            if sub.is_file():
                return str(sub.resolve())
    if compiler:
        try:
            probed = subprocess.check_output(
                [compiler, f"-print-file-name={name}"], text=True, stderr=subprocess.DEVNULL
            ).strip()
            if probed and Path(probed).is_file():
                return str(Path(probed).resolve())
        except (OSError, subprocess.CalledProcessError):
            pass
    return None


def enforce_static_entries(entries, search_dirs):
    filtered = []
    skip_next = False
    for index, entry in enumerate(entries):
        if skip_next:
            skip_next = False
            continue
        if entry == "-rpath":
            skip_next = True
            continue
        if entry.startswith(("-Wl,-rpath,", "--rpath=")):
            continue
        if SHARED_LIB_FILE.search(entry) and not entry.startswith("-"):
            stem = Path(entry).name
            stem = re.sub(r"\.(?:dylib|dll|so(?:\.\d+)*)$", "", stem, flags=re.IGNORECASE)
            replacement = find_static_archive(f"{stem}.a", search_dirs)
            if replacement is None:
                raise ValueError(
                    f"static toolchain mode forbids shared dependency {entry!r} and no {stem}.a was found"
                )
            filtered.append(replacement)
            continue
        if sys.platform != "darwin" and entry in {"-lz", "-lzstd", "-lc++", "-lc++abi", "-lstdc++", "-lgcc_s"}:
            archive_name = f"lib{entry[2:]}.a"
            replacement = find_static_archive(archive_name, search_dirs)
            if replacement is None:
                raise ValueError(f"static toolchain mode requires {archive_name} instead of {entry}")
            filtered.append(replacement)
            continue
        if sys.platform == "darwin" and entry in {"-lz", "-lzstd", "-lc++", "-lc++abi"}:
            archive_name = f"lib{entry[2:]}.a"
            replacement = find_static_archive(archive_name, search_dirs)
            if replacement is None:
                raise ValueError(f"macOS static toolchain mode requires {archive_name} instead of {entry}")
            filtered.append(replacement)
            continue
        filtered.append(entry)
    return filtered


def validate_static_response(response):
    responses = set()

    def arguments(path, active):
        path = path.resolve()
        if path in active:
            raise ValueError(f"recursive backend response file: {path}")
        responses.add(path)
        for entry in split_command(path.read_text(encoding="utf-8")):
            if entry.startswith("@") and not entry.startswith(("@loader_path/", "@rpath/", "@executable_path/")):
                yield from arguments(Path(entry[1:]), active | {path})
            else:
                yield entry

    shared_input = re.compile(r"\.(?:dylib|tbd|dll|so(?:\.[\w-]+)*)$", re.IGNORECASE)

    def reject(entry):
        raise ValueError(f"static toolchain mode forbids shared backend input {entry!r} in {response}")

    entries = iter(arguments(response, set()))
    for entry in entries:
        if entry == "-l":
            entry += next(entries, "")
        if shared_input.search(entry) or entry in {"-Bdynamic", "-dy", "-call_shared"}:
            reject(entry)
        # Backend libraries must name archives explicitly: -l lookup can select a shared library.
        if re.match(r"-l(?:LLVM|LLD|(?:kova|keel)_llvm_bridge$)", entry, re.IGNORECASE):
            reject(entry)
        if entry.startswith("-"):
            continue
        # COFF archive options can carry a file argument after the colon.
        candidate = Path(re.sub(r"^/(?:wholearchive|defaultlib):", "", entry, flags=re.IGNORECASE))
        if candidate.is_file() and shared_input.search(candidate.resolve().name):
            reject(entry)
        if sys.platform == "win32" and candidate.suffix.lower() == ".lib" and candidate.with_suffix(".dll").is_file():
            reject(entry)
    return sorted(responses)


def shared_bridge_inputs(entries, bridge_dir=None):
    bridge_name = {
        "darwin": "libkova_llvm_bridge.dylib",
        "win32": "kova_llvm_bridge.lib",
    }.get(sys.platform, "libkova_llvm_bridge.so")
    if not any(Path(entry).name == bridge_name for entry in entries):
        raise ValueError(f"shared bridge link is missing {bridge_name}")
    result = []
    arguments = iter(entries)
    for entry in arguments:
        if not entry.startswith("-") and re.match(
            r"(?:lib)?(?:LLVM|lld).*\.(?:a|lib|dylib|dll|so(?:\.\d+)*)$",
            Path(entry).name, re.IGNORECASE,
        ):
            raise ValueError(f"shared bridge consumer links LLVM or LLD directly: {entry}")
        if entry == "-rpath":
            next(arguments)
        elif sys.platform.startswith("linux") and Path(entry).name == bridge_name:
            result.extend(("--push-state", "--as-needed", entry, "--pop-state"))
        else:
            result.append(entry)
    if bridge_dir:
        result.extend(("-rpath", bridge_dir))
    if sys.platform == "darwin":
        # The bridge's response-file validation accepts @loader_path/ paths.
        result.extend(("-dead_strip_dylibs", "-rpath", "@loader_path/.", "-rpath", "@loader_path/.."))
    elif sys.platform != "win32":
        result.extend(("-rpath", "$ORIGIN", "-rpath", "$ORIGIN/.."))
    return result


def host_libraries(compiler, msvc_runtime, *, static_toolchain=False, shared_bridge=False, search_dirs=()):
    # Direct LLD calls need the host C++ runtime normally added by the compiler driver.
    if sys.platform == "darwin":
        if shared_bridge:
            return []
        if static_toolchain:
            libs = []
            for archive in ("libc++.a", "libc++abi.a"):
                found = find_static_archive(archive, search_dirs, compiler)
                if found is None:
                    raise ValueError(f"macOS static toolchain could not locate {archive}")
                libs.append(found)
            return libs
        return ["-lc++"]
    if sys.platform == "win32":
        if static_toolchain and msvc_runtime not in {"MultiThreaded", "MultiThreadedDebug"}:
            raise ValueError(
                f"Windows static toolchain requires MultiThreaded (/MT), got {msvc_runtime or 'MD'!r}"
            )
        crt = {
            "MultiThreaded": "libcpmt.lib",
            "MultiThreadedDebug": "libcpmtd.lib",
            "MultiThreadedDebugDLL": "msvcprtd.lib",
        }.get(msvc_runtime, "msvcprt.lib")
        # Retain the COFF symbol table on self-linked compilers for the Stage-0 audit.
        # Older bootstrap compilers also need the stack reserve for Stage-1.
        flags = ["/debug:dwarf", "/Brepro", "/STACK:33554432"]
        return flags if shared_bridge else [*flags, crt]
    if static_toolchain:
        libs = []
        libcxx = find_static_archive("libc++.a", search_dirs, compiler)
        if libcxx:
            libs.append(libcxx)
            for companion in ("libc++abi.a", "libunwind.a"):
                found = find_static_archive(companion, search_dirs, compiler)
                if found:
                    libs.append(found)
        else:
            libstdcxx = find_static_archive("libstdc++.a", search_dirs, compiler)
            if not libstdcxx:
                raise ValueError("Linux static toolchain requires libc++.a or libstdc++.a")
            libs.append(libstdcxx)
            libgcc_eh = find_static_archive("libgcc_eh.a", search_dirs, compiler)
            if libgcc_eh:
                libs.append(libgcc_eh)
        builtins = None
        for arch in ("x86_64", "aarch64"):
            builtins = find_static_archive(f"libclang_rt.builtins-{arch}.a", search_dirs, compiler)
            if builtins:
                break
        if not builtins:
            builtins = find_static_archive("libclang_rt.builtins.a", search_dirs, compiler)
        if not builtins:
            builtins = find_static_archive("libgcc.a", search_dirs, compiler)
        if builtins:
            libs.append(builtins)
        return libs + ["-lm", "-lc"]

    libraries = []
    # Static LLVM can call outlined ARM64 atomic helpers from libgcc.a.
    runtime_libraries = ("libgcc.a", "libgcc_s.so.1")
    if not shared_bridge:
        runtime_libraries = ("libstdc++.so", *runtime_libraries)
    for library in runtime_libraries:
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
    linkage = parser.add_mutually_exclusive_group()
    linkage.add_argument("--static-toolchain", action="store_true",
                        help="Emit purely static archive inputs without shared runtime dependencies")
    linkage.add_argument("--shared-bridge", action="store_true",
                        help="Require the shared LLVM bridge and emit relative runtime search paths")
    linkage.add_argument("--validate-static-response", type=Path,
                        help="Check supplied backend inputs without rewriting the response file")
    parser.add_argument("--bridge-dir", help="Preferred runtime search path for the selected shared bridge")
    parser.add_argument("--bootstrap-archive", type=Path,
                        help="Add a bootstrap-only archive to keel_bootstrap_libs.rsp")
    parser.add_argument("--llvm-lib-dir", action="append", default=[],
                        help="Additional library directories for static LLVM/C++/compression archives")
    parser.add_argument("--musl-sysroot", default="",
                        help="Optional musl sysroot prefix on Linux")
    args = parser.parse_args()
    if args.validate_static_response:
        try:
            for response in validate_static_response(args.validate_static_response):
                print(response)
        except (OSError, ValueError) as error:
            parser.exit(1, f"gen_backend_rsp: {error}\n")
        return
    build_dir = args.build_dir.resolve()
    target = "kova-seed-boot"
    search_dirs = []
    for raw_dir in args.llvm_lib_dir:
        for part in raw_dir.split(";"):
            if part:
                search_dirs.append(part)
    if args.musl_sysroot:
        search_dirs.append(str(Path(args.musl_sysroot) / "lib"))
    try:
        raw = target_link_inputs(build_dir, target)
        if raw is None:
            raise ValueError(f"cannot find a native link line for {target} in {build_dir}")
        for argument in (*raw, args.msvc_runtime):
            if "$<" in argument:
                raise ValueError(f"unexpanded CMake generator expression in {argument!r}")
        entries = list(linker_arguments(raw, build_dir))
        if args.bootstrap_archive:
            bootstrap_archive = args.bootstrap_archive.resolve()
            entries = [arg for arg in entries
                       if not INPUT_FILE.search(arg) or Path(arg).resolve() != bootstrap_archive]
        if not entries:
            raise ValueError(f"no native link inputs for {target} in {build_dir}")
        if args.static_toolchain and sys.platform != "win32":
            entries = enforce_static_entries(entries, search_dirs)
        elif args.shared_bridge:
            entries = shared_bridge_inputs(entries, args.bridge_dir)
        # Link order and repeated archives can be significant for static linking.
        extra_libs = host_libraries(
            args.compiler, args.msvc_runtime,
            static_toolchain=args.static_toolchain, shared_bridge=args.shared_bridge, search_dirs=search_dirs,
        )
        entries.extend(lib for lib in extra_libs if lib not in entries)
        rsp = build_dir / "keel_backend_libs.rsp"
        contents = "".join(quote_argument(arg) + "\n" for arg in entries)
        rsp.write_text(contents, encoding="utf-8")
        if args.bootstrap_archive:
            bootstrap = build_dir / "keel_bootstrap_libs.rsp"
            bootstrap.write_text(contents + quote_argument(str(args.bootstrap_archive)) + "\n",
                                 encoding="utf-8")
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"gen_backend_rsp: {error}\n")
    print(f"Wrote {len(entries)} linker entries for {target} to {rsp}")


if __name__ == "__main__":
    main()
