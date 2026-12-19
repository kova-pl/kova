"""Per-task affinity survives nested calls, timer rearming and cache reuse."""

import os
from pathlib import Path
import re
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
TIMER = (ROOT / "tests/v051_carriers/timer.kova").read_text()
TRACE = re.compile(r"kova-frame event=(enter|pending|complete|destroy) "
                   r"handle=(0x[0-9a-f]+) header=(0x[0-9a-f]+) pc=(\d+) tid=(\d+)")


def worker_program(bound):
    decl = ("@thread_bound\n" if bound else "") + """struct Token { value: i64 }
struct Record[T] { item: T }

fn make(id: i64) -> Record[Token] {
    return Record[Token] { item: Token { value: id } }
}

"""
    # No capture crosses admission. The token originates inside the task.
    return (TIMER.replace("fn timed(", decl + "fn timed(")
            .replace("let mut value = id", "let token = make(id)\n    let mut value = id")
            .replace("id + 12", "token.item.value + 12"))


def migrations(trace):
    parked = {}
    moves = edges = 0
    for line in trace.splitlines():
        if not line.startswith("kova-frame"):
            continue
        row = TRACE.fullmatch(line)
        assert row, line
        event, handle, header, pc, tid = row.groups()
        if event == "pending":
            assert handle not in parked
            parked[handle] = (header, pc, tid)
        if event == "enter" and handle in parked:
            old_header, old_pc, old_tid = parked.pop(handle)
            assert (old_header, old_pc) == (header, pc)
            moves += old_tid != tid
            edges += 1
    assert not parked and edges >= 32 * 8
    return moves


@pytest.mark.parametrize("opt", [0, 2])
def test_pin_only_activations_with_affine_values(tmp_path, opt):
    src, exe = tmp_path / "main.kova", tmp_path / "frames"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
    env.update(KEEL_GLOBAL_CACHE_DIR=str(tmp_path / "cache"), KEEL_CGU_CACHE="1",
               KEEL_FRONTEND_CACHE="1", KEEL_NOOP_FASTPATH="0", KEEL_CGU_JOBS="1",
               KEEL_STD_DIR=str(ROOT / "std"), KOVA_STD_DIR=str(ROOT / "std"))
    for bound in (False, True, False):
        src.write_text(worker_program(bound))
        result = subprocess.run([KOVA, "build", src, "--verify-llvm", f"--opt={opt}",
                                 "--coro-mode=stackless", "-o", exe], cwd=tmp_path,
                                env=env, text=True, capture_output=True, timeout=180)
        assert result.returncode == 0, result.stderr
        for mode in ("local", "4"):
            run = subprocess.run([exe], env=dict(env, KOVA_TEST_CARRIERS=mode, KOVA_FRAME_TRACE="1"),
                                 text=True, capture_output=True, timeout=45)
            assert run.returncode == 42, run.stderr[-600:]
            assert run.stdout.splitlines()[-1:] == ["drained"]
            moves = migrations(run.stderr)
            assert (moves == 0) == (bound or mode == "local"), (bound, mode, moves)


def test_cancel_keeps_caller_pin_in_nested_timer(tmp_path):
    # The leaf has no affine value and must still resume on the caller's
    # carrier. Reuse the real cancellation trace with a second caller frame.
    src, exe = tmp_path / "main.kova", tmp_path / "cancel"
    source = (ROOT / "tests/v051_carriers/cancel.kova").read_text()
    original = "assert(manager.spawn(move || { parked(reactor, n) }).is_ok())"
    assert original in source
    source = source.replace(original, original.replace("parked(", "pinned("))
    src.write_text(source.replace("fn main()", """@thread_bound
struct Ticket { id: i64 }
fn pinned(reactor: i64, n: i64) {
    let ticket = Ticket { id: n }
    parked(reactor, n)
    assert_eq(ticket.id, 41)
}

fn main()"""))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
    env.update(KEEL_GLOBAL_CACHE_DIR=str(tmp_path / "cache"), KEEL_CGU_CACHE="0",
               KEEL_FRONTEND_CACHE="0", KEEL_CGU_JOBS="1",
               KEEL_STD_DIR=str(ROOT / "std"), KOVA_STD_DIR=str(ROOT / "std"))
    result = subprocess.run([KOVA, "build", src, "--verify-llvm", "--opt=2",
                             "--coro-mode=stackless", "-o", exe], cwd=tmp_path,
                            env=env, text=True, capture_output=True, timeout=180)
    assert result.returncode == 0, result.stderr
    for _ in range(8):
        run = subprocess.run([exe], env=dict(env, KOVA_TEST_CARRIERS="4", KOVA_FRAME_TRACE="1"),
                             text=True, capture_output=True, timeout=45)
        assert run.returncode == 42, run.stderr[-600:]
        assert run.stdout.splitlines()[1:] == ["cancel requested", "canceled", "drained"]
        rows = TRACE.findall(run.stderr)
        assert any(event == "pending" for event, *_ in rows)
        assert any(event == "destroy" for event, *_ in rows)
        assert len({row[-1] for row in rows}) == 1, run.stderr
