"""Check the actual std providers and counterexamples in private std copies."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

if __package__:
    from . import exit_proofs
else:
    import exit_proofs


ROOT = Path(__file__).resolve().parents[3]
KOVA = Path(os.environ["KOVA_BIN"]).resolve()
Z3 = os.environ.get("Z3_BIN") or shutil.which("z3")

# Each production transition must emit a postcondition and a satisfiable
# premise check. Ghost declarations alone do not cause verification.
MODELS = "contracts/manager_models"
PROVIDERS = {
    MODELS: {"arena_allocate", "arena_reclaim", "dma_cancel", "dma_finish",
             "pool_stale_step", "pool_release", "pool_reissue", "limit_empty", "limit_acquire",
             "limit_publish", "limit_cancel", "limit_release",
             "debt_empty", "debt_issue", "debt_rotate", "queue_retirement",
             "debt_settle", "debt_destroy", "scope_reserve", "scope_initialize",
             "scope_commit", "scope_cancel", "scope_abandon", "scope_complete",
             "scope_close", "scope_drain_permit", "scope_drain_child", "scope_drain", "scope_exit", "scope_dispatch_exit"},
    "contracts/manager_lemmas": {"can_advance", "reserve_slot", "return_slot", "can_enter"},
    "mem/region_core": {"activate", "advance", "growth", "padding", "chunk", "valid_ref", "release_bytes"},
    "mem/scope_arena": {"scope_rewind", "scope_invalidate"},
    "mem/handle_core": {"recycle", "occupied", "add_reader", "add_writer", "owns_lease"},
    "task/task": {"scope_handoff", "drop_unclaimed"},
    "task/debt_ticket": {"fits", "charge_amount", "discharge_amount", "rotate_debt"},
    "io/manager_transfer": {"dma_matches", "dma_return_pin"},
}

# Change the implementation only. No new premise or weakened specification
# is injected into the copied source.
MUTANTS = [
    (MODELS, "arena_allocate", "a.allocations.insert(id)", "a.allocations.remove(id)"),
    (MODELS, "arena_reclaim", "a.ledger_charge -= returned", "a.ledger_charge -= 0"),
    (MODELS, "dma_cancel", "d.waiter_attached = false", "d.waiter_attached = true"),
    (MODELS, "dma_finish", "d.pinned = d.waiter_attached", "d.pinned = true"),
    (MODELS, "scope_reserve", "n.charged.insert(id)", "n.charged.remove(id)"),
    (MODELS, "scope_initialize", "n.initialized.insert(id)", "n.initialized.remove(id)"),
    (MODELS, "scope_commit", "n.child_ids.insert(id)", "n.child_ids.remove(id)"),
    (MODELS, "scope_cancel", "n.dropped.insert(id)", "n.dropped.remove(id)"),
    (MODELS, "scope_abandon", "n.charged.remove(id)", "n.charged.insert(id)"),
    (MODELS, "scope_complete", "n.borrowed_envs.remove(id)", "n.borrowed_envs.insert(id)"),
    (MODELS, "scope_close", "n.admission_open = false", "n.admission_open = true"),
    (MODELS, "scope_drain", "n.cancel_settled = s.cancel_requested", "n.cancel_settled = false"),
    (MODELS, "scope_drain_permit", "return scope_abandon(s, id)", "return s"),
    (MODELS, "scope_drain_child", "return scope_complete(s, id, claimed)", "return s"),
    (MODELS, "scope_exit", "return scope_drain(closed)", "return closed"),
    (MODELS, "scope_dispatch_exit", "scope_drain_child(closed, id, !abnormal)", "scope_drain_child(closed, id, true)"),
    (MODELS, "debt_empty", "n.generation = 1", "n.generation = 0"),
    (MODELS, "debt_issue", "n.live_tickets.insert(id)", "n.live_tickets.remove(id)"),
    (MODELS, "debt_rotate", "n.outstanding = 0", "n.outstanding = 1"),
    (MODELS, "queue_retirement", "n.queued_retirements.insert(id)", "n.queued_retirements.remove(id)"),
    (MODELS, "debt_settle", "n.live_tickets.remove(id)", "n.live_tickets.insert(id)"),
    (MODELS, "debt_destroy", "return d.outstanding == 0", "return d.outstanding != 0"),
    (MODELS, "limit_empty", "n.reserved = 0", "n.reserved = 1"),
    (MODELS, "limit_acquire", "n.reserved_ids.insert(id)", "n.reserved_ids.remove(id)"),
    (MODELS, "limit_publish", "n.reserved_ids.remove(id)", "n.reserved_ids.insert(id)"),
    (MODELS, "limit_cancel", "n.reserved -= 1", "n.reserved -= 0"),
    (MODELS, "limit_release", "n.published.remove(id)", "n.published.insert(id)"),
    (MODELS, "pool_stale_step", "if current == 0 { return 0 }", "if current == 0 { return 1 }"),
    (MODELS, "pool_release", "pool_stale_step(current, current, true)", "current"),
    (MODELS, "pool_reissue", "p.free.remove(i)", "p.free.insert(i)"),
    ("mem/region_core", "growth", "return 262144", "return 65536"),
    ("mem/region_core", "chunk", "return bytes + (alignment - 1)", "return bytes"),
    ("mem/region_core", "activate", "return active + size", "return active"),
    ("mem/region_core", "padding", "wrapping_sub(address)", "wrapping_add(address)"),
    ("mem/region_core", "advance", "return pad + bytes", "return bytes"),
    ("mem/region_core", "release_bytes", "return charged - returned", "return 0"),
    ("mem/region_core", "valid_ref", "return current != 0 &&", "return"),
    ("mem/scope_arena", "scope_rewind", "state.completed_used = 0", "state.completed_used = 1"),
    ("mem/scope_arena", "scope_invalidate", "state.alive = false", "state.alive = true"),
    ("contracts/manager_lemmas", "can_advance", "return issued != 0 &&", "return"),
    ("mem/handle_core", "occupied", "4294967296 | generation", "generation"),
    ("mem/handle_core", "recycle", "4294967295 { return 0 }", "4294967295 { return 1 }"),
    ("mem/handle_core", "add_reader", "return flags + 4", "return flags"),
    ("mem/handle_core", "add_writer", "if flags == 1", "if flags != 0"),
    ("mem/handle_core", "owns_lease", "issuer == owner", "issuer != owner"),
    ("task/task", "scope_handoff", "children.handle = 0", "children.handle = 1"),
    ("task/task", "drop_unclaimed", "return initialized && !claimed", "return initialized"),
    ("contracts/manager_lemmas", "reserve_slot", "return available - 1", "return available"),
    ("contracts/manager_lemmas", "return_slot", "return available + 1", "return available"),
    ("contracts/manager_lemmas", "can_enter", "return users <=", "return users <"),
    ("task/debt_ticket", "charge_amount", "v.outstanding += amount", "v.outstanding += 0"),
    ("task/debt_ticket", "discharge_amount", "v.retired_outstanding -= amount", "v.retired_outstanding -= 0"),
    ("task/debt_ticket", "rotate_debt", "v.outstanding = 0", "v.outstanding = 1"),
    ("task/debt_ticket", "fits", "if amount == 0 || serial", "if serial"),
    ("io/manager_transfer", "dma_matches", "return receipt == operation", "return receipt != operation"),
    ("io/manager_transfer", "dma_return_pin", "return !cancelled && !waiter_gone", "return !cancelled"),
]


# Each deletion targets a unique site in the production input, before
# projection. Multiple mutants for a function run as independent copies.
EXITS = {
    "task_exit": ("task/task", exit_proofs.task_exit, [
        "drain_and_destroy_scope(guard)",
        "drain_and_destroy_scope(context_address)",
        "__free_state(guard)",
        "keel_vthread_scope_destroy(guard.scope)",
    ]),
    "pool_slot": ("mem/object_pool", exit_proofs.pool_slot, [
        ("fn clear(", "self.bump_and_recycle(idx)"),
        "drop(move item)",
    ]),
    "pool_exit": ("mem/object_pool", exit_proofs.pool_exit, [
        "pool.release_storage()",
        "(*remaining).clear()",
        "(*remaining).release_storage()",
        "pool.clear()",
        ("fn release_storage(", "__ledger_raw_release(self.ledger)"),
    ]),
    "arena_exit": ("mem/scope_arena", exit_proofs.arena_exit, [
        "scope_state_destroy_storage(self.state)",
        ("Drop for ScopeArena ", "scope_state_destroy_storage(unsafe { ptr.from_addr[*mut ScopeArenaState](st_addr) })"),
        "keel_cleanup_register_owned(guard_node, destroy_cb, builtin.addr(self.state))",
    ]),
    "arena_unwind": ("mem/scope_arena", lambda s: exit_proofs.arena_exit(s, outer=True), [
        "scope_state_destroy_storage(state)",
        "scope_arena_drop_unwind(unsafe { ptr.from_addr[*mut ScopeArenaState](st_addr) })",
    ]),
    "dma_exit": ("io/transfer", exit_proofs.dma_exit, [
        ("fn complete(move self,", "(move buffer).drop()"),
        ("fn complete(move self,", "__free_state(node)"),
        "self.phase = DmaTransferState.OrphanedCanceling",
    ]),
    "orphan_exit": ("io/transfer", lambda s: exit_proofs.dma_exit(s, orphan=True), [
        "drop(move owner)",
        "dma_unlink_claimed(node)",
        "dma_abandon(self.node)",
    ]),
    "worker_exit": ("task/task", exit_proofs.worker_exit, [
        ("fn run_task(", "limit_release_held(limiter)"),
        ("fn run_task_always(", "defer __free_state(address)"),
    ]),
    "reserve_exit": ("task/task", exit_proofs.reserve_exit, [
        "limit_release_reserved(state)",
    ]),
    "permit_exit": ("task/task", exit_proofs.permit_exit, [
        "release_permit(job, true)",
        ("fn abort_permit(", "release_permit(address, false)"),
        "limit_release_held(header.limiter)",
        "else { limit_release_reserved(header.limiter) }",
    ]),
    "cancel_exit": ("task/task", lambda s: exit_proofs.permit_exit(s, cancelled=True), [
        "release_permit_canceled(handle)",
        "limit_commit_reserved(limiter)",
        "defer { if header.limiter != 0 { limit_release_reserved(header.limiter) } }",
    ]),
    "limiter_exit": ("task/task", exit_proofs.limiter_exit, [
        "limit_release_slow(address)",
        ("fn limit_release_slow(", "let next = manager_lemmas.return_slot(avail, max_c) | next_flags"),
        ("fn limit_exit(", "limit_exit_n(address, 1)"),
        "let _ = atomic_fetch_sub_u64(builtin.lossy_to[usize](address + counter_off), 1)",
    ]),
    "ticket_drop": ("task/debt_ticket", exit_proofs.ticket_drop, [
        "if atomic_cmpxchg_i64_relaxed_failure(head, old, self.node, 0, .Release) { return }",
    ]),
    "debt_exit": ("task/debt_ticket", exit_proofs.debt_exit, [
        ("fn destroy(move self)", "reconcile(mut s)"),
        "discharge_amount(mut s.view, amount, retired)",
    ]),
}


# Break the concrete call sites while leaving the proved functions intact.
# Require a specific failed assertion or test result at the witness.
RUNTIME_MUTANTS = [
    ("io/manager_transfer", "let node = dma_take_orphan(receipts[i], key)", "let node: i64 = 0",
     "dma", "orphan_across_workers: retirement failed"),
    ("io/manager_transfer", "let mut node = unsafe { *head }", "let mut node: i64 = 0",
     "dma", "orphan_across_workers: missing completion"),
    ("mem/scope_arena", "scope_rewind(mut *st)", "(*st).completed_used = 0",
     "arena", "(arena_history): assertion failed"),
    ("mem/object_pool", "(*saved).index, (*saved).previous)", "(*saved).index, 3)",
     "pool", "(unwind_borrow): assertion failed"),
    ("mem/blocks", "!__block_slab_claim(self.ctrl_addr)", "true", "pool", "(cow): assertion failed"),
    ("task/task", "if status == -3 { return Err(SpawnErr.UnresolvedPermit) }",
     "if status == -3 { return Ok(void) }", "task", "unresolved: pending reservation reported drained"),
    ("task/debt_ticket", "rotate_debt(mut s.view)", "s.view.revision += 1",
     "task", "conservation: rotation lost retired debt"),
    ("io/transfer", "if self.node != 0 { dma_abandon(self.node) }",
     "if self.node != 0 { let owner = unsafe { ptr_load[DmaOwner](self.node, 0) }; "
     "__free_state(self.node); drop(move owner) }", "dma", "orphaned: abandoned pin released early"),
]


def copy_sources(root):
    shutil.copy2(ROOT / "CMakeLists.txt", root)
    shutil.copytree(ROOT / "std", root / "std")
    for dependency in ("compiler", "runtime"):
        (root / dependency).symlink_to(ROOT / dependency, target_is_directory=True)


def verify(root, module, function=None, *, negative=False):
    source = root / "std" / (module + ".kova")
    args = [KOVA, "verify", "--json", "--solver", Z3]
    if function:
        args.extend(["--fn", function])
    env = dict(os.environ, KOVA_SOURCE_ROOT=str(root), KOVA_STD_DIR=str(root / "std"))
    result = subprocess.run([*args, source], cwd=root, env=env, text=True,
                            capture_output=True, timeout=300)
    if result.returncode != (10 if negative else 0):
        raise AssertionError((module, result.returncode, result.stderr[-800:], result.stdout[-800:]))
    data = json.loads(result.stdout)
    if data["status"] != ("failed" if negative else "proved"):
        raise AssertionError(data["summary"])
    if any(row["status"] not in {"proved", "failed"} for row in data["results"]):
        raise AssertionError(data["summary"])
    return data["results"]


class ProductionTests(unittest.TestCase):
    def check_exits(self, cases, *, negative):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            copy_sources(root)
            module = "contracts/production_exits"
            path = root / "std" / (module + ".kova")
            path.write_text("package std.contracts.production_exits\n" + "".join(cases.values()))
            rows = verify(root, module, negative=negative)
        self.assertEqual(set(cases), {r["function"] for r in rows})
        for name in cases:
            with self.subTest(function=name):
                goals = [r for r in rows if r["function"] == name]
                self.assertTrue(any(r["goal"] == "premise_consistency" and
                                    r["status"] == "proved" for r in goals))
                self.assertTrue(any(r["goal"].startswith("ensures") for r in goals))
                failures = [r for r in goals if r["status"] == "failed"]
                self.assertEqual(bool(failures), negative)
                for failure in failures:
                    self.assertTrue(failure["goal"].startswith("ensures"), failure)
                    self.assertTrue(failure["counterexample"])

    def test_production_exits(self):
        cases = {}
        for name, (provider, project, _) in EXITS.items():
            source = exit_proofs.read_source(ROOT / "std" / (provider + ".kova"))
            cases[name] = project(source)
        self.check_exits(cases, negative=False)

    def test_exit_mutations(self):
        mutants = {}
        for name, (provider, project, deletions) in EXITS.items():
            source = exit_proofs.read_source(ROOT / "std" / (provider + ".kova"))
            self.assertTrue(deletions, name)
            for index, site in enumerate(deletions):
                scope, call = site if isinstance(site, tuple) else (None, site)
                body = exit_proofs.block(source, scope) if scope else source
                self.assertEqual(source.count(body), 1, (name, scope))
                self.assertEqual(body.count(call), 1, (name, call))
                changed = source.replace(body, body.replace(call, ""))
                mutant = f"{name}_skip_{index}"
                mutants[mutant] = project(changed).replace(name, mutant)
        self.check_exits(mutants, negative=True)

    def test_providers(self):
        env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"))
        models = subprocess.run([KOVA, "check", "std/contracts/manager_models.kova"],
                                cwd=ROOT, env=env, text=True, capture_output=True, timeout=300)
        self.assertEqual(models.returncode, 0, models.stderr[-800:])
        for module, functions in PROVIDERS.items():
            with self.subTest(module=module):
                rows = verify(ROOT, module)
                self.assertTrue(rows)
                self.assertTrue(all(row["status"] == "proved" for row in rows))
                for name in functions:
                    goals = {row["goal"] for row in rows if row["function"] == name}
                    self.assertIn("premise_consistency", goals, name)
                    self.assertTrue(any(goal.startswith("ensures") for goal in goals), name)

    def test_ticket_sum(self):
        # Exercise the full fold on symbolic amounts and generations in
        # addition to the arbitrary-serial single-key transition proofs.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            copy_sources(root)
            path = root / "std/contracts/manager_models.kova"
            source = path.read_text() + """
