"""Supervised SMT-LIB sessions and bounded reset-isolated persistent Z3 worker pool."""
from collections import deque
import os
from queue import Queue, Empty
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time

MAX_DEPTH = 256
MAX_MS = 120000
MAX_WORKERS = 8
RECYCLE_OBLIGATIONS = 128
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
PENDING_QUEUE_MULTIPLIER = 2
MEMORY_LIMIT_MIB = 512

# Match Z3 4.x/5.x versions including Windows Z3 5.5.0 suffixes like "5.5.0 - 64 bit".
_VERSION_RE = re.compile(
    r'\(:version "([0-9]+(?:\.[0-9]+)*(?:[._+-][0-9A-Za-z._+-]+)?(?:\s*-\s*[0-9A-Za-z._+ -]+)?)"\)'
)

APPROVED_SET_OPTIONS = frozenset({
    ":produce-models",
    ":smt.relevancy",
    ":rlimit",
    ":timeout",
    ":smt.random_seed",
    ":random-seed",
})
DISALLOWED_OPTIONS = frozenset({
    ":regular-output-channel",
    ":diagnostic-output-channel",
    ":global-declarations",
    ":interactive-mode",
    ":print-success",
    ":verbosity",
    ":memory_max_size",
})
ALLOWED_COMMANDS = frozenset({
    "set-logic",
    "set-option",
    "declare-sort",
    "define-sort",
    "declare-const",
    "declare-fun",
    "define-fun",
    "define-fun-rec",
    "define-funs-rec",
    "declare-datatype",
    "declare-datatypes",
    "assert",
    "push",
    "pop",
    "check-sat",
    "get-value",
    "get-model",
    "minimize",
    "maximize",
    "get-assertions",
    "get-unsat-core",
})
FORBIDDEN_COMMANDS = frozenset({
    "exit",
    "reset",
    "reset-assertions",
    "echo",
    "include",
    "get-info",
    "get-option",
    "set-info",
    "simplify",
    "apply",
    "eval",
    "check-sat-using",
    "help",
})
_BOOL_OPTIONS = frozenset({":produce-models"})
_VERDICT_TOKENS = frozenset({"sat", "unsat", "unknown"})
_READ_CHUNK_MAX = 65536


class Failure(Exception):
    pass


def budget(schedule, depth, timeout_ms):
    if (type(depth) is not int or not 0 <= depth <= min(MAX_DEPTH, schedule.model["check"]["max_steps"])
            or type(timeout_ms) is not int or not 1 <= timeout_ms <= MAX_MS
            or depth * len(schedule.actions) > 1000000):
        raise Failure("budget_exceeded")


def parse_solver_version(line):
    match = _VERSION_RE.fullmatch(line.rstrip())
    if not match:
        raise Failure("solver_error")
    return match[1].strip()


def _resolve_solver_path(solver):
    if not solver:
        return ""
    if os.path.sep in solver or (os.path.altsep and os.path.altsep in solver):
        return os.path.realpath(solver) if os.path.isfile(solver) else ""
    found = shutil.which(solver)
    return os.path.realpath(found) if found else ""


def _pool_partition_key(resolved_solver, solver_version, policy):
    return f"{len(resolved_solver)}:{resolved_solver}|{len(solver_version)}:{solver_version}|{len(policy)}:{policy}"


def _kill_process_tree(process):
    if process is None:
        return
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except OSError:
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        try:
            process.kill()
            process.wait()
        except OSError:
            pass


def _make_preexec_fn(memory_limit_mib):
    if os.name != "posix":
        return None
    if not sys.platform.startswith("linux") or memory_limit_mib <= 0:
        return None
    limit_bytes = int(memory_limit_mib) * 1024 * 1024

    def _apply_limits():
        import resource
        try:
            resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))
        except (ValueError, OSError):
            pass

    return _apply_limits


def _is_smt_ws(ch):
    return ch in (" ", "\t", "\r", "\n")


def _is_smt_delim(ch):
    return ch in ("(", ")", ";", '"', "|") or _is_smt_ws(ch)


