"""Exercise the generated Bash adapter through Readline and inspect the resulting argv."""

import os
import pty
import select
import shlex
import signal
import subprocess
import sys
import tempfile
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
            f'if [[ $KOVA_COMPLETE == bash ]]; then {shlex.quote(app)} "$@"; '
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




def verify_cword_zero(bash, adapter, app):
    script = (
        'source "$1"; '
        'COMP_WORDS=("$2" "s"); '
        'COMP_CWORD=0; '
        '_issue83_cli_completions "$2" "$2" ""'
    )
    proc = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", script, "bash", adapter, app],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or "substring expression < 0" in proc.stderr or proc.stderr:
        raise AssertionError(
            f"COMP_CWORD=0 failed: rc={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}"
        )


def verify_static_bash_no_split_no_glob(bash, static_adapter):
    with tempfile.TemporaryDirectory() as tmpd:
        for name in ("SECRET_FILE_A", "SECRET_FILE_B"):
            open(os.path.join(tmpd, name), "w").close()
        script = (
            'source "$1"; '
            'COMP_WORDS=("demo" ""); '
            'COMP_CWORD=1; '
            '_demo_completions; '
            'printf "%d\n" "${#COMPREPLY[@]}"; '
            'for item in "${COMPREPLY[@]}"; do printf "<%s>\n" "$item"; done'
        )
        proc = subprocess.run(
            [bash, "--noprofile", "--norc", "-c", script, "bash", static_adapter],
            cwd=tmpd,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or proc.stderr:
            raise AssertionError(
                f"static bash failed: rc={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}"
            )
        expected = "3\n<run>\n<two words; *>\n<a[b]c>\n"
        if proc.stdout != expected:
            raise AssertionError(f"static bash expected {expected!r}, got {proc.stdout!r}")


if __name__ == "__main__":
    bash_arg, adapter_arg, app_arg = sys.argv[1], sys.argv[2], sys.argv[3]
    verify(bash_arg, adapter_arg, app_arg)
    verify_cword_zero(bash_arg, adapter_arg, app_arg)
    if len(sys.argv) > 4:
        verify_static_bash_no_split_no_glob(bash_arg, sys.argv[4])
    print("Bash interactive completion PASS")
