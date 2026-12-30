"""One supervised SMT-LIB session per bounded request."""
import os
from queue import Queue, Empty
import re
import signal
import subprocess
import threading
import time

MAX_DEPTH = 256
MAX_MS = 120000


class Failure(Exception):
    pass


def budget(schedule, depth, timeout_ms):
    if (type(depth) is not int or not 0 <= depth <= min(MAX_DEPTH, schedule.model["check"]["max_steps"])
            or type(timeout_ms) is not int or not 1 <= timeout_ms <= MAX_MS
            or depth * len(schedule.actions) > 1000000):
        raise Failure("budget_exceeded")


class Session:
    def __init__(self, process):
        self.process = process
        self.version = self.ask("(get-info :version)", r'\(:version "([0-9.]+)(?:[^"]*)"\)')

    def send(self, text):
        self.process.stdin.write(text + "\n")

    def ask(self, text, pattern):
        self.send(text)
        self.process.stdin.flush()
        line = self.process.stdout.readline(4096)
        match = re.fullmatch(pattern, line.rstrip())
        if not match:
            raise Failure("solver_error")
        return match[1]

    def sat(self):
        answer = self.ask("(check-sat)", "(sat|unsat|unknown)")
        if answer == "unknown":
            raise Failure("unknown")
        return answer == "sat"

    def value(self, symbol):
        return int(self.ask(f"(get-value ({symbol}))", rf"\(\({symbol} ([0-9]+)\)\)"))

    def path(self, depth):
        return {"states": [self.value(f"s{i}") for i in range(depth + 1)],
                "actions": [self.value(f"a{i}") for i in range(depth)]}


def supervised(command, operation, timeout_ms, cancelled=None):
    """Supervise even blocked writes, startup, malformed replies and exit."""
    deadline = time.monotonic() + timeout_ms / 1000
    replies = Queue()

    def worker():
        try:
            result = operation(process)
            replies.put((True, result))
        except Exception as exc:
            replies.put((False, exc))

    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, encoding="utf-8",
                                   start_new_session=os.name == "posix")
    except OSError as exc:
        raise Failure("solver_unavailable") from exc
    thread = threading.Thread(target=worker, daemon=True)
    try:
        thread.start()
        while True:
            if cancelled and cancelled():
                raise Failure("cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Failure("timeout")
            try:
                ok, value = replies.get(timeout=min(remaining, 0.05) if cancelled else remaining)
            except Empty:
                continue
            if ok:
                return value
            if isinstance(value, Failure):
                raise value
            raise Failure("solver_error") from value
    finally:
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except OSError:
            process.kill()
        process.wait()
        thread.join()
        process.stdout.close()
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass


def session_run(solver, timeout_ms, operation, cancelled=None):
    def run(process):
        session = Session(process)
        result = operation(session)
        session.send("(exit)")
        process.stdin.close()
        if process.stdout.read(1) or process.wait() != 0:
            raise Failure("solver_error")
        return session.version, result

    return supervised([solver, "-in", "-smt2"], run, timeout_ms, cancelled)


def solve(schedule, depth, solver="z3", timeout_ms=10000, cancelled=None):
    budget(schedule, depth, timeout_ms)

    def search(session):
        session.send(schedule.initial())
        results = {}
        for i in range(depth + 1):
            if i:
                session.send(schedule.step(i - 1))
            if not session.sat():
                if not i:
                    raise Failure("empty_initial")
                break
            for goal, bad in schedule.targets.items():
                if goal in results:
                    continue
                session.send(f"(push 1)\n(assert {schedule.at(i, bad)})")
                if session.sat():
                    results[goal] = dict(status="failed", completed_depth=i, path=session.path(i))
                session.send("(pop 1)")
            if len(results) == len(schedule.targets):
                break
        else:
            i = depth + 1
        for goal in schedule.targets.keys() - results.keys():
            results[goal] = dict(status="bounded_safe", completed_depth=i - 1,
                                 empty_frontier=i if i <= depth else None)
        return results

    return session_run(solver, timeout_ms, search, cancelled)
