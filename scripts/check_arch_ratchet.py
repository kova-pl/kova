#!/usr/bin/env python3
# verify_cmd: python3 -B scripts/audit_stage1_boundaries.py && python3 -B scripts/audit_std_core_boundaries.py && python3 -B scripts/check_arch_ratchet.py && python3 -m unittest tests/tooling/test_arch_ratchet.py tests/cli/test_r22_tls_sansio.py && git diff --check
"""Enforce the Wave 1A architecture cleanup invariants."""
from __future__ import annotations

import subprocess
import sys
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = ("compiler", "scripts", "tools")
FORBIDDEN = ("--emit-kir", "CBPIR_MOD_CLEANUP_PUSH_COMPAT")
FORBIDDEN_PATHS = ("experiments/compiler-rewrite", "kova/x/ui", "x/ui/")
FORBIDDEN_TOP_LEVEL_DIRS = ("core",)
RETIRED_CORE_IMPORT = re.compile(r"^\s*(?:pub\s+)?(?:lazy\s+)?import\s+core(?:\.|\b)")
KEEL_ENV = "keel_env_get(\"KEEL_"
ZERO_UNSAFE_PACKAGES = ("x/yaml", "x/toml")
BASELINE_ABSENT_FILES = ("core/math.kova",)

# Hard non-increasing compiler architecture ceilings (Wave A ratchets).
# Lower these constants whenever migrations reduce legacy patterns further.
MAX_COMPILER_STAGE1_STORAGE_IMPORTS = 242
MAX_COMPILER_DEFER_DESTROY = 769
MAX_COMPILER_HOST_SETENV = 0
MAX_COMPILER_KOVA_ENV_GET = 15

