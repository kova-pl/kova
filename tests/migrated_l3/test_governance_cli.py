#!/usr/bin/env python3
"""Black-box migration of tests/test_governance_cli.cpp.

Run with the public kova from the build tree. The fixture is a private Git
worktree; every CLI result captures stdout and stderr separately.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile


GOVERNANCE_ENV = (
    "KEEL_CI_GOVERNANCE_BASE",
    "KEEL_CI_GOVERNANCE_EVIDENCE",
    "KEEL_CI_GOVERNANCE_ACKS",
    "GITHUB_BASE_SHA",
    "GITHUB_BASE_REF",
)

def run(command, *, cwd, environment, timeout=120):
    return subprocess.run(
        [str(item) for item in command],
        cwd=cwd,
        env=environment,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def checked(command, *, cwd, environment, timeout=120):
    result = run(command, cwd=cwd, environment=environment, timeout=timeout)
    if result.returncode != 0:
        raise AssertionError(
            f"{command} exited {result.returncode}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result.stdout.strip()


def write(path, contents):
    path.write_text(contents, encoding="utf-8", newline="\n")


def fixture_environment():
    environment = os.environ.copy()
    for name in GOVERNANCE_ENV:
        environment.pop(name, None)
    return environment


def git_environment():
    environment = fixture_environment()
    environment.update({
        "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    })
    return environment


def initialize_fixture(work, filename):
    environment = git_environment()
    def git(*args):
        return checked(("git", *args), cwd=work, environment=environment)

    git("init", "-q")
    git("config", "user.email", "ci@example.com")
    git("config", "user.name", "Keel CI")
    git("config", "commit.gpgsign", "false")

    version = 2 if filename == "kova.baseline.json" else 1
    strict = json.dumps({"schema_version": version, "entries": []})
    relaxed = json.dumps({"schema_version": version, "entries": [{"id": "w1"}]})
    write(work / filename, strict)
    git("add", filename)
    git("commit", "-q", "-m", "strict baseline")
    base = git("rev-parse", "HEAD")
    branch = git("symbolic-ref", "--short", "HEAD")

    git("checkout", "-q", "-b", "side", base)
    write(work / filename, relaxed)
    git("add", filename)
    git("commit", "-q", "-m", "divergent relaxation")
    side = git("rev-parse", "HEAD")

    git("checkout", "-q", branch)
    write(work / filename, relaxed)
    git("add", filename)
    git("commit", "-q", "-m", "relaxed baseline")
    git("diff", "--quiet", side, "HEAD")
    return side


def assert_finding(result, label):
    assert result.returncode == 1, (
        f"{label} must exit 1 with the E1901 finding",
        result.returncode,
        result.stdout,
        result.stderr,
    )
    assert "E1901" in result.stdout, (
        f"{label} must report E1901 on stdout",
        result.stdout,
        result.stderr,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path, help="public kova from the build tree")
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    if not compiler.is_file():
        raise SystemExit(f"compiler not found: {compiler}")

    for filename in ("kova.baseline.json", "keel.baseline.json"):
        check_baseline(compiler, filename)


def check_baseline(compiler, filename):
    with tempfile.TemporaryDirectory(prefix="keel-governance-cli-") as directory:
        work = Path(directory)
        side = initialize_fixture(work, filename)
        environment = fixture_environment()

        def cli(*arguments):
            return run((compiler, *arguments), cwd=work, environment=environment)

        default_base = cli("check", "--ci-governance", "--json")
        assert_finding(default_base, "the HEAD~1 fallback on a clean checkout")
        assert filename in default_base.stdout, default_base.stdout
        assert "baseline relaxation" in default_base.stdout, default_base.stdout
        # Original: explicit base exits 1 and emits E1901 on stdout.
        explicit_base = cli(
            "check", "--ci-governance", "--json", f"--governance-base={side}"
        )
        assert_finding(explicit_base, "an explicit base")

        # Original: KEEL_CI_GOVERNANCE_BASE resolves side; exits 1, E1901 on stdout.
        environment["KEEL_CI_GOVERNANCE_BASE"] = side
        environment_base = cli("check", "--ci-governance", "--json")
        assert_finding(environment_base, "KEEL_CI_GOVERNANCE_BASE")
        del environment["KEEL_CI_GOVERNANCE_BASE"]

        # Original: GITHUB_BASE_SHA resolves side; exits 1, E1901 on stdout.
        environment["GITHUB_BASE_SHA"] = side
        github_base = cli("check", "--ci-governance", "--json")
        assert_finding(github_base, "GITHUB_BASE_SHA")


if __name__ == "__main__":
    main()