def _tokenize_smt2_top_commands(smt2):
    """Parse SMT-LIB2 into a list of top-level command token lists.

    Raises ValueError on malformed syntax (NUL, unclosed strings/symbols/parens).
    """
    if not isinstance(smt2, str) or "\x00" in smt2:
        raise ValueError("invalid SMT input or NUL byte")
    n = len(smt2)
    i = 0
    commands = []
    while i < n:
        ch = smt2[i]
        if _is_smt_ws(ch):
            i += 1
            continue
        if ch == ";":
            while i < n and smt2[i] != "\n":
                i += 1
            continue
        if ch != "(":
            raise ValueError("unexpected top-level token outside command")
        # Parse one complete top-level S-expression, recording nested command heads too.
        depth = 0
        nested_heads = []
        top_tokens = []
        expect_head_at = set()
        while i < n:
            c = smt2[i]
            if _is_smt_ws(c):
                i += 1
                continue
            if c == ";":
                while i < n and smt2[i] != "\n":
                    i += 1
                continue
            if c == "(":
                depth += 1
                expect_head_at.add(depth)
                i += 1
                continue
            if c == ")":
                expect_head_at.discard(depth)
                depth -= 1
                i += 1
                if depth == 0:
                    break
                continue
            if c == '"':
                start = i
                i += 1
                closed = False
                while i < n:
                    if smt2[i] == '"':
                        if i + 1 < n and smt2[i + 1] == '"':
                            i += 2
                            continue
                        i += 1
                        closed = True
                        break
                    i += 1
                if not closed:
                    raise ValueError("unclosed string literal")
                tok = smt2[start:i]
                if depth in expect_head_at:
                    expect_head_at.discard(depth)
                if depth == 1:
                    top_tokens.append(tok)
                continue
            if c == "|":
                start = i
                i += 1
                closed = False
                while i < n:
                    if smt2[i] == "|":
                        i += 1
                        closed = True
                        break
                    i += 1
                if not closed:
                    raise ValueError("unclosed quoted symbol")
                tok = smt2[start:i]
                if depth in expect_head_at:
                    expect_head_at.discard(depth)
                    if depth > 1:
                        nested_heads.append(tok)
                if depth == 1:
                    top_tokens.append(tok)
                continue
            start = i
            while i < n and not _is_smt_delim(smt2[i]):
                i += 1
            tok = smt2[start:i]
            if depth in expect_head_at:
                expect_head_at.discard(depth)
                if depth > 1:
                    nested_heads.append(tok)
            if depth == 1:
                top_tokens.append(tok)
        if depth != 0:
            raise ValueError("unbalanced parentheses")
        commands.append((top_tokens, nested_heads))
    return commands


def scan_smt2_safety(smt2):
    """Return (True, "") if script is safe for persistent pooled execution."""
    try:
        commands = _tokenize_smt2_top_commands(smt2)
    except ValueError as exc:
        return False, str(exc)
    if not commands:
        return False, "empty SMT script"
    for top_tokens, nested_heads in commands:
        if not top_tokens:
            return False, "empty command form"
        head = top_tokens[0]
        if head in FORBIDDEN_COMMANDS or head.startswith("dbg-"):
            return False, f"forbidden command: {head}"
        if head not in ALLOWED_COMMANDS:
            return False, f"unapproved command: {head}"
        for nh in nested_heads:
            if nh in ("exit", "reset", "reset-assertions", "echo", "include", "set-option"):
                return False, f"forbidden nested command: {nh}"
        if head == "set-option":
            if len(top_tokens) != 3:
                return False, "malformed set-option arity"
            opt, val = top_tokens[1], top_tokens[2]
            if opt in DISALLOWED_OPTIONS or opt not in APPROVED_SET_OPTIONS:
                return False, f"unapproved option: {opt}"
            if opt in _BOOL_OPTIONS:
                if val not in ("true", "false"):
                    return False, f"invalid boolean option value for {opt}"
            else:
                if not re.fullmatch(r"[0-9]+", val):
                    return False, f"invalid integer option value for {opt}"
    return True, ""


def _parse_top_level_sexprs(text):
    """Split SMT-LIB2 response payload into top-level forms (stripping comments/whitespace).

    Raises ValueError on unbalanced parentheses, unclosed string, or unclosed symbol.
    """
    n = len(text)
    i = 0
    forms = []
    while i < n:
        c = text[i]
        if _is_smt_ws(c):
            i += 1
            continue
        if c == ";":
            while i < n and text[i] != "\n":
                i += 1
            continue
        start = i
        if c == "(":
            depth = 0
            while i < n:
                ch = text[i]
                if ch == ";":
                    while i < n and text[i] != "\n":
                        i += 1
                    continue
                if ch == '"':
                    i += 1
                    closed = False
                    while i < n:
                        if text[i] == '"':
                            if i + 1 < n and text[i + 1] == '"':
                                i += 2
                                continue
                            i += 1
                            closed = True
                            break
                        i += 1
                    if not closed:
                        raise ValueError("unclosed string in solver response")
                    continue
                if ch == "|":
                    i += 1
                    closed = False
                    while i < n:
                        if text[i] == "|":
                            i += 1
                            closed = True
                            break
                        i += 1
                    if not closed:
                        raise ValueError("unclosed symbol in solver response")
                    continue
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            if depth != 0:
                raise ValueError("unbalanced parentheses in solver response")
            forms.append(text[start:i])
        elif c == ")":
            raise ValueError("unexpected closing parenthesis in solver response")
        elif c == '"':
            i += 1
            closed = False
            while i < n:
                if text[i] == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ValueError("unclosed string atom in solver response")
            forms.append(text[start:i])
        elif c == "|":
            i += 1
            closed = False
            while i < n:
                if text[i] == "|":
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ValueError("unclosed symbol atom in solver response")
            forms.append(text[start:i])
        else:
            while i < n and not _is_smt_delim(text[i]):
                i += 1
            forms.append(text[start:i])
    return forms