HOST_SETENV_SYMBOL = "keel_rt_host_setenv"
KOVA_ENV_GET_PREFIX = 'keel_env_get("KOVA_'
STAGE1_STORAGE_IMPORT_RE = re.compile(r"^\s*import\s+stage1\.storage\b", re.MULTILINE)
DEFER_DESTROY_RE = re.compile(r"\bdefer\b[^\n]*\.destroy\s*\(")
KOVA_ENV_GET_RE = re.compile(r'keel_env_get\s*\(\s*"KOVA_')
RAW_LAYOUT_CONSTANT = re.compile(
    r"^\s*(?:pub\s+)?const\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*(?:_OFFSET|_BYTES))"
    r"\s*:\s*[^=]+?=\s*(?:0x[0-9A-Fa-f]+|[0-9]+)\s*$"
)
STATIC_ASSERT_START = re.compile(r"\b(?:_Static_assert|static_assert)\s*\(")
BASELINE_RAW_LAYOUT_CONSTANTS = frozenset({
    "runtime/collections/typed_buffer.kova::WORD_BYTES",
    "runtime/core/allocation.kova::KOVA_TRACK_SLOT_BYTES",
    "runtime/core/decisions.kova::KOVA_DECISION_BYTES",
    "runtime/core/domain.kova::KOVA_DOMAIN_BYTES",
    "runtime/core/domain.kova::KOVA_SCOPE_BYTES",
    "runtime/core/fatal.kova::KOVA_PACKET_BYTES",
    "runtime/core/replay.kova::KOVA_REPLAY_HASH_OFFSET",
    "runtime/core/sim.kova::KOVA_NAME_BYTES",
    "runtime/coro/stackless.kova::S_BYTES",
    "runtime/coro/stackless.kova::T_BYTES",
    "runtime/coro/stackless.kova::RT_NODE_BYTES",
    "runtime/debug/packet.kova::V1_BYTES",
    "runtime/debug/packet.kova::V2_BYTES",
    "runtime/debug/packet.kova::TRAP_BYTES",
    "runtime/fs/atomic.kova::TEMP_DIR_BYTES",
    "runtime/fs/atomic.kova::TEMP_FILE_BYTES",
    "runtime/http/send.kova::SEND_STATE_META_OFFSET",
    "runtime/io/linear.kova::MAX_FILE_OFFSET",
    "runtime/mem/arena_core.kova::ARENA_CACHE_CHUNKS_OFFSET",
    "runtime/mem/arena_core.kova::CHUNK_POOL_CHECKED_OUT_OFFSET",
    "runtime/mem/arena_core.kova::CHUNK_RECORD_ARENA_OFFSET",
    "runtime/mem/arena_core.kova::CHUNK_RECORD_BINDING_OFFSET",
    "runtime/mem/arena_core.kova::CHUNK_RECORD_BUMP_LIMIT_OFFSET",
    "runtime/mem/arena_core.kova::CHUNK_RECORD_LEGACY_BORROWS_OFFSET",
    "runtime/mem/arena_core.kova::CHUNK_RECORD_LOGICAL_END_OFFSET",
    "runtime/mem/arena_core.kova::DMA_PIN_COUNT_OFFSET",
    "runtime/mem/arena_core.kova::HEADER_ACTIVE_BORROWS_OFFSET",
    "runtime/mem/arena_core.kova::HEADER_ARENA_FIRST_OFFSET_OFFSET",
    "runtime/mem/arena_core.kova::HEADER_DESTROYED_OFFSET",
    "runtime/mem/arena_core.kova::HEADER_LIVE_OBJECTS_OFFSET",
    "runtime/mem/arena_core.kova::HEADER_USED_BYTES_OFFSET",
    "runtime/mem/arena_core.kova::LEASE_OVERSIZED_OFFSET",
    "runtime/mem/arena_core.kova::LEASE_REFS_OFFSET",
    "runtime/mem/arena_core.kova::LEASE_STATE_OFFSET",
    "runtime/mem/arena_core.kova::LEASE_STATS_OFFSET",
    "runtime/mem/arena_core.kova::MANAGER_CURRENT_OFFSET",
    "runtime/mem/arena_core.kova::MANAGER_ISLAND_FLAGS_OFFSET",
    "runtime/mem/arena_core.kova::MANAGER_LEASE_OFFSET",
    "runtime/mem/arena_core.kova::MANAGER_MODAL_OFFSET",
    "runtime/mem/arena_core.kova::MANAGER_LABEL_OFFSET",
    "runtime/mem/arena_core.kova::MANAGER_OWNER_ID_OFFSET",
    "runtime/mem/arena_core.kova::STATS_ACTIVE_BORROWS_OFFSET",
    "runtime/mem/arena_core.kova::STATS_LIVE_OBJECTS_OFFSET",
    "runtime/mem/arena_core.kova::MAX_FIRST_OFFSET",
    "runtime/mem/arena_island.kova::CHUNK_BYTES",
    "runtime/mem/arena_layout.kova::CHUNK_BYTES",
    "runtime/mem/arena_observation.kova::MAX_OFFSET",
    "runtime/mem/arena_pool.kova::ARENA_CACHE_CHUNK_COUNT_OFFSET",
    "runtime/mem/arena_pool.kova::ARENA_CACHE_IDS_LEFT_OFFSET",
    "runtime/mem/arena_pool.kova::ARENA_CACHE_MANAGERS_OFFSET",
    "runtime/mem/arena_pool.kova::ARENA_CACHE_MANAGER_COUNT_OFFSET",
    "runtime/mem/arena_pool.kova::ARENA_CACHE_NEXT_ID_OFFSET",
    "runtime/mem/arena_pool.kova::ARENA_CACHE_REUSED_OFFSET",
    "runtime/mem/arena_pool.kova::CHAIN_COUNT_OFFSET",
    "runtime/mem/arena_pool.kova::CHAIN_LAST_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_POOL_CHECKED_OUT_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_POOL_FREE_COUNT_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_POOL_LAZY_RECLAIMS_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_POOL_OWNED_CHUNKS_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_POOL_TOTAL_ALLOCATED_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_POOL_TOTAL_REUSED_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_ARENA_NEXT_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_ARENA_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_ARENA_PREV_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_BINDING_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_HASH_LINK_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_HASH_NEXT_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_KIND_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_ORIGIN_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_POOL_LINK_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_POOL_NEXT_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_POOL_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_SPAN_BYTES_OFFSET",
    "runtime/mem/arena_pool.kova::CHUNK_RECORD_STATE_OFFSET",
    "runtime/mem/arena_pool.kova::HEADER_ISLAND_FLAGS_OFFSET",
    "runtime/mem/arena_pool.kova::LEASE_REFS_OFFSET",
    "runtime/mem/arena_pool.kova::POOL_STORAGE_NEXT_GENERATION_OFFSET",
    "runtime/mem/arena_pool.kova::POOL_STORAGE_QUARANTINED_OFFSET",
    "runtime/mem/arena_pool.kova::POOL_STORAGE_QUARANTINE_NEXT_OFFSET",
    "runtime/mem/arena_pool.kova::POOL_STORAGE_QUARANTINE_OFFSET",
    "runtime/mem/arena_pool.kova::POOL_STORAGE_SANITIZE_OFFSET",
    "runtime/mem/arena_wasm.kova::PAGE_BYTES",
    "runtime/obs/native_event_ring.kova::WORKER_BYTES",
    "runtime/obs/native_ledger.kova::RING_BYTES",
    "runtime/obs/native_ledger.kova::CONFIG_BYTES",
    "runtime/obs/native_ledger.kova::NATIVE_PAYLOAD_BYTES",
    "runtime/obs/native_ledger.kova::AUTH_BYTES",
    "runtime/obs/native_ledger.kova::POLL_BYTES",
    "runtime/obs/native_ledger.kova::CLOSE_BYTES",
    "runtime/obs/native_log.kova::RECORD_BYTES",
    "runtime/obs/native_log.kova::FIELD_BYTES",
    "runtime/obs/native_wire.kova::HEADER_BYTES",
    "runtime/obs/ring_core.kova::RECORD_BYTES",
    "runtime/obs/ring_core.kova::HEADER_BYTES",
    "runtime/obs/ring_core.kova::MAX_TOTAL_BYTES",
    "runtime/obs/wire.kova::NATIVE_HEADER_BYTES",
    "runtime/obs/wire.kova::BOOT_CONTRACT_HEADER_BYTES",
    "runtime/sched/core.kova::PARKED_TOTAL_OFFSET",
    "runtime/sched/core.kova::CLEANUP_DESC_OFFSET",
    "runtime/sched/deque.kova::BOTTOM_OFFSET",
    "runtime/sched/deque.kova::STORAGE_OFFSET",
    "runtime/sched/manager.kova::M_BYTES",
    "runtime/sched/timer.kova::BUCKETS_OFFSET",
    "runtime/sync/once.kova::CACHE_COUNT_OFFSET",
    "runtime/sync/select.kova::MAX_REGISTRATION_BYTES",
    "runtime/sync/shared_lock.kova::CLEANUP_BYTES",
    "runtime/thin/client.kova::FRAME_HEADER_BYTES",
})


