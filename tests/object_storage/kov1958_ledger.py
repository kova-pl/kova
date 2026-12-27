"""Test-only retained-storage accounting.

Payload capacity is partitioned into live, retired, reusable and unused
storage. Metadata and alignment are disjoint overhead. Unavailable evidence
stays unknown; it never becomes an exact live-byte or reclaimed-byte count.
"""
from dataclasses import dataclass, fields

MAX_BYTES = (1 << 64) - 1
EVIDENCE = ("measured", "derived", "model", "unknown")


class ContractError(ValueError):
    """A retained-storage transition that the contract must forbid."""


@dataclass(frozen=True)
class BackingKey:
    allocator_kind: str
    allocation_id: str
    incarnation: int


@dataclass(frozen=True)
class Snapshot:
    scenario: str
    sequence: int
    snapshot_point: str
    accounting_boundary: str
    backing_key: BackingKey
    owner_key: tuple
    object_generation: int = 1
    live_bytes: int | None = None
    retired_bytes: int | None = None
    reusable_bytes: int | None = None
    unused_bytes: int | None = None
    payload_capacity: int | None = None
    metadata_bytes: int | None = None
    alignment_delta_bytes: int | None = None
    reserved_bytes: int | None = None
    retired_still_pinned_bytes: int | None = None
    reclaimable_bytes: int | None = None
    retired_blocked_other_bytes: int | None = None
    returned_bytes_total: int | None = None
    reuse_frames: tuple = ()
    pinned_frames: tuple = ()
    unit: str = "bytes"
    evidence: str = "unknown"


@dataclass(frozen=True)
class WorkDelta:
    scan_count: int | None
    scan_work_units: int | None
    reclaim_count: int
    reclaim_bytes: int
    returned_bytes_delta: int
    scan_budget: int
    reclaim_count_budget: int
    reclaim_bytes_budget: int
    scan_evidence: str = "model"


def _uint(value):
    if value is None:
        return None
    if type(value) is not int or value < 0 or value > MAX_BYTES:
        raise ContractError("INVALID_BYTES")
    return value


def _sequence(value):
    if type(value) is not int or value < 0:
        raise ContractError("INCOMPARABLE_EVIDENCE")


def _text(value):
    if not isinstance(value, str) or not value:
        raise ContractError("INCOMPARABLE_EVIDENCE")


def _owner_key(value):
    if value == ():
        return
    if not isinstance(value, tuple) or len(value) != 4:
        raise ContractError("INCOMPARABLE_EVIDENCE")
    for item in value:
        if item is None or isinstance(item, bool):
            raise ContractError("INCOMPARABLE_EVIDENCE")
        if isinstance(item, str):
            _text(item)
        elif type(item) is not int or item < 0:
            raise ContractError("INCOMPARABLE_EVIDENCE")


def _frame_keys(value):
    if not isinstance(value, tuple):
        raise ContractError("INCOMPARABLE_EVIDENCE")
    seen = set()
    for frame in value:
        if not isinstance(frame, tuple) or len(frame) != 2:
            raise ContractError("INCOMPARABLE_EVIDENCE")
        frame_id, generation = frame
        _text(frame_id)
        _uint(generation)
        if generation == 0 or frame in seen:
            raise ContractError("INCOMPARABLE_EVIDENCE")
        seen.add(frame)


def _byte_fields(snapshot):
    for item in fields(snapshot):
        if item.name.endswith("_bytes") or item.name == "payload_capacity":
            _uint(getattr(snapshot, item.name))


def _partition(total, parts):
    known = [part for part in parts if part is not None]
    if total is None:
        if known and sum(known) > MAX_BYTES:
            raise ContractError("INVALID_BYTES")
        return False
    if sum(known) > MAX_BYTES:
        raise ContractError("INVALID_BYTES")
    if sum(known) > total:
        raise ContractError("PARTITION_MISMATCH")
    if len(known) == len(parts) and sum(known) != total:
        raise ContractError("PARTITION_MISMATCH")
    return len(known) == len(parts)


