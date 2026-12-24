"""Exercise SDK packaging across stale builds, postfixes and custom directories."""

import argparse
from pathlib import Path
import shutil
import tempfile

from run_tests import run


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def exercise(args, root, generator):
    repository = Path(__file__).resolve().parents[3]
    source = root / "source"
    shutil.copytree(repository / "sdk/runtime", source / "sdk/runtime")
    headers = [Path("sdk/runtime/include/keel/runtime_sdk.h")]
    for name in ("rt_alloc.h", "rt_mem.h", "rt_types.h", "rt_collections.h"):
        relative = Path("runtime/abi/include/kova/runtime") / name
        destination = source / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repository / relative, destination)
        headers.append(relative)
    # The installed C probe covers the real runtime objects and ABI descriptor.
    # Use stub sources here to test packaging independently of the ABI.
    (source / "empty.c").write_text("typedef int packaging_fixture;\n")
    (source / "sdk/runtime/abi.c").write_text(
        '#include "keel/runtime_sdk.h"\ntypedef int packaging_sdk_fixture;\n'
    )
    (source / "CMakeLists.txt").write_text("""
cmake_minimum_required(VERSION 3.23)
project(pairing_regression LANGUAGES C)
enable_testing()
add_library(kova_rt_core_objects OBJECT empty.c)
add_library(kova_rt_sys_objects OBJECT empty.c)
add_subdirectory(sdk/runtime)
file(GENERATE OUTPUT "${CMAKE_BINARY_DIR}/archive-$<CONFIG>.txt"
    CONTENT "$<TARGET_FILE:keel_runtime_sdk>")
""")
    build = root / "build"
    configure = [args.cmake, "-S", str(source), "-B", str(build), "-G", generator,
                 f"-DCMAKE_C_COMPILER={args.cc}", "-DCMAKE_BUILD_TYPE=Release",
                 "-DCMAKE_RELEASE_POSTFIX=_sdk", "-DCMAKE_DEBUG_POSTFIX=_debug",
                 "-DCMAKE_INSTALL_LIBDIR=sdk-artifacts",
                 "-DCMAKE_INSTALL_INCLUDEDIR=sdk-headers"]
    if args.arch:
        configure.append(f"-DCMAKE_OSX_ARCHITECTURES={args.arch}")
    if args.sysroot:
        configure.append(f"-DCMAKE_OSX_SYSROOT={args.sysroot}")
    run(configure)

    def rebuild(config):
        run([args.cmake, "--build", str(build), "--config", config,
             "--target", "keel_runtime_sdk"])

    def install_into(prefix, config):
        run([args.cmake, "--install", str(build), "--config", config,
             "--component", "RuntimeSDK", "--prefix", str(prefix)])

    def install(name, config="Release"):
        staging = root / f"{name}-staging"
        prefix = root / f"{name} relocated SDK"
        install_into(staging, config)
        shutil.move(staging, prefix)
        return prefix

    consumer = root / "consumer"
    consumer.mkdir()
    (consumer / "CMakeLists.txt").write_text("""
cmake_minimum_required(VERSION 3.23)
project(pairing_consumer LANGUAGES C)
find_package(KeelRuntime 1 REQUIRED CONFIG NO_DEFAULT_PATH)
file(GENERATE OUTPUT "${CMAKE_BINARY_DIR}/archive.txt"
    CONTENT "$<TARGET_FILE:KeelRuntime::Runtime>")
""")

    def consume(prefix, *, reject=False, config="Release"):
        consumer_build = prefix / f"consumer-build-{config}"
        run([args.cmake, "-S", str(consumer), "-B", str(consumer_build),
             f"-DKeelRuntime_DIR={prefix}/sdk-artifacts/cmake/KeelRuntime",
             f"-DCMAKE_C_COMPILER={args.cc}", f"-DCMAKE_BUILD_TYPE={config}"],
            expect_pairing_failure=reject)
        if not reject:
            return Path((consumer_build / "archive.txt").read_text())

    rebuild("Release")
    originals = {relative: (source / relative).read_bytes() for relative in headers}
    # Edit both the SDK and core public headers without rebuilding the archive.
    for relative in (headers[0], headers[3]):
        with (source / relative).open("ab") as header:
            header.write(b"\n/* source edit after archive build */\n")
    prefix = install("stale-source")
    for relative, original in originals.items():
        if relative == headers[0]:
            installed = prefix / "sdk-headers/keel" / relative.name
        else:
            installed = prefix / "sdk-headers/kova/runtime" / relative.name
        check(installed.read_bytes() == original, f"Installed unbuilt source header: {relative}")
    archive = consume(prefix)
    check("_sdk" in archive.name, f"Wrong Release archive: {archive}")
    manifest = prefix / "sdk-artifacts/cmake/KeelRuntime/KeelRuntimePairing-release.cmake"
    check(archive.name in manifest.read_text(), "Manifest missed the target's actual filename")

    # An old unsuffixed archive must not hide corruption in the exported one.
    shutil.copyfile(archive, archive.with_name(archive.name.replace("_sdk", "")))
    with archive.open("ab") as output:
        output.write(b"corrupted installed archive")
    consume(prefix, reject=True)

    # Installing must preserve the expected digests even if build outputs were
    # replaced after linking; hashing the installed copies would bless them.
    build_archive = Path((build / "archive-Release.txt").read_text())
    release_header = build / "sdk/runtime/Release/include/keel/runtime_sdk.h"
    for artifact in (build_archive, release_header):
        original = artifact.read_bytes()
        try:
            artifact.write_bytes(original + b"\n/* changed build artifact */\n")
            consume(install(f"modified-{artifact.suffix[1:]}"), reject=True)
        finally:
            artifact.write_bytes(original)

    if generator == "Ninja Multi-Config":
        rebuild("Debug")
        debug_prefix = install("debug", "Debug")
        check("_debug" in consume(debug_prefix).name, "Wrong Debug archive")
        check((debug_prefix / "sdk-headers/keel/runtime_sdk.h").read_bytes()
              == (source / headers[0]).read_bytes(), "Debug did not snapshot its headers")
        release_prefix = install("release-again")
        consume(release_prefix)
        check((release_prefix / "sdk-headers/keel/runtime_sdk.h").read_bytes()
              == originals[headers[0]], "Debug overwrote the Release snapshot")

        # CMake retains the Release export when Debug is installed into the
        # same prefix. Both archives must match the now-shared header snapshot.
        shared_prefix = install("shared")
        # Ensure replacement even if the snapshots have coinciding mtimes.
        shutil.rmtree(shared_prefix / "sdk-headers")
        install_into(shared_prefix, "Debug")
        check((shared_prefix / "sdk-headers/keel/runtime_sdk.h").read_bytes()
              == (source / headers[0]).read_bytes(), "Shared prefix missed Debug headers")
        consume(shared_prefix, reject=True)
        consume(shared_prefix, reject=True, config="Debug")

        # Matching snapshots allow both exports, but corruption of the retained
        # Release archive must be rejected even by a Debug consumer.
        changed = {relative: (source / relative).read_bytes() for relative in headers}
        try:
            for relative, original in originals.items():
                (source / relative).write_bytes(original)
            rebuild("Debug")
            install_into(shared_prefix, "Debug")
            release_archive = consume(shared_prefix)
            check("_sdk" in release_archive.name, "Shared prefix lost Release export")
            check("_debug" in consume(shared_prefix, config="Debug").name,
                  "Shared prefix lost Debug export")
            original_archive = release_archive.read_bytes()
            try:
                release_archive.write_bytes(original_archive + b"corrupted retained Release archive")
                consume(shared_prefix, reject=True)
                consume(shared_prefix, reject=True, config="Debug")
            finally:
                release_archive.write_bytes(original_archive)
            release_manifest = (shared_prefix / "sdk-artifacts/cmake/KeelRuntime"
                                / "KeelRuntimePairing-release.cmake")
            manifest_content = release_manifest.read_bytes()
            try:
                release_manifest.unlink()
                consume(shared_prefix, reject=True)
                consume(shared_prefix, reject=True, config="Debug")
            finally:
                release_manifest.write_bytes(manifest_content)
        finally:
            for relative, content in changed.items():
                (source / relative).write_bytes(content)

    rebuild("Release")
    rebuilt = install("rebuilt")
    consume(rebuilt)
    check((rebuilt / "sdk-headers/keel/runtime_sdk.h").read_bytes()
          == (source / headers[0]).read_bytes(), "Rebuild did not refresh staged headers")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cmake", default="cmake")
    parser.add_argument("--cc", required=True)
    parser.add_argument("--arch", default="")
    parser.add_argument("--sysroot", default="")
    args = parser.parse_args()
    for generator in ("Ninja", "Ninja Multi-Config"):
        with tempfile.TemporaryDirectory(prefix="keel-pairing-021-") as temporary:
            exercise(args, Path(temporary), generator)
    print("build-time pairing, configuration postfixes and custom install directories OK")


if __name__ == "__main__":
    main()