@requires(d.live_tickets.is_empty() && d.serial == 1 && d.issued == 10 && d.discharged == 0)
@requires(d.outstanding == 10 && d.retired_outstanding == 0 && d.capacity == 10)
@requires(d.queued_retirements.is_empty())
@ensures(!debt_conserved(d))
pub fn orphan_debt(d: DebtModel) {}

@requires(d.serial == 1 && debt_conserved(d) && d.live_tickets.contains(1))
@requires(d.queued_retirements.contains(1) == queued && amount == d.amount.get(1))
@requires(generation == d.ticket_generation.get(1))
@ensures(debt_conserved(result) && result.live_tickets.is_empty())
@ensures(result.outstanding == 0 && result.retired_outstanding == 0 && result.issued == result.discharged)
pub fn last_ticket(d: DebtModel, generation: u64, amount: u64, queued: bool) -> DebtModel {
    return debt_settle(d, 1, amount, generation, queued)
}
@requires(d.serial == 0 && debt_conserved(d) && d.generation > 0)
@requires(d.issued == 0 && amount > 0 && amount <= d.target && amount <= d.capacity)
@ensures(debt_conserved(result))
pub fn first_ticket(d: DebtModel, amount: u64) -> DebtModel {
    return debt_issue(d, 1, amount)
}
@requires(d.serial == 1 && debt_conserved(d) && d.live_tickets.contains(1))
@requires(!d.queued_retirements.contains(1))
@ensures(debt_conserved(result))
pub fn pending_ticket(d: DebtModel) -> DebtModel {
    return queue_retirement(d, 1)
}
@requires(d.serial == 1 && debt_conserved(d) && d.generation < 18446744073709551615)
@ensures(debt_conserved(result))
pub fn rotated_ticket(d: DebtModel) -> DebtModel {
    return debt_rotate(d)
}
"""
            path.write_text(source)
            rows = verify(root, MODELS)
            for name in ("first_ticket", "pending_ticket", "rotated_ticket", "last_ticket", "orphan_debt"):
                goals = {r["goal"] for r in rows if r["function"] == name and r["status"] == "proved"}
                self.assertIn("premise_consistency", goals)
                self.assertTrue(any(g.startswith("ensures") for g in goals))
            path.write_text(source.replace("if d.live_tickets.is_empty() { return d.outstanding == 0",
                                           "if d.live_tickets.is_empty() { return true"))
            rows = verify(root, MODELS, "orphan_debt", negative=True)
            self.assertTrue(any(r["goal"].startswith("ensures") and r["status"] == "failed"
                                and r["counterexample"] for r in rows))

    def rejected_call(self, client, function, target, condition):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            copy_sources(root)
            with (root / "std/contracts/manager_models.kova").open("a") as source:
                source.write(client)
            rows = verify(root, MODELS, function, negative=True)
            self.assertTrue(any(r["goal"] == "premise_consistency" and
                                r["status"] == "proved" for r in rows))
            failures = [r for r in rows if r["status"] == "failed"]
            self.assertEqual([r["goal"] for r in failures], ["call_requires_" + target])
            self.assertIn(condition, failures[0]["detail"])
            self.assertTrue(failures[0]["counterexample"])

    def test_late_commit(self):
        self.rejected_call("""
