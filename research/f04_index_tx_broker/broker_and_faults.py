#!/usr/bin/env python3
"""Short-lived AF_UNIX broker, 1/4/16/32 concurrency driver, and kill-point/GC fault suite for F-04."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import socket
import statistics
import tempfile
import threading
import time
from typing import Any

from research.f04_index_tx_broker.index_adapters import (
    ActionEntry,
    BaseCacheIndexAdapter,
    KILL_AFTER_AC_VISIBLE,
    KILL_AFTER_COMMIT_JOURNAL,
    KILL_AFTER_MANIFEST_WRITTEN,
    KILL_AT_FENCING_REJECTED,
    LeaseToken,
    SimulatedKillPointCrash,
    StaleFenceRejectedError,
    create_index_adapter,
)


class ShortLivedUnixBroker:
    """Ephemeral on-demand AF_UNIX socket broker wrapping any BaseCacheIndexAdapter.

    Serializes index transactions over a local stream socket without requiring a permanent
    background daemon, and supports deterministic broker restart mid-workload.
    """

    def __init__(self, adapter: BaseCacheIndexAdapter, socket_path: Path) -> None:
        self.adapter = adapter
        self.socket_path = socket_path
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._srv_sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            self.socket_path.unlink()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.socket_path))
        srv.listen(64)
        srv.settimeout(0.05)
        self._srv_sock = srv
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._srv_sock is not None:
            self._srv_sock.close()
            self._srv_sock = None
        if self.socket_path.exists():
            self.socket_path.unlink()

    def restart(self) -> None:
        """Simulate short-lived broker idle exit and fresh restart with recovery."""
        self.stop()
        self.adapter.recover()
        self.start()

    def _serve_loop(self) -> None:
        assert self._srv_sock is not None
        while not self._stop_event.is_set():
            try:
                conn, _ = self._srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn: socket.socket) -> None:
        with conn:
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
            t_wait = time.perf_counter_ns()
            with self._lock:
                self.adapter.metrics.lock_wait_ns += time.perf_counter_ns() - t_wait
                resp = self._dispatch(req)
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    def _dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        op = req["op"]
        try:
            if op == "lookup":
                hit = self.adapter.lookup(req["action_key"])
                if hit is None:
                    return {"ok": True, "entry": None}
                return {
                    "ok": True,
                    "entry": {
                        "action_key": hit.action_key,
                        "manifest_digest": hit.manifest_digest,
                        "blob_digests": list(hit.blob_digests),
                        "fence_token": hit.fence_token,
                        "epoch_generation": hit.epoch_generation,
                    },
                }
            if op == "acquire_lease":
                lt = self.adapter.acquire_lease(
                    req["action_key"],
                    req["producer_id"],
                    int(req["now_ms"]),
                    int(req.get("ttl_ms", 30_000)),
                )
                return {
                    "ok": True,
                    "lease": {
                        "action_key": lt.action_key,
                        "producer_id": lt.producer_id,
                        "lease_id": lt.lease_id,
                        "fence_token": lt.fence_token,
                        "epoch_generation": lt.epoch_generation,
                        "expires_at_ms": lt.expires_at_ms,
                    },
                }
            if op == "publish":
                ld = req["lease"]
                lt = LeaseToken(
                    action_key=ld["action_key"],
                    producer_id=ld["producer_id"],
                    lease_id=int(ld["lease_id"]),
                    fence_token=int(ld["fence_token"]),
                    epoch_generation=int(ld["epoch_generation"]),
                    expires_at_ms=int(ld["expires_at_ms"]),
                )
                ent = self.adapter.publish(
                    lt,
                    req["manifest_digest"],
                    list(req["blob_digests"]),
                    int(req["now_ms"]),
                )
                return {
                    "ok": True,
                    "entry": {
                        "action_key": ent.action_key,
                        "manifest_digest": ent.manifest_digest,
                        "blob_digests": list(ent.blob_digests),
                        "fence_token": ent.fence_token,
                        "epoch_generation": ent.epoch_generation,
                    },
                }
            return {"ok": False, "error": f"unknown_op:{op}"}
        except StaleFenceRejectedError as exc:
            return {"ok": False, "error_kind": "stale_fence", "error": str(exc)}


def _broker_rpc(socket_path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
        cli.connect(str(socket_path))
        cli.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = cli.recv(4096)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))


def run_kill_point_and_gc_fault_suite(scratch_base: Path | None = None) -> dict[str, Any]:
    """Verify all 4 kill points, stale producer fencing, paused-publisher GC race, and SQLite network FS block."""
    own_tmp = False
    if scratch_base is None:
        scratch_base = Path(tempfile.mkdtemp(prefix="kovar_f04_faults_"))
        own_tmp = True
    else:
        scratch_base.mkdir(parents=True, exist_ok=True)

    try:
        adapter_ids = (
            "A_loose_index_recoverable",
            "B_sealed_segment_tx_log",
            "C_local_sqlite_wal",
        )
        per_adapter: dict[str, Any] = {}

        for aid in adapter_ids:
            adir = scratch_base / aid
            if adir.exists():
                shutil.rmtree(adir)
            adp = create_index_adapter(aid, adir, fsync_commits=False)
            blob_a = adp.write_cas_blob(b"artifact-payload-alpha")
            blob_b = adp.write_cas_blob(b"artifact-payload-beta")

            # 1. KP1: Crash right after staged manifest written -> orphan manifest MUST NOT resurrect!
            lease1 = adp.acquire_lease("act_kp1", "prod_1", now_ms=1000)
            try:
                adp.publish(
                    lease1,
                    "manifest_orphan_1",
                    [blob_a],
                    now_ms=1010,
                    kill_point=KILL_AFTER_MANIFEST_WRITTEN,
                )
            except SimulatedKillPointCrash:
                pass
            rec_kp1 = adp.recover()
            kp1_orphan_never_resurrected = (
                adp.lookup("act_kp1") is None and rec_kp1["quarantined_orphan_manifests"] == 1
            )

            # 2. KP2: Superseded producer attempts publish -> fencing rejects & preserves newer winner!
            lease_old = adp.acquire_lease("act_kp2", "prod_slow", now_ms=2000)
            lease_new = adp.acquire_lease("act_kp2", "prod_fast", now_ms=2005)
            adp.publish(lease_new, "manifest_winner_new", [blob_b], now_ms=2010)
            fenced_rejected = False
            try:
                adp.publish(
                    lease_old,
                    "manifest_stale_old",
                    [blob_a],
                    now_ms=2020,
                    kill_point=KILL_AT_FENCING_REJECTED,
                )
            except SimulatedKillPointCrash:
                fenced_rejected = True
            adp.recover()
            winner_after_kp2 = adp.lookup("act_kp2")
            kp2_fencing_preserved_winner = (
                fenced_rejected
                and winner_after_kp2 is not None
                and winner_after_kp2.manifest_digest == "manifest_winner_new"
            )

            # 3. KP3: Crash after commit journal / WAL commit -> recovery makes committed AC visible!
            lease3 = adp.acquire_lease("act_kp3", "prod_3", now_ms=3000)
            try:
                adp.publish(
                    lease3,
                    "manifest_committed_3",
                    [blob_a],
                    now_ms=3010,
                    kill_point=KILL_AFTER_COMMIT_JOURNAL,
                )
            except SimulatedKillPointCrash:
                pass
            adp.recover()
            hit_kp3 = adp.lookup("act_kp3")
            kp3_committed_recovered = (
                hit_kp3 is not None and hit_kp3.manifest_digest == "manifest_committed_3"
            )

            # 4. KP4: Crash after AC visible before lease cleanup -> idempotent recovery!
            lease4 = adp.acquire_lease("act_kp4", "prod_4", now_ms=4000)
            try:
                adp.publish(
                    lease4,
                    "manifest_visible_4",
                    [blob_b],
                    now_ms=4010,
                    kill_point=KILL_AFTER_AC_VISIBLE,
                )
            except SimulatedKillPointCrash:
                pass
            adp.recover()
            hit_kp4 = adp.lookup("act_kp4")
            kp4_visible_preserved = (
                hit_kp4 is not None and hit_kp4.manifest_digest == "manifest_visible_4"
            )

            # 5. Paused-Publisher + GC Race:
            # Producer writes unreferenced blob_paused, acquires lease (ttl=100ms), then pauses for 500ms.
            # GC runs at t=5500ms, expires the lease, advances retired_generation, and sweeps blob_paused.
            # Even if producer re-materializes or checks file existence, retired_generation rejects publish!
            blob_paused = adp.write_cas_blob(b"ephemeral-blob-swept-by-gc")
            paused_lease = adp.acquire_lease("act_gc_race", "prod_paused", now_ms=5000, ttl_ms=100)
            gc_stats = adp.retire_and_gc(now_ms=5500)
            # Simulate attacker/buggy producer re-dropping blob file onto disk and attempting to publish retired lease:
            adp.write_cas_blob(b"ephemeral-blob-swept-by-gc")
            retired_publish_blocked = False
            try:
                adp.publish(paused_lease, "manifest_zombie", [blob_paused], now_ms=5600)
            except StaleFenceRejectedError:
                retired_publish_blocked = True
            gc_race_safe = (
                gc_stats["swept_blobs"] >= 1
                and retired_publish_blocked
                and adp.lookup("act_gc_race") is None
            )

            per_adapter[aid] = {
                "kp1_orphan_never_resurrected": kp1_orphan_never_resurrected,
                "kp2_fencing_preserved_winner": kp2_fencing_preserved_winner,
                "kp3_committed_recovered": kp3_committed_recovered,
                "kp4_visible_preserved": kp4_visible_preserved,
                "gc_race_retired_generation_blocked": gc_race_safe,
                "all_passed": all(
                    [
                        kp1_orphan_never_resurrected,
                        kp2_fencing_preserved_winner,
                        kp3_committed_recovered,
                        kp4_visible_preserved,
                        gc_race_safe,
                    ]
                ),
            }
            shutil.rmtree(adir, ignore_errors=True)

        # Verify negative control X fails the paused-publisher GC race (dangling / retired resurrection)!
        x_dir = scratch_base / "neg_control_x"
        x_adp = create_index_adapter("X_uncoordinated_loose_no_fence", x_dir)
        b_zombie = x_adp.write_cas_blob(b"zombie-blob")
        x_lease = x_adp.acquire_lease("act_x_race", "prod_paused", now_ms=5000, ttl_ms=100)
        x_adp.retire_and_gc(now_ms=5500)
        # X blindly publishes manifest pointing to already-GC'd b_zombie!
        x_adp.publish(x_lease, "dangling_manifest", [b_zombie], now_ms=5600)
        x_entry = x_adp.lookup("act_x_race")
        negative_control_vetoed = (
            x_entry is not None and not x_adp.has_cas_blob(b_zombie)
        )
        shutil.rmtree(x_dir, ignore_errors=True)

        # Verify SQLite WAL explicitly refuses network filesystems.
        sqlite_netfs_refused = False
        try:
            create_index_adapter("C_local_sqlite_wal", scratch_base / "netfs_sqlite", is_network_fs=True)
        except ValueError:
            sqlite_netfs_refused = True

        return {
            "per_adapter": per_adapter,
            "negative_control_x_vetoed_on_dangling_gc_publish": negative_control_vetoed,
            "sqlite_wal_network_fs_refused": sqlite_netfs_refused,
        }
    finally:
        if own_tmp:
            shutil.rmtree(scratch_base, ignore_errors=True)


def run_concurrency_scaling_matrix(
    scratch_base: Path,
    *,
    client_counts: tuple[int, ...] = (1, 4, 16, 32),
    ops_per_client: int = 8,
) -> dict[str, Any]:
    """Run identical access sequences across (A, B, C) x (inproc, broker) x (1, 4, 16, 32 clients)."""
    matrix_results: dict[str, Any] = {}
    variants = [
        ("A_loose_index_recoverable", "inproc"),
        ("A_loose_index_recoverable", "broker"),
        ("B_sealed_segment_tx_log", "inproc"),
        ("B_sealed_segment_tx_log", "broker"),
        ("C_local_sqlite_wal", "inproc"),
        ("C_local_sqlite_wal", "broker"),
    ]

    for adapter_id, mode in variants:
        v_key = f"{adapter_id}__{mode}"
        matrix_results[v_key] = {}
        for n_clients in client_counts:
            run_dir = scratch_base / f"scale_{v_key}_c{n_clients}"
            if run_dir.exists():
                shutil.rmtree(run_dir)
            # Use identical durability setting across all candidates for fair apples-to-apples comparison.
            adp = create_index_adapter(adapter_id, run_dir / "store", fsync_commits=False)
            # Pre-populate 16 shared CAS blobs & 8 warm keys.
            shared_blobs = [adp.write_cas_blob(f"blob-seed-{i:03d}".encode("utf-8") * 32) for i in range(16)]
            for k_idx in range(8):
                lt = adp.acquire_lease(f"warm_key_{k_idx:03d}", "seed", now_ms=100)
                adp.publish(lt, f"seed_manifest_{k_idx}", [shared_blobs[k_idx]], now_ms=110)

            sock_path = Path(tempfile.gettempdir()) / f"kov_f04_{adapter_id[:1]}_{n_clients}_{time.perf_counter_ns() % 100000}.sock"
            broker: ShortLivedUnixBroker | None = None
            if mode == "broker":
                broker = ShortLivedUnixBroker(adp, sock_path)
                broker.start()

            commit_latencies_ms: list[float] = []
            lookup_latencies_ms: list[float] = []
            lat_lock = threading.Lock()

            def _worker(cid: int) -> None:
                local_commits: list[float] = []
                local_lookups: list[float] = []
                for step in range(ops_per_client):
                    # 1. Warm lookup
                    w_key = f"warm_key_{(cid + step) % 8:03d}"
                    tl0 = time.perf_counter_ns()
                    if mode == "inproc":
                        hit = adp.lookup(w_key)
                        assert hit is not None
                    else:
                        r = _broker_rpc(sock_path, {"op": "lookup", "action_key": w_key})
                        assert r["ok"] and r["entry"] is not None
                    local_lookups.append((time.perf_counter_ns() - tl0) / 1_000_000.0)

                    # 2. Contended + unique key publish (every 4th op contends on a shared hot key!)
                    is_contended = step % 4 == 0
                    p_key = f"hot_contended_{step // 4:02d}" if is_contended else f"uniq_c{cid:02d}_s{step:02d}"
                    tc0 = time.perf_counter_ns()
                    if mode == "inproc":
                        lt_w = adp.acquire_lease(p_key, f"cli_{cid}", now_ms=10_000 + step)
                        try:
                            adp.publish(
                                lt_w,
                                f"m_{cid}_{step}",
                                [shared_blobs[(cid + step) % len(shared_blobs)]],
                                now_ms=10_005 + step,
                            )
                        except StaleFenceRejectedError:
                            # Expected on contended key when another concurrent producer won the race cleanly!
                            pass
                    else:
                        lr = _broker_rpc(
                            sock_path,
                            {
                                "op": "acquire_lease",
                                "action_key": p_key,
                                "producer_id": f"cli_{cid}",
                                "now_ms": 10_000 + step,
                            },
                        )
                        assert lr["ok"]
                        _broker_rpc(
                            sock_path,
                            {
                                "op": "publish",
                                "lease": lr["lease"],
                                "manifest_digest": f"m_{cid}_{step}",
                                "blob_digests": [shared_blobs[(cid + step) % len(shared_blobs)]],
                                "now_ms": 10_005 + step,
                            },
                        )
                    local_commits.append((time.perf_counter_ns() - tc0) / 1_000_000.0)

                with lat_lock:
                    commit_latencies_ms.extend(local_commits)
                    lookup_latencies_ms.extend(local_lookups)

            t_wall0 = time.perf_counter_ns()
            with ThreadPoolExecutor(max_workers=n_clients) as pool:
                futs = [pool.submit(_worker, c) for c in range(n_clients)]
                for f in futs:
                    f.result()
            total_wall_ms = (time.perf_counter_ns() - t_wall0) / 1_000_000.0

            # Test deterministic broker restart / crash recovery time at end of wave.
            if broker is not None:
                broker.restart()
                broker.stop()
            else:
                adp.recover()

            foot = adp.storage_footprint_bytes()
            commit_latencies_ms.sort()
            lookup_latencies_ms.sort()
            p95_idx = min(len(commit_latencies_ms) - 1, int(0.95 * (len(commit_latencies_ms) - 1)))

            matrix_results[v_key][f"clients_{n_clients}"] = {
                "total_wall_ms": round(total_wall_ms, 4),
                "commit_median_ms": round(statistics.median(commit_latencies_ms), 4),
                "commit_p95_ms": round(commit_latencies_ms[p95_idx], 4),
                "lookup_median_ms": round(statistics.median(lookup_latencies_ms), 4),
                "lock_wait_ms": round(adp.metrics.lock_wait_ns / 1_000_000.0, 4),
                "fencing_rejections_on_contended_keys": adp.metrics.fencing_rejections,
                "recovery_ms": round(adp.metrics.recovery_ms, 4),
                "journal_or_wal_bytes": foot["journal_or_wal_bytes"],
                "total_allocated_bytes": foot["total_allocated_bytes"],
            }
            shutil.rmtree(run_dir, ignore_errors=True)

    return matrix_results
