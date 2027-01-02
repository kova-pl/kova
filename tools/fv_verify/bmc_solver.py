"""Supervised SMT-LIB sessions and bounded reset-isolated persistent Z3 worker pool."""
from collections import deque
import os
from queue import Queue, Empty
import re
import secrets
import select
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

# Match Z3 4.x/5.x versions including Windows Z3 5.5.0 suffixes like "5.5.0 - 64 bit"
# and decorated build strings like "4.13.4 - build hashcode ..." or "5.4.1-rc1".
_VERSION_RE = re.compile(
    r'\(:version "([0-9]+(?:\.[0-9]+)*(?:[._+-][0-9A-Za-z._+-]+)?(?:\s*-\s*[0-9A-Za-z._+: -]+)?(?:\s*\([0-9A-Za-z._+: -]+\))?)"\)'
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
FALLBACK_ONLY_COMMANDS = frozenset({
    "exit",
    "reset",
    "reset-assertions",
})
FALLBACK_ONLY_OPTIONS = frozenset({
    ":global-declarations",
})
FORBIDDEN_COMMANDS = frozenset({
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
_BOOL_OPTIONS = frozenset({":produce-models", ":global-declarations"})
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


def persistent_pool_supported():
    """Return True only when synchronized non-blocking stderr polling is available."""
    return (
        os.name == "posix"
        and hasattr(os, "set_blocking")
        and hasattr(select, "select")
    )


def _kill_process_tree(process, deadline=None):
    """Send SIGKILL to the process tree and reap up to `deadline`.

    Returns True iff the process is confirmed terminated and reaped.
    """
    if process is None:
        return True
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
    if process.poll() is not None:
        return True
    if deadline is None:
        try:
            process.wait(timeout=5.0)
            return process.poll() is not None
        except (subprocess.TimeoutExpired, OSError):
            return process.poll() is not None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return process.poll() is not None
    try:
        process.wait(timeout=remaining)
        return process.poll() is not None
    except (subprocess.TimeoutExpired, OSError):
        return process.poll() is not None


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


def classify_smt2_script(smt2, *, expected_verdicts=1):
    """Classify an SMT-LIB2 script for pool execution, safe fallback, or rejection.

    Returns (mode, reason) where mode is one of:
      - "pool": safe for persistent reset-isolated worker reuse
      - "oneshot_fallback": contains reset/exit/:global-declarations, no verdict spoofing
      - "reject": contains echo/channel-redirection/unapproved commands/malformed syntax
                  or check-sat count mismatch; MUST NOT fall back to one-shot.
    """
    try:
        commands = _tokenize_smt2_top_commands(smt2)
    except ValueError as exc:
        return "reject", str(exc)
    if not commands:
        return "reject", "empty SMT script"
    fallback_reasons = []
    check_sat_count = 0
    for top_tokens, nested_heads in commands:
        if not top_tokens:
            return "reject", "empty command form"
        head = top_tokens[0]
        if head in FORBIDDEN_COMMANDS or head.startswith("dbg-"):
            return "reject", f"forbidden command: {head}"
        for nh in nested_heads:
            if nh in ("exit", "reset", "reset-assertions", "echo", "include", "set-option"):
                return "reject", f"forbidden nested command: {nh}"
        if head in FALLBACK_ONLY_COMMANDS:
            fallback_reasons.append(f"fallback command: {head}")
            continue
        if head not in ALLOWED_COMMANDS:
            return "reject", f"unapproved command: {head}"
        if head == "check-sat":
            check_sat_count += 1
        if head == "set-option":
            if len(top_tokens) != 3:
                return "reject", "malformed set-option arity"
            opt, val = top_tokens[1], top_tokens[2]
            if opt in FALLBACK_ONLY_OPTIONS:
                if val not in ("true", "false"):
                    return "reject", f"invalid boolean option value for {opt}"
                fallback_reasons.append(f"fallback option: {opt}")
                continue
            if opt in DISALLOWED_OPTIONS or opt not in APPROVED_SET_OPTIONS:
                return "reject", f"unapproved option: {opt}"
            if opt in _BOOL_OPTIONS:
                if val not in ("true", "false"):
                    return "reject", f"invalid boolean option value for {opt}"
            else:
                if not re.fullmatch(r"[0-9]+", val):
                    return "reject", f"invalid integer option value for {opt}"
    if expected_verdicts is not None and check_sat_count != expected_verdicts:
        return (
            "reject",
            f"check-sat count mismatch: script has {check_sat_count}, expected {expected_verdicts}",
        )
    if fallback_reasons:
        return "oneshot_fallback", fallback_reasons[0]
    return "pool", ""


def scan_smt2_safety(smt2, *, expected_verdicts=1):
    """Return (True, "") if script is safe for persistent pooled execution."""
    mode, reason = classify_smt2_script(smt2, expected_verdicts=expected_verdicts)
    return mode == "pool", reason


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
        if self._worker is not None and self._worker.check_poisoned():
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
        self._stderr_lock = threading.Lock()
        self._kill_lock = threading.Lock()
        self._stop_event = threading.Event()
        self.dead = False
        self._killed = False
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

        self._stderr_fd = None
        if persistent_pool_supported() and self.process.stderr is not None:
            try:
                fd = self.process.stderr.fileno()
                os.set_blocking(fd, False)
                self._stderr_fd = fd
            except (OSError, ValueError):
                self._stderr_fd = None
        if self._stderr_fd is None:
            # Fail closed: never run a persistent worker without synchronized
            # non-blocking stderr inspection (eliminates read-before-lock race).
            self._killed = False
            self._stderr_thread = None
            self.kill()
            raise Failure("persistent_unsupported")

        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()

        try:
            startup_budget = _OutputBudget(max_output_bytes)
            self.set_budget(startup_budget)
            self.version = self._supervise_io(self._handshake, deadline, cancelled)
            if self.check_poisoned():
                raise Failure("solver_error")
        except BaseException:
            self.kill()
            raise
        finally:
            self.set_budget(None)

    def set_budget(self, budget_tracker):
        with self._state_lock:
            self.active_budget = budget_tracker

    def _record_stderr_chunk(self, chunk):
        with self._state_lock:
            self.poisoned = True
            if len(self.stderr_bytes) < 65536:
                self.stderr_bytes.extend(chunk[: 65536 - len(self.stderr_bytes)])
            budget_tracker = self.active_budget
        if budget_tracker is not None:
            try:
                budget_tracker.charge(len(chunk))
            except Failure:
                return False
        return True

    def check_poisoned(self):
        """Serialize non-blocking stderr consumption and poison recording under _stderr_lock."""
        with self._state_lock:
            if self.poisoned:
                return True
        if self._stderr_fd is None:
            return True
        with self._stderr_lock:
            with self._state_lock:
                if self.poisoned:
                    return True
            if self.dead:
                return False
            try:
                chunk = os.read(self._stderr_fd, 4096)
                if chunk:
                    self._record_stderr_chunk(chunk)
                    return True
            except BlockingIOError:
                pass
            except (OSError, ValueError):
                pass
        with self._state_lock:
            return self.poisoned

    def _drain_stderr(self):
        try:
            while not self._stop_event.is_set():
                ready, _, _ = select.select([self._stderr_fd], [], [], 0.05)
                if not ready:
                    continue
                with self._stderr_lock:
                    if self._stop_event.is_set() or self.dead:
                        break
                    try:
                        chunk = os.read(self._stderr_fd, 4096)
                    except BlockingIOError:
                        continue
                    except (OSError, ValueError):
                        break
                    if not chunk:
                        break
                    keep_going = self._record_stderr_chunk(chunk)
                if not keep_going:
                    break
        except (OSError, ValueError):
            pass

    def _check_clean(self, budget_tracker):
        if self.check_poisoned():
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
        completed = False
        try:
            while True:
                if cancelled and cancelled():
                    self.kill()
                    raise Failure("cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.kill()
                    raise Failure("timeout")
                if self.check_poisoned():
                    self.kill()
                    raise Failure("solver_error")
                try:
                    ok, value = replies.get(timeout=min(remaining, 0.02))
                except Empty:
                    continue
                completed = True
                if ok:
                    if self.check_poisoned():
                        self.kill()
                        raise Failure("solver_error")
                    return value
                if isinstance(value, Failure):
                    raise value
                raise Failure("solver_error") from value
        finally:
            if completed:
                # Runner produced its response cleanly; wait briefly without killing a healthy worker.
                thread.join(timeout=1.0)
            else:
                self.kill()
                thread.join(timeout=5.0)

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

    def kill(self, deadline=None):
        """Terminate and reap worker up to `deadline`.

        Returns True iff termination, reaping, and stderr thread join completed.
        """
        if deadline is None:
            acquired = self._kill_lock.acquire()
        else:
            rem = max(0.0, deadline - time.monotonic())
            acquired = self._kill_lock.acquire(timeout=rem)
        if not acquired:
            return False
        try:
            if self._killed:
                return True
            self.dead = True
            self._stop_event.set()
            if not _kill_process_tree(self.process, deadline=deadline):
                return False
            if self._stderr_thread is not None:
                if deadline is None:
                    self._stderr_thread.join(timeout=2.0)
                else:
                    rem = deadline - time.monotonic()
                    if rem > 0:
                        self._stderr_thread.join(timeout=rem)
                if self._stderr_thread.is_alive():
                    return False
            for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            self._killed = True
            return True
        finally:
            self._kill_lock.release()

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
                      max_output_bytes, cancelled=None, fallback_reason="",
                      register_proc=None, unregister_proc=None):
    start = time.monotonic()
    remaining_ms = int((deadline - start) * 1000)
    if remaining_ms <= 0:
        return dict(
            status="timeout", verdict="timeout", payload="", reason="timeout",
            elapsed_ms=int((time.monotonic() - start) * 1000),
            mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="", error_msg="solver timed out before launch",
        )
    if cancelled and cancelled():
        return dict(
            status="solver_error", verdict="cancelled", payload="", reason="cancelled",
            elapsed_ms=int((time.monotonic() - start) * 1000),
            mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="", error_msg="cancelled",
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
    if register_proc is not None and not register_proc(process):
        _kill_process_tree(process)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        return dict(
            status="solver_error", verdict="pool_closed", payload="", reason="pool_closed",
            elapsed_ms=int((time.monotonic() - start) * 1000),
            mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="", error_msg="pool_closed",
        )

    out_chunks = []
    err_chunks = []
    out_state = {"done": False, "error": None}
    err_state = {"done": False, "error": None}

    def _drain(stream, target, state):
        try:
            while True:
                rem = budget_tracker.remaining()
                chunk = stream.read(min(4096, rem + 1) if rem > 0 else 1)
                if not chunk:
                    state["done"] = True
                    break
                budget_tracker.charge(len(chunk))
                target.append(chunk)
        except BaseException as exc:
            state["error"] = exc
            _kill_process_tree(process)

    def _feed():
        try:
            process.stdin.write(smt2.encode("utf-8"))
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    t_in = threading.Thread(target=_feed, daemon=True)
    t_out = threading.Thread(target=_drain, args=(process.stdout, out_chunks, out_state), daemon=True)
    t_err = threading.Thread(target=_drain, args=(process.stderr, err_chunks, err_state), daemon=True)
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
        reaped = process.poll() is not None
        if not reaped:
            reaped = bool(_kill_process_tree(process))
        join_budget = min(2.0, max(0.05, deadline - time.monotonic()))
        t_in.join(timeout=join_budget)
        t_out.join(timeout=join_budget)
        t_err.join(timeout=join_budget)
        if reaped:
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            if unregister_proc is not None:
                unregister_proc(process)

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
    if t_err.is_alive() or not err_state["done"] or err_state["error"] is not None:
        return dict(
            status="solver_error", verdict="solver_error", payload="",
            reason="stderr_drain_incomplete",
            elapsed_ms=elapsed_ms, mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="",
            error_msg="stderr drainage did not complete cleanly",
        )
    if t_out.is_alive() or not out_state["done"] or out_state["error"] is not None:
        return dict(
            status="solver_error", verdict="solver_error", payload="",
            reason="stdout_drain_incomplete",
            elapsed_ms=elapsed_ms, mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="",
            error_msg="stdout drainage did not complete cleanly",
        )
    stdout_s = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr_bytes = b"".join(err_chunks)
    if stderr_bytes:
        stderr_s = stderr_bytes.decode("utf-8", errors="replace")
        return dict(
            status="solver_error", verdict="malformed", payload="", reason="stderr_nonempty",
            elapsed_ms=elapsed_ms, mode="oneshot_fallback", fallback_reason=fallback_reason,
            worker_id=None, solver_version="",
            error_msg=f"solver emitted stderr: {stderr_s[:512]!r}",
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


def _run_oneshot_session(solver, operation, deadline, cancelled, *,
                         max_output_bytes, register_proc=None, unregister_proc=None):
    """Run a single bounded one-shot BMC Session when persistent pooling is unsupported."""
    if cancelled and cancelled():
        raise Failure("cancelled")
    if time.monotonic() >= deadline:
        raise Failure("timeout")
    try:
        process = subprocess.Popen(
            [solver, "-in", "-smt2"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            start_new_session=(os.name == "posix"),
        )
    except OSError as exc:
        raise Failure("solver_unavailable") from exc
    if register_proc is not None and not register_proc(process):
        _kill_process_tree(process)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        raise Failure("pool_closed")

    budget_tracker = _OutputBudget(max_output_bytes)
    stderr_chunks = []
    err_state = {"done": False, "error": None}
    replies = Queue()

    def _drain_err():
        try:
            while True:
                chunk = process.stderr.read(4096)
                if not chunk:
                    err_state["done"] = True
                    break
                stderr_chunks.append(chunk)
                budget_tracker.charge(len(chunk.encode("utf-8", errors="replace")))
        except BaseException as exc:
            err_state["error"] = exc
            _kill_process_tree(process)

    def _runner():
        try:
            session = Session(process, budget_tracker=budget_tracker)
            result = operation(session)
            session.send("(exit)")
            process.stdin.close()
            if process.stdout.read(1) or process.wait() != 0:
                raise Failure("solver_error")
            replies.put((True, (session.version, result)))
        except BaseException as exc:
            replies.put((False, exc))

    t_err = threading.Thread(target=_drain_err, daemon=True)
    t_run = threading.Thread(target=_runner, daemon=True)
    t_err.start()
    t_run.start()
    try:
        while True:
            if cancelled and cancelled():
                raise Failure("cancelled")
            if budget_tracker.overflowed:
                raise Failure("output_overflow")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Failure("timeout")
            try:
                ok, value = replies.get(timeout=min(remaining, 0.02))
            except Empty:
                continue
            if ok:
                t_err.join(timeout=min(2.0, max(0.05, deadline - time.monotonic())))
                if t_err.is_alive() or not err_state["done"] or err_state["error"] is not None:
                    raise Failure("stderr_drain_incomplete")
                if "".join(stderr_chunks):
                    raise Failure("solver_error")
                return value
            if isinstance(value, Failure):
                raise value
            raise Failure("solver_error") from value
    finally:
        # Always confirm process termination & reap before unregistering and
        # releasing the capacity slot — including on Failure("unknown") / malformed replies.
        reaped = process.poll() is not None
        if not reaped:
            reaped = bool(_kill_process_tree(process))
        t_run.join(timeout=2.0)
        t_err.join(timeout=2.0)
        if reaped:
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            if unregister_proc is not None:
                unregister_proc(process)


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
        self._active_workers = set()
        self._retiring_workers = set()
        self._active_fallback_procs = set()
        self._retiring_fallback_procs = set()
        self._active_slots = 0
        self._pending = 0
        self._next_worker_id = 1
        self._closed = False
        self._shutdown_event = threading.Event()
        self.persistent_supported = bool(persistent_pool_supported())

        # Observability counters (per-pool, never global).
        self.completed_total = 0
        self.recycled_total = 0
        self.poisoned_total = 0
        self.fallback_total = 0
        self.rejected_total = 0
        self.spawned_total = 0

    @property
    def _live_workers(self):
        """Count of non-idle leased/retiring worker slots."""
        with self._lock:
            return self._active_slots + len(self._retiring_workers) + len(self._retiring_fallback_procs)

    def live_process_count(self):
        """Count of all accounted solver slots (active + idle + retiring)."""
        with self._lock:
            return (
                self._active_slots
                + len(self._idle)
                + len(self._retiring_workers)
                + len(self._retiring_fallback_procs)
            )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.shutdown()
        return False

    def matches_solver(self, solver):
        resolved = _resolve_solver_path(solver)
        return bool(resolved and self.resolved_solver and resolved == self.resolved_solver)

    def _effective_cancel(self, cancelled):
        if cancelled is None:
            return self._shutdown_event.is_set
        return lambda: self._shutdown_event.is_set() or bool(cancelled())

    def _reserved_locked(self):
        return (
            self._active_slots
            + len(self._idle)
            + len(self._retiring_workers)
            + len(self._retiring_fallback_procs)
        )

    def _try_grant_locked(self, take_idle):
        if take_idle and self._idle:
            worker = self._idle.popleft()
            self._active_slots += 1
            self._active_workers.add(worker)
            return True, worker, None
        if self._reserved_locked() < self.max_workers:
            self._active_slots += 1
            return True, None, None
        if not take_idle and self._idle:
            # Evict an idle persistent worker before launching a fallback process
            # so active + idle + retiring NEVER exceeds max_workers.
            evict = self._idle.popleft()
            self._retiring_workers.add(evict)
            return False, None, evict
        return False, None, None

    def _acquire(self, deadline, cancelled=None, *, take_idle=True):
        pending_added = False
        try:
            while True:
                evict = None
                with self._cond:
                    if self._closed:
                        raise Failure("pool_closed")
                    granted, worker, evict = self._try_grant_locked(take_idle)
                    if granted:
                        return worker
                    if evict is None:
                        if not pending_added:
                            if self._pending >= self.max_pending:
                                raise Failure("queue_full")
                            self._pending += 1
                            pending_added = True
                        if cancelled and cancelled():
                            raise Failure("cancelled")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise Failure("timeout")
                        self._cond.wait(timeout=min(remaining, 0.05))
                        continue
                # Kill & reap evicted idle worker outside lock while keeping it
                # tracked in _retiring_workers so its slot is not reused early.
                reaped = False
                try:
                    reaped = bool(evict.kill())
                finally:
                    if reaped:
                        with self._cond:
                            self._retiring_workers.discard(evict)
                            self._cond.notify_all()
        finally:
            if pending_added:
                with self._cond:
                    self._pending -= 1

    def _release(self, worker, reusable):
        to_kill = None
        with self._cond:
            if worker is not None:
                self._active_workers.discard(worker)
            if reusable and worker is not None and not self._closed and worker.is_alive():
                if worker.completed >= self.recycle_obligations:
                    self.recycled_total += 1
                    # Atomically transfer active reservation -> retiring reservation
                    # so each OS process is charged exactly once while reaping.
                    if self._active_slots > 0:
                        self._active_slots -= 1
                    self._retiring_workers.add(worker)
                    to_kill = worker
                else:
                    if self._active_slots > 0:
                        self._active_slots -= 1
                    self._idle.append(worker)
            elif worker is not None:
                if worker.poisoned:
                    self.poisoned_total += 1
                # Atomically transfer active reservation -> retiring reservation.
                if self._active_slots > 0:
                    self._active_slots -= 1
                self._retiring_workers.add(worker)
                to_kill = worker
            else:
                if self._active_slots > 0:
                    self._active_slots -= 1
            self._cond.notify_all()
        if to_kill is not None:
            reaped = False
            try:
                reaped = bool(to_kill.kill())
            finally:
                if reaped:
                    with self._cond:
                        self._retiring_workers.discard(to_kill)
                        self._cond.notify_all()

    def _acquire_worker(self, deadline, cancelled=None):
        """Acquire one active slot and return a healthy, live, non-recycled worker.

        Postcondition: on return, caller owns exactly 1 slot in `_active_slots`
        and the returned worker is in `_active_workers`. On exception, caller
        owns 0 slots and no worker.
        """
        while True:
            worker = self._acquire(deadline, cancelled, take_idle=True)
            if worker is not None and worker.is_alive() and worker.completed < self.recycle_obligations:
                return worker
            if worker is not None:
                # Atomically transfer active -> retiring so each process is charged once.
                with self._cond:
                    self._active_workers.discard(worker)
                    if self._active_slots > 0:
                        self._active_slots -= 1
                    self._retiring_workers.add(worker)
                    if worker.poisoned:
                        self.poisoned_total += 1
                    elif worker.completed >= self.recycle_obligations:
                        self.recycled_total += 1
                    self._cond.notify_all()
                reaped = False
                try:
                    reaped = bool(worker.kill())
                finally:
                    if reaped:
                        with self._cond:
                            self._retiring_workers.discard(worker)
                            self._cond.notify_all()
                continue
            slot_held = True
            try:
                if self._closed:
                    raise Failure("pool_closed")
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
                kill_now = False
                with self._cond:
                    if self._closed:
                        slot_held = False
                        if self._active_slots > 0:
                            self._active_slots -= 1
                        self._retiring_workers.add(new_worker)
                        self._cond.notify_all()
                        kill_now = True
                    else:
                        self._active_workers.add(new_worker)
                        self.spawned_total += 1
                        if not self.solver_version:
                            self.solver_version = new_worker.version
                            self.partition_key = _pool_partition_key(
                                self.resolved_solver, self.solver_version, self.policy
                            )
                if kill_now:
                    reaped = False
                    try:
                        reaped = bool(new_worker.kill())
                    finally:
                        if reaped:
                            with self._cond:
                                self._retiring_workers.discard(new_worker)
                                self._cond.notify_all()
                    raise Failure("pool_closed")
                return new_worker
            except BaseException:
                if slot_held:
                    with self._cond:
                        if self._active_slots > 0:
                            self._active_slots -= 1
                        self._cond.notify_all()
                raise

    def _retire_unreaped_fallbacks(self, procs):
        if not procs:
            self._release(None, False)
            return
        reaped_now = []
        still_alive = []
        for proc in procs:
            if proc.poll() is not None:
                reaped_now.append(proc)
            else:
                still_alive.append(proc)
        for proc in reaped_now:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        with self._cond:
            for proc in reaped_now:
                self._active_fallback_procs.discard(proc)
            for proc in still_alive:
                self._active_fallback_procs.discard(proc)
                self._retiring_fallback_procs.add(proc)
            if self._active_slots > 0:
                self._active_slots -= 1
            self._cond.notify_all()

    def _run_with_fallback_tracking(self, fn):
        tracked = []

        def _reg(proc):
            if not self._register_fallback_proc(proc):
                return False
            tracked.append(proc)
            return True

        def _unreg(proc):
            self._unregister_fallback_proc(proc)
            if proc in tracked:
                tracked.remove(proc)

        try:
            return fn(_reg, _unreg)
        finally:
            self._retire_unreaped_fallbacks(tracked)

    def _register_fallback_proc(self, proc):
        with self._lock:
            if self._closed:
                return False
            self._active_fallback_procs.add(proc)
            return True

    def _unregister_fallback_proc(self, proc):
        with self._lock:
            self._active_fallback_procs.discard(proc)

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

        Scripts containing verdict-spoofing/unapproved commands (including `(echo ...)`)
        are rejected outright. Scripts using `(reset)`/`(exit)`/`:global-declarations`
        with valid `(check-sat)` counts fall back to bounded, admitted one-shot execution.
        """
        start = time.monotonic()
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= MAX_MS:
            return dict(
                status="solver_error", verdict="solver_error", payload="", reason="",
                elapsed_ms=0, mode="pool", fallback_reason="",
                worker_id=None, solver_version=self.solver_version, error_msg="invalid timeout",
            )
        deadline = start + timeout_ms / 1000.0
        eff_cancel = self._effective_cancel(cancelled)
        mode, reason_detail = classify_smt2_script(smt2, expected_verdicts=expected_verdicts)
        if mode == "reject":
            with self._lock:
                self.rejected_total += 1
            return dict(
                status="solver_error", verdict="rejected", payload="", reason=reason_detail,
                elapsed_ms=int((time.monotonic() - start) * 1000),
                mode="rejected", fallback_reason=reason_detail,
                worker_id=None, solver_version=self.solver_version,
                error_msg=f"rejected unsafe SMT script: {reason_detail}",
            )

        if not self.resolved_solver:
            return dict(
                status="solver_error", verdict="solver_error", payload="", reason="solver_unavailable",
                elapsed_ms=int((time.monotonic() - start) * 1000),
                mode=mode, fallback_reason=reason_detail if mode == "oneshot_fallback" else "",
                worker_id=None, solver_version=self.solver_version,
                error_msg="solver unavailable",
            )

        if mode == "pool" and not self.persistent_supported:
            mode = "oneshot_fallback"
            reason_detail = "persistent_unsupported"

        if mode == "oneshot_fallback":
            acquired = False
            try:
                self._acquire(deadline, eff_cancel, take_idle=False)
                acquired = True
                with self._lock:
                    self.fallback_total += 1
                return self._run_with_fallback_tracking(
                    lambda reg, unreg: _run_oneshot_smt2(
                        self.resolved_solver, smt2, deadline=deadline,
                        need_model=need_model, expected_verdicts=expected_verdicts,
                        max_output_bytes=self.max_output_bytes, cancelled=eff_cancel,
                        fallback_reason=reason_detail,
                        register_proc=reg,
                        unregister_proc=unreg,
                    )
                )
            except Failure as exc:
                r = str(exc)
                status = "timeout" if r == "timeout" else "solver_error"
                return dict(
                    status=status, verdict=r, payload="", reason=r,
                    elapsed_ms=int((time.monotonic() - start) * 1000),
                    mode="oneshot_fallback", fallback_reason=reason_detail,
                    worker_id=None, solver_version=self.solver_version, error_msg=r,
                )

        acquired = False
        worker = None
        reusable = False
        if not self.persistent_supported:
            self._acquire(deadline, eff_cancel, take_idle=False)
            with self._lock:
                self.fallback_total += 1
            return self._run_with_fallback_tracking(
                lambda reg, unreg: _run_oneshot_session(
                    self.resolved_solver,
                    operation,
                    deadline,
                    eff_cancel,
                    max_output_bytes=self.max_output_bytes,
                    register_proc=reg,
                    unregister_proc=unreg,
                )
            )
        try:
            worker = self._acquire_worker(deadline, eff_cancel)
            acquired = True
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

            payload = worker._supervise_io(_exchange, deadline, eff_cancel)
            # Synchronize stderr poisoning check BEFORE accepting or returning any verdict.
            if worker.check_poisoned():
                reusable = False
                stderr_detail = worker.stderr_text()
                return dict(
                    status="solver_error", verdict="solver_error", payload="",
                    reason="stderr_poisoned",
                    elapsed_ms=int((time.monotonic() - start) * 1000),
                    mode="pool", fallback_reason="",
                    worker_id=worker.worker_id, solver_version=worker.version,
                    error_msg=f"unsolicited stderr poisoned worker: {stderr_detail[:512]}",
                )
            status, verdict, reason, err = validate_smt_response(
                payload, need_model=need_model, expected_verdicts=expected_verdicts
            )
            if worker.check_poisoned():
                reusable = False
                stderr_detail = worker.stderr_text()
                return dict(
                    status="solver_error", verdict="solver_error", payload="",
                    reason="stderr_poisoned",
                    elapsed_ms=int((time.monotonic() - start) * 1000),
                    mode="pool", fallback_reason="",
                    worker_id=worker.worker_id, solver_version=worker.version,
                    error_msg=f"unsolicited stderr poisoned worker: {stderr_detail[:512]}",
                )
            elapsed_ms = int((time.monotonic() - start) * 1000)
            if status in ("proved", "failed", "unknown"):
                worker.completed += 1
                reusable = True
                with self._lock:
                    self.completed_total += 1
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
            if acquired:
                self._release(worker, reusable)

    def run_session(self, operation, timeout_ms, cancelled=None, *, rlimit=0, seed=0):
        """Run an incremental BMC push/pop Session inside one leased obligation."""
        deadline = time.monotonic() + timeout_ms / 1000.0
        eff_cancel = self._effective_cancel(cancelled)
        acquired = False
        worker = None
        reusable = False
        if not self.persistent_supported:
            self._acquire(deadline, eff_cancel, take_idle=False)
            with self._lock:
                self.fallback_total += 1
            return self._run_with_fallback_tracking(
                lambda reg, unreg: _run_oneshot_session(
                    self.resolved_solver,
                    operation,
                    deadline,
                    eff_cancel,
                    max_output_bytes=self.max_output_bytes,
                    register_proc=reg,
                    unregister_proc=unreg,
                )
            )
        try:
            worker = self._acquire_worker(deadline, eff_cancel)
            acquired = True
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

            version, result = worker._supervise_io(_run, deadline, eff_cancel)
            if worker.check_poisoned():
                reusable = False
                raise Failure("solver_error")
            worker.completed += 1
            reusable = True
            with self._lock:
                self.completed_total += 1
            return version, result
        finally:
            if worker is not None:
                worker.set_budget(None)
            if acquired:
                self._release(worker, reusable)

    def shutdown(self, wait_timeout=5.0):
        # Compute deadline at VERY entry so synchronous termination is bounded too.
        end = None if wait_timeout is None else time.monotonic() + max(0.0, float(wait_timeout))
        self._shutdown_event.set()
        with self._cond:
            self._closed = True
            idle_workers = list(self._idle)
            self._idle.clear()
            self._retiring_workers.update(idle_workers)
            active_workers = list(self._active_workers)
            retiring_real = [
                w for w in self._retiring_workers
                if isinstance(w, _PoolWorker) and w not in idle_workers
            ]
            active_fallbacks = list(self._active_fallback_procs)
            retiring_fallbacks = list(self._retiring_fallback_procs)
            self._cond.notify_all()
        for worker in idle_workers:
            reaped = False
            try:
                reaped = bool(worker.kill(deadline=end))
            finally:
                if reaped:
                    with self._cond:
                        self._retiring_workers.discard(worker)
                        self._cond.notify_all()
        for worker in retiring_real:
            reaped = False
            try:
                reaped = bool(worker.kill(deadline=end))
            finally:
                if reaped:
                    with self._cond:
                        self._retiring_workers.discard(worker)
                        self._cond.notify_all()
        for worker in active_workers:
            worker.kill(deadline=end)
        for proc in active_fallbacks:
            _kill_process_tree(proc, deadline=end)
        for proc in retiring_fallbacks:
            if _kill_process_tree(proc, deadline=end):
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass
                with self._cond:
                    self._retiring_fallback_procs.discard(proc)
                    self._cond.notify_all()
        while True:
            with self._cond:
                if not (
                    self._active_slots > 0
                    or self._idle
                    or self._retiring_workers
                    or self._active_fallback_procs
                    or self._retiring_fallback_procs
                ):
                    return True
                if end is not None:
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            "SolverPool.shutdown timed out before all workers drained: "
                            f"active={self._active_slots}, idle={len(self._idle)}, "
                            f"retiring={len(self._retiring_workers)}, "
                            f"fallback={len(self._active_fallback_procs)}, "
                            f"retiring_fallback={len(self._retiring_fallback_procs)}"
                        )
                else:
                    remaining = None
                pending_fb = list(self._retiring_fallback_procs)
                pending_rt = [w for w in self._retiring_workers if isinstance(w, _PoolWorker)]
                if not pending_fb and not pending_rt:
                    self._cond.wait(timeout=0.05 if remaining is None else min(remaining, 0.05))
                    continue
            # Retry reaping any newly-transferred retiring entries outside _cond
            # so a concurrent transfer of an already-reaped proc drains cleanly.
            progressed = False
            for proc in pending_fb:
                if proc.poll() is not None or _kill_process_tree(proc, deadline=end):
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        if pipe is not None:
                            try:
                                pipe.close()
                            except OSError:
                                pass
                    with self._cond:
                        self._retiring_fallback_procs.discard(proc)
                        self._cond.notify_all()
                    progressed = True
            for worker in pending_rt:
                if worker.kill(deadline=end):
                    with self._cond:
                        self._retiring_workers.discard(worker)
                        self._cond.notify_all()
                    progressed = True
            if not progressed:
                with self._cond:
                    wait_for = 0.05 if end is None else max(0.0, min(end - time.monotonic(), 0.05))
                    if wait_for > 0:
                        self._cond.wait(timeout=wait_for)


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