def tracked_files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "--", *SCAN_ROOTS],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return [ROOT / line for line in result.stdout.splitlines()]


def raw_layout_constants() -> set[str]:
    found = set()
    for path in (ROOT / "runtime").rglob("*.kova"):
        for line in path.read_text(encoding="utf-8").splitlines():
            match = RAW_LAYOUT_CONSTANT.match(line)
            if match:
                found.add(f"{path.relative_to(ROOT).as_posix()}::{match.group('name')}")
    return found


def native_source_text() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in (ROOT / "runtime" / "native").rglob("*")
        if path.is_file() and path.suffix in {".c", ".h"}
    )


def _without_c_comments_and_literals(text: str) -> str:
    text = re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.DOTALL)
    return re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', "", text)


def native_static_assert_expressions() -> list[str]:
    text = _without_c_comments_and_literals(native_source_text())
    expressions: list[str] = []
    for match in STATIC_ASSERT_START.finditer(text):
        depth = 1
        index = match.end()
        while index < len(text) and depth:
            if text[index] == "(":
                depth += 1
            elif text[index] == ")":
                depth -= 1
            index += 1
        if depth == 0:
            expressions.append(text[match.end():index - 1])
    return expressions


def compiler_ratchet_counts(compiler_root: Path | None = None) -> dict[str, int]:
    target = (ROOT / "compiler") if compiler_root is None else compiler_root
    counts = {
        "stage1_storage_imports": 0,
        "defer_destroy": 0,
        "host_setenv": 0,
        "kova_env_get": 0,
    }
    if not target.is_dir():
        return counts
    for path in sorted(target.rglob("*.kova")):
        text = path.read_text(encoding="utf-8")
        if STAGE1_STORAGE_IMPORT_RE.search(text):
            counts["stage1_storage_imports"] += 1
        counts["defer_destroy"] += len(DEFER_DESTROY_RE.findall(text))
        counts["host_setenv"] += text.count(HOST_SETENV_SYMBOL)
        counts["kova_env_get"] += len(KOVA_ENV_GET_RE.findall(text))
    return counts


