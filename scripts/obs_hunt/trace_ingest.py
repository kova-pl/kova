"""Normalize producer captures to TraceV1.

A peer on a receiving event names its causal predecessor. Native site
references are relative to the capture's build. Producer timestamps and
other backend fields stay in the original capture.
"""

from collections import defaultdict
import json
from pathlib import Path
import struct
import zlib


_TRACE_FIELDS = {"version", "producer", "producer_version", "build_id", "complete", "events"}
_EVENT_FIELDS = {"id", "task", "seq", "kind", "object", "peer", "source"}

# rt_obs_stub.h tier-0 anchors followed by the reserved semantic events from
# obs_client.hpp. Only the latter document the resource field layout.
_ANCHORS = (
    "island_create", "island_freeze", "island_adopt", "island_evacuate",
    "island_chunk_slow", "island_release", "gc_sweep_begin", "gc_sweep_end",
    "gc_pin_delay", "task_spawn", "task_park", "task_yield", "task_suspend",
    "task_resume", "task_stackful_fallback", "task_complete", "isolate_fault",
    "isolate_decision", "scope_cancel", "scope_cancel_deliver", "lock_contended",
    "lock_acquire", "lock_release", "io_submit", "io_cancel", "io_cancel_complete",
    "io_complete", "io_orphan_cqe",
)
_SEMANTIC = (
    "task_handoff", "task_scope", "lock_acquire", "lock_release", "lock_wait_begin",
    "lock_wait_end", "io_submit", "io_complete",
)
_WIRE_HEADER = struct.Struct("<IHHIIQII")
_RING_RECORD = struct.Struct("<QQQIIIHHQQQ")
# PollRing producer-record extension v1. Raw runtime records leave flags at
# zero and carry a tier-0 site in event_kind. A producer record puts a
# semantic kind in event_kind, [object, generation, task seq] in fields, and
# keeps request_tag as the I/O match token.
_PRODUCER_RECORD_VERSION_MASK = 0xF000
_PRODUCER_RECORD_VERSION_1 = 0x1000
_SEMANTIC_DOMAIN = {
    0x100: "task", 0x101: "task",
    0x102: "lock", 0x103: "lock", 0x104: "lock", 0x105: "lock",
    0x106: "io", 0x107: "io",
}


def _string(value):
    return isinstance(value, str) and bool(value)


def validate_trace(trace):
    """Check the v1 shape and unique event IDs and task positions."""
    if (not isinstance(trace, dict) or set(trace) != _TRACE_FIELDS
            or type(trace["version"]) is not int
            or trace["version"] != 1 or type(trace["complete"]) is not bool
            or not all(_string(trace[key]) for key in ("producer", "producer_version", "build_id"))
            or not isinstance(trace["events"], list)):
        raise ValueError("invalid TraceV1 header")
    ids, positions = set(), set()
    for event in trace["events"]:
        if (not isinstance(event, dict) or set(event) != _EVENT_FIELDS
                or not all(_string(event[key]) for key in ("id", "task", "kind"))
                or type(event["seq"]) is not int or event["seq"] < 0
                or not all(event[key] is None or _string(event[key]) for key in ("object", "peer"))
                or not (event["source"] is None or isinstance(event["source"], dict)
                        or _string(event["source"]))):
            raise ValueError("invalid TraceV1 event")
        pos = (event["task"], event["seq"])
        if event["id"] in ids or pos in positions:
            raise ValueError("duplicate event ID or task sequence")
        ids.add(event["id"])
        positions.add(pos)


def _trace(producer, version, build_id, complete, events):
    trace = dict(version=1, producer=producer, producer_version=version,
                 build_id=build_id, complete=complete, events=events)
    validate_trace(trace)
    return trace


def _event(event_id, task, seq, kind, obj=None, peer=None, source=None):
    return dict(id=event_id, task=task, seq=seq, kind=kind, object=obj, peer=peer, source=source)


def _source(site, worker, order):
    """Preserve backend identity without claiming an unevidenced task order."""
    return {"site_id": site, "worker": worker, "order": order}


