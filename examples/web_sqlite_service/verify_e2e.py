#!/usr/bin/env python3
"""End-to-end live HTTP + SQLite3 verification for examples/web_sqlite_service.

Compiles the Kova service with `kova build ... --link-lib=-lsqlite3`, launches
the resulting native executable on a free localhost port against a temporary
SQLite database, exercises every REST endpoint, error path, optimistic lock
conflict, SQL-injection payload, and process-restart WAL durability.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


EXAMPLE_DIR = Path(__file__).resolve().parent
REPO_ROOT = EXAMPLE_DIR.parent.parent
DEFAULT_KOVA_BIN = Path("/Users/jihuayu/code/keel-wt-m22-unified/build/kova")


def resolve_kova_bin() -> Path:
    env_override = os.environ.get("KOVA_BIN")
    if env_override:
        p = Path(env_override)
        if p.is_file():
            return p
        raise RuntimeError(f"KOVA_BIN does not exist: {p}")
    for candidate in (
        DEFAULT_KOVA_BIN,
        REPO_ROOT / "build" / "kova",
        Path(shutil.which("kova") or ""),
    ):
        if candidate and candidate.is_file():
            return candidate
    raise RuntimeError(
        "Unable to locate kova compiler binary (set KOVA_BIN=/path/to/kova)"
    )


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def http_req(
    port: int,
    method: str,
    path: str,
    body: Any | None = None,
    raw_body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        hdrs: dict[str, str] = {"Connection": "close"}
        payload: bytes | None = None
        if raw_body is not None:
            payload = raw_body
            hdrs.setdefault("Content-Type", "application/json")
        elif body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def expect_json(
    status: int,
    headers: dict[str, str],
    data: bytes,
    expected_status: int,
    label: str,
) -> dict[str, Any]:
    if status != expected_status:
        raise AssertionError(
            f"[{label}] expected HTTP {expected_status}, got {status}: {data.decode('utf-8', 'replace')}"
        )
    ctype = headers.get("content-type", "")
    if not ctype.startswith("application/json"):
        raise AssertionError(
            f"[{label}] expected application/json Content-Type, got {ctype!r}"
        )
    try:
        parsed = json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise AssertionError(f"[{label}] invalid JSON response: {data!r}") from exc
    if not isinstance(parsed, dict):
        raise AssertionError(f"[{label}] expected JSON object, got {parsed!r}")
    return parsed


def start_server(
    binary: Path, port: int, db_path: Path, log_path: Path
) -> tuple[subprocess.Popen[bytes], Any]:
    env = os.environ.copy()
    env["KOVA_HOST"] = "127.0.0.1"
    env["KOVA_PORT"] = str(port)
    env["KOVA_DB_PATH"] = str(db_path)

    log_file = open(log_path, "wb")
    proc = subprocess.Popen(
        [str(binary)],
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )

    deadline = time.monotonic() + 5.0
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            log_file.flush()
            output = log_path.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(
                f"Server exited prematurely with code {proc.returncode}:\n{output}"
            )
        try:
            st, hdrs, body = http_req(port, "GET", "/healthz")
            if st == 200:
                parsed = expect_json(st, hdrs, body, 200, "startup /healthz")
                assert parsed == {"status": "ok", "db": "ok"}, parsed
                return proc, log_file
        except Exception as exc:
            last_err = exc
            time.sleep(0.05)

    stop_server(proc, log_file)
    raise RuntimeError(f"Timed out waiting for server on port {port}: {last_err}")


def stop_server(proc: subprocess.Popen[bytes], log_file: Any) -> None:
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3.0)
    log_file.close()


def build_service(kova_bin: Path, out_bin: Path, release: bool = False) -> float:
    cmd = [
        str(kova_bin),
        "build",
        str(EXAMPLE_DIR),
    ]
    if release:
        cmd.append("--release")
    cmd.extend([
        "--link-lib=-lsqlite3",
        "-o",
        str(out_bin),
    ])
    print(f"[build] {' '.join(cmd)}")
    t0 = time.monotonic()
    res = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    elapsed = time.monotonic() - t0
    if res.stdout.strip():
        print(res.stdout.strip())
    if res.stderr.strip():
        print(res.stderr.strip(), file=sys.stderr)
    if res.returncode != 0:
        raise RuntimeError(f"kova build failed with exit code {res.returncode}")
    if "warning[" in res.stdout or "warning[" in res.stderr:
        raise AssertionError("Expected zero compiler warnings during kova build")
    print(f"[build] PASS ({elapsed:.2f}s, binary={out_bin.stat().st_size} bytes)")
    return elapsed


def main() -> int:
    release = "--release" in sys.argv[1:]
    kova_bin = resolve_kova_bin()
    passed = 0

    def mark(name: str) -> None:
        nonlocal passed
        passed += 1
        print(f"  [PASS] {name}")

    with tempfile.TemporaryDirectory(prefix="kova-web-sqlite-e2e-") as tmp:
        tmp_dir = Path(tmp)
        binary = tmp_dir / "web_sqlite_service"
        db_path = tmp_dir / "tasks.db"
        log1 = tmp_dir / "server_run1.log"
        log2 = tmp_dir / "server_run2.log"

        build_service(kova_bin, binary, release=release)

        port1 = find_free_port()
        proc, log_file = start_server(binary, port1, db_path, log1)
        try:
            print(f"[e2e] Run #1 against http://127.0.0.1:{port1} (db={db_path})")

            # 1. Health check & empty stats
            st, hdrs, body = http_req(port1, "GET", "/healthz")
            data = expect_json(st, hdrs, body, 200, "GET /healthz")
            assert data == {"status": "ok", "db": "ok"}
            mark("GET /healthz -> 200 ok")

            st, hdrs, body = http_req(port1, "GET", "/api/v1/stats")
            stats = expect_json(st, hdrs, body, 200, "GET /api/v1/stats empty")
            assert stats == {"total": 0, "todo": 0, "doing": 0, "done": 0}
            mark("GET /api/v1/stats (empty DB)")

            # 2. Create valid tasks (including Unicode & defaults)
            st, hdrs, body = http_req(
                port1,
                "POST",
                "/api/v1/tasks",
                body={
                    "title": "  Ship Kova SQLite service  ",
                    "description": "WAL + parameterized SQL + optimistic lock",
                    "priority": 5,
                },
            )
            t1 = expect_json(st, hdrs, body, 201, "POST valid task 1")
            assert t1["id"] == 1
            assert t1["title"] == "Ship Kova SQLite service"
            assert t1["status"] == "todo"
            assert t1["priority"] == 5
            assert t1["version"] == 1
            assert t1["created_at"] > 0 and t1["updated_at"] == t1["created_at"]
            mark("POST /api/v1/tasks valid #1 (trimming + defaults)")

            st, hdrs, body = http_req(
                port1,
                "POST",
                "/api/v1/tasks",
                body={
                    "title": "编写端到端测试",
                    "description": "Verify UTF-8 round-trip",
                    "status": "doing",
                    "priority": 4,
                },
            )
            t2 = expect_json(st, hdrs, body, 201, "POST valid task 2")
            assert t2["id"] == 2 and t2["title"] == "编写端到端测试" and t2["status"] == "doing"
            mark("POST /api/v1/tasks valid #2 (UTF-8 + status=doing)")

            st, hdrs, body = http_req(
                port1,
                "POST",
                "/api/v1/tasks",
                body={"title": "Archive old logs", "status": "done", "priority": 2},
            )
            t3 = expect_json(st, hdrs, body, 201, "POST valid task 3")
            assert t3["id"] == 3 and t3["status"] == "done" and t3["description"] == ""
            mark("POST /api/v1/tasks valid #3 (status=done)")

            # 3. Validation & error handling on POST
            st, hdrs, body = http_req(port1, "POST", "/api/v1/tasks", raw_body=b"{not-valid-json")
            err = expect_json(st, hdrs, body, 400, "POST malformed JSON")
            assert err["error"]["code"] == "bad_request"
            mark("POST malformed JSON -> 400 bad_request")

            st, hdrs, body = http_req(port1, "POST", "/api/v1/tasks", body={"title": "   "})
            err = expect_json(st, hdrs, body, 400, "POST empty title")
            assert err["error"]["code"] == "validation_error"
            mark("POST empty/whitespace title -> 400 validation_error")

            st, hdrs, body = http_req(port1, "POST", "/api/v1/tasks", body={"title": "x" * 121})
            err = expect_json(st, hdrs, body, 400, "POST >120 byte title")
            assert err["error"]["code"] == "validation_error"
            mark("POST >120 byte title -> 400 validation_error")

            st, hdrs, body = http_req(
                port1, "POST", "/api/v1/tasks", body={"title": "Bad priority", "priority": 6}
            )
            err = expect_json(st, hdrs, body, 400, "POST priority=6")
            assert err["error"]["code"] == "validation_error"
            mark("POST invalid priority -> 400 validation_error")

            st, hdrs, body = http_req(
                port1, "POST", "/api/v1/tasks", body={"title": "Bad status", "status": "archived"}
            )
            err = expect_json(st, hdrs, body, 400, "POST unknown status")
            assert err["error"]["code"] == "validation_error"
            mark("POST unknown status -> 400 validation_error")

            oversized = json.dumps({"title": "ok", "description": "a" * 70000}).encode("utf-8")
            st, hdrs, body = http_req(port1, "POST", "/api/v1/tasks", raw_body=oversized)
            err = expect_json(st, hdrs, body, 413, "POST >64KiB body")
            assert err["error"]["code"] == "payload_too_large"
            mark("POST >64 KiB payload -> 413 payload_too_large")

            # 4. SQL-injection safety
            sqli_title = "hack'; DROP TABLE tasks; --"
            st, hdrs, body = http_req(
                port1,
                "POST",
                "/api/v1/tasks",
                body={"title": sqli_title, "description": "1 OR 1=1; DELETE FROM tasks;", "priority": 1},
            )
            t4 = expect_json(st, hdrs, body, 201, "POST SQLi payload")
            assert t4["title"] == sqli_title
            assert t4["description"] == "1 OR 1=1; DELETE FROM tasks;"
            st, hdrs, body = http_req(port1, "GET", f"/api/v1/tasks/{t4['id']}")
            t4_get = expect_json(st, hdrs, body, 200, "GET SQLi task back")
            assert t4_get["title"] == sqli_title
            mark("SQL-injection payload stored literally & table intact")

            # 5. List, filter, and pagination
            st, hdrs, body = http_req(port1, "GET", "/api/v1/tasks?limit=2&offset=0")
            page1 = expect_json(st, hdrs, body, 200, "GET list page 1")
            assert page1["total"] == 4 and page1["limit"] == 2 and page1["offset"] == 0
            assert len(page1["items"]) == 2
            assert page1["items"][0]["priority"] >= page1["items"][1]["priority"]

            st, hdrs, body = http_req(port1, "GET", "/api/v1/tasks?limit=2&offset=2")
            page2 = expect_json(st, hdrs, body, 200, "GET list page 2")
            assert page2["total"] == 4 and len(page2["items"]) == 2
            ids_seen = {item["id"] for item in page1["items"] + page2["items"]}
            assert ids_seen == {1, 2, 3, 4}
            mark("GET /api/v1/tasks pagination (limit + offset + total)")

            st, hdrs, body = http_req(port1, "GET", "/api/v1/tasks?status=todo&limit=999")
            todo_page = expect_json(st, hdrs, body, 200, "GET status=todo")
            assert todo_page["total"] == 2 and todo_page["limit"] == 100
            assert all(item["status"] == "todo" for item in todo_page["items"])
            mark("GET /api/v1/tasks?status=todo&limit=999 (filter + clamp)")

            st, hdrs, body = http_req(port1, "GET", "/api/v1/tasks?status=bogus")
            expect_json(st, hdrs, body, 400, "GET invalid status filter")
            mark("GET /api/v1/tasks?status=bogus -> 400")

            # 6. GET /:id (200, 404, 400)
            st, hdrs, body = http_req(port1, "GET", "/api/v1/tasks/1")
            got1 = expect_json(st, hdrs, body, 200, "GET /api/v1/tasks/1")
            assert got1["id"] == 1 and got1["title"] == "Ship Kova SQLite service"

            st, hdrs, body = http_req(port1, "GET", "/api/v1/tasks/99999")
            err = expect_json(st, hdrs, body, 404, "GET missing task")
            assert err["error"]["code"] == "not_found"

            st, hdrs, body = http_req(port1, "GET", "/api/v1/tasks/not-an-int")
            err = expect_json(st, hdrs, body, 400, "GET non-numeric id")
            assert err["error"]["code"] == "bad_request"
            mark("GET /api/v1/tasks/:id (200, 404, 400)")

            # 7. PATCH /:id optimistic locking (200, 409, 404, 400, transitions)
            st, hdrs, body = http_req(
                port1,
                "PATCH",
                "/api/v1/tasks/1",
                body={"version": 1, "status": "doing", "title": "Ship Kova SQLite v1"},
            )
            updated1 = expect_json(st, hdrs, body, 200, "PATCH valid version=1")
            assert updated1["version"] == 2
            assert updated1["status"] == "doing"
            assert updated1["title"] == "Ship Kova SQLite v1"
            mark("PATCH /api/v1/tasks/1 valid (version 1 -> 2)")

            st, hdrs, body = http_req(
                port1,
                "PATCH",
                "/api/v1/tasks/1",
                body={"version": 1, "title": "Stale writer"},
            )
            conflict = expect_json(st, hdrs, body, 409, "PATCH stale version=1")
            assert conflict["error"]["code"] == "conflict"
            mark("PATCH stale version -> 409 Conflict")

            st, hdrs, body = http_req(
                port1,
                "PATCH",
                "/api/v1/tasks/99999",
                body={"version": 1, "title": "Ghost task"},
            )
            missing = expect_json(st, hdrs, body, 404, "PATCH missing id")
            assert missing["error"]["code"] == "not_found"
            mark("PATCH missing id -> 404 Not Found (distinguished from 409)")

            st, hdrs, body = http_req(
                port1,
                "PATCH",
                "/api/v1/tasks/3",
                body={"version": 1, "status": "todo"},
            )
            bad_trans = expect_json(st, hdrs, body, 400, "PATCH illegal transition done->todo")
            assert bad_trans["error"]["code"] == "validation_error"
            mark("PATCH illegal transition done -> todo -> 400")

            # 8. Stats check before delete:
            # Task 1: doing, Task 2: doing, Task 3: done, Task 4 (SQLi): todo
            st, hdrs, body = http_req(port1, "GET", "/api/v1/stats")
            stats = expect_json(st, hdrs, body, 200, "GET /api/v1/stats populated")
            assert stats == {"total": 4, "todo": 1, "doing": 2, "done": 1}, stats
            mark("GET /api/v1/stats exact counts (total=4, todo=1, doing=2, done=1)")

            # 9. DELETE /:id (204, then 404)
            st, hdrs, body = http_req(port1, "DELETE", "/api/v1/tasks/2")
            assert st == 204 and body == b"", (st, body)
            st, hdrs, body = http_req(port1, "DELETE", "/api/v1/tasks/2")
            expect_json(st, hdrs, body, 404, "DELETE second time")
            mark("DELETE /api/v1/tasks/2 (204 then 404)")

            # 10. Unknown route (404) & wrong method (405 + Allow)
            st, hdrs, body = http_req(port1, "GET", "/api/v1/unknown")
            expect_json(st, hdrs, body, 404, "GET unknown route")
            st, hdrs, body = http_req(port1, "PUT", "/healthz")
            expect_json(st, hdrs, body, 405, "PUT /healthz")
            assert "GET" in hdrs.get("allow", "")
            mark("Unknown route (404) & wrong method (405 + Allow)")

            # 11. HTTP/1.1 keep-alive connection reuse
            ka = http.client.HTTPConnection("127.0.0.1", port1, timeout=5.0)
            try:
                for idx in range(3):
                    ka.request("GET", "/healthz", headers={"Connection": "keep-alive"})
                    r = ka.getresponse()
                    payload = r.read()
                    assert r.status == 200, (idx, r.status, payload)
                    assert json.loads(payload) == {"status": "ok", "db": "ok"}
            finally:
                ka.close()
            mark("HTTP/1.1 keep-alive connection reuse (3 sequential requests)")
        finally:
            stop_server(proc, log_file)

        # Verify SQLite WAL mode & schema_version directly on disk
        with sqlite3.connect(str(db_path)) as sconn:
            mode = sconn.execute("PRAGMA journal_mode;").fetchone()[0]
            assert str(mode).lower() == "wal", f"expected WAL mode, got {mode!r}"
            versions = [r[0] for r in sconn.execute("SELECT version FROM schema_version;").fetchall()]
            assert versions == [1], f"expected schema_version [1], got {versions!r}"
        mark("On-disk SQLite WAL journal_mode & schema_version verified")

        # Verify structured access logs were emitted in run #1
        run1_logs = log1.read_text(encoding="utf-8", errors="replace")
        assert "ready host=127.0.0.1" in run1_logs, run1_logs
        assert "access method=POST path=/api/v1/tasks status=201 latency_us=" in run1_logs, run1_logs
        assert "access method=PATCH path=/api/v1/tasks/1 status=409 latency_us=" in run1_logs, run1_logs
        mark("Structured startup & access logs verified")

        # 11. Restart durability test against the SAME SQLite file
        assert db_path.exists() and db_path.stat().st_size > 0
        port2 = find_free_port()
        proc2, log_file2 = start_server(binary, port2, db_path, log2)
        try:
            print(f"[e2e] Run #2 (restart durability) against http://127.0.0.1:{port2}")

            st, hdrs, body = http_req(port2, "GET", "/api/v1/stats")
            stats2 = expect_json(st, hdrs, body, 200, "stats after restart")
            assert stats2 == {"total": 3, "todo": 1, "doing": 1, "done": 1}, stats2

            st, hdrs, body = http_req(port2, "GET", "/api/v1/tasks/1")
            t1_after = expect_json(st, hdrs, body, 200, "task 1 after restart")
            assert t1_after["title"] == "Ship Kova SQLite v1"
            assert t1_after["status"] == "doing"
            assert t1_after["version"] == 2

            st, hdrs, body = http_req(port2, "GET", "/api/v1/tasks/4")
            t4_after = expect_json(st, hdrs, body, 200, "SQLi task after restart")
            assert t4_after["title"] == "hack'; DROP TABLE tasks; --"

            st, hdrs, body = http_req(port2, "GET", "/api/v1/tasks/2")
            expect_json(st, hdrs, body, 404, "deleted task stays deleted after restart")

            mark("SQLite WAL persistence across process restart verified")
        finally:
            stop_server(proc2, log_file2)

    print(f"\nALL {passed} E2E CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