def validate_snapshot(snapshot):
    """Validate one snapshot; return balanced or unknown."""
    if type(snapshot.object_generation) is not int:
        raise ContractError("STALE_GENERATION")
    _sequence(snapshot.sequence)
    _text(snapshot.scenario)
    _text(snapshot.snapshot_point)
    _text(snapshot.accounting_boundary)
    _text(snapshot.backing_key.allocator_kind)
    _text(snapshot.backing_key.allocation_id)
    _uint(snapshot.backing_key.incarnation)
    _owner_key(snapshot.owner_key)
    _frame_keys(snapshot.reuse_frames)
    _frame_keys(snapshot.pinned_frames)
    if snapshot.object_generation <= 0:
        raise ContractError("STALE_GENERATION")
    if snapshot.unit != "bytes" or snapshot.evidence not in EVIDENCE:
        raise ContractError("INCOMPARABLE_EVIDENCE")
    _byte_fields(snapshot)
    lifetime = _partition(snapshot.payload_capacity, [
        snapshot.live_bytes, snapshot.retired_bytes,
        snapshot.reusable_bytes, snapshot.unused_bytes,
    ])
    reserved = _partition(snapshot.reserved_bytes, [
        snapshot.payload_capacity, snapshot.metadata_bytes,
        snapshot.alignment_delta_bytes,
    ])
    retirement = _partition(snapshot.retired_bytes, [
        snapshot.retired_still_pinned_bytes, snapshot.reclaimable_bytes,
        snapshot.retired_blocked_other_bytes,
    ])
    return "balanced" if lifetime and reserved and retirement else "unknown"


def validate_declared_layout(snapshot, *, payload_capacity=None,
                             metadata_bytes=None, alignment_delta_bytes=None,
                             reserved_bytes=None):
    """Compare a snapshot with an independently declared backing layout."""
    validate_snapshot(snapshot)
    for name, expected in (
        ("payload_capacity", payload_capacity),
        ("metadata_bytes", metadata_bytes),
        ("alignment_delta_bytes", alignment_delta_bytes),
        ("reserved_bytes", reserved_bytes),
    ):
        _uint(expected)
        actual = getattr(snapshot, name)
        if actual is not None and expected is not None and actual != expected:
            raise ContractError("PARTITION_MISMATCH")


def partition_retirement(retired_bytes, *, lifetime_pinned_bytes=0,
                         dirty_bytes=0, incomplete_cleanup_bytes=0):
    """Apply pin, other blocking, then reclaim priority."""
    retired = _uint(retired_bytes)
    pinned = _uint(lifetime_pinned_bytes)
    blocked = _uint(dirty_bytes) + _uint(incomplete_cleanup_bytes)
    if retired is None:
        return None, None, None
    if blocked > MAX_BYTES or pinned + blocked > retired:
        raise ContractError("PARTITION_MISMATCH")
    return pinned, retired - pinned - blocked, blocked


def validate_retirement_classification(retired_bytes, pinned_bytes,
                                       blocked_other_bytes, reclaimable_bytes,
                                       *, dirty_bytes=0,
                                       incomplete_cleanup_bytes=0):
    """Dirty or incomplete storage cannot be presented as reclaimable."""
    expected = partition_retirement(
        retired_bytes, lifetime_pinned_bytes=pinned_bytes,
        dirty_bytes=dirty_bytes, incomplete_cleanup_bytes=incomplete_cleanup_bytes,
    )
    if expected != (pinned_bytes, reclaimable_bytes, blocked_other_bytes):
        if (reclaimable_bytes or 0) > (expected[1] or 0) or (
                dirty_bytes > 0 or incomplete_cleanup_bytes > 0):
            raise ContractError("BLOCKED_RECLAIM")
        raise ContractError("PARTITION_MISMATCH")
    return expected[1]


def validate_reuse(snapshot):
    """Reusable storage cannot include a frame with a live retired pin."""
    validate_snapshot(snapshot)
    if not snapshot.reusable_bytes or not snapshot.retired_still_pinned_bytes:
        return
    if not snapshot.reuse_frames or not snapshot.pinned_frames:
        raise ContractError("INCOMPARABLE_EVIDENCE")
    if set(snapshot.reuse_frames) & set(snapshot.pinned_frames):
        raise ContractError("PINNED_REUSE")


def assert_disjoint_reservations(snapshots):
    """One backing may not be counted twice in one aggregate."""
    seen = set()
    for snapshot in snapshots:
        validate_snapshot(snapshot)
        if snapshot.backing_key in seen:
            raise ContractError("DOUBLE_COUNT")
        seen.add(snapshot.backing_key)