def _is_error_form(form):
    stripped = form.lstrip()
    return stripped.startswith("(error ") or stripped.startswith('(error"') or stripped == "(error)"


def _is_reason_unknown_form(form):
    stripped = form.lstrip()
    return stripped.startswith("(:reason-unknown") or stripped.startswith("( :reason-unknown")


def _extract_reason_unknown(form):
    match = re.search(r':reason-unknown\s+(?:"([^"]*)"|([^)\r\n]+))', form)
    if not match:
        return ""
    return (match.group(1) if match.group(1) is not None else match.group(2)).strip()


def _reason_is_rlimit(text):
    low = text.lower()
    return "resource limit" in low or "rlimit" in low or "resource out" in low


def _reason_is_timeout(text):
    low = text.lower()
    return "timeout" in low or "canceled" in low or "cancelled" in low or _reason_is_rlimit(text)


def validate_smt_response(payload, *, need_model=False, expected_verdicts=1):
    """Strictly validate framed solver response sequence.

    Returns (status, verdict, reason, error_msg).
    """
    try:
        forms = _parse_top_level_sexprs(payload)
    except ValueError as exc:
        return "solver_error", "malformed", "", f"malformed solver S-expression: {exc}"
    if not forms:
        return "solver_error", "malformed", "", "empty solver response"
    for form in forms:
        if _is_error_form(form):
            return "solver_error", "malformed", "", f"solver emitted error response: {form[:512]}"
    if expected_verdicts > 1:
        if len(forms) != expected_verdicts:
            return ("solver_error", "malformed", "",
                    f"expected {expected_verdicts} verdicts, got {len(forms)}")
        for form in forms:
            if form not in _VERDICT_TOKENS:
                return "solver_error", "malformed", "", f"unexpected verdict token: {form[:128]}"
        verdict = "sat" if "sat" in forms else ("unknown" if "unknown" in forms else "unsat")
        status = "failed" if verdict == "sat" else ("unknown" if verdict == "unknown" else "proved")
        return status, verdict, "", ""

    first = forms[0]
    if first == "unsat":
        if len(forms) != 1:
            return ("solver_error", "malformed", "",
                    f"unexpected trailing output after unsat: {forms[1][:128]}")
        return "proved", "unsat", "", ""
    if first == "sat":
        if need_model:
            if len(forms) != 2 or not forms[1].startswith("("):
                return ("solver_error", "malformed", "",
                        "expected single model/value S-expression after sat")
            return "failed", "sat", "", ""
        if len(forms) != 1:
            return ("solver_error", "malformed", "",
                    f"unexpected trailing output after sat: {forms[1][:128]}")
        return "failed", "sat", "", ""
    if first == "unknown":
        reason = ""
        if len(forms) == 2:
            if not _is_reason_unknown_form(forms[1]):
                return ("solver_error", "malformed", "",
                        f"unexpected trailing output after unknown: {forms[1][:128]}")
            reason = _extract_reason_unknown(forms[1])
        elif len(forms) > 2:
            return ("solver_error", "malformed", "",
                    f"unexpected extra forms after unknown: {forms[2][:128]}")
        if reason and _reason_is_timeout(reason):
            v = "rlimit" if _reason_is_rlimit(reason) else "timeout"
            return "timeout", v, reason, f"solver {v}: {reason}"
        return "unknown", "unknown", reason, f"solver returned unknown ({reason})" if reason else "solver returned unknown"
    if first == "timeout":
        return "timeout", "timeout", "timeout", "solver timed out"
    return "solver_error", "malformed", "", f"unexpected solver verdict token: {first[:128]}"


class _SmtFrameTracker:
    """Tracks SMT-LIB2 lexical state so sentinels inside strings/models never match."""

    def __init__(self):
        self.depth = 0
        self.in_string = False
        self.in_quoted_sym = False

    def at_top_level(self):
        return self.depth == 0 and not self.in_string and not self.in_quoted_sym

    def feed_line(self, line):
        n = len(line)
        i = 0
        while i < n:
            c = line[i]
            if self.in_string:
                if c == '"':
                    if i + 1 < n and line[i + 1] == '"':
                        i += 2
                        continue
                    self.in_string = False
                i += 1
                continue
            if self.in_quoted_sym:
                if c == "|":
                    self.in_quoted_sym = False
                i += 1
                continue
            if c == ";":
                break
            if c == '"':
                self.in_string = True
            elif c == "|":
                self.in_quoted_sym = True
            elif c == "(":
                self.depth += 1
            elif c == ")":
                self.depth -= 1
                if self.depth < 0:
                    raise ValueError("unbalanced closing parenthesis in solver stream")
            i += 1


class _OutputBudget:
    def __init__(self, limit_bytes):
        self.limit = int(limit_bytes)
        self._used = 0
        self._lock = threading.Lock()
        self.overflowed = False

    def charge(self, count):
        if count <= 0:
            return
        with self._lock:
            self._used += count
            if self._used > self.limit:
                self.overflowed = True
                raise Failure("output_overflow")

    def remaining(self):
        with self._lock:
            rem = self.limit - self._used
            return rem if rem > 0 else 0


