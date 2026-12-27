"""KOV-1958 retained-storage reconciliation.

ContractReplay exercises the deterministic five-state, retirement, transfer and
second-chance contracts. ObservationCompatibility checks ResourceFacts-style
unknown propagation. RealAllocatorEvidence feeds the Kova fixture through the
same oracle and rejects skipped or synthetic coverage.
"""
from dataclasses import replace
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from kov1958_ledger import (
    BackingKey, ContractError, Snapshot, StorageLedger, WorkDelta,
    assert_disjoint_reservations, assert_unique_ownership, model_clock,
    project_obs, validate_global_conservation, validate_handoff,
    validate_reuse, validate_snapshot, validate_transfer_totals,
    validate_transition, validate_work,
)


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).with_name("kov1958_retained_storage.kova")


def sample(**changes):
    scenario = changes.pop("scenario", "page")
    sequence = changes.pop("sequence", 0)
    base = Snapshot(
        scenario, sequence, "initial", "slab",
        BackingKey("page", "one", 1),
        ("domain", "owner", 1, "region"), live_bytes=0, retired_bytes=0,
        reusable_bytes=0, unused_bytes=65, payload_capacity=65,
        metadata_bytes=10, alignment_delta_bytes=5, reserved_bytes=80,
        retired_still_pinned_bytes=0, reclaimable_bytes=0,
        retired_blocked_other_bytes=0, returned_bytes_total=0, evidence="model",
    )
    return replace(base, **changes)


def frame(occupied=True, pinned=False, dirty=False, hot=False):
    return dict(occupied=occupied, pinned=pinned, dirty=dirty, hot=hot)


def validate_replay_transfers(transitions, declared):
    observed = set()
    for scenario, point, source_owner, destination_owner in transitions:
        expected = declared.get((scenario, point))
        if expected is None:
            if source_owner != destination_owner:
                raise ContractError("TRANSFER_ROLLBACK")
            continue
        if (source_owner, destination_owner) != expected:
            raise ContractError("TRANSFER_ROLLBACK")
        observed.add((scenario, point))
    if observed != set(declared):
        raise ContractError("TRANSFER_ROLLBACK")
    return "balanced"


