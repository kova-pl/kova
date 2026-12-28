"""KOV-1915 single-order loopback fixture. Only the server owns payout evidence."""

from __future__ import annotations
from dataclasses import dataclass
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile

from operations import CommitError, Err, Ok
from test_kov1899 import Service, receive

MODEL = Path(__file__).resolve().parents[2] / "examples/order_refund"


@dataclass(frozen=True)
class CommitUnknown:
    transaction_id: str
    original: str
    reconciliation: CommitError | str | None = None


def decode(item):
    """Wire schema and aggregate revision are independent. Reject before money()."""
    if not isinstance(item, dict) or type(item.get("schema")) is not int:
        return "InvalidInput"
    if item["schema"] == 0:
        return "LegacyEvent"
    if item["schema"] != 1:
        return "UnknownVersion"
    if item.get("kind") not in ("Paid", "Refunded"):
        return "UnknownVariant"
    if (not isinstance(item.get("key"), str) or not item["key"]
            or type(item.get("units")) is not int or not -(2**63) < item["units"] < 2**63
            or type(item.get("version")) is not int or not 1 <= item["version"] < 2**63):
        return "InvalidInput"
    return None


class Domain:
    """Run KOV-1912 on the exact persisted prefix and optional candidate."""

    def __init__(self, kova):
        self.kova = kova
        self.source = (MODEL / "order.kova").read_text() + (MODEL / "ledger.kova.in").read_text()

    def replay(self, events):
        lines = [self.source, """@io
pub fn main() -> i64 {
    let total = money(100, Currency.USD) catch { return 1 }
    let mut order = open_order(OrderId { value: 11 }, UserId { value: 22 }, total)"""]
        for event in events:
            if error := decode(event):
                raise ValueError(error)
            action = {"Paid": "Pay", "Refunded": "Refund"}[event["kind"]]
            lines.append(f'    order = step(order, 11, 22, {event["version"] - 1}, '
                         f'"{action}", {event["units"]}, Currency.USD)')
        lines.append("    return 0\n}")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.kova"
            path.write_text("\n".join(lines))
            output = subprocess.check_output([self.kova, "run", "--opt=0", path], text=True)
        rows = [line.split(",") for line in output.splitlines()]
        if len(rows) != len(events):
            raise AssertionError(output)
        return rows