class Session:
    def __init__(self, process, *, budget_tracker=None, worker=None, line_limit=4096):
        self.process = process
        self._budget = budget_tracker
        self._worker = worker
        self._line_limit = line_limit
        mode = getattr(process.stdin, "mode", "")
        self._binary = isinstance(mode, str) and "b" in mode
        if worker is None:
            self.version = self.ask("(get-info :version)", _VERSION_RE)
        else:
            self.version = worker.version

    def _check_healthy(self):
        if self._worker is not None and self._worker.poisoned:
            raise Failure("solver_error")
        if self._budget is not None and self._budget.overflowed:
            raise Failure("output_overflow")

    def _write_raw(self, text):
        self._check_healthy()
        if self._binary:
            self.process.stdin.write(text.encode("utf-8"))
        else:
            self.process.stdin.write(text)

    def _read_line(self, max_bytes=None):
        self._check_healthy()
        limit = self._line_limit if max_bytes is None else max_bytes
        if self._budget is not None:
            rem = self._budget.remaining()
            if rem <= 0:
                self._budget.overflowed = True
                raise Failure("output_overflow")
            limit = min(limit, rem + 1)
        raw = self.process.stdout.readline(limit)
        if not raw:
            return ""
        if self._budget is not None:
            raw_len = len(raw) if isinstance(raw, (bytes, bytearray)) else len(raw.encode("utf-8"))
            self._budget.charge(raw_len)
        if isinstance(raw, (bytes, bytearray)):
            if len(raw) >= limit and not raw.endswith(b"\n"):
                raise Failure("output_overflow" if self._budget and self._budget.overflowed else "solver_error")
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise Failure("solver_error") from exc
        else:
            line = raw
        self._check_healthy()
        return line

    def send(self, text):
        self._write_raw(text + "\n")

    def ask(self, text, pattern):
        self.send(text)
        self.process.stdin.flush()
        line = self._read_line()
        if isinstance(pattern, re.Pattern):
            match = pattern.fullmatch(line.rstrip())
        else:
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