def assert_unique_ownership(snapshots):
    """A live backing has at most one owner at a snapshot time."""
    owned = set()
    for snapshot in snapshots:
        validate_snapshot(snapshot)
        key = (snapshot.sequence, snapshot.backing_key)
        if key in owned:
            raise ContractError("DUPLICATE_OWNER")
        owned.add(key)


def validate_transition(before, after, acquired_bytes=0, transferred_in_bytes=0,
                        transferred_out_bytes=0, returned_bytes_delta=None,
                        upstream_return=False, failed_transfer=False,
                        transfer_commit=False):
    """Check reservation conservation for one accounting boundary."""
    validate_snapshot(before)
    validate_snapshot(after)
    if (before.scenario != after.scenario or
            before.accounting_boundary != after.accounting_boundary or
            before.backing_key != after.backing_key or
            before.unit != after.unit or after.sequence <= before.sequence):
        raise ContractError("INCOMPARABLE_EVIDENCE")
    for value in (acquired_bytes, transferred_in_bytes, transferred_out_bytes):
        _uint(value)
    if returned_bytes_delta is not None:
        _uint(returned_bytes_delta)
    if after.object_generation < before.object_generation:
        raise ContractError("STALE_GENERATION")
    if after.object_generation > before.object_generation and (
            acquired_bytes or transferred_in_bytes or transferred_out_bytes):
        if after.object_generation > before.object_generation + 1:
            raise ContractError("STALE_GENERATION")

    changed = before.owner_key != after.owner_key
    if failed_transfer:
        if changed or transferred_in_bytes or transferred_out_bytes:
            raise ContractError("TRANSFER_ROLLBACK")
        if (before.reserved_bytes is not None and after.reserved_bytes is not None and
                before.reserved_bytes != after.reserved_bytes):
            raise ContractError("TRANSFER_ROLLBACK")
        if returned_bytes_delta:
            raise ContractError("TRANSFER_ROLLBACK")
    elif changed and not transfer_commit:
        raise ContractError("TRANSFER_ROLLBACK")

    if returned_bytes_delta is None:
        if (before.returned_bytes_total is not None and
                after.returned_bytes_total is not None):
            if after.returned_bytes_total < before.returned_bytes_total:
                raise ContractError("DOUBLE_RETURN")
            returned_bytes_delta = (after.returned_bytes_total -
                                    before.returned_bytes_total)
        else:
            returned_bytes_delta = 0
    if returned_bytes_delta and not upstream_return:
        raise ContractError("FALSE_RETURN")
    if (before.returned_bytes_total is not None and
            after.returned_bytes_total is not None and
            after.returned_bytes_total !=
            before.returned_bytes_total + returned_bytes_delta):
        raise ContractError("DOUBLE_RETURN")

    if before.reserved_bytes is not None:
        expected = (before.reserved_bytes + acquired_bytes +
                    transferred_in_bytes - transferred_out_bytes -
                    returned_bytes_delta)
        if expected < 0 or expected > MAX_BYTES:
            raise ContractError("INVALID_BYTES")
        if after.reserved_bytes is not None and after.reserved_bytes != expected:
            raise ContractError("RESERVED_CONSERVATION")
    return ("balanced" if before.reserved_bytes is not None and
            after.reserved_bytes is not None else "unknown")


def validate_handoff(source_before, source_after, destination_before,
                     destination_after, amount_bytes, committed,
                     transferred_out_bytes=None):
    """Check failed rollback or committed attribution conservation."""
    for snapshot in (source_before, source_after,
                     destination_before, destination_after):
        validate_snapshot(snapshot)
    amount = _uint(amount_bytes)
    if not committed:
        if (source_after.owner_key != source_before.owner_key or
                source_after.reserved_bytes != source_before.reserved_bytes or
                destination_after.owner_key != destination_before.owner_key or
                destination_after.reserved_bytes != destination_before.reserved_bytes):
            raise ContractError("TRANSFER_ROLLBACK")
        return "balanced"
    if source_before.backing_key != destination_after.backing_key:
        raise ContractError("INCOMPARABLE_EVIDENCE")
    if (source_after.owner_key != source_before.owner_key or
            destination_after.owner_key != destination_before.owner_key):
        raise ContractError("TRANSFER_ROLLBACK")
    if source_before.owner_key == destination_before.owner_key:
        raise ContractError("DUPLICATE_OWNER")
    if (source_before.reserved_bytes is None or
            destination_before.reserved_bytes is None or
            source_after.reserved_bytes is None or
            destination_after.reserved_bytes is None):
        raise ContractError("INCOMPARABLE_EVIDENCE")
    moved = amount if transferred_out_bytes is None else _uint(transferred_out_bytes)
    if moved > MAX_BYTES:
        raise ContractError("INVALID_BYTES")
    if (source_after.reserved_bytes != source_before.reserved_bytes - moved or
            destination_after.reserved_bytes !=
            destination_before.reserved_bytes + amount):
        raise ContractError("RESERVED_CONSERVATION")
    if (source_before.reserved_bytes + destination_before.reserved_bytes !=
            source_after.reserved_bytes + destination_after.reserved_bytes):
        raise ContractError("RESERVED_CONSERVATION")
    return "balanced"


