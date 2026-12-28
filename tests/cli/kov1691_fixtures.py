"""Independent Git and proof inputs shared by receipt consumer tests."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]

PURE = "@pure @no_suspend\n"
CHAIN = (
    PURE + "fn leaf(x: i64) -> bool { return x >= 0 }\n"
    + PURE + "fn middle(x: i64) -> bool { return leaf(x) }\n"
    + PURE + "fn valid(x: i64) -> bool { return middle(x) }\n"
)
CHECKED = """@requires(valid(x))
@ensures(result == x)
pub fn checked(x: i64) -> i64 { return x }
"""
API = "package api\n" + CHAIN + CHECKED
CONFIG = {"domain": [0, 100], "fault_bound": 3, "invariants": ["valid"]}


def find_z3_bin():
    def usable(candidate):
        path = Path(candidate)
        if not path.is_file():
            return None
        try:
            probe = subprocess.run([str(path), "--version"], text=True,
                                   capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        output = probe.stdout + probe.stderr
        if probe.returncode == 0 and "z3" in output.lower():
            return str(path)
        return None

    for name in ("KOVA_Z3_BIN", "Z3_BIN"):
        value = os.environ.get(name, "").strip()
        if not value:
            continue
        found = usable(value)
        if found:
            return found
        resolved = shutil.which(value)
        if resolved and usable(resolved):
            return resolved
    for name in ("KOVA_TEST_LLVM_BIN", "KOVA_BUILD_DIR", "KOVA_SDK_DIR", "LLVM_ROOT",
                 "KOVA_HOST_TOOLS_DIR", "KEEL_LLVM_SDK_BIN"):
        value = os.environ.get(name, "").strip()
        if not value:
            continue
        base = Path(value)
        for candidate in (base / "z3.exe", base / "z3", base / "bin" / "z3.exe", base / "bin" / "z3"):
            found = usable(candidate)
            if found:
                return found
    for candidate in (
        ROOT / "build" / "windows-x64-release" / "z3.exe",
        ROOT / "build" / "windows-x64-release" / "bin" / "z3.exe",
        ROOT / "build" / "z3.exe",
    ):
        found = usable(candidate)
        if found:
            return found
    for name in ("z3", "z3.exe"):
        resolved = shutil.which(name)
        if resolved and usable(resolved):
            return resolved
    return None


class Project:
    def __init__(self, root, source=API, target="api.kova", **files):
        self.root = Path(root)
        self.compiler = os.environ["KOVA_BIN"]
        self.solver = find_z3_bin()
        if self.solver is None:
            if sys.platform == "win32":
                raise unittest.SkipTest("z3 not installed in environment")
            raise AssertionError("KOV-1691 requires real Z3")
        self.env = dict(os.environ, CI="true")
        self.env.pop("KOVA_CI_GOVERNANCE_ACKS", None)
        self.target = target
        self.write(target, source)
        self.write(Path(target).with_suffix(".verify.json"), json.dumps(CONFIG))
        self.write("contract.lock", "tool = 1\n")
        for name, content in files.items():
            self.write(name, content)
        self.run("git", "init", "-q")
        self.run("git", "add", ".")
        self.run("git", "-c", "commit.gpgsign=false", "-c", "user.name=Fixture",
                 "-c", "user.email=test@example.invalid", "commit", "-qm", "baseline")
        self.base = self.run("git", "rev-parse", "HEAD").strip()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run(self, *cmd, code=0):
        p = subprocess.run(cmd, cwd=self.root, env=self.env, text=True,
                           capture_output=True, timeout=90)
        expected = code if isinstance(code, tuple) else (code,)
        assert p.returncode in expected, (cmd, p.returncode, p.stdout, p.stderr)
        return p.stdout

    def run_bytes(self, *cmd, code=0):
        p = subprocess.run(cmd, cwd=self.root, env=self.env, capture_output=True,
                           timeout=90)
        expected = code if isinstance(code, tuple) else (code,)
        assert p.returncode in expected, (cmd, p.returncode, p.stdout, p.stderr)
        return p.stdout

    def verify(self, *args, code=0):
        return json.loads(self.run(self.compiler, "verify", "--json", "--solver",
                                   self.solver, "--fn", "checked", *args, self.target, code=code))

    def baseline(self):
        report = self.verify("--emit-receipt", "proof.json")
        assert report["verdict"] == "PROVED", report
        self.replay(True)
        return report

    def replay(self, fresh=False, *args, path="proof.json"):
        r = self.verify("--check-receipt", path, *args, code=0 if fresh else 11)
        assert r["receipt_fresh"] is fresh, r
        assert r["verdict"] == ("PROVED" if fresh else "STALE"), r
        return r

    def governance(self, error=None):
        r = json.loads(self.run(self.compiler, "check", "--ci-governance", "--json",
                                "--base-ref", self.base, code=1 if error else 0))
        assert r["ok"] == (error is None), r
        if error:
            assert any(f["code"] == error for f in r["findings"]), r
        return r["findings"]

    def approval(self, scope):
        diff = self.run_bytes("git", "-c", "core.quotePath=true", "diff", "--no-ext-diff",
                              "--binary", self.base, "--")
        return json.dumps([dict(ack_id="review", baseline_sha=self.base, scope=scope,
                                author="Reviewer", reason="Checked predicate change",
                                expires_epoch=int(time.time()) + 3600,
                                diff_sha256=hashlib.sha256(diff).hexdigest())])

    def build_and_prove(self, cache, profile="default"):
        path = str(self.root / cache)
        self.env.update(KOVA_CACHE_DIR=path, KOVA_GLOBAL_CACHE_DIR=path)
        output = self.root / (cache + "-bin")
        build = subprocess.run([self.compiler, "build", ".", "-o", output, "--timings"],
                               cwd=self.root, env=self.env, text=True, capture_output=True,
                               timeout=180)
        log = build.stdout + build.stderr
        assert build.returncode == 0, log
        stats = dict(re.findall(r"(?m)^(recompiled_cgus|lld_link)\s+(\d+)$", log))
        assert set(stats) == {"recompiled_cgus", "lld_link"}, log
        print(cache, stats)
        run = subprocess.run([output], cwd=self.root, capture_output=True, timeout=10)
        proof = self.verify("--emit-receipt", cache + ".json", "--assertion-profile", profile)
        assert proof["verdict"] == "PROVED", proof
        return (run.returncode, run.stdout, run.stderr, proof["verdict"], proof["summary"],
                proof["invalidation"]), int(stats["recompiled_cgus"])