def _qualified(domain, identifier, generation):
    if type(generation) is not int or generation <= 0:
        return None
    if (type(identifier) is not int or identifier < 0) and not _string(identifier):
        return None
    return f"{domain}:{identifier}@{generation}"


def _native_kind(code):
    if 1 <= code <= len(_ANCHORS):
        return _ANCHORS[code - 1]
    if 0x100 <= code < 0x100 + len(_SEMANTIC):
        return _SEMANTIC[code - 0x100]
    return f"native:{code}"


def _semantic_ring_kind(kind):
    return 0x100 <= kind < 0x100 + len(_SEMANTIC)


def _json_lines(contents):
    """Recover a partial final line while rejecting malformed interior records."""
    lines = contents.splitlines(keepends=True)
    rows = []
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except (json.JSONDecodeError, UnicodeDecodeError):
            if index == len(lines) - 1 and not line.endswith((b"\n", b"\r")):
                return rows, False
            raise
    return rows, True


def normalize_obsd(contents):
    """Read JSONL of consecutive CausalSlice replies rendered by obs_client.cpp.

    CausalSlice renders the endpoints needed to explain selected edges, not a
    complete event history. In particular, lock overlaps expose the acquiring
    and waiting events while suppressing the matching release and wait-end
    records. The response therefore cannot certify that the omitted
    transitions did not occur, even when its page-level coverage is clean.
    """
    pages, complete = _json_lines(contents)
    if not pages:
        raise ValueError("missing obsd causal-slice response")
    build_id = pages[0]["build_id"]
    window = pages[0]["coverage"]["window"]
    samples, sample_index, objects, peers = set(), {}, {}, {}
    producer_seqs, invalid_seqs = {}, set()
    seen_correlated = set()

    def retain(sample, obj=None):
        # The rendered endpoint is the only exposed event key. It can be
        # repeated as the endpoint of more than one rendered edge.
        key = tuple(sample[field] for field in (
            "entity_id", "generation", "mono_ns", "site_id", "worker", "event_kind"))
        if key not in samples:
            sample_index[key] = len(sample_index)
        samples.add(key)
        if "seq" in sample:
            seq = sample["seq"]
            if type(seq) is not int or seq < 0:
                invalid_seqs.add(key)
            elif key in producer_seqs and producer_seqs[key] != seq:
                invalid_seqs.add(key)
            else:
                producer_seqs[key] = seq
        if obj is not None:
            if key in objects and objects[key] != obj:
                raise ValueError("conflicting object identities for obsd event")
            objects[key] = obj
        return key

    for index, page in enumerate(pages):
        if type(page["schema_version"]) is not int or page["schema_version"] != 1:
            raise ValueError("unknown obsd response version")
        if page["build_id"] != build_id or page["coverage"]["window"] != window:
            raise ValueError("obsd pages do not describe the same capture")
        coverage = page["coverage"]
        data = page["data"]
        complete &= (page["status"] == "ok" and not coverage["missing"]
                     and not coverage["dropped"] and not data.get("history_gap", False)
                     and all(shard["status"] == "ok" for shard in coverage["shard_epochs"])
                     and (page["cursor"] is None) == (index == len(pages) - 1))
        for sample in data.get("correlated", ()):
            key = retain(sample)
            complete &= key not in seen_correlated
            seen_correlated.add(key)
        for edge in data.get("causal_edges", ()):
            kind, start, end = edge["kind"], edge["from"], edge["to"]
            if kind == "io_token_match":
                obj = _qualified("io", edge["token_id"], edge["token_generation"])
                complete &= obj is not None
                before, after = retain(start, obj), retain(end, obj)
                if after == before:
                    complete = False
                elif after in peers and peers[after] != before:
                    raise ValueError("ambiguous obsd I/O peer")
                else:
                    peers[after] = before
            elif kind == "lock_overlap":
                obj = _qualified("lock", edge["lock_id"], edge["lock_generation"])
                complete &= obj is not None
                before, after = retain(start, obj), retain(end, obj)
                complete &= before != after
                # The measured intervals overlap. Their start order is not
                # an evidenced synchronization edge.
            elif kind in {"task_scope", "task_handoff"}:
                obj = _qualified("task", end["entity_id"], end["generation"])
                complete &= obj is not None
                retain(start, obj)
                # The destination is an entity description, not an event.
            else:
                raise ValueError(f"unknown obsd edge kind {kind!r}")

    events, ids = {}, {}
    by_task = defaultdict(list)
    for key in sorted(samples):
        entity, generation, *_ = key
        task = _qualified("task", entity, generation)
        if task is None:
            complete = False
            task = f"unknown-task:{len(by_task)}"
        by_task[task].append(key)

    for task, keys in sorted(by_task.items()):
        explicit = all(key in producer_seqs and key not in invalid_seqs for key in keys)
        if explicit:
            explicit = len({producer_seqs[key] for key in keys}) == len(keys)
        if explicit:
            ordered = sorted(keys, key=lambda key: (producer_seqs[key], sample_index[key]))
            order = "producer"
        else:
            # CausalSlice v1 has no task sequence. A native timestamp locates
            # an event but does not establish task-local order, so keep a
            # deterministic presentation order only and mark the sequence as
            # unresolved for the hunter.
            ordered = sorted(keys, key=lambda key: (
                key[3], key[4], key[5], key[0], key[1], sample_index[key]))
            order = "missing"
        for fallback_seq, key in enumerate(ordered):
            seq = producer_seqs[key] if explicit else fallback_seq
            event_id = f"{task}/{seq}"
            ids[key] = event_id
            events[key] = _event(event_id, task, seq, _native_kind(key[5]),
                                 objects.get(key), source=_source(key[3], key[4], order))
    for after, before in peers.items():
        if after == before:
            complete = False
            continue
        events[after]["peer"] = ids[before]
    # Schema-v1 CausalSlice has no event-history coverage declaration. Keep
    # the projection fail-closed so an apparently open hold or pending wait
    # cannot be promoted into a complete-trace verdict.
    return _trace("keel-obsd", "1", build_id, False, list(events.values()))


