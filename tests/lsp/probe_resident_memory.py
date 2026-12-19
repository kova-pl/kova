#!/usr/bin/env python3
"""Sample a live Kova language server with a bounded set of open documents.

Three independent processes separate editing from reopen churn and new paths.
Each sample follows an acknowledged semantic request or close notification.
Use --leaks on macOS for live malloc reachability and an exit-time check.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import tempfile

from test_snapshot_lifecycle import frame


def send(server, method, params=None, request=None):
    server.stdin.write(frame(method, params, request))
    server.stdin.flush()
    if method in ("initialized", "exit"):
        return
    header = server.stdout.readline()
    if not header.startswith(b"Content-Length: ") or server.stdout.readline() != b"\r\n":
        raise ValueError(f"{method} invalid frame {header!r}")
    message = json.loads(server.stdout.read(int(header.split(b":", 1)[1])))
    if request is not None:
        if message.get("id") != request or "result" not in message:
            raise ValueError(message)
        return message["result"]
    document = params["textDocument"]
    if message.get("method") != "textDocument/publishDiagnostics":
        raise ValueError(message)
    result = message["params"]
    if (result.get("diagnostics") != [] or result["uri"] != document["uri"]
            or result["version"] != document["version"]):
        raise ValueError(message)


def leak_scan(pid):
    proc = subprocess.run(["leaks", "--noContent", "--nostacks", str(pid)],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, timeout=60)
    return leak_summary(proc.returncode, proc.stdout)


def leak_summary(status, report):
    count = re.search(r"^Process \d+: ([\d,]+) leaks? for ([\d,]+) total leaked bytes", report, re.M)
    if not count or status not in (0, 1):
        raise RuntimeError(report[-1000:])
    summary = dict(zip(("leaks", "leaked_bytes"),
                       (int(v.replace(",", "")) for v in count.groups())))
    # The size of malloc nodes includes reachable allocations. Keep Apple's
    # units as printed; this is neither RSS nor the size of leaked objects.
    live = re.search(r"^Process \d+: ([\d,]+) nodes malloced for ([^\n]+)$", report, re.M)
    if live:
        summary.update(malloc_nodes=int(live[1].replace(",", "")), malloc_size=live[2])
    return summary


def measure(server, version, leaks):
    rss = subprocess.check_output(["ps", "-o", "rss=", "-p", str(server.pid)])
    point = {"version": version, "rss_kib": int(rss)}
    if leaks:
        point.update(leak_scan(server.pid))
    return point


def probe(compiler, mode, steps, interval, leaks, *, at_exit=False):
    command = [compiler, "lsp"]
    if at_exit:
        # The leaks wrapper has a different PID. Use a separate run without
        # live ps sampling to avoid reporting the wrapper's memory use.
        command = ["leaks", "--noContent", "--nostacks", "--atExit", "--", *command]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
    with tempfile.TemporaryDirectory(prefix="lsp-probe-") as root, subprocess.Popen(
        command, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        env=env,
    ) as server:
        try:
            send(server, "initialize", {}, 1)
            send(server, "initialized", {})
            samples = [] if at_exit else [measure(server, 0, leaks)]
            for version in range(1, steps + 1):
                number = version if mode == "churn" else 1
                path = Path(root) / f"draft-{number:07d}.kova"
                document = {"uri": path.as_uri(), "version": version}
                name = f"fn{version:07d}"
                source = f"fn {name}() -> i64 {{ 42 }}\nfn main() -> i64 {{ {name}() }}\n"
                if version == 1 or mode != "edit":
                    send(server, "textDocument/didOpen", {
                        "textDocument": dict(document, languageId="kova", text=source)})
                else:
                    send(server, "textDocument/didChange", {
                        "textDocument": document, "contentChanges": [{"text": source}]})
                hover = send(server, "textDocument/hover", {
                    "textDocument": {"uri": document["uri"]},
                    "position": {"line": 1, "character": 20},
                }, version + 1)
                if name not in hover["contents"]["value"]:
                    raise ValueError(f"stale response at {version}: {hover}")
                if mode != "edit" or version == steps:
                    send(server, "textDocument/didClose", {"textDocument": document})
                checkpoint = version in (steps // 2, steps)
                if not at_exit and (version % interval == 0 or checkpoint):
                    samples.append(measure(server, version, leaks and checkpoint))
            if send(server, "shutdown", request=steps + 2) is not None:
                raise ValueError("shutdown should return null")
            send(server, "exit")
            server.stdin.close()
            if at_exit:
                report = server.stdout.read().decode(errors="replace")
                return leak_summary(server.wait(timeout=15), report)
            if server.wait(timeout=15):
                raise RuntimeError(f"exit status {server.returncode}")
            if list(Path(root).glob("*.kova")):
                raise RuntimeError("server persisted unsaved overlays")
            return samples
        finally:
            if server.poll() is None:
                server.kill()
                server.wait()


def timeout(signum, frame):
    raise TimeoutError("LSP probe exceeded time limit")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--steps", type=int, default=2000)
    parser.add_argument("--interval", type=int, default=100)
    parser.add_argument("--leaks", action="store_true")
    args = parser.parse_args()
    if min(args.steps, args.interval) <= 0:
        parser.error("positive steps and interval required")
    if args.leaks and platform.system() != "Darwin":
        parser.error("--leaks requires macOS")
    exe = args.compiler.resolve(strict=True)
    output = {"sha256": hashlib.sha256(exe.read_bytes()).hexdigest(),
              "platform": platform.platform(), "modes": {}}
    signal.signal(signal.SIGALRM, timeout)
    for mode in ("edit", "reopen", "churn"):
        signal.alarm(600)
        output["modes"][mode] = probe(exe, mode, args.steps, args.interval, args.leaks)
        signal.alarm(0)
    if args.leaks:
        signal.alarm(180)
        output["exit_churn"] = probe(exe, "churn", 250, 250, False, at_exit=True)
        signal.alarm(0)
    print(json.dumps(output, indent=2))
    if args.leaks and (output["exit_churn"]["leaks"] or any(
            point.get("leaks") for samples in output["modes"].values() for point in samples)):
        raise SystemExit("leaks reported unreachable allocations")


if __name__ == "__main__":
    main()
