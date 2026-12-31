"""Build standalone S5 harnesses with a stage1 compiler and native runtime.

Run with --build-dir DIR --kova PATH [--sanitize thread|address]. DIR must
contain libkova_rt_obs_stub.a and the matching runtime archives for mTLS.
Set CLANG to the driver matching the Kova LLVM sanitizer ABI.
"""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--kova", type=Path, required=True)
    parser.add_argument("--sanitize", choices=("thread", "address"))
    args = parser.parse_args()
    output = args.build_dir.resolve()
    kova = args.kova.resolve()
    stub = output / "libkova_rt_obs_stub.a"
    env = dict(os.environ, KOVA=str(kova), PYTHONDONTWRITEBYTECODE="1")

    # A staged compiler can retain the bootstrap installation's runtime
    # paths. Link the same archives as the observation stub when available.
    runtime = output / "libkova_rt.a"
    if runtime.is_file():
        env.update(KOVA_RT_LIB=str(runtime), KEEL_RT_LIB=str(runtime))

    def run(*cmd):
        subprocess.run(cmd, env=env, timeout=300, check=True)

    with tempfile.TemporaryDirectory(prefix="s5-", dir=output) as tmp:
        # Keep stage1 trust roots and the standalone test entrypoints out of
        # the checkout. Each fixture shares the daemon's private package API.
        root = Path(tmp)
        env.update(KOVA_SOURCE_ROOT=tmp, KEEL_SOURCE_ROOT=tmp)
        for tree in ("std", "runtime", "compiler/storage"):
            shutil.copytree(ROOT / tree, root / tree)
        for source in ("CMakeLists.txt", "compiler/kova_s1.kova"):
            shutil.copyfile(ROOT / source, root / source)
        modules = [*sorted((ROOT / "compiler").glob("obs*.kova")),
                   *(ROOT / "compiler" / f"{m}.kova" for m in
                     ("runtime_abi", "kova_obs_core", "kova_obs_cards", "kova_obs_bundle"))]

        for module in modules:
            shutil.copyfile(module, root / "compiler" / module.name)

        def build(name, fixture=None):
            package = root / "compiler" / name
            package.mkdir()
            for module in modules:
                shutil.copyfile(module, package / module.name)
            entry = package / "obsd_main.kova"
            if fixture:
                entry.write_text(entry.read_text().replace("fn main()", "fn obsd_binary_entry()"))
                entry = package / fixture.name
                shutil.copyfile(fixture, entry)
            if name == "s5_native":
                # Share the conformance target, its request encoder and
                # close counters with the stalled audit writer test.
                server = ROOT / "tests/stage1_conformance/obs_server_test.kova"
                (package / server.name).write_text(
                    server.read_text().replace("fn main()", "fn server_fixture_entry()"))
            binary = output / name
            if args.sanitize:
                obj = root / f"{name}.o"
                run(kova, "build", entry, "--opt=0", "--emit-obj", f"--sanitize={args.sanitize}", "-o", obj)
                link = subprocess.check_output([kova, "print-link-args", "--emit-obj-runtime", "--json"],
                                               env=env, timeout=300)
                run(os.environ.get("CLANG", "clang"), f"-fsanitize={args.sanitize}", obj, stub, *json.loads(link)["args"], "-o", binary)
            else:
                run(kova, "build", entry, "--opt=0", "--verify-llvm", f"--link-lib={stub}", "-o", binary)
            return binary

        if args.sanitize == "thread":
            # Measure daemon shutdown without TSan's artificial post-exit wait.
            env["TSAN_OPTIONS"] = f"halt_on_error=1:atexit_sleep_ms=0:log_path={root}/report"
        elif args.sanitize == "address":
            env["ASAN_OPTIONS"] = "halt_on_error=1"
        if args.sanitize != "thread":
            run(build("s5_native", HERE / "s5_native.kova"))
        if not args.sanitize:
            for name in ("obs_server_test", "obs_obsd_main_test", "obs_obsd_e2e_test"):
                run(build(name, ROOT / "tests/stage1_conformance" / f"{name}.kova"))
            return
        env["KEEL_OBSD"] = str(build(f"obsd-{args.sanitize}"))
        cases = []
        if args.sanitize == "address":
            env["ASAN_OPTIONS"] += f":log_path={root}/report"
            cases = ["-k", "shutdown"]
        try:
            run(sys.executable, HERE / "test_concurrency.py", *cases)
        finally:
            reports = list(root.glob("report.*"))
            for report in reports:
                print(report.read_text(), file=sys.stderr)
            if reports:
                raise RuntimeError("sanitizer findings")


if __name__ == "__main__":
    main()