class Ledger(Service):
    """Serialize competing snapshots at append. Replies can vanish after COMMIT."""

    def __init__(self, path, domain):
        super().__init__()
        self.traces = {}
        self.domain = domain
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS events(version INTEGER PRIMARY KEY, key TEXT UNIQUE, body TEXT);
            CREATE TABLE IF NOT EXISTS ledger(key TEXT PRIMARY KEY, version INTEGER, delta INTEGER);
        """)

    def record(self, key, op, operation):
        trace = self.traces.setdefault(key, [])
        seq = len(trace) + 1
        trace.append(dict(id=str(seq), seq=seq, cause=trace[-1]["id"] if trace else None,
                          op=op, operation=operation))

    def events(self):
        events = []
        rows = self.db.execute("SELECT key, version, body FROM events ORDER BY version")
        for revision, (key, version, body) in enumerate(rows, 1):
            if not isinstance(body, str):
                raise ValueError("InvalidEventBody")
            event = json.loads(body)
            if (decode(event) or version != revision or event["version"] != version
                    or event["key"] != key):
                raise ValueError("EventIdentityMismatch")
            events.append(event)
        return events

    def audit(self):
        return self.audited_prefix()[1]

    def audited_prefix(self):
        if not self.db.in_transaction:
            with self.db:
                self.db.execute("BEGIN")
                return self._audit_snapshot()
        return self._audit_snapshot()

    def _audit_snapshot(self):
        events = self.events()
        rows = self.domain.replay(events) if events else []
        entries = list(self.db.execute("SELECT key, version, delta FROM ledger ORDER BY version"))
        if len(entries) != len(events):
            raise ValueError("LedgerLength")
        paid = credit = 0
        for version, (event, row, entry) in enumerate(zip(events, rows, entries), 1):
            units = event["units"]
            if event["kind"] == "Paid":
                paid = units
            delta = units if event["kind"] == "Paid" else -units
            credit += delta
            if (event["version"] != version or entry != (event["key"], version, delta)
                    or not 0 <= credit <= paid
                    or row != [event["kind"], "Paid", str(paid - credit), str(version)]):
                raise ValueError("LedgerMismatch")
        return events, paid - credit

    def append(self, item):
        if error := decode(item):
            return error
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                prefix, _ = self.audited_prefix()
            except ValueError:
                return "LedgerMismatch"
            for prior in prefix:
                if prior["key"] == item["key"]:
                    return "Duplicate" if prior == item else "KeyConflict"
            row = self.domain.replay(prefix + [item])[-1]
            if row[0] != item["kind"]:
                return row[0]
            key, version = item["key"], int(row[3])
            delta = item["units"] if row[0] == "Paid" else -item["units"]
            self.db.execute("INSERT INTO events VALUES (?,?,?)", (version, key, json.dumps(item)))
            self.db.execute("INSERT INTO ledger VALUES (?,?,?)", (key, version, delta))
        self.record(key, "commit", "save")
        self.record(key, "commit", "charge")
        return "Committed"

    def handle(self, peer, fault):
        op, key, item = json.loads(receive(peer))
        self.requests.append([op, key])
        if fault == "disconnect":
            return
        if op == "read":
            # A generic successful read is insufficient. Require the exact transaction.
            try:
                events, _ = self.audited_prefix()
            except json.JSONDecodeError:
                raise
            except ValueError:
                peer.sendall(b"rejected")
                return
            if item["key"] == key and item in events:
                peer.sendall(b"committed")
            return
        if op != "write" or key != item["key"]:
            raise AssertionError((op, key))
        self.decision = self.append(item)
        if fault != "lose_reply":
            peer.sendall(b"committed" if self.decision in ("Committed", "Duplicate") else b"rejected")


class Refunds:
    def __init__(self, service, journal):
        self.service = service
        self.pending = sqlite3.connect(journal, isolation_level=None)
        self.pending.execute("CREATE TABLE IF NOT EXISTS pending(key TEXT PRIMARY KEY, body TEXT, cause TEXT)")

    def submit(self, item, fault=None, read_fault=None):
        if error := decode(item):
            return Err(error)
        if item["kind"] != "Refunded":
            return Err("InvalidInput")
        key = item["key"]
        cause = "CommitTimeout"
        try:
            saved = self.pending.execute("SELECT body, cause FROM pending WHERE key=?", (key,)).fetchone()
            if saved:
                cause = saved[1]
                if json.loads(saved[0]) != item:
                    return Err("KeyConflict")
        except (ValueError, sqlite3.Error) as exc:
            return Err(CommitUnknown(key, cause, type(exc).__name__))
        if not saved:
            # Journal before send so even a client restart cannot authorize a second payout.
            self.pending.execute("INSERT INTO pending VALUES (?,?,?)", (key, json.dumps(item), cause))
            result = self.service.call("write", key, fault, item)
            if result != Err(CommitError.UNKNOWN):
                self.pending.execute("DELETE FROM pending WHERE key=?", (key,))
                return Ok(self.service.decision) if isinstance(result, Ok) else Err(self.service.decision)
        try:
            read = self.service.call("read", key, read_fault, item)
            if isinstance(read, Err):
                return Err(CommitUnknown(key, cause, read.error))
            self.pending.execute("DELETE FROM pending WHERE key=?", (key,))
        except (ValueError, sqlite3.Error, OSError, socket.timeout) as exc:
            return Err(CommitUnknown(key, cause, type(exc).__name__))
        return Ok("Reconciled")