class ContractReplay(unittest.TestCase):
    def test_five_state_partition_and_overhead(self):
        start = sample()
        self.assertEqual(validate_snapshot(start), "balanced")
        with self.assertRaisesRegex(ContractError, "PARTITION_MISMATCH"):
            validate_snapshot(replace(start, alignment_delta_bytes=6))
        with self.assertRaisesRegex(ContractError, "PARTITION_MISMATCH"):
            validate_snapshot(replace(start, payload_capacity=64, unused_bytes=64))
        with self.assertRaisesRegex(ContractError, "PARTITION_MISMATCH"):
            validate_snapshot(replace(start, retired_bytes=1))
        unknown = replace(start, metadata_bytes=None)
        self.assertEqual(validate_snapshot(unknown), "unknown")
        self.assertEqual(validate_snapshot(replace(start, reserved_bytes=None)), "unknown")

    def test_negative_and_overflowing_bytes(self):
        for invalid in (-1, True, 1.5, 1 << 64):
            for field_name in ("live_bytes", "reserved_bytes"):
                with self.subTest(invalid=invalid, field=field_name):
                    with self.assertRaisesRegex(ContractError, "INVALID_BYTES"):
                        validate_snapshot(replace(start := sample(), **{field_name: invalid}))

    def test_reserved_conservation_and_logical_exit(self):
        start = sample()
        allocated = replace(start, sequence=1, snapshot_point="allocated",
                            live_bytes=0, retired_bytes=0, reusable_bytes=0,
                            unused_bytes=65)
        self.assertEqual(validate_transition(start, allocated, acquired_bytes=0),
                         "balanced")
        with self.assertRaisesRegex(ContractError, "RESERVED_CONSERVATION"):
            validate_transition(start, replace(
                start, sequence=1, reserved_bytes=0, payload_capacity=0,
                unused_bytes=0, metadata_bytes=0, alignment_delta_bytes=0))
        ledger = StorageLedger()
        ledger.record(start)
        ledger.transition(replace(start, sequence=1, snapshot_point="allocated",
                                  live_bytes=0, retired_bytes=0,
                                  reusable_bytes=0, unused_bytes=65))
        logical = replace(start, sequence=1, reserved_bytes=0,
                          live_bytes=0, retired_bytes=0, reusable_bytes=0,
                          unused_bytes=65, metadata_bytes=0,
                          alignment_delta_bytes=0, returned_bytes_total=0)
        retired = replace(start, sequence=2, snapshot_point="retired",
                          reserved_bytes=60,
                          live_bytes=0, retired_bytes=0, reusable_bytes=0,
                          unused_bytes=60, metadata_bytes=0,
                          alignment_delta_bytes=0,
                          retired_still_pinned_bytes=0,
                          retired_blocked_other_bytes=0,
                          reclaimable_bytes=0)
        with self.assertRaisesRegex(ContractError, "PARTITION_MISMATCH"):
            validate_transition(logical, retired)

    def test_double_count_views(self):
        start = sample()
        with self.assertRaisesRegex(ContractError, "DOUBLE_COUNT"):
            assert_disjoint_reservations([start, start])
        parent = replace(start, accounting_boundary="parent-logical")
        child = replace(start, accounting_boundary="child-physical")
        with self.assertRaisesRegex(ContractError, "DOUBLE_COUNT"):
            assert_disjoint_reservations([parent, child])
        reader = replace(start, owner_key=("domain", "reader", 1, "region"))
        with self.assertRaisesRegex(ContractError, "DUPLICATE_OWNER"):
            assert_unique_ownership([start, reader])
        with self.assertRaisesRegex(ContractError, "DUPLICATE_OWNER"):
            assert_unique_ownership([start, start])
        weak = replace(start, accounting_boundary="weak-control")
        with self.assertRaisesRegex(ContractError, "DOUBLE_COUNT"):
            assert_disjoint_reservations([start, weak])

    def test_pinned_reuse_and_dirty_blocking(self):
        pinned = sample(sequence=1, live_bytes=0, retired_bytes=65, unused_bytes=0,
                        reusable_bytes=65, payload_capacity=130,
                        reserved_bytes=145,
                        retired_still_pinned_bytes=65,
                        retired_blocked_other_bytes=0, reclaimable_bytes=0)
        self.assertEqual(validate_snapshot(pinned), "balanced")
        mixed = replace(pinned,
                        pinned_frames=(("retired-frame", 1),),
                        reuse_frames=(("reusable-frame", 1),))
        self.assertIsNone(validate_reuse(mixed))
        with self.assertRaisesRegex(ContractError, "PINNED_REUSE"):
            validate_reuse(replace(mixed,
                                   reuse_frames=(("retired-frame", 1),)))
        with self.assertRaisesRegex(ContractError, "INCOMPARABLE_EVIDENCE"):
            validate_reuse(pinned)
        # A dirty page stays retired until its writer flushes it; the clean
        # classification may only be claimed after that blocking evidence ends.
        from kov1958_ledger import validate_retirement_classification
        with self.assertRaisesRegex(ContractError, "BLOCKED_RECLAIM"):
            validate_retirement_classification(
                65, 0, 0, 65, dirty_bytes=65)
        validate_retirement_classification(65, 0, 65, 0, dirty_bytes=65)
        validate_retirement_classification(65, 0, 0, 65)

    def test_eviction_is_not_slab_return(self):
        before = sample(sequence=1, live_bytes=0, retired_bytes=65,
                        payload_capacity=65, unused_bytes=0,
                        retired_blocked_other_bytes=0, reclaimable_bytes=65)
        after = replace(before, sequence=2, retired_bytes=0, reusable_bytes=65,
                        reclaimable_bytes=0, unused_bytes=0)
        self.assertEqual(validate_transition(before, after), "balanced")
        with self.assertRaisesRegex(ContractError, "FALSE_RETURN"):
            validate_transition(before, after, returned_bytes_delta=65)
        with self.assertRaisesRegex(ContractError, "DOUBLE_RETURN"):
            validate_transition(before, after, returned_bytes_delta=65,
                                upstream_return=True, failed_transfer=False)

    def test_double_return_and_cumulative_flow(self):
        start = sample(sequence=1, returned_bytes_total=0)
        first = replace(start, sequence=2, reserved_bytes=20,
                        payload_capacity=5, unused_bytes=5,
                        metadata_bytes=10, alignment_delta_bytes=5,
                        live_bytes=0, retired_bytes=0, reusable_bytes=0,
                        returned_bytes_total=60)
        self.assertEqual(validate_transition(start, first, returned_bytes_delta=60,
                                             upstream_return=True), "balanced")
        with self.assertRaisesRegex(ContractError, "DOUBLE_RETURN"):
            validate_transition(start, replace(start, sequence=2,
                                               returned_bytes_total=120),
                                returned_bytes_delta=60, upstream_return=True)
        with self.assertRaisesRegex(ContractError, "PARTITION_MISMATCH"):
            validate_transition(start, replace(first, sequence=3,
                                               payload_capacity=64))

    def test_failed_and_committed_transfers(self):
        source = sample(sequence=1, reserved_bytes=80,
                        backing_key=BackingKey("pool", "source", 1))
        destination = replace(source, owner_key=("domain", "destination", 1, "region"),
                              reserved_bytes=0, payload_capacity=0,
                              unused_bytes=0, metadata_bytes=0,
                              alignment_delta_bytes=0, live_bytes=0,
                              retired_bytes=0, reusable_bytes=0,
                              backing_key=BackingKey("pool", "destination", 1))
        failed = replace(source, sequence=2, snapshot_point="failed-transfer",
                         owner_key=source.owner_key)
        self.assertEqual(validate_transition(source, failed, failed_transfer=True),
                         "balanced")
        with self.assertRaisesRegex(ContractError, "TRANSFER_ROLLBACK"):
            validate_transition(
                source,
                replace(failed, owner_key=destination.owner_key),
                failed_transfer=True,
            )
        source_after = replace(source, sequence=2, reserved_bytes=0,
                               payload_capacity=0, unused_bytes=0,
                               metadata_bytes=0, alignment_delta_bytes=0,
                               live_bytes=0, retired_bytes=0,
                               reusable_bytes=0,
                               snapshot_point="committed")
        destination_after = replace(
            destination, sequence=2, reserved_bytes=80,
            payload_capacity=65, unused_bytes=65,
            metadata_bytes=15, alignment_delta_bytes=0,
            backing_key=source.backing_key,
            owner_key=("domain", "destination", 1, "region"),
        )
        self.assertEqual(
            validate_handoff(
                source,
                source_after,
                destination, destination_after, 80, True,
            ),
            "balanced",
        )
        self.assertEqual(source_after.owner_key, source.owner_key)
        self.assertEqual(destination_after.owner_key, destination.owner_key)
        self.assertNotEqual(source.owner_key, destination.owner_key)
        with self.assertRaisesRegex(ContractError, "RESERVED_CONSERVATION"):
            validate_handoff(
                source,
                replace(source_after, reserved_bytes=10,
                                payload_capacity=10, unused_bytes=10),
                destination, destination_after, 80, True)
        with self.assertRaisesRegex(ContractError, "TRANSFER_ROLLBACK"):
            validate_handoff(
                source, source_after,
                destination,
                replace(destination_after,
                        owner_key=("domain", "third", 1, "region")),
                80, True)
        with self.assertRaisesRegex(ContractError, "INCOMPARABLE_EVIDENCE"):
            validate_handoff(
                source, source_after,
                destination,
                replace(destination_after, backing_key=destination.backing_key),
                80, True)
        with self.assertRaisesRegex(ContractError, "TRANSFER_ROLLBACK"):
            validate_handoff(
                source,
                replace(source, sequence=2,
                        owner_key=destination.owner_key),
                destination, destination, 0, False,
            )

    def test_failed_transfer_cumulative_return_and_acquire_is_rollback(self):
        source = sample(sequence=1, reserved_bytes=80)
        failed = replace(source, sequence=2, snapshot_point="failed-transfer",
                         payload_capacity=68, reusable_bytes=3,
                         metadata_bytes=7, returned_bytes_total=3)
        with self.assertRaisesRegex(ContractError, "TRANSFER_ROLLBACK"):
            validate_transition(source, failed, acquired_bytes=3,
                                upstream_return=True, failed_transfer=True)

    def test_global_and_cross_domain_conservation(self):
        self.assertEqual(validate_global_conservation(80, 80, 0, 0), "balanced")
        with self.assertRaisesRegex(ContractError, "RESERVED_CONSERVATION"):
            validate_global_conservation(80, 80, 20, 0)
        self.assertEqual(validate_transfer_totals([65], [65]), "balanced")
        with self.assertRaisesRegex(ContractError, "RESERVED_CONSERVATION"):
            validate_transfer_totals([65], [64])

    def test_declared_transfer_ownership(self):
        declared = {
            ("transfer", "active-b"): ("left1", "right1"),
            ("transfer", "cross-root-after"): ("first", "second"),
        }
        transitions = [
            ("page", "eviction", "page1", "page1"),
            ("transfer", "active-a", "left1", "left1"),
            ("transfer", "active-b", "left1", "right1"),
            ("transfer", "cross-root-before", "first", "first"),
            ("transfer", "cross-root-after", "first", "second"),
        ]
        self.assertEqual(validate_replay_transfers(transitions, declared),
                         "balanced")
        with self.assertRaisesRegex(ContractError, "TRANSFER_ROLLBACK"):
            validate_replay_transfers(
                transitions[:-5] + [("page", "eviction", "page1", "page3")] +
                transitions[-4:], declared)
        with self.assertRaisesRegex(ContractError, "TRANSFER_ROLLBACK"):
            validate_replay_transfers(transitions[:-1], declared)
        with self.assertRaisesRegex(ContractError, "TRANSFER_ROLLBACK"):
            validate_replay_transfers(
                transitions[:-1] + [("transfer", "cross-root-after",
                                     "first", "third")], declared)

    def test_stale_generation(self):
        start = sample(object_generation=2)
        stale = replace(start, sequence=1, object_generation=0)
        with self.assertRaisesRegex(ContractError, "STALE_GENERATION"):
            validate_transition(start, stale)
        older = sample(object_generation=1)
        reused = replace(older, sequence=1, object_generation=2,
                         snapshot_point="reused")
        self.assertEqual(validate_transition(older, reused), "balanced")
        with self.assertRaisesRegex(ContractError, "STALE_GENERATION"):
            validate_transition(stale := replace(start, object_generation=0),
                                replace(stale, object_generation=-1))

    def test_mismatched_evidence(self):
        start = sample()
        for changed in (
            dict(unit="pages"),
            dict(evidence="guess"),
            dict(accounting_boundary="other-slab"),
            dict(backing_key=BackingKey("arena", "one", 1)),
        ):
            with self.assertRaisesRegex(ContractError, "INCOMPARABLE_EVIDENCE"):
                validate_transition(start, replace(start, sequence=1, **changed))
        with self.assertRaisesRegex(ContractError, "INCOMPARABLE_EVIDENCE"):
            validate_transition(start, start)

    def test_work_patterns(self):
        cases = {
            "all pinned": ([frame(pinned=True)] * 3, 0, 6, 1, 130, 0),
            "all dirty": ([frame(dirty=True)] * 3, 0, 6, 1, 130, 0),
            "hot clean": ([frame(hot=True)], 0, 2, 1, 65, 1),
            "zero work limit": ([frame()], 0, 0, 1, 65, 0),
            "zero reclaim limit": ([frame()], 0, 2, 0, 65, 0),
            "partial batch": ([frame(), frame(pinned=True)], 0, 2, 1, 65, 1),
        }
        for name, (frames, hand, scans, count_limit, byte_limit, expected) in cases.items():
            with self.subTest(name=name):
                state, _, work = model_clock(frames, hand, scans, count_limit,
                                             byte_limit, 65)
                self.assertGreaterEqual(work.scan_count, 0)
                self.assertEqual(work.reclaim_count, expected)
                self.assertEqual(sum(1 for item in state if item["occupied"]),
                                 sum(1 for item in frames if item["occupied"]) - expected)
        _, _, work = model_clock([frame(hot=True)], 0, 2, 1, 65, 65)
        self.assertEqual((work.scan_count, work.reclaim_count), (2, 1))
        _, _, work = model_clock([frame(hot=True)] * 3, 0, 2, 1, 65, 65)
        self.assertEqual((work.scan_count, work.reclaim_count), (2, 0))

    def test_work_budgets(self):
        work = WorkDelta(2, 2, 1, 65, 0, 2, 1, 65)
        validate_work(work, 65)
        with self.assertRaisesRegex(ContractError, "SCAN_BUDGET"):
            validate_work(replace(work, scan_count=3), 65)
        with self.assertRaisesRegex(ContractError, "SCAN_BUDGET"):
            validate_work(replace(work, scan_work_units=3), 65)
        with self.assertRaisesRegex(ContractError, "RECLAIM_BUDGET"):
            validate_work(replace(work, reclaim_count_budget=0), 65)
        with self.assertRaisesRegex(ContractError, "RECLAIM_BUDGET"):
            validate_work(replace(work, reclaim_bytes_budget=64), 65)
        with self.assertRaisesRegex(ContractError, "PARTITION_MISMATCH"):
            validate_work(replace(work, reclaim_bytes=64), 65)


