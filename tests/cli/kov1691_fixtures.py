"""Independent Git and proof inputs shared by receipt consumer tests."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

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


class Project:
    def __init__(self, root, source=API, **files):
        self.root = Path(root)
        self.compiler = os.environ["KOVA_BIN"]
        self.solver = shutil.which("z3")
        assert self.solver, "KOV-1691 requires real Z3"
        self.env = dict(os.environ, CI="true")
        self.env.pop("KOVA_CI_GOVERNANCE_ACKS", None)
        self.write("api.kova", source)
        self.write("api.verify.json", json.dumps(CONFIG))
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
        assert p.returncode == code, (cmd, p.returncode, p.stdout, p.stderr)
        return p.stdout

    def verify(self, *args, code=0):
        return json.loads(self.run(self.compiler, "verify", "--json", "--solver",
                                   self.solver, "--fn", "checked", *args, "api.kova", code=code))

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
        diff = self.run("git", "-c", "core.quotePath=true", "diff", "--no-ext-diff",
                        "--binary", self.base, "--")
        return json.dumps([dict(ack_id="review", baseline_sha=self.base, scope=scope,
                                author="Reviewer", reason="Checked predicate change",
                                expires_epoch=int(time.time()) + 3600,
                                diff_sha256=hashlib.sha256(diff.encode()).hexdigest())])
