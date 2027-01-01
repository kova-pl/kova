"""Independent AArch64 program oracle and optional live M1 differential."""
from itertools import zip_longest
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
STACKLESS = ROOT / "runtime" / "coro" / "stackless.kova"
RUNNING_REARM = "if next == NOTIFIED { sl_notify(task); return }"
FAMILIES = {
    # state, data, negative variant, successful handoff, stale observation
    "lazy": ("ready", "value", "relaxed", "1:X3=1", "1:X4=0"),
    "byte": ("tail", "payload", "relaxed", "1:X3=1", "1:X4=0"),
    "drop": ("refs", "payload", "no_fence", r"0:X4=2 /\ 1:X4=1", "1:X5=0"),
    "park": ("wake", "cancel", "reordered", r"0:X3=0 /\ 1:X3=1", "1:X4=0"),
}
# Architectural instruction words, checked against llvm-mc -triple=aarch64 -mattr=+lse.
WORDS = {
    "LDAR X3,[X1]": 0xC8DFFC23, "STLR X3,[X1]": 0xC89FFC23,
    "LDAR W3,[X1]": 0x88DFFC23, "LDAR W4,[X2]": 0x88DFFC44,
    "CASAL W3,W4,[X1]": 0x88E3FC24, "DMB ISH": 0xD5033BBF,
    "LDADDL X3,X4,[X1]": 0xF8630024,
}


def read(path):
    with path.open(encoding="utf-8", newline="\n") as stream:
        return stream.read()


def programs(family, ordered):
    if family == "drop":
        release = ["MOV X3,#-1", "LDADDL X3,X4,[X1]"]
        fence = ["DMB ISH"] if ordered else []
        return ["MOV X5,#1", "STR X5,[X2]", *release], [*release, *fence, "LDR X5,[X2]"]
    if family == "park":
        publish = ["STR W4,[X2]", "CASAL W3,W4,[X1]"]
        if not ordered:
            publish.reverse()
        return ["MOV W3,#0", "MOV W4,#1", *publish], ["LDAR W3,[X1]", "LDAR W4,[X2]"]
    store, load = ("STLR", "LDAR") if ordered else ("STR", "LDR")
    return ["MOV X3,#1", "STR X3,[X2]", store + " X3,[X1]"], [load + " X3,[X1]", "LDR X4,[X2]"]


def encode(op):
    # A64 fixed opcode bits plus Rs, Rn and Rt. Match the complete operand form.
    if op == "DMB ISH":
        return 0xD50330BF | (11 << 8)
    match = re.fullmatch(r"(LDAR|STLR) ([WX])(\d+),\[X(\d+)\]", op)
    if match:
        name, width, rt, rn = match.groups()
        base = 0x88DFFC00 if name == "LDAR" else 0x889FFC00
        return base | ((width == "X") << 30) | (int(rn) << 5) | int(rt)
    match = re.fullmatch(r"(CASAL W|LDADDL X)(\d+),([WX])(\d+),\[X(\d+)\]", op)
    if match and match[1][-1] == match[3]:
        base = 0x88E0FC00 if match[1] == "CASAL W" else 0xF8600000
        return base | (int(match[2]) << 16) | (int(match[5]) << 5) | int(match[4])
    raise ValueError(op)


def check_report(row, report):
    name = re.escape(Path(row["file"]).stem)
    report = report.replace("Flag Shareability-argument-for-DMB-is-deprecated\n", "")
    match = re.fullmatch(
        rf"Test {name} Allowed\nStates (\d+)\n((?:[^\n]+;\n)+)(Ok|No)\n"
        r"Witnesses\nPositive: (\d+) Negative: (\d+)\nCondition (.+)\n"
        rf"Observation {name} (Never|Sometimes) (\d+) (\d+)\n"
        rf"Time {name} [\d.]+\nHash=[a-f0-9]{{32}}\n*", report)
    if not match:
        raise ValueError("malformed or mismatched report")
    count, lines, answer, pos, neg, query, verdict, yes, no = match.groups()
    states = [frozenset(line[:-1].split("; ")) for line in lines.splitlines()]
    premise = set(row["premise"].split(" /\\ "))
    predicate = set(row["predicate"][8:-1].split(" /\\ "))
    hits = sum(predicate <= state for state in states)
    expected = "Never" if row["expected"] == "Forbid" else "Sometimes"
    if (query != row["predicate"] or int(count) != len(states)
            or len(set(states)) != len(states)
            or not any(premise <= state for state in states)
            or (pos, neg) != (yes, no) or int(pos) < hits or int(neg) < len(states) - hits
            or bool(hits) != bool(int(pos)) or hits == len(states)
            or answer != ("Ok" if hits else "No")
            or verdict != ("Sometimes" if hits else "Never") or verdict != expected):
        raise ValueError("contradictory verdict or unreachable handoff")
    return set(states)