class ObservationCompatibility(unittest.TestCase):
    scope = dict(owner_id=7, owner_gen=11, region_id=19,
                 accounting_boundary="slab", snapshot_point="retained")

    def obs(self, **changes):
        base = dict(self.scope, requested_bytes=96, committed_bytes=80,
                    retained_bytes_current=80, known_dead_lower_bound_bytes=8,
                    retained_byte_seconds=240, exact_live_known=0,
                    quiescent_reclaimable=False)
        base.update(changes)
        return base

    def test_missing_and_null_are_unknown(self):
        missing = project_obs(
            dict(self.scope, retained_bytes_current=None), self.scope)
        self.assertIsNone(missing["reserved_bytes"])
        self.assertEqual(missing["reconciliation"], "unknown")
        self.assertEqual(project_obs({}, self.scope)["live_bytes"], None)
        self.assertIsNone(project_obs({}, self.scope)["reclaimable_bytes"])

    def test_known_zero_is_zero(self):
        zero = project_obs(dict(self.obs(), retained_bytes_current=0,
                                known_dead_lower_bound_bytes=0), self.scope)
        self.assertEqual(zero["reserved_bytes"], 0)
        self.assertEqual(zero["known_dead_lower_bound_bytes"], 0)
        missing_dead = project_obs(dict(self.obs(), known_dead_lower_bound_bytes=None),
                                   self.scope)
        self.assertIsNone(missing_dead["known_dead_lower_bound_bytes"])

    def test_missing_owner_generation(self):
        unknown = project_obs(dict(self.obs(), owner_gen=None), self.scope)
        self.assertFalse(unknown["identity_known"])
        self.assertIsNone(unknown["reserved_bytes"])

    def test_missing_observation_provenance(self):
        matching = sample(owner_key=("domain", 7, 11, 19),
                          snapshot_point="retained")
        for field_name in ("accounting_boundary", "snapshot_point"):
            observed = dict(self.obs())
            del observed[field_name]
            with self.subTest(field=field_name):
                unknown = project_obs(observed, self.scope)
                self.assertFalse(unknown["scope_known"])
                self.assertIsNone(unknown["reserved_bytes"])
                self.assertEqual(unknown["reconciliation"], "unknown")
                self.assertEqual(unknown["leak_status"], "unknown")
                with_snapshot = project_obs(observed, self.scope, matching)
                self.assertIsNone(with_snapshot["reserved_bytes"])
                self.assertEqual(with_snapshot["reconciliation"], "unknown")
                self.assertEqual(with_snapshot["leak_status"], "unknown")

    def test_known_dead_is_not_live(self):
        projection = project_obs(dict(self.obs(), exact_live_known=None), self.scope)
        self.assertIsNone(projection["live_bytes"])
        self.assertEqual(projection["known_dead_lower_bound_bytes"], 8)
        self.assertFalse(projection["exact_live_known"] or False)

    def test_retained_only_has_no_leak_or_reclaim_inference(self):
        projection = project_obs(self.obs(quiescent_reclaimable=True), self.scope)
        self.assertEqual(projection["reserved_bytes"], 80)
        self.assertEqual(projection["leak_status"], "unknown")
        self.assertIsNone(projection["reclaimable_bytes"])
        self.assertEqual(projection["retained_byte_seconds"], 240)

    def test_positive_reusable_and_pinned_are_not_leaks(self):
        reusable = sample(sequence=1, reusable_bytes=65, unused_bytes=0,
                          payload_capacity=65, metadata_bytes=10,
                          alignment_delta_bytes=5, reserved_bytes=80)
        pinned = sample(sequence=1, retired_bytes=65,
                        retired_still_pinned_bytes=65, unused_bytes=0)
        projection = project_obs(dict(self.scope, retained_bytes_current=80),
                                 self.scope, replace(reusable,
                                                     snapshot_point="retained",
                                                     owner_key=("domain", 7, 11, 19)))
        self.assertEqual(projection["leak_status"], "no_unexplained_residual")
        projection = project_obs(dict(self.scope, retained_bytes_current=80),
                                 self.scope, replace(pinned,
                                                     snapshot_point="retained",
                                                     owner_key=("domain", 7, 11, 19)))
        self.assertEqual(projection["leak_status"], "no_unexplained_residual")

    def test_contradictory_known_values(self):
        with self.assertRaisesRegex(ContractError, "PARTITION_MISMATCH"):
            project_obs(dict(self.scope, retained_bytes_current=8,
                             known_dead_lower_bound_bytes=9), self.scope)
        with self.assertRaisesRegex(ContractError, "INCOMPARABLE_EVIDENCE"):
            project_obs(dict(self.obs(), owner_gen=12), self.scope)
        matching = sample(owner_key=("domain", 7, 11, 19),
                          snapshot_point="retained")
        with self.assertRaisesRegex(ContractError, "INCOMPARABLE_EVIDENCE"):
            project_obs(self.obs(accounting_boundary="other"), self.scope, matching)
        with self.assertRaisesRegex(ContractError, "PARTITION_MISMATCH"):
            project_obs(dict(self.obs(), retained_bytes_current=81),
                        self.scope, matching)


