"""Compile std entry modules and run SDK business probes with one selected compiler."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(root, compiler):
    sdk = [(p.relative_to(root).as_posix(), digest(p))
           for tree in ("std", "runtime") for p in sorted((root / tree).rglob("*.kova"))]
    return dict(compiler_sha256=digest(compiler),
                sdk_sha256=hashlib.sha256(json.dumps(sdk).encode()).hexdigest(),
                inputs={p.name: digest(p) for p in HERE.iterdir() if p.is_file()},
                runtime={p.name: digest(p) for p in sorted(compiler.parent.glob("libk*.a"))})


class Gate:
    def __init__(self, compiler, dest, root=ROOT):
        self.compiler = compiler.resolve(strict=True)
        self.dest = dest
        self.root = root
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
        self.env.update(KEEL_SOURCE_ROOT=str(root), KEEL_INSTALLED_ROOT=str(root),
                        KEEL_STD_DIR=str(root / "std"), KOVA_STD_DIR=str(root / "std"),
                        KEEL_NO_CACHE="1", KEEL_NOOP_FASTPATH="0", KEEL_CGU_JOBS="1",
                        KEEL_GLOBAL_CACHE_DIR=str(dest / "cache"))
        # A frozen source archive may live inside a newer Git checkout.
        marker = root / "revision"
        revision = (marker.read_text().strip() if marker.is_file() else
                    subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip())
        self.provenance = fingerprint(root, self.compiler)
        self.report = dict(complete=False, host=platform.platform(), compiler=str(self.compiler),
                           source_root=str(root), revision=revision, **self.provenance, commands={})
        self.save()

    def save(self):
        (self.dest / "report.json").write_text(json.dumps(self.report, indent=2) + "\n")

    def run(self, key, *args, expected=0):
        command = list(map(str, args))
        record = dict(command=command, expected=expected)
        self.report["commands"][key] = record
        self.save()
        out = self.dest / (key + ".stdout")
        with out.open("wb") as stdout, (self.dest / (key + ".stderr")).open("wb") as stderr:
            result = subprocess.run(command, cwd=self.root, env=self.env, stdout=stdout,
                                    stderr=stderr, timeout=240)
        record["actual"] = result.returncode
        self.save()
        if result.returncode != expected:
            raise RuntimeError(f"{key} exited {result.returncode}, expected {expected}. See {self.dest}")
        return out

    def standard(self):
        # Discover only top-level public entry modules, not every leaf or API.
        modules = sorted(p.stem for p in (self.root / "std").glob("*/*.kova")
                         if p.parent.name == p.stem and p.stem != "internal")
        if not {"bytes", "collections", "mem", "task", "time"} <= set(modules):
            raise ValueError("missing required standard library entry modules")
        self.report["std_imports"] = modules
        for name in modules:
            src = self.dest / f"import_{name}.kova"
            src.write_text(f"package smoke\nimport std.{name}\nfn main() {{}}\n")
            log = self.run("check-" + name, self.compiler, "check", src, "--format=json")
            doc = json.loads(log.read_bytes())
            if (doc["checked"], doc["passed"], doc["failed"]) != (1, 1, 0):
                raise ValueError(f"unexpected check result in {log}")
        print(f"PASS {len(modules)} std entry imports", flush=True)

    def native(self):
        binaries = {}
        for opt in [0, 2]:
            tag = f"owner-O{opt}"
            exe = self.dest / (tag + (".exe" if os.name == "nt" else ""))
            self.run(tag, self.compiler, "build", HERE / "owner.kova", "--verify-llvm",
                     f"--opt={opt}", "-o", exe)
            binaries[tag] = digest(exe)
            self.run(tag + "-run", exe, expected=42)
        self.report["native"] = binaries
        print("PASS native owner O0/O2", flush=True)

    def targets(self, llvm_dir):
        """Foreign object verification does not establish foreign runtime support."""
        if llvm_dir is None:
            cache = self.compiler.with_name("CMakeCache.txt")
            if cache.exists():
                for line in cache.read_text().splitlines():
                    if line.startswith("LLVM_DIR:"):
                        llvm_dir = Path(line.split("=", 1)[1]).parents[2] / "bin"
        tools = str(llvm_dir) if llvm_dir is not None else None
        llc = shutil.which("llc", path=tools)
        reader = shutil.which("llvm-readobj", path=tools)
        if not llc or not reader:
            raise RuntimeError("llc and llvm-readobj required, supply --llvm-bin")
        self.run("llvm-version", llc, "--version")
        self.run("abi", sys.executable, self.root / "tests/test_target_abi_contract.py", self.compiler)
        targets = self.report["desktop_objects"] = {}
        for triple, fmt in (
            ("aarch64-apple-darwin", "Mach-O"),
            ("x86_64-pc-windows-msvc", "COFF"),
            ("x86_64-unknown-linux-gnu", "elf64"),
            ("x86_64-unknown-linux-musl", "elf64"),
            ("aarch64-unknown-linux-gnu", "elf64"),
            ("aarch64-unknown-linux-musl", "elf64"),
        ):
            ir = self.run(triple, self.compiler, "check", HERE / "owner.kova", "--emit-llvm",
                          "--opt=0", "--verify-llvm", f"--target={triple}")
            text = ir.read_text().replace("arm64-apple-darwin", "aarch64-apple-darwin")
            if f'target triple = "{triple}"' not in text or not re.search(
                    r"^define (?:dllexport )?i64 @owner_run\(", text, re.MULTILINE):
                raise ValueError(f"{triple} did not lower the owner probe")
            # The Kova CLI accepts --emit-obj for only a subset of host builds.
            # Use the same external LLVM route everywhere and record its origin.
            obj = self.dest / (triple + ".o")
            self.run("llc-" + triple, llc, "-filetype=obj", "-O0", ir, "-o", obj)
            header = self.run("header-" + triple, reader, "--file-headers", obj).read_text()
            if f"Format: {fmt}" not in header or f"Arch: {triple.split('-')[0]}\n" not in header:
                raise ValueError(f"wrong object type for {triple}")
            targets[triple] = dict(object_sha256=digest(obj), producer="llc",
                                   linked=False, executed=False)
            self.save()
        print("PASS 8 ABI contracts and 6 desktop LLVM objects (not executed)", flush=True)

    def wasm(self):
        self.run("node-version", "node", "--version")
        modules = self.report["wasm_core_modules"] = {}
        for target in ("wasm32-unknown-unknown", "wasm64-unknown-unknown", "wasm32-wasip2"):
            for opt in (0, 2):
                case = f"{target}-O{opt}"
                module = self.dest / (case + ".wasm")
                self.run(case, self.compiler, "build", HERE / "owner.kova", "--verify-llvm",
                         f"--target={target}", f"--opt={opt}", "--wasm-chunks=single", "-o", module)
                out = self.run(case + "-node", "node", HERE / "run_owner.mjs", target, module)
                modules[case] = dict(module_sha256=digest(module), **json.loads(out.read_bytes()))
                self.save()
            print(f"PASS {target} owner under Node O0/O2", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--out", type=Path, default=ROOT / "build/m11/sdk")
    parser.add_argument("--llvm-bin", type=Path, help="directory containing llc and llvm-readobj")
    parser.add_argument("--source-root", type=Path, default=ROOT, help="checkout or frozen SDK source snapshot")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    dest = Path(tempfile.mkdtemp(prefix="gate-", dir=args.out.resolve()))
    print(f"M11 SDK evidence in {dest}", flush=True)
    gate = Gate(args.compiler, dest, args.source_root.resolve(strict=True))
    gate.run("version", gate.compiler, "--version")
    gate.standard()
    gate.native()
    gate.targets(args.llvm_bin)
    gate.wasm()
    if fingerprint(gate.root, gate.compiler) != gate.provenance:
        raise RuntimeError("compiler, runtime, SDK or test input changed during verification")
    gate.report["complete"] = True
    gate.save()


if __name__ == "__main__":
    main()