def outcomes(matrix, verdict):
    return {frozenset(f"{key}={value}" for key, value in zip(matrix["registers"], values, strict=True))
            for values in matrix[verdict]}


class HerdTests(unittest.TestCase):
    def test_matrix(self):
        manifest = json.loads(read(HERE / "manifest.json"))
        matrix = json.loads(read(HERE / "matrix.json"))
        self.assertEqual(matrix.keys(), FAMILIES.keys())
        self.assertEqual(manifest["architecture"], "AArch64")
        self.assertEqual(manifest["model"], "aarch64.cat")
        rows = {row["file"]: row for row in manifest["cases"]}
        self.assertEqual(len(rows), len(manifest["cases"]))
        self.assertEqual(set(rows), {path.name for path in HERE.glob("*.litmus")})
        instructions = set()
        executable = os.environ.get("HERD7") or shutil.which("herd7")
        for family, (state, data, control, premise, stale) in FAMILIES.items():
            sound = outcomes(matrix[family], "Forbid")
            broken = outcomes(matrix[family], "Allowed")
            handoff = frozenset(premise.split(" /\\ "))
            # The unsuccessful handoff has two possible payload values.
            # The control additionally permits stale data on success.
            if family == "drop":
                missed = {"0:X4=1", "1:X4=2"}
            else:
                missed = (handoff - {"1:X3=1"}) | {"1:X3=0"}
            payload = stale.split("=")[0]
            all_states = {frozenset(keys | {f"{payload}={v}"})
                          for keys in (handoff, missed) for v in (0, 1)}
            self.assertEqual(broken, all_states)
            self.assertEqual(sound, all_states - {handoff | {stale}})
            for label, states in (("Forbid", sound), ("Allowed", broken)):
                self.assertEqual(len(matrix[family][label]), len(states))
            for variant in ("ordered", control):
                name = f"{family}_{variant}"
                with self.subTest(name=name):
                    ordered = variant == "ordered"
                    row = rows.pop(name + ".litmus")
                    predicate = f"exists ({premise} /\\ {stale})"
                    self.assertEqual(row, dict(file=name + ".litmus", family=family,
                                               expected="Forbid" if ordered else "Allowed",
                                               premise=premise, predicate=predicate))
                    path = HERE / row["file"]
                    typ = "int" if family == "park" else "int64_t"
                    initial = 2 if family == "drop" else 0
                    lines = [f"AArch64 {name}", "{", f"{typ} {state}={initial}; {typ} {data}=0;",
                             f"0:X1={state}; 0:X2={data};", f"1:X1={state}; 1:X2={data};", "}", "P0 | P1 ;"]
                    p0, p1 = programs(family, ordered)
                    for left, right in zip_longest(p0, p1, fillvalue=""):
                        lines.append(f"{left} | {right} ;")
                    self.assertEqual([line.split() for line in read(path).splitlines()],
                                     [line.split() for line in lines + [predicate]])
                    instructions.update(op for op in p0 + p1 if op.split()[0] not in {"MOV", "STR", "LDR"})
                    if executable:
                        run = subprocess.run([executable, "-cat", manifest["model"], path.as_posix()],
                                             capture_output=True, encoding="utf-8", timeout=45)
                        self.assertEqual(run.returncode, 0, run.stderr)
                        self.assertEqual(check_report(row, run.stdout), sound if ordered else broken)
        self.assertFalse(rows)
        self.assertEqual({op: encode(op) for op in instructions}, WORDS)

    def test_report_controls(self):
        row = dict(file="probe.litmus", premise="1:X3=1", expected="Forbid",
                   predicate=r"exists (1:X3=1 /\ 1:X4=0)")
        report = ("Test probe Allowed\nStates 1\n1:X3=1; 1:X4=1;\nNo\nWitnesses\n"
                  "Positive: 0 Negative: 1\nCondition " + row["predicate"] +
                  "\nObservation probe Never 0 1\nTime probe 0.01\nHash=" + "0" * 32)
        check_report(row, report)
        for invalid in (report * 2, report.replace("1:X3=1;", "1:X3=0;"),
                        report.replace("Never 0", "Sometimes 1")):
            with self.assertRaises(ValueError):
                check_report(row, invalid)

    def assert_scheduler_order(self, lines):
        # Cancellation excludes destroying tasks; RUNNING wakes coalesce into NOTIFIED.
        text = "\n".join(lines)
        anchors = [
            "fn sl_wake_locked(",
            "let next = wake_decision(state)",
            "if next == state { return }",
            "sl_detach_parked_locked(sched, task)",
            "let destroying = atomic_load_u8(task + T_DESTROYING, .Acquire) != 0",
            "if destroying { sl_ready_push(sched, task) }",
            "else { kova_obs_ready(sched, task, reason) }",
            "fn sl_wait_wake_cancel(",
            "sl_lock(sched)",
            "if atomic_load_u8(task + T_DESTROYING, .Acquire) == 0 && (state == RUNNING || state == IDLE)",
            "sl_wake_locked(sched, task, 1)",
            "sl_unlock(sched)",
            "fn sl_wait_wake_gen(",
            "if task == 0 || expected_gen == 0 { return 0 }",
            "sl_lock(sched)",
            "if status == CANCEL_WAKE_STATUS",
            "let park_kind =",
            "let action = park_decision(state, park_kind, waiting, sl_read[bool](task, T_TIMER_ARMED))",
            "if action == 1 {",
            "sl_ready_push(sched, task)",
            "atomic_store_u32(task + T_STATE, IDLE, .Release)",
            "sl_wait_link(sched, task)",
        ]
        for anchor in anchors:
            before, found, text = text.partition(anchor)
            self.assertTrue(found, (STACKLESS, anchor))
            if anchor == "let destroying = atomic_load_u8(task + T_DESTROYING, .Acquire) != 0":
                self.assertIn("    " + RUNNING_REARM, before.splitlines(), "NOTIFIED")

    def test_missing_running_rearm(self):
        lines = read(STACKLESS).splitlines()
        lines.remove("    " + RUNNING_REARM)
        with self.assertRaisesRegex(AssertionError, "NOTIFIED"):
            self.assert_scheduler_order(lines)

    def test_source_order(self):
        self.assert_scheduler_order(read(STACKLESS).splitlines())
        sources = {
            "std/sync/locks.kova": ["self.state.ready.address), .Acquire", "pub fn get_or_init(",
                                    "slot.cell.set(Some(value))", "self.state.ready.address), 1, .Release",
                                    "return self.once.get_or_init(self.init)"],
            "std/sync/arc.kova": ["self.slot.word(), -1, .AcqRel", "if previous == 1", "self.slot.destroy(true)"],
            "std/collections/cmap/swap_box.kova": ["(slot + 8), -1, SWAP_SEQ_CST",
                                                   "(previous + 8), SWAP_SEQ_CST) } != 0"],
            "std/sync/byte_channel.kova": ["ptr_store[T](self.payload_address(address)", "state.tail = address",
                                           "keel_sync_resource_publish(gate, owner, 0)", "pub fn try_recv(",
                                           "keel_sync_resource_lock(owner)", "self.take_node_payload(address)"],
            "runtime/native/rt_stackless_park.c": ["&ctx->canceled, memory_order_acquire",
                                                   "keel_task_ctx_notify_canceled(ctx)",
                                                   "kova_sl_wait_wake(ctx->sched_task_view, SL_CANCEL_WAKE_STATUS)"],
            "runtime/native/rt_stackless_pal.c": ["atomic_exchange_explicit(&ctx->canceled, 1u, memory_order_seq_cst)",
                                                  "atomic_load_explicit(&ctx->cold, memory_order_seq_cst)",
                                                  "keel_cancel_notify_task(NULL, &cold->task_cancel)",
                                                  "atomic_compare_exchange_strong_explicit(&ctx->cold, &expected, fresh",
                                                  "sl_sync_cold_cancel(ctx, cold, memory_order_seq_cst)"],
        }
        for path, anchors in sources.items():
            text = read(ROOT / path)
            for anchor in anchors:
                _, found, text = text.partition(anchor)
                self.assertTrue(found, (path, anchor))