def resolve_compiler():
    candidates = []
    value = os.environ.get("KOVA_BIN")
    if value:
        candidates.append(Path(value))
    for relative in (Path("build") / "kov1958" / "kova.exe",
                     Path("build") / "kov1958" / "kova"):
        candidates.append(ROOT / relative)
    found = shutil.which("kova")
    if found:
        candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError("Unable to locate kova; set KOVA_BIN to the compiler executable.")


class RealAllocatorEvidence(unittest.TestCase):
    """Execute the live fixture; no scenario may fall back to model rows."""

    @classmethod
    def setUpClass(cls):
        cls.kova = resolve_compiler()
        env = os.environ.copy()
        env.setdefault("KOVA_SOURCE_ROOT", str(ROOT))
        env.setdefault("KEEL_SOURCE_ROOT", str(ROOT))
        env.setdefault("KOVA_STD_DIR", str(ROOT / "std"))
        env.setdefault("KEEL_STD_DIR", str(ROOT / "std"))
        cls.result = subprocess.run(
            [str(cls.kova), "run", str(FIXTURE), "--sanitize=mem"],
            cwd=ROOT, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=240,
        )
        if cls.result.returncode != 0:
            raise AssertionError(cls.result.stdout + "\n" + cls.result.stderr)
        cls.rows = [line for line in cls.result.stdout.splitlines()
                    if line.startswith("K1958|")]
        if "leak" in cls.result.stderr.lower() or "error" in cls.result.stderr.lower():
            raise AssertionError(cls.result.stderr)

    def test_real_observations_reconcile(self):
        names = ("live", "retired", "reusable", "unused", "metadata", "alignment",
                 "reserved", "pinned", "reclaimable", "blocked", "returned_delta",
                 "returned_total", "page_size", "capacity", "scan_count", "scan_work",
                 "reclaim_count", "reclaim_bytes", "scan_budget", "reclaim_budget",
                 "bytes_budget")
        points = {
            "parent": ("admitted", "failed-child", "lease", "logical-exit", "last-lease", "returned"),
            "arena": ("allocated", "reset", "reused", "keep-all"),
            "page": ("new", "allocated", "logical-exit", "one-reader", "unpinned-dirty", "flushed", "eviction", "frame-reuse", "slab-return", "guard-survives", "guard-return"),
            "weak": ("strong", "weak-only", "final-audit"),
            "transfer": ("active-a", "idle", "failed-child", "active-b", "idle-b", "drain", "cross-root-before", "cross-root-after", "cross-root-drain"),
            "obs": ("digest-retained", "digest-known-dead"),
        }
        rows = {key: [] for key in points}
        self.assertEqual(len(self.rows), sum(map(len, points.values())))
        self.assertEqual(len(set(self.rows)), len(self.rows))
        for raw in self.rows:
            parts = raw.split("|")
            self.assertEqual(len(parts), 29, raw)
            _, scenario, seq, point, boundary, backing, owner, evidence, *values = parts
            self.assertIn(scenario, rows)
            sequence = int(seq)
            self.assertEqual(sequence, len(rows[scenario]) + 1)
            self.assertEqual(point, points[scenario][sequence - 1])
            values = dict(zip(names, map(int, values)))
            rows[scenario].append((sequence, point, boundary, backing, owner, evidence, values))

        snapshots = {}
        for scenario in ("parent", "arena", "page", "weak", "transfer"):
            snapshots[scenario] = []
            for sequence, point, boundary, backing, owner, evidence, v in rows[scenario]:
                partial = point == "keep-all"
                # Parent and root views refer to one physical chunk. The fixture
                # separately asserts their attribution at every handoff.
                if scenario == "transfer" and sequence <= 6:
                    boundary = "inclusive-root"
                generation = (2 if scenario == "page" and point in
                              ("frame-reuse", "slab-return") else 1)
                states = [v[k] for k in ("live", "retired", "reusable", "unused")]
                snap = Snapshot(
                    scenario, sequence, point, boundary,
                    BackingKey(scenario, backing, 1), ("domain", owner, 1, "region"),
                    object_generation=generation,
                    live_bytes=None if partial else states[0],
                    retired_bytes=None if partial else states[1],
                    reusable_bytes=None if partial else states[2],
                    unused_bytes=None if partial else states[3],
                    payload_capacity=None if partial else sum(states),
                    metadata_bytes=None if partial else v["metadata"],
                    alignment_delta_bytes=None if partial else v["alignment"],
                    reserved_bytes=v["reserved"],
                    retired_still_pinned_bytes=None if partial else v["pinned"],
                    reclaimable_bytes=None if partial else v["reclaimable"],
                    retired_blocked_other_bytes=None if partial else v["blocked"],
                    returned_bytes_total=v["returned_total"], evidence=evidence)
                self.assertEqual(validate_snapshot(snap), "unknown" if partial else "balanced", point)
                snapshots[scenario].append(snap)

        simultaneous_counts = {}
        for sequence in sorted({snap.sequence for group in snapshots.values()
                                for snap in group}):
            simultaneous = [snap for group in snapshots.values() for snap in group
                            if snap.sequence == sequence]
            simultaneous_counts[sequence] = len(simultaneous)
            assert_unique_ownership(simultaneous)
        self.assertGreater(max(simultaneous_counts.values()), 1)

        owners = {
            "parent": ("parent1",) * 6,
            "arena": ("arena1", "arena1", "arena1", "arena2"),
            "page": ("page1",) * 9 + ("page3", "page3"),
            "weak": ("weak1",) * 3,
            "transfer": ("left1", "left1", "left1", "right1", "right1",
                         "right1", "first", "second", "second"),
        }
        for scenario, group in snapshots.items():
            for snapshot in group:
                self.assertEqual(snapshot.owner_key[1],
                                 owners[scenario][snapshot.sequence - 1])

        transfers = {
            ("transfer", "active-b"): ("left1", "right1"),
            ("transfer", "cross-root-after"): ("first", "second"),
        }
        transitions = []
        for scenario, groups in {
            "parent": ((0, 6),), "arena": ((0, 3),),
            "page": ((0, 9), (9, 11)), "weak": ((0, 3),),
            "transfer": ((0, 6), (6, 9)),
        }.items():
            for start, end in groups:
                for before, after in zip(snapshots[scenario][start:end], snapshots[scenario][start + 1:end]):
                    delta = after.returned_bytes_total - before.returned_bytes_total
                    self.assertEqual(rows[scenario][after.sequence - 1][-1]["returned_delta"], delta)
                    declared = transfers.get((scenario, after.snapshot_point))
                    transitions.append((scenario, after.snapshot_point,
                                        before.owner_key[1], after.owner_key[1]))
                    validate_transition(before, after, returned_bytes_delta=delta,
                                        upstream_return=bool(delta),
                                        transfer_commit=declared is not None,
                                        failed_transfer=after.snapshot_point == "failed-child")
        self.assertEqual(validate_replay_transfers(transitions, transfers),
                         "balanced")

        self.assertEqual([(x.live_bytes, x.retired_bytes, x.reusable_bytes, x.reserved_bytes)
                          for x in snapshots["parent"]],
                         [(64, 0, 0, 64)] * 3 + [(0, 64, 0, 64),
                         (0, 0, 64, 64), (0, 0, 0, 0)])
        arena = snapshots["arena"]
        self.assertEqual((arena[0].live_bytes, arena[0].reserved_bytes), (9, 65552))
        self.assertEqual(arena[1].reusable_bytes,
                         arena[0].live_bytes + arena[0].alignment_delta_bytes)
        self.assertEqual(arena[1].unused_bytes, arena[0].unused_bytes)
        self.assertEqual(arena[2].reserved_bytes, arena[0].reserved_bytes)
        self.assertGreater(arena[3].reserved_bytes, 64)
        expected_page = [(0, 0, 0, 195), (65, 0, 0, 130), (0, 65, 0, 130),
                         (0, 65, 0, 130), (0, 65, 0, 130), (0, 65, 0, 130),
                         (0, 0, 65, 130), (65, 0, 0, 130), (0, 0, 0, 0)]
        self.assertEqual([(x.live_bytes, x.retired_bytes, x.reusable_bytes, x.unused_bytes)
                          for x in snapshots["page"][:9]], expected_page)
        self.assertEqual([x.reserved_bytes for x in snapshots["page"]],
                         [4671] * 8 + [0, 4671, 0])
        self.assertEqual(snapshots["page"][4].retired_blocked_other_bytes, 65)
        self.assertEqual(snapshots["page"][5].reclaimable_bytes, 65)
        eviction = rows["page"][6][-1]
        self.assertEqual((eviction["scan_count"], eviction["scan_work"]), (-1, -1))
        work = WorkDelta(None, None, eviction["reclaim_count"], eviction["reclaim_bytes"],
                         eviction["returned_delta"], eviction["scan_budget"],
                         eviction["reclaim_budget"], eviction["bytes_budget"], "unknown")
        self.assertEqual(validate_work(work, eviction["page_size"]), "balanced")
        self.assertEqual((work.reclaim_count, work.reclaim_bytes), (1, 65))
        self.assertEqual([x.reserved_bytes for x in snapshots["transfer"]],
                         [65552] * 5 + [0, 65552, 65552, 0])
        self.assertEqual(snapshots["weak"][1].retired_still_pinned_bytes,
                         snapshots["weak"][0].live_bytes)

        digest, identity = (row[-1] for row in rows["obs"])
        scope = dict(owner_id=identity["live"], owner_gen=identity["retired"],
                     region_id=identity["reusable"], accounting_boundary="owner-region",
                     snapshot_point="digest")
        observed = dict(region_id=digest["metadata"], requested_bytes=digest["live"],
                        committed_bytes=digest["retired"], retained_bytes_current=digest["reserved"],
                        known_dead_lower_bound_bytes=identity["reserved"],
                        retained_byte_seconds=digest["reusable"],
                        quiescent_reclaimable=digest["unused"])
        projected = project_obs(observed, scope)
        self.assertIsNone(projected["reserved_bytes"])
        self.assertIsNone(projected["live_bytes"])
        self.assertEqual(projected["known_dead_lower_bound_bytes"], 512)
        observed.update(owner_id=scope["owner_id"], owner_gen=scope["owner_gen"],
                        accounting_boundary=scope["accounting_boundary"],
                        snapshot_point=scope["snapshot_point"],
                        exact_live_known=identity["unused"])
        projected = project_obs(observed, scope)
        self.assertEqual(projected["reserved_bytes"], 2048)
        self.assertEqual(projected["reconciliation"], "unknown")
        self.assertIsNone(projected["reclaimable_bytes"])
        self.assertEqual(projected["requested_bytes"], 4096)
        self.assertEqual(projected["committed_bytes"], 2048)
        self.assertEqual(projected["retained_byte_seconds"], 0)
        self.assertFalse(projected["quiescent_reclaimable"])
        self.assertEqual(projected["known_dead_lower_bound_bytes"], 512)
        observed.pop("accounting_boundary")
        projected = project_obs(observed, scope)
        self.assertIsNone(projected["reserved_bytes"])
        self.assertEqual(projected["reconciliation"], "unknown")
        self.assertEqual(projected["leak_status"], "unknown")
        observed["accounting_boundary"] = scope["accounting_boundary"]
        observed.pop("snapshot_point")
        projected = project_obs(observed, scope)
        self.assertIsNone(projected["reserved_bytes"])
        self.assertEqual(projected["reconciliation"], "unknown")
        self.assertEqual(projected["leak_status"], "unknown")


if __name__ == "__main__":
    unittest.main()
