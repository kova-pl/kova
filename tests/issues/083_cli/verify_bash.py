"""Exercise the generated Bash adapter through Readline and inspect the resulting argv."""

import os
import pty
import select
import shlex
import signal
import sys
import time


def read_prompt(fd):
    prompt = b"issue83> "
    output = bytearray()
    deadline = time.monotonic() + 15
    while not output.endswith(prompt):
        remaining = max(0, deadline - time.monotonic())
        if not select.select([fd], [], [], remaining)[0]:
            raise AssertionError(f"Bash did not return to the prompt: {bytes(output)!r}")
        chunk = os.read(fd, 4096)
        if not chunk:
            raise AssertionError(f"Bash exited before the prompt: {bytes(output)!r}")
        output.extend(chunk)
    return bytes(output)


def verify(bash, adapter, app):
    env = dict(os.environ, TERM="dumb", PS1="issue83> ", PROMPT_COMMAND="",
               INPUTRC="/dev/null", HISTFILE="/dev/null", BASH_SILENCE_DEPRECATION_WARNING="1")
    pid, fd = pty.fork()
    if pid == 0:
        os.execve(bash, [bash, "--noprofile", "--norc", "-i"], env)

    try:
        read_prompt(fd)
        # Let the adapter call the fixture, then capture argv when the completed command runs.
        setup = (
            "set -o emacs; "
            "issue83-cli() { "
            f'if [[ $KEEL_COMPLETE == bash ]]; then {shlex.quote(app)} "$@"; '
            """else printf 'ARG=<%s>\\n' "$@"; fi; }; """
            f"source {shlex.quote(adapter)}\n"
        )
        os.write(fd, setup.encode())
        read_prompt(fd)

        special = """quoted value; $(printf expanded) * 'x' "y" \\z"""
        cases = [
            ("--mode=s", ["--mode=safe"]),
            ("--profile=", ["--profile=production"]),
            ("--dest ~/", ["--dest", "~/item"]),
            ("--package quoted", ["--package", special]),
            ("--package='quoted v", ["--package=" + special]),
            ('--package="quoted v', ["--package=" + special]),
        ]
        for typed, args in cases:
            os.write(fd, f"issue83-cli s {typed}\t\n".encode())
            output = read_prompt(fd)
            actual = [line for line in output.split(b"\r\n") if line.startswith(b"ARG=")]
            expected = [f"ARG=<{value}>".encode() for value in ["s", *args]]
            if actual != expected:
                raise AssertionError(f"Completion of {typed!r} expected {expected!r}, got {output!r}")
    finally:
        os.kill(pid, signal.SIGKILL)
        os.close(fd)
        os.waitpid(pid, 0)


if __name__ == "__main__":
    verify(*sys.argv[1:])
    print("Bash interactive completion PASS")
