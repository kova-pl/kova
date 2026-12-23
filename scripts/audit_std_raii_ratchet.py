#!/usr/bin/env python3
# verify_cmd: python3 -B scripts/audit_std_raii_ratchet.py && python3 -B -m unittest -v tests/tooling/test_std_raii_ratchet.py tests/tooling/test_with_capability_corpus.py && cc -std=c11 -fsyntax-only -Iruntime/abi/include -Iruntime/native runtime/native/rt_core_pal.c && git diff --check
"""Audit public standard-library handle structs for RAII cleanup."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
# Legacy shared managers retain copy semantics because existing callers borrow
# their handles across tasks. New public handles must not be added here.
DEFAULT_ALLOWLIST: set[tuple[str, str]] = {
    ("std/task/task.kova", "TaskMgr"),
    ("std/collections/cmap/cmap.kova", "ConcurrentMap"),
    ("std/collections/cmap/contract.kova", "ConcurrentMapContract"),
    ("std/collections/cmap/frozen/atomic_frozen.kova", "AtomicFrozen"),
    ("std/collections/cmap/swap_box.kova", "SwapBox"),
    ("std/collections/vec.kova", "BoundedVec"),
    ("std/err/err.kova", "ServiceErrMgr"),
    ("std/err/err.kova", "StrictErrMgr"),
    ("std/fs/fs.kova", "OsFs"),
    ("std/internal/sync.kova", "CoMutex"),
    ("std/io/io.kova", "Reactor"),
    ("std/mem/mem.kova", "ArenaMgr"),
    ("std/mem/mem.kova", "QuotaArenaMgr"),
    ("std/mem/mem.kova", "PoolMgr"),
    ("std/mem/mem.kova", "BudgetArenaMgr"),
    ("std/mem/mem.kova", "GenPool64Mgr"),
    ("std/obs/logging/task_fields.kova", "TaskLogFields"),
    ("std/obs/span.kova", "MemorySpanCollector"),
    ("std/compress/gzip/header.kova", "GzipHeader"),
    ("std/compress/gzip/header.kova", "GzipHeaderRead"),
    ("std/obs/logging/output.kova", "BufferSink"),
    ("std/obs/logging/output.kova", "QueuedStreamSink"),
    ("std/obs/obs.kova", "MetricsRegistry"),
    ("std/sync/broadcast/broadcast.kova", "Broadcast"),
    ("std/sync/broadcast/broadcast.kova", "Receiver"),
    ("std/sync/byte_channel.kova", "ByteBoundedChannel"),
    ("std/sync/channel.kova", "Channel"),
    ("std/sync/channel.kova", "Oneshot"),
    ("std/sync/locks.kova", "Semaphore"),
    ("std/sync/locks.kova", "Completion"),
    ("std/sync/locks.kova", "LockSlot"),
    ("std/sync/locks.kova", "Mutex"),
    ("std/sync/locks.kova", "Once"),
    ("std/sync/locks.kova", "WaitGroup"),
    ("std/sync/locks.kova", "OnceState"),
    ("std/sync/locks.kova", "BarrierState"),
    ("std/sync/permit_pool.kova", "PermitPool"),
    ("std/sync/rwlock/rwlock.kova", "RwLock"),
    ("std/sync/watch_flight.kova", "Watch"),
    ("std/sync/watch_flight.kova", "SingleFlight"),
    ("std/sys/foreign_lease.kova", "ForeignMemoryLedger"),
    ("std/sys/mmap.kova", "PageLease"),
    ("std/sys/mmap.kova", "SuspendFrameCancelLedger"),
    ("std/sys/verified_frame.kova", "ExternalBufferCapsule"),
    ("std/testing/snapshot/prop/prop.kova", "PropReplay"),
    ("std/tls/tls.kova", "SharedTlsClientConfig"),
    ("std/tls/tls.kova", "SharedTlsServerConfig"),
}
STRUCT_RE = re.compile(
    r"(?m)^(?:(?P<unique>@unique)\s*\n)?pub\s+struct\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:\[[^\n{}]+\])?\s*\{"
)
IMPL_RE = re.compile(
    r"(?m)^impl(?:\[[^\n{}]+\])?\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*(?:\[[^\n{}]+\])?)\s*\{"
)
DESTROY_RE = re.compile(
    r"\bpub\s+fn\s+destroy\s*\(\s*"
    r"(?:(?:move|mut|ref)(?:\s+(?:mut|ref))?\s+)?self\s*\)"
)


@dataclass(frozen=True)
class Finding:
    path: str
    name: str
    line: int


def _balanced_body(source: str, start: int) -> str:
    depth = 0
    opened = False
    for index in range(start, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
            opened = True
        elif char == "}" and opened:
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    return source[start:]


def _impl_has_destroy(source: str, name: str, struct_end: int) -> bool:
    for match in IMPL_RE.finditer(source, struct_end):
        impl_name = match.group("name").split("[", 1)[0]
        if impl_name != name:
            continue
        if DESTROY_RE.search(_balanced_body(source, match.start())):
            return True
    return False


def find_manual_destroy_handles(root: Path = ROOT) -> list[Finding]:
    findings: list[Finding] = []
    std = root / "std"
    for path in sorted(std.rglob("*.kova")):
        source = path.read_text(encoding="utf-8")
        for match in STRUCT_RE.finditer(source):
            if match.group("unique") is None and _impl_has_destroy(
                source, match.group("name"), match.end()
            ):
                findings.append(Finding(
                    path=path.relative_to(root).as_posix(),
                    name=match.group("name"),
                    line=source.count("\n", 0, match.start()) + 1,
                ))
    return findings


def audit(root: Path = ROOT, allowlist: set[tuple[str, str]] = DEFAULT_ALLOWLIST) -> list[Finding]:
    return [item for item in find_manual_destroy_handles(root)
            if (item.path, item.name) not in allowlist]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    findings = audit(args.root)
    if findings:
        for item in findings:
            print(f"{item.path}:{item.line}: public non-@unique handle has destroy(self): {item.name}")
        return 1
    print("std RAII ratchet passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
