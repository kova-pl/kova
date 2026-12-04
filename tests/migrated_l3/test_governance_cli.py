#!/usr/bin/env python3
"""Black-box migration of tests/test_governance_cli.cpp.

Run with the public keelc from the build tree. The fixture is a private Git
worktree; every CLI result captures stdout and stderr separately.
"""

import argparse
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

STRICT = '{"schema_version":1,"entries":[]}'
RELAXED = '{"schema_version":1,"entries":[{"id":"w1"}]}'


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


def initialize_fixture(work):
    environment = git_environment()
    def git(*args):
        return checked(("git", *args), cwd=work, environment=environment)

    git("init", "-q")
    git("config", "user.email", "ci@example.com")
    git("config", "user.name", "Keel CI")
    git("config", "commit.gpgsign", "false")

    write(work / "keel.baseline.json", STRICT)
    git("add", "keel.baseline.json")
    git("commit", "-q", "-m", "strict baseline")
    base = git("rev-parse", "HEAD")
    branch = git("symbolic-ref", "--short", "HEAD")

    git("checkout", "-q", "-b", "side", base)
    write(work / "keel.baseline.json", RELAXED)
    git("add", "keel.baseline.json")
    git("commit", "-q", "-m", "divergent relaxation")
    side = git("rev-parse", "HEAD")

    git("checkout", "-q", branch)
    write(work / "keel.baseline.json", RELAXED)
    git("add", "keel.baseline.json")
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
    parser.add_argument("compiler", type=Path, help="public keelc from the build tree")
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    if not compiler.is_file():
        raise SystemExit(f"compiler not found: {compiler}")

    with tempfile.TemporaryDirectory(prefix="keel-governance-cli-") as directory:
        work = Path(directory)
        side = initialize_fixture(work)
        environment = fixture_environment()

        def cli(*arguments):
            return run((compiler, *arguments), cwd=work, environment=environment)

        # Original: a clean checkout without a base exits 2.
        closed = cli("check", "--ci-governance", "--json")
        assert closed.returncode == 2, (
            "a clean checkout without a base must exit 2",
            closed.returncode,
            closed.stdout,
            closed.stderr,
        )

        # Original: three substring checks over closed.err.
        closed_hints = (
            "governance base is required on a clean checkout",
            "--governance-base",
            "KEEL_CI_GOVERNANCE_BASE",
        )
        for hint in closed_hints:
            assert hint in closed.stderr, (
                f"the closed failure must explain {hint!r} on stderr",
                closed.stdout,
                closed.stderr,
            )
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