def validate_global_conservation(before_reserved, after_reserved,
                                 acquired_bytes=0, returned_bytes_delta=0):
    for value in (before_reserved, after_reserved,
                  acquired_bytes, returned_bytes_delta):
        _uint(value)
    if before_reserved is None or after_reserved is None:
        return "unknown"
    expected = before_reserved + acquired_bytes - returned_bytes_delta
    if expected < 0 or expected > MAX_BYTES or expected != after_reserved:
        raise ContractError("RESERVED_CONSERVATION")
    return "balanced"


def validate_transfer_totals(transferred_in, transferred_out):
    if sum(transferred_in) != sum(transferred_out):
        raise ContractError("RESERVED_CONSERVATION")
    return "balanced"


def validate_work(work, page_size):
    for value in (work.reclaim_count, work.reclaim_bytes,
                  work.returned_bytes_delta, work.scan_budget,
                  work.reclaim_count_budget, work.reclaim_bytes_budget,
                  work.scan_count, work.scan_work_units, page_size):
        _uint(value)
    if work.scan_evidence not in EVIDENCE:
        raise ContractError("INCOMPARABLE_EVIDENCE")
    if page_size == 0:
        raise ContractError("INVALID_BYTES")
    if work.scan_count is not None and work.scan_count > work.scan_budget:
        raise ContractError("SCAN_BUDGET")
    if (work.scan_work_units is not None and
            work.scan_work_units > work.scan_budget):
        raise ContractError("SCAN_BUDGET")
    if (work.reclaim_count > work.reclaim_count_budget or
            work.reclaim_bytes > work.reclaim_bytes_budget):
        raise ContractError("RECLAIM_BUDGET")
    if work.reclaim_count * page_size != work.reclaim_bytes:
        raise ContractError("PARTITION_MISMATCH")
    return "balanced"


def model_clock(frames, hand, scan_budget, reclaim_count_budget,
                reclaim_bytes_budget, page_size):
    """Replay bounded second-chance passes; input frames are not mutated."""
    for value in (hand, scan_budget, reclaim_count_budget,
                  reclaim_bytes_budget, page_size):
        _uint(value)
    if page_size == 0:
        raise ContractError("INVALID_BYTES")
    state = [dict(frame) for frame in frames]
    if not state:
        return state, 0, WorkDelta(0, 0, 0, 0, 0, scan_budget,
                                   reclaim_count_budget, reclaim_bytes_budget)
    hand %= len(state)
    visits = 0
    reclaimed = 0
    while (visits < scan_budget and reclaimed < reclaim_count_budget and
           page_size <= reclaim_bytes_budget - reclaimed * page_size):
        found = False
        for _ in range(min(2 * len(state), scan_budget - visits)):
            frame = state[hand]
            hand = (hand + 1) % len(state)
            visits += 1
            if not frame["occupied"] or frame["pinned"] or frame["dirty"]:
                continue
            if frame["hot"]:
                frame["hot"] = False
                continue
            frame["occupied"] = False
            reclaimed += 1
            found = True
            break
        if not found:
            break
    work = WorkDelta(visits, visits, reclaimed, reclaimed * page_size, 0,
                     scan_budget, reclaim_count_budget, reclaim_bytes_budget)
    validate_work(work, page_size)
    return state, hand, work


def _obs_uint(obs, key):
    return _uint(obs.get(key))


def _obs_bool(value):
    if value is None:
        return None
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise ContractError("INCOMPARABLE_EVIDENCE")


