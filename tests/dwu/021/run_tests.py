"""Install and relocate the SDK, then test it as an independent C consumer."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def run(command, *, expect_pairing_failure=False):
    # An outer package builder's DESTDIR must not redirect the private install.
    environment = {key: value for key, value in os.environ.items() if key != "DESTDIR"}
    result = subprocess.run(command, text=True, capture_output=True, check=False,
                            env=environment)
    output = result.stdout + result.stderr
    if expect_pairing_failure:
        if result.returncode == 0 or "archive/header pairing" not in output:
            raise RuntimeError(f"Expected pairing rejection: {command}\n{output}")
    elif result.returncode:
        raise RuntimeError(f"Command failed: {command}\n{output}")
    else:
        print(output, end="")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--config", default="Release")
    parser.add_argument("--cmake", default="cmake")
    parser.add_argument("--cc", required=True)
    parser.add_argument("--arch", default="")
    parser.add_argument("--sysroot", default="")
    parser.add_argument("--include-dir", default="include")
    parser.add_argument("--package-dir", default="lib/cmake/KeelRuntime")
    parser.add_argument("--archive-path")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="keel-sdk-021-") as temporary:
        root = Path(temporary)
        staging = root / "staging"
        prefix = root / "relocated SDK"
        run([args.cmake, "--install", str(args.build_dir), "--config", args.config,
             "--prefix", str(staging), "--component", "RuntimeSDK"])
        shutil.move(staging, prefix)
        # Copy only the consumer to ensure relative source includes cannot help.
        consumer = root / "consumer"
        consumer.mkdir()
        for name in ("CMakeLists.txt", "probe.c"):
            shutil.copyfile(Path(__file__).with_name(name), consumer / name)
        configure = [args.cmake, "-S", str(consumer),
                     f"-DKeelRuntime_DIR={prefix / args.package_dir}",
                     f"-DCMAKE_C_COMPILER={args.cc}", "-DCMAKE_BUILD_TYPE=Release"]
        if args.arch:
            configure.append(f"-DCMAKE_OSX_ARCHITECTURES={args.arch}")
        if args.sysroot:
            configure.append(f"-DCMAKE_OSX_SYSROOT={args.sysroot}")
        build = root / "consumer-build"
        run([*configure, "-B", str(build)])
        run([args.cmake, "--build", str(build), "--config", args.config])
        ctest = str(Path(args.cmake).with_name("ctest")) if Path(args.cmake).is_absolute() else "ctest"
        run([ctest, "--test-dir", str(build), "-C", args.config,
             "--output-on-failure", "--no-tests=error"])

        header = prefix / args.include_dir / "keel/runtime_sdk.h"
        if args.archive_path:
            archive = prefix / args.archive_path
        else:
            archive, = (path for path in prefix.rglob("*keel_runtime*")
                        if path.suffix in (".a", ".lib"))
        for index, artifact in enumerate((header, archive)):
            original = artifact.read_bytes()
            try:
                artifact.write_bytes(original + b"\n/* mismatched SDK artifact */\n")
                run([*configure, "-B", str(root / f"mismatch-{index}")],
                    expect_pairing_failure=True)
            finally:
                artifact.write_bytes(original)
        public_header = prefix / args.include_dir / "keel/runtime/rt_types.h"
        public_header.unlink()
        run([*configure, "-B", str(root / "missing-header")],
            expect_pairing_failure=True)
        print("archive/header pairing: modified header, modified archive, missing header rejected")


if __name__ == "__main__":
    main()