class _PoolWorker:
    """Single supervised persistent `z3 -in -smt2` subprocess."""

    def __init__(self, worker_id, command, memory_limit_mib, max_output_bytes, deadline, cancelled):
        self.worker_id = worker_id
        self.completed = 0
        self.poisoned = False
        self.stderr_bytes = bytearray()
        self.active_budget = None
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self.dead = False
        self.version = ""

        preexec = _make_preexec_fn(memory_limit_mib)
        try:
            self.process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                start_new_session=(os.name == "posix"),
                preexec_fn=preexec,
            )
        except OSError as exc:
            raise Failure("solver_unavailable") from exc

        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()

        try:
            startup_budget = _OutputBudget(max_output_bytes)
            self.set_budget(startup_budget)
            self.version = self._supervise_io(self._handshake, deadline, cancelled)
            if self.poisoned:
                raise Failure("solver_error")
        except BaseException:
            self.kill()
            raise
        finally:
            self.set_budget(None)

    def set_budget(self, budget_tracker):
        with self._state_lock:
            self.active_budget = budget_tracker

    def _drain_stderr(self):
        stream = self.process.stderr
        try:
            while not self._stop_event.is_set():
                chunk = stream.read(4096)
                if not chunk:
                    break
                with self._state_lock:
                    self.poisoned = True
                    if len(self.stderr_bytes) < 65536:
                        self.stderr_bytes.extend(chunk[: 65536 - len(self.stderr_bytes)])
                    budget_tracker = self.active_budget
                if budget_tracker is not None:
                    try:
                        budget_tracker.charge(len(chunk))
                    except Failure:
                        break
        except (OSError, ValueError):
            pass

    def _check_clean(self, budget_tracker):
        if self.poisoned:
            raise Failure("solver_error")
        if budget_tracker.overflowed:
            raise Failure("output_overflow")

    def _write_all(self, data):
        view = memoryview(data.encode("utf-8") if isinstance(data, str) else data)
        written = 0
        while written < len(view):
            n = self.process.stdin.write(view[written:])
            if n is None or n == 0:
                raise Failure("solver_error")
            written += n
        self.process.stdin.flush()

    def _read_bounded_line(self, budget_tracker):
        rem = budget_tracker.remaining()
        if rem <= 0:
            budget_tracker.overflowed = True
            raise Failure("output_overflow")
        limit = min(_READ_CHUNK_MAX, rem + 1)
        raw = self.process.stdout.readline(limit)
        if not raw:
            return ""
        budget_tracker.charge(len(raw))
        if self.poisoned:
            raise Failure("solver_error")
        if len(raw) >= limit and not raw.endswith(b"\n"):
            # Complete line exceeded single-chunk cap without exceeding total budget;
            # keep accumulating up to the 4 MiB combined output cap.
            parts = [raw]
            while not parts[-1].endswith(b"\n"):
                rem = budget_tracker.remaining()
                if rem <= 0:
                    budget_tracker.overflowed = True
                    raise Failure("output_overflow")
                more = self.process.stdout.readline(min(_READ_CHUNK_MAX, rem + 1))
                if not more:
                    break
                budget_tracker.charge(len(more))
                if self.poisoned:
                    raise Failure("solver_error")
                parts.append(more)
            raw = b"".join(parts)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise Failure("solver_error") from exc

    def _handshake(self):
        self._write_all("(get-info :version)\n")
        raw = self.process.stdout.readline(4096)
        if not raw:
            raise Failure("solver_error")
        try:
            line = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise Failure("solver_error") from exc
        if self.poisoned:
            raise Failure("solver_error")
        return parse_solver_version(line)

    def _supervise_io(self, operation, deadline, cancelled=None):
        replies = Queue()

        def _runner():
            try:
                replies.put((True, operation()))
            except BaseException as exc:
                replies.put((False, exc))

        thread = threading.Thread(target=_runner, daemon=True)
        thread.start()
        try:
            while True:
                if cancelled and cancelled():
                    self.kill()
                    raise Failure("cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.kill()
                    raise Failure("timeout")
                if self.poisoned:
                    self.kill()
                    raise Failure("solver_error")
                try:
                    ok, value = replies.get(timeout=min(remaining, 0.02))
                except Empty:
                    continue
                if ok:
                    if self.poisoned:
                        self.kill()
                        raise Failure("solver_error")
                    return value
                if isinstance(value, Failure):
                    raise value
                raise Failure("solver_error") from value
        finally:
            if thread.is_alive():
                self.kill()
                thread.join(timeout=5)

    def _read_exact_marker(self, marker, budget_tracker):
        while True:
            line = self._read_bounded_line(budget_tracker)
            if line == "":
                raise Failure("solver_eof")
            stripped = line.strip()
            if stripped == "" or stripped.startswith(";"):
                continue
            if stripped != marker:
                raise Failure("malformed_frame")
            self._check_clean(budget_tracker)
            return

    def _read_until_marker(self, marker, budget_tracker):
        tracker = _SmtFrameTracker()
        chunks = []
        while True:
            line = self._read_bounded_line(budget_tracker)
            if line == "":
                raise Failure("solver_eof")
            if tracker.at_top_level() and line.strip() == marker:
                self._check_clean(budget_tracker)
                return "".join(chunks)
            try:
                tracker.feed_line(line)
            except ValueError as exc:
                raise Failure("malformed_frame") from exc
            chunks.append(line)

    def is_alive(self):
        return (not self.dead and not self.poisoned
                and self.process.poll() is None)

    def kill(self):
        if self.dead:
            return
        self.dead = True
        self._stop_event.set()
        _kill_process_tree(self.process)
        self._stderr_thread.join(timeout=2)
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    def stderr_text(self):
        with self._state_lock:
            return bytes(self.stderr_bytes).decode("utf-8", errors="replace").strip()

    def build_preamble(self, nonce, *, rlimit, timeout_ms, seed, memory_limit_mib, restore_memory_option):
        lines = [
            "(reset)",
            "(set-option :produce-models true)",
            "(set-option :smt.relevancy 2)",
            f"(set-option :smt.random_seed {int(seed)})",
            f"(set-option :rlimit {max(0, int(rlimit))})",
            f"(set-option :timeout {max(1, int(timeout_ms))})",
        ]
        if restore_memory_option and memory_limit_mib > 0:
            lines.append(f"(set-option :memory_max_size {int(memory_limit_mib)})")
        lines.append(f'(echo "BEGIN-{nonce}")')
        return "\n".join(lines) + "\n"


def _run_oneshot_smt2(solver, smt2, *, deadline, need_model, expected_verdicts,
                      max_output_bytes, cancelled=None, fallback_reason=""):
    start = time.monotonic()
    remaining_ms = int((deadline - start) * 1000)
    if remaining_ms <= 0:
        return dict(
            status="timeout", verdict="timeout", payload="", reason="timeout",
            elapsed_ms=int((time.monotonic() - start) * 1000),
            mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="", error_msg="solver timed out before launch",
        )
    cmd = [solver, "-smt2", "-in", f"-t:{remaining_ms}"]
    budget_tracker = _OutputBudget(max_output_bytes)
    process = None
    try:
        process = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0, start_new_session=(os.name == "posix"),
        )
    except OSError:
        return dict(
            status="solver_error", verdict="solver_error", payload="", reason="",
            elapsed_ms=int((time.monotonic() - start) * 1000),
            mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="", error_msg=f"solver unavailable: {solver}",
        )

    out_chunks = []
    err_chunks = []

    def _drain(stream, target):
        try:
            while True:
                rem = budget_tracker.remaining()
                chunk = stream.read(min(4096, rem + 1) if rem > 0 else 1)
                if not chunk:
                    break
                budget_tracker.charge(len(chunk))
                target.append(chunk)
        except Failure:
            _kill_process_tree(process)
        except OSError:
            pass

    def _feed():
        try:
            process.stdin.write(smt2.encode("utf-8"))
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    t_in = threading.Thread(target=_feed, daemon=True)
    t_out = threading.Thread(target=_drain, args=(process.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(process.stderr, err_chunks), daemon=True)
    t_in.start()
    t_out.start()
    t_err.start()
    timed_out = False
    was_cancelled = False
    try:
        while process.poll() is None:
            if cancelled and cancelled():
                was_cancelled = True
                _kill_process_tree(process)
                break
            if budget_tracker.overflowed:
                _kill_process_tree(process)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_process_tree(process)
                break
            time.sleep(0.01)
    finally:
        if process.poll() is None:
            _kill_process_tree(process)
        t_in.join(timeout=2)
        t_out.join(timeout=2)
        t_err.join(timeout=2)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    elapsed_ms = int((time.monotonic() - start) * 1000)
    if was_cancelled:
        return dict(
            status="solver_error", verdict="cancelled", payload="", reason="cancelled",
            elapsed_ms=elapsed_ms, mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="", error_msg="cancelled",
        )
    if budget_tracker.overflowed:
        return dict(
            status="solver_error", verdict="output_overflow", payload="", reason="output_overflow",
            elapsed_ms=elapsed_ms, mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="", error_msg="solver output exceeded limit",
        )
    if timed_out:
        return dict(
            status="timeout", verdict="timeout", payload="", reason="timeout",
            elapsed_ms=elapsed_ms, mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="", error_msg="solver timed out",
        )
    stdout_s = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr_s = b"".join(err_chunks).decode("utf-8", errors="replace")
    if stderr_s.strip():
        return dict(
            status="solver_error", verdict="malformed", payload="", reason="",
            elapsed_ms=elapsed_ms, mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="",
            error_msg=f"solver emitted stderr: {stderr_s.strip()[:512]}",
        )
    if process.returncode != 0:
        return dict(
            status="solver_error", verdict="malformed", payload="", reason="",
            elapsed_ms=elapsed_ms, mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="",
            error_msg=f"solver exited with status {process.returncode}",
        )
    status, verdict, reason, err = validate_smt_response(
        stdout_s, need_model=need_model, expected_verdicts=expected_verdicts
    )
    return dict(
        status=status, verdict=verdict,
        payload=stdout_s if status in ("proved", "failed", "unknown") else "",
        reason=reason, elapsed_ms=elapsed_ms,
        mode="oneshot_fallback", fallback_reason=fallback_reason,
        worker_id=None, solver_version="", error_msg=err,
    )


class SolverPool:
    """Invocation-scoped bounded pool of reset-isolated persistent Z3 workers.

    Never store daemon-global solver state. Instantiate one pool per verification
    invocation and always call `shutdown()` (or use as a context manager).
    """

    def __init__(
        self,
        solver="z3",
        *,
        jobs=1,
        policy="",
        solver_version="",
        recycle_obligations=RECYCLE_OBLIGATIONS,
        max_output_bytes=MAX_OUTPUT_BYTES,
        memory_limit_mib=MEMORY_LIMIT_MIB,
        restore_memory_option=True,
    ):
        self.requested_solver = solver
        self.resolved_solver = _resolve_solver_path(solver)
        self.policy = policy or ""
        self.solver_version = solver_version or ""
        self.max_workers = max(1, min(int(jobs), MAX_WORKERS))
        self.max_pending = self.max_workers * PENDING_QUEUE_MULTIPLIER
        self.recycle_obligations = max(1, int(recycle_obligations))
        self.max_output_bytes = max(1024, int(max_output_bytes))
        self.memory_limit_mib = max(0, int(memory_limit_mib))
        self.restore_memory_option = bool(restore_memory_option)
        self.partition_key = _pool_partition_key(
            self.resolved_solver or solver, self.solver_version, self.policy
        )

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._idle = deque()
        self._live_workers = 0
        self._pending = 0
        self._next_worker_id = 1
        self._closed = False

        # Observability counters (per-pool, never global).
        self.completed_total = 0
        self.recycled_total = 0
        self.poisoned_total = 0
        self.fallback_total = 0
        self.spawned_total = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.shutdown()
        return False

    def matches_solver(self, solver):
        resolved = _resolve_solver_path(solver)
        return bool(resolved and self.resolved_solver and resolved == self.resolved_solver)

    def _acquire(self, deadline, cancelled=None):
        with self._cond:
            if self._closed:
                raise Failure("pool_closed")
            if self._idle:
                worker = self._idle.popleft()
                return worker
            if self._live_workers < self.max_workers:
                self._live_workers += 1
                return None
            if self._pending >= self.max_pending:
                raise Failure("queue_full")
            self._pending += 1
            try:
                while not self._idle and self._live_workers >= self.max_workers:
                    if self._closed:
                        raise Failure("pool_closed")
                    if cancelled and cancelled():
                        raise Failure("cancelled")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise Failure("timeout")
                    self._cond.wait(timeout=min(remaining, 0.05))
                if self._closed:
                    raise Failure("pool_closed")
                if self._idle:
                    return self._idle.popleft()
                self._live_workers += 1
                return None
            finally:
                self._pending -= 1

    def _release(self, worker, reusable):
        to_kill = None
        with self._cond:
            if reusable and worker is not None and not self._closed and worker.is_alive():
                if worker.completed >= self.recycle_obligations:
                    self.recycled_total += 1
                    self._live_workers -= 1
                    to_kill = worker
                else:
                    self._idle.append(worker)
            else:
                if worker is not None:
                    if worker.poisoned:
                        self.poisoned_total += 1
                    to_kill = worker
                self._live_workers -= 1
            self._cond.notify()
        if to_kill is not None:
            to_kill.kill()

    def _ensure_worker(self, worker, deadline, cancelled=None):
        if worker is not None and worker.is_alive() and worker.completed < self.recycle_obligations:
            return worker
        if worker is not None:
            if worker.poisoned:
                with self._lock:
                    self.poisoned_total += 1
            elif worker.completed >= self.recycle_obligations:
                with self._lock:
                    self.recycled_total += 1
            worker.kill()
        if not self.resolved_solver:
            raise Failure("solver_unavailable")
        with self._lock:
            wid = self._next_worker_id
            self._next_worker_id += 1
        new_worker = _PoolWorker(
            wid,
            [self.resolved_solver, "-in", "-smt2"],
            self.memory_limit_mib,
            self.max_output_bytes,
            deadline,
            cancelled,
        )
        with self._lock:
            self.spawned_total += 1
            if not self.solver_version:
                self.solver_version = new_worker.version
                self.partition_key = _pool_partition_key(
                    self.resolved_solver, self.solver_version, self.policy
                )
        return new_worker

    def solve_smt2(
        self,
        smt2,
        *,
        timeout_ms=10000,
        need_model=False,
        expected_verdicts=1,
        rlimit=0,
        seed=0,
        cancelled=None,
    ):
        """Solve one complete SMT-LIB2 obligation with strict reset isolation.

        Scripts containing embedded exit/reset/echo or unapproved options fall back
        automatically to bounded one-shot execution using the same deadline.
        """
        start = time.monotonic()
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= MAX_MS:
            return dict(
                status="solver_error", verdict="solver_error", payload="", reason="",
                elapsed_ms=0, mode="oneshot_fallback", fallback_reason="invalid_timeout",
                worker_id=None, solver_version=self.solver_version, error_msg="invalid timeout",
            )
        deadline = start + timeout_ms / 1000.0
        safe, unsafe_reason = scan_smt2_safety(smt2)
        if not safe:
            with self._lock:
                self.fallback_total += 1
            if not self.resolved_solver:
                return dict(
                    status="solver_error", verdict="solver_error", payload="", reason="",
                    elapsed_ms=int((time.monotonic() - start) * 1000),
                    mode="oneshot_fallback", fallback_reason=unsafe_reason,
                    worker_id=None, solver_version=self.solver_version,
                    error_msg="solver unavailable",
                )
            return _run_oneshot_smt2(
                self.resolved_solver, smt2, deadline=deadline,
                need_model=need_model, expected_verdicts=expected_verdicts,
                max_output_bytes=self.max_output_bytes, cancelled=cancelled,
                fallback_reason=unsafe_reason,
            )

        if not self.resolved_solver:
            return dict(
                status="solver_error", verdict="solver_error", payload="", reason="",
                elapsed_ms=int((time.monotonic() - start) * 1000),
                mode="pool", fallback_reason="", worker_id=None,
                solver_version=self.solver_version, error_msg="solver unavailable",
            )

        worker = None
        reusable = False
        try:
            worker = self._acquire(deadline, cancelled)
            worker = self._ensure_worker(worker, deadline, cancelled)
            budget_tracker = _OutputBudget(self.max_output_bytes)
            worker.set_budget(budget_tracker)
            nonce = secrets.token_hex(16)
            begin_marker = f"BEGIN-{nonce}"
            end_marker = f"END-{nonce}"
            ack_marker = f"ACK-{nonce}"
            rem_ms = max(1, int((deadline - time.monotonic()) * 1000))
            preamble = worker.build_preamble(
                nonce,
                rlimit=rlimit,
                timeout_ms=rem_ms,
                seed=seed,
                memory_limit_mib=self.memory_limit_mib,
                restore_memory_option=self.restore_memory_option,
            )
            body = smt2 if smt2.endswith("\n") else smt2 + "\n"
            epilogue = f'(echo "{end_marker}")\n'

            def _exchange():
                worker._write_all(preamble)
                worker._read_exact_marker(begin_marker, budget_tracker)
                worker._write_all(body + epilogue)
                payload = worker._read_until_marker(end_marker, budget_tracker)
                worker._write_all(f'(reset)\n(echo "{ack_marker}")\n')
                worker._read_exact_marker(ack_marker, budget_tracker)
                return payload

            payload = worker._supervise_io(_exchange, deadline, cancelled)
            status, verdict, reason, err = validate_smt_response(
                payload, need_model=need_model, expected_verdicts=expected_verdicts
            )
            elapsed_ms = int((time.monotonic() - start) * 1000)
            if status in ("proved", "failed", "unknown") and not worker.poisoned:
                worker.completed += 1
                reusable = True
                with self._lock:
                    self.completed_total += 1
            elif status == "timeout" and not worker.poisoned:
                # Never reuse a worker after solver timeout; discard & replace lazily.
                reusable = False
            else:
                reusable = False
                payload = ""
            return dict(
                status=status, verdict=verdict,
                payload=payload if status in ("proved", "failed", "unknown") else "",
                reason=reason, elapsed_ms=elapsed_ms,
                mode="pool", fallback_reason="",
                worker_id=worker.worker_id, solver_version=worker.version,
                error_msg=err,
            )
        except Failure as exc:
            reusable = False
            reason = str(exc)
            elapsed_ms = int((time.monotonic() - start) * 1000)
            if reason == "timeout":
                status, verdict = "timeout", "timeout"
            else:
                status, verdict = "solver_error", reason
            stderr_detail = worker.stderr_text() if worker is not None else ""
            err_msg = reason if not stderr_detail else f"{reason}: {stderr_detail[:512]}"
            return dict(
                status=status, verdict=verdict, payload="", reason=reason,
                elapsed_ms=elapsed_ms, mode="pool", fallback_reason="",
                worker_id=worker.worker_id if worker is not None else None,
                solver_version=worker.version if worker is not None else self.solver_version,
                error_msg=err_msg,
            )
        finally:
            if worker is not None:
                worker.set_budget(None)
                self._release(worker, reusable)

    def run_session(self, operation, timeout_ms, cancelled=None, *, rlimit=0, seed=0):
        """Run an incremental BMC push/pop Session inside one leased obligation."""
        deadline = time.monotonic() + timeout_ms / 1000.0
        worker = None
        reusable = False
        try:
            worker = self._acquire(deadline, cancelled)
            worker = self._ensure_worker(worker, deadline, cancelled)
            budget_tracker = _OutputBudget(self.max_output_bytes)
            worker.set_budget(budget_tracker)
            nonce = secrets.token_hex(16)
            begin_marker = f"BEGIN-{nonce}"
            end_marker = f"END-{nonce}"
            ack_marker = f"ACK-{nonce}"
            rem_ms = max(1, int((deadline - time.monotonic()) * 1000))
            preamble = worker.build_preamble(
                nonce,
                rlimit=rlimit,
                timeout_ms=rem_ms,
                seed=seed,
                memory_limit_mib=self.memory_limit_mib,
                restore_memory_option=self.restore_memory_option,
            )

            def _run():
                worker._write_all(preamble)
                worker._read_exact_marker(begin_marker, budget_tracker)
                session = Session(worker.process, budget_tracker=budget_tracker, worker=worker)
                result = operation(session)
                worker._write_all(f'(echo "{end_marker}")\n')
                trailing = worker._read_until_marker(end_marker, budget_tracker)
                if any(ln.strip() and not ln.strip().startswith(";") for ln in trailing.splitlines()):
                    raise Failure("solver_error")
                worker._write_all(f'(reset)\n(echo "{ack_marker}")\n')
                worker._read_exact_marker(ack_marker, budget_tracker)
                return worker.version, result

            version, result = worker._supervise_io(_run, deadline, cancelled)
            if not worker.poisoned:
                worker.completed += 1
                reusable = True
                with self._lock:
                    self.completed_total += 1
            return version, result
        finally:
            if worker is not None:
                worker.set_budget(None)
                self._release(worker, reusable)

    def shutdown(self):
        with self._cond:
            self._closed = True
            workers = list(self._idle)
            self._idle.clear()
            self._live_workers -= len(workers)
            self._cond.notify_all()
        for worker in workers:
            worker.kill()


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
        _kill_process_tree(process)
        thread.join()
        process.stdout.close()
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass


def session_run(solver, timeout_ms, operation, cancelled=None, *, pool=None):
    if pool is not None:
        if not pool.matches_solver(solver):
            raise Failure("solver_partition_mismatch")
        return pool.run_session(operation, timeout_ms, cancelled)

    def run(process):
        session = Session(process)
        result = operation(session)
        session.send("(exit)")
        process.stdin.close()
        if process.stdout.read(1) or process.wait() != 0:
            raise Failure("solver_error")
        return session.version, result

    return supervised([solver, "-in", "-smt2"], run, timeout_ms, cancelled)


def solve(schedule, depth, solver="z3", timeout_ms=10000, cancelled=None, *, pool=None):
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

    return session_run(solver, timeout_ms, search, cancelled, pool=pool)
