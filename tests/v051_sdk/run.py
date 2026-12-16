"""Compile std entry modules and run SDK business probes with one selected compiler."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Gate:
    def __init__(self, compiler, dest):
        self.compiler = compiler.resolve(strict=True)
        self.dest = dest
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
        self.env.update(KEEL_SOURCE_ROOT=str(ROOT), KEEL_INSTALLED_ROOT=str(ROOT),
                        KEEL_STD_DIR=str(ROOT / "std"), KOVA_STD_DIR=str(ROOT / "std"),
                        KEEL_NO_CACHE="1", KEEL_NOOP_FASTPATH="0", KEEL_CGU_JOBS="1",
                        KEEL_GLOBAL_CACHE_DIR=str(dest / "cache"))
        sdk = [(p.relative_to(ROOT).as_posix(), digest(p))
               for p in sorted((ROOT / "std").rglob("*.kova"))]
        self.report = dict(complete=False, host=platform.platform(), compiler=str(self.compiler),
                           compiler_sha256=digest(self.compiler),
                           revision=subprocess.check_output(["git", "rev-parse", "HEAD"],
                                                            cwd=ROOT, text=True).strip(),
                           sdk_sha256=hashlib.sha256(json.dumps(sdk).encode()).hexdigest(),
                           inputs={p.name: digest(p) for p in HERE.glob("*.kova")},
                           runtime={p.name: digest(p) for p in sorted(self.compiler.parent.glob("libk*.a"))},
                           commands={})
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
            result = subprocess.run(command, cwd=ROOT, env=self.env, stdout=stdout,
                                    stderr=stderr, timeout=240)
        record["actual"] = result.returncode
        self.save()
        if result.returncode != expected:
            raise RuntimeError(f"{key} exited {result.returncode}, expected {expected}. See {self.dest}")
        return out

    def standard(self):
        # Discover only top-level public entry modules, not every leaf or API.
        modules = sorted(p.stem for p in (ROOT / "std").glob("*/*.kova")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--out", type=Path, default=ROOT / "build/m11/sdk")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    dest = Path(tempfile.mkdtemp(prefix="gate-", dir=args.out.resolve()))
    print(f"M11 SDK evidence in {dest}", flush=True)
    gate = Gate(args.compiler, dest)
    gate.run("version", gate.compiler, "--version")
    gate.standard()
    gate.native()
    if digest(gate.compiler) != gate.report["compiler_sha256"]:
        raise RuntimeError("compiler changed during verification")
    gate.report["complete"] = True
    gate.save()


if __name__ == "__main__":
    main()