def check_compiler_ratchets(compiler_root: Path | None = None) -> list[str]:
    counts = compiler_ratchet_counts(compiler_root)
    checks = (
        ("stage1_storage_imports", MAX_COMPILER_STAGE1_STORAGE_IMPORTS,
         "compiler/ files importing stage1.storage"),
        ("defer_destroy", MAX_COMPILER_DEFER_DESTROY,
         "compiler/ defer .destroy() occurrences"),
        ("host_setenv", MAX_COMPILER_HOST_SETENV,
         "compiler/ keel_rt_host_setenv occurrences"),
        ("kova_env_get", MAX_COMPILER_KOVA_ENV_GET,
         'compiler/ keel_env_get("KOVA_ occurrences'),
    )
    violations: list[str] = []
    for key, ceiling, label in checks:
        observed = counts[key]
        if observed > ceiling:
            violations.append(
                f"{label} exceeded ratchet ceiling: {observed} > {ceiling}"
            )
    return violations


def main() -> int:
    violations: list[str] = []
    for directory in FORBIDDEN_TOP_LEVEL_DIRS:
        if (ROOT / directory).exists():
            violations.append(f"retired top-level directory remains: {directory}/")
    violations.extend(check_compiler_ratchets())
    for name in BASELINE_ABSENT_FILES:
        if (ROOT / name).exists():
            violations.append(f"post-#693 file remains: {name}")
    for package in ZERO_UNSAFE_PACKAGES:
        for path in (ROOT / package).rglob("*.kova"):
            for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"\bunsafe\b", line):
                    violations.append(f"{path.relative_to(ROOT)}:{line_number}: unsafe in ratcheted package")
    native_asserts = native_static_assert_expressions()
    for constant in sorted(raw_layout_constants() - BASELINE_RAW_LAYOUT_CONSTANTS):
        name = constant.rsplit("::", 1)[1]
        if not any(re.search(rf"\b{re.escape(name)}\b", expression)
                   for expression in native_asserts):
            violations.append(f"new raw layout constant lacks native _Static_assert: {constant}")
    for path in tracked_files():
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if path == ROOT / "scripts/check_arch_ratchet.py":
            continue
        for line_number, line in enumerate(text.splitlines(), 1):
            for token in FORBIDDEN:
                if token in line:
                    violations.append(f"{path.relative_to(ROOT)}:{line_number}: {token}")
            if path.parts[-2:] and path.parts[0] == "compiler" and KEEL_ENV in line:
                violations.append(f"{path.relative_to(ROOT)}:{line_number}: KEEL_ environment fallback")
    result = subprocess.run(["git", "ls-files"], cwd=ROOT, check=True,
                            capture_output=True, text=True)
    for name in result.stdout.splitlines():
        if any(token in name for token in FORBIDDEN_PATHS):
            violations.append(f"tracked path remains: {name}")
        if any(name.startswith(f"{directory}/") for directory in FORBIDDEN_TOP_LEVEL_DIRS):
            violations.append(f"tracked retired core path remains: {name}")
        if name.endswith(".kova"):
            file_path = ROOT / name
            if file_path.is_file():
                try:
                    file_text = file_path.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                stripped = _without_c_comments_and_literals(file_text)
                has_sibling_core = (file_path.parent / "core.kova").is_file()
                for line_number, line in enumerate(stripped.splitlines(), 1):
                    match = RETIRED_CORE_IMPORT.match(line)
                    if match:
                        if match.group(0).endswith(".") or not has_sibling_core:
                            violations.append(f"{name}:{line_number}: retired `import core.` remains")
    if violations:
        print("architecture ratchet failed:", file=sys.stderr)
        print("\n".join(violations), file=sys.stderr)
        return 1
    print("architecture ratchet passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