def normalize_flight_recorder(contents):
    """Read a native GetManifest reply followed by PollRing reply frames.

    This export contains filtered worker rings. It has no capture-wide
    coverage declaration, so even a drained ring is incomplete for analysis.
    Raw records retain their tier-0 anchor kind and provide no
    synchronization objects. Producer-extension records carry semantic kinds,
    lifetime-qualified objects, an explicit task sequence, and I/O match
    tokens. A task split across worker rings without producer sequences has
    no evidenced total order.
    """
    offset = 0
    build_id = None
    records = defaultdict(list)
    record_order = 0
    while offset < len(contents):
        if len(contents) - offset < _WIRE_HEADER.size:
            break
        magic, version, opcode, size, _, _, status, crc = _WIRE_HEADER.unpack_from(contents, offset)
        if magic != 0x53424F4B or version != 1 or size > 65536:
            raise ValueError("invalid flight recorder wire header")
        start = offset + _WIRE_HEADER.size
        end = start + size
        if end > len(contents):
            break
        body = contents[start:end]
        if zlib.crc32(contents[offset:start - 4] + bytes(4) + body) != crc:
            raise ValueError("invalid flight recorder frame CRC")
        offset = end

        if build_id is None:
            if opcode != 1 or status != 0 or size != 32 + len(_ANCHORS) * 8:
                raise ValueError("expected a v1 GetManifest reply")
            build_id = body[:32].hex()
        elif opcode != 7:
            raise ValueError("expected a PollRing reply")
        elif body and status in (0, 1):
            if size < 8:
                raise ValueError("invalid PollRing payload")
            count, _dropped = struct.unpack_from("<II", body)
            if count > 16 or size != 8 + count * _RING_RECORD.size:
                raise ValueError("invalid PollRing record count")
            page = list(_RING_RECORD.iter_unpack(body[8:]))
            if len({record[5] for record in page}) > 1:
                raise ValueError("mixed workers in PollRing page")
            for record in page:
                _, entity, _, generation, *_ = record
                task = _qualified("task", entity, generation)
                records[task or f"unknown-task:{len(records)}"].append((record_order, record))
                record_order += 1

    if build_id is None:
        raise ValueError("missing flight recorder build manifest")
    events = []
    io_matches = defaultdict(lambda: ([], []))
    for task, task_records in sorted(records.items()):
        producer = [((raw[7] & _PRODUCER_RECORD_VERSION_MASK) == _PRODUCER_RECORD_VERSION_1)
                    for _, raw in task_records]
        if all(producer):
            explicit = len({raw[10] for _, raw in task_records}) == len(task_records)
            ordered = sorted(task_records, key=lambda item: item[1][10]) if explicit else task_records
            order = "producer" if explicit else "missing"
        else:
            workers = {raw[5] for _, raw in task_records}
            # A worker ring is FIFO. A migrated task spread across worker
            # rings has no evidence for a total timestamp order.
            ordered = task_records
            explicit = not any(producer) and len(workers) == 1
            order = "fifo" if explicit else "missing"
        for fallback_seq, (_, record) in enumerate(ordered):
            _, _, request, _, site, worker, kind, flags, obj_id, epoch, value = record
            producer_record = (flags & _PRODUCER_RECORD_VERSION_MASK) == _PRODUCER_RECORD_VERSION_1
            semantic_record = producer_record or _semantic_ring_kind(kind)
            seq = value if producer_record and explicit else fallback_seq
            domain = _SEMANTIC_DOMAIN.get(kind) if semantic_record else None
            obj = _qualified(domain, obj_id, epoch) if domain else None
            event = _event(f"{task}/{seq}", task, seq, _native_kind(kind), obj,
                           source=_source(site, worker, order))
            events.append(event)
            if semantic_record and kind in (0x106, 0x107) and obj is not None and request:
                io_matches[(obj, request)][kind - 0x106].append(event)
    for sends, receives in io_matches.values():
        if len(sends) == len(receives) == 1:
            receives[0]["peer"] = sends[0]["id"]
    return _trace("rt_obs_stub", "1", build_id, False, events)