def project_obs(obs, scope, snapshot=None):
    """Project owner ledger/digest evidence without manufacturing exact bytes."""
    if not hasattr(obs, "get") or not hasattr(scope, "get"):
        raise ContractError("INCOMPARABLE_EVIDENCE")
    for key in ("owner_id", "owner_gen", "region_id",
                "accounting_boundary", "snapshot_point"):
        if scope.get(key) is None:
            raise ContractError("INCOMPARABLE_EVIDENCE")
    for key in ("owner_id", "owner_gen", "region_id",
                "accounting_boundary", "snapshot_point"):
        if obs.get(key) is not None and obs[key] != scope[key]:
            raise ContractError("INCOMPARABLE_EVIDENCE")

    identity_known = all(obs.get(key) is not None
                         for key in ("owner_id", "owner_gen", "region_id"))
    scope_known = all(obs.get(key) is not None and obs[key] == scope[key]
                      for key in ("accounting_boundary", "snapshot_point"))
    requested = _obs_uint(obs, "requested_bytes")
    committed = _obs_uint(obs, "committed_bytes")
    retained = _obs_uint(obs, "retained_bytes_current")
    dead = _obs_uint(obs, "known_dead_lower_bound_bytes")
    integral = _obs_uint(obs, "retained_byte_seconds")
    exact_live = _obs_bool(obs.get("exact_live_known"))
    quiescent = _obs_bool(obs.get("quiescent_reclaimable"))
    resolved = identity_known and scope_known
    reserved = retained if resolved else None

    if dead is not None and reserved is not None and dead > reserved:
        raise ContractError("PARTITION_MISMATCH")
    if snapshot is not None:
        validate_snapshot(snapshot)
        if not identity_known:
            raise ContractError("INCOMPARABLE_EVIDENCE")
        if scope_known:
            if (snapshot.accounting_boundary != scope["accounting_boundary"] or
                    snapshot.snapshot_point != scope["snapshot_point"]):
                raise ContractError("INCOMPARABLE_EVIDENCE")
            owner = snapshot.owner_key
            if len(owner) != 4 or owner[1:] != (
                    scope["owner_id"], scope["owner_gen"], scope["region_id"]):
                raise ContractError("INCOMPARABLE_EVIDENCE")
            if (reserved is not None and snapshot.reserved_bytes is not None and
                    reserved != snapshot.reserved_bytes):
                raise ContractError("PARTITION_MISMATCH")
            if (dead is not None and snapshot.reserved_bytes is not None and
                    dead > snapshot.reserved_bytes):
                raise ContractError("PARTITION_MISMATCH")

    reconciliation = ("balanced" if resolved and snapshot is not None and
                      reserved is not None and
                      validate_snapshot(snapshot) == "balanced"
                      else "unknown")
    return {
        "identity_known": identity_known,
        "scope_known": scope_known,
        "requested_bytes": requested,
        "committed_bytes": committed,
        "reserved_bytes": reserved,
        "known_dead_lower_bound_bytes": dead,
        "exact_live_known": exact_live,
        "quiescent_reclaimable": quiescent,
        "retained_byte_seconds": integral,
        "live_bytes": None,
        "reclaimable_bytes": None,
        "reconciliation": reconciliation,
        "leak_status": ("no_unexplained_residual" if reconciliation == "balanced"
                        else "unknown"),
    }


class StorageLedger:
    """A transition log shared by deterministic and real-evidence traces."""

    def __init__(self):
        self.snapshots = []

    def record(self, snapshot):
        validate_snapshot(snapshot)
        self.snapshots.append(snapshot)
        return snapshot

    def transition(self, after, **changes):
        if not self.snapshots:
            raise ContractError("INCOMPARABLE_EVIDENCE")
        validate_transition(self.snapshots[-1], after, **changes)
        self.snapshots.append(after)
        return after

    def latest(self):
        if not self.snapshots:
            raise ContractError("INCOMPARABLE_EVIDENCE")
        return self.snapshots[-1]

    def current_by_backing(self):
        latest = {}
        for snapshot in self.snapshots:
            latest[snapshot.backing_key] = snapshot
        return list(latest.values())

    def total_reserved(self):
        current = self.current_by_backing()
        assert_disjoint_reservations(current)
        values = [snapshot.reserved_bytes for snapshot in current]
        if any(value is None for value in values):
            return None
        return sum(values)