@requires(scope_barrier(s, 0) && s.admission_open && s.spawned == 0 && s.reserved == 0)
@requires(s.child_ids.is_empty() && s.unresolved_permits.is_empty() && !s.dropped.contains(id))
@ensures(result.spawned == 1)
pub fn late(s: TaskScopeModel, id: u64) -> TaskScopeModel {
    let permit = scope_reserve(s, id)
    let closed = scope_close(permit, true)
    let ready = scope_initialize(closed, id)
    return scope_commit(ready, id, false)
}
""", "late", "scope_commit", "s.admission_open")

    def test_duplicate_publication(self):
        self.rejected_call("""
@requires(l.max_concurrent == 2 && l.reserved == 2 && l.held == 0)
@requires(l.reserved_ids.contains(42) && l.reserved_ids.contains(43) && l.published.is_empty())
@ensures(result.held == 2)
pub fn duplicate(l: LimitModel) -> LimitModel {
    let first = limit_publish(l, 42)
    return limit_publish(first, 42)
}
""", "duplicate", "limit_publish", "reserved_ids.contains(id)")

    def test_mutations(self):
        self.assertCountEqual(
            [(module, name) for module, name, _, _ in MUTANTS],
            [(module, name) for module, names in PROVIDERS.items() for name in names],
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            copy_sources(root)
            for module, name, before, after in MUTANTS:
                with self.subTest(function=name):
                    path = root / "std" / (module + ".kova")
                    original = path.read_text()
                    start = original.index("fn " + name + "(")
                    end = original.index("\n}", start)
                    body = original[start:end]
                    self.assertEqual(body.count(before), 1)
                    path.write_text(original[:start] + body.replace(before, after) + original[end:])
                    try:
                        rows = verify(root, module, name, negative=True)
                    finally:
                        path.write_text(original)
                    self.assertEqual({row["function"] for row in rows}, {name})
                    self.assertTrue(any(row["goal"] == "premise_consistency" and
                                        row["status"] == "proved" for row in rows))
                    failures = [row for row in rows if row["status"] == "failed"]
                    self.assertTrue(failures)
                    for row in failures:
                        self.assertTrue(row["goal"].startswith("ensures"), row["goal"])
                        self.assertTrue(row["counterexample"])

    def test_runtime(self):
        env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"))
        for test in sorted(Path(__file__).parent.glob("*_test.kova")):
            with self.subTest(fixture=test.name):
                result = subprocess.run([KOVA, "test", test.resolve()], cwd=ROOT, env=env,
                                        capture_output=True, text=True, timeout=300)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output[-1200:])
                self.assertIn("[PASS]", output)
                if test.name == "dma_test.kova":
                    self.assertIn("[PASS] orphan_across_workers", output)

    def test_runtime_mutations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            copy_sources(root)
            env = dict(os.environ, KOVA_SOURCE_ROOT=str(root), KOVA_STD_DIR=str(root / "std"),
                       KOVA_NO_CACHE="1")
            tests = Path("tests/wave053/mgr_s3")
            shutil.copytree(ROOT / tests, root / tests)
            for module, before, after, fixture, witness in RUNTIME_MUTANTS:
                with self.subTest(module=module):
                    path = root / "std" / (module + ".kova")
                    original = path.read_text()
                    self.assertEqual(original.count(before), 1)
                    path.write_text(original.replace(before, after, 1))
                    test = tests / (fixture + "_test.kova")
                    command = "test"
                    if fixture in {"task", "dma"}:
                        # Keep the diagnostic outside the test runner's trap cleanup.
                        command = "run"
                        function = witness.split(":")[0]
                        main = f"""
fn main() -> i64 {{
    {function}() catch message {{ println(message); return 1 }}
    return 0
}}
"""
                        (root / test).write_text((ROOT / test).read_text() + main)
                    try:
                        result = subprocess.run([KOVA, command, test],
                                                cwd=root, env=env, capture_output=True,
                                                text=True, timeout=300)
                    finally:
                        path.write_text(original)
                    output = result.stdout + result.stderr
                    self.assertNotEqual(result.returncode, 0, output[-800:])
                    self.assertNotIn("error[E", output, output[-800:])
                    if command == "run":
                        self.assertIn(witness, result.stdout.splitlines(), output[-800:])
                    else:
                        self.assertIn("keel runtime trap:", output, output[-800:])
                        self.assertIn(witness, output, output[-800:])


if __name__ == "__main__":
    unittest.main()