def normalize_structured(contents):
    """Read std.obs.Logger lines using the RFC-0012 application fields.

    The logger supplies level/msg/fields. The capture application supplies
    rfc12.capture, rfc12.event and rfc12.end messages and their scalar fields.
    """
    rows, complete = _json_lines(contents)
    events, build_id = [], None
    finished = False
    for row in rows:
        msg, fields = row["msg"], row["fields"]
        if msg == "rfc12.capture":
            if build_id is not None or type(fields["version"]) is not int or fields["version"] != 1:
                raise ValueError("duplicate or unknown structured capture version")
            build_id = fields["build_id"]
        elif msg in {"rfc12.event", "rfc12.end"}:
            if finished or build_id is None:
                raise ValueError("structured record outside capture")
            if msg == "rfc12.end":
                finished = True
                complete &= fields.get("complete") is True and fields.get("dropped", 0) == 0
                continue
            obj = None
            if "object_id" in fields:
                domain = fields.get("object_kind")
                if _string(domain) and domain.isidentifier():
                    obj = _qualified(domain, fields["object_id"], fields.get("object_generation"))
                complete &= obj is not None
            events.append(_event(fields["id"], fields["task"], fields["seq"],
                                 fields["kind"], obj, fields.get("peer"), fields.get("source")))
        elif msg == "rfc12.loss":
            complete = False
    if build_id is None:
        raise ValueError("missing structured capture header")

    ids = {event["id"] for event in events}
    for event in events:
        if (event["peer"] is not None
                and (event["peer"] not in ids or event["peer"] == event["id"])):
            complete = False
            event["peer"] = None
    events.sort(key=lambda event: (event["task"], event["seq"]))
    return _trace("std.obs.Logger", "1", build_id, complete and finished, events)


def load_trace(path, producer):
    """Normalize a capture file using its declared producer."""
    adapter = {
        "keel-obsd": normalize_obsd,
        "rt_obs_stub": normalize_flight_recorder,
        "std.obs.Logger": normalize_structured,
    }[producer]
    return adapter(Path(path).read_bytes())
