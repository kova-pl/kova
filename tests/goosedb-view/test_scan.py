"""KOV-2013 row and batch contract on the KOV-2012 packed page (Python 3.9+)."""
import json
import os
from pathlib import Path
import tempfile

from test_packed import HERE, LANES, ROWS, SOURCE, invoke

WIDTH = 4
MODES = ("snapshot", "scan", "owned", "reuse")


def program():
    shared, marker, _ = SOURCE.read_text(encoding="utf-8").partition(
        "// End of shared PackedLanes fixture.")
    if not marker:
        raise AssertionError("missing KOV-2012 fixture boundary")
    return shared + (HERE / "scan.kova").read_text(encoding="utf-8")


def measure(binary, mode, scenario, count, status=0):
    output = invoke(binary, mode, scenario)
    # Each ScanPin destructor emits one line. Extra/missing drops fail unpacking.
    drops, outcome, rows, checksum, batches, last, copied, first, rss = map(int, output.split())
    expected = sum(
        (1 + lane * ROWS + i) * (((7 + lane) * i + i // 17 + 11 * lane) & 15)
        for i in range(count) for lane in range(LANES)
    )
    if (drops, outcome, rows, checksum) != (1, status, count, expected):
        raise AssertionError((mode, scenario, output))
    batched = mode in ("owned", "reuse")
    lengths = [min(WIDTH, count - i) for i in range(0, count, WIDTH)] if batched else []
    if batched and status:
        lengths[-1] = WIDTH  # exit during consumption of an already filled batch
    materialized = sum(lengths) if batched else count + int(status == 2)
    if mode == "scan":
        materialized = 0
    if (batches, last, copied) != (len(lengths), lengths[-1] if lengths else 0,
                                   materialized * LANES * 8):
        raise AssertionError((mode, scenario, output))
    if first < 0 or (not count and first) or rss < 0:
        raise AssertionError((mode, scenario, output))
    return dict(rows=rows, checksum=checksum, batches=batches, last_batch=last,
                first_row_ns=first if count else None, peak_rss_bytes=rss or None,
                peak_payload_bytes=max(lengths, default=min(materialized, 1)) * LANES * 8,
                copied_bytes=copied, pin_drops=drops)


def check_windows(kova, directory):
    cases = {
        "reenter": ("E0944", "c.reset()"),
        "task_escape": ("E0933", "spawn(move || { let _ = row.bytes[0] })"),
    }
    for name, (diagnostic, body) in cases.items():
        source = directory / (name + ".kova")
        source.write_text(program() + """
fn bad() {
    let mut c = PackedLanes { data: Vec[u8].with_capacity(SIZE) }
    fill(mut c.data)
    let _ = c.scan(ROWS, mut |row: RowView| -> Result[bool, Failure] {
        BODY
        return Ok(row.bytes.len() > 0)
    })
}
""".replace("BODY", body), encoding="utf-8")
        invoke(kova, "check", source, reject=diagnostic)

    # KOV-2008 scan_ret counterexample. Only the returned projection escapes.
    source = directory / "return_window.kova"
    source.write_text(program() + """
impl PackedLanes {
    fn project(mut self, f: scoped @no_suspend fn(RowView) -> []u8) -> []u8 {
        let leaked = f(RowView { bytes: self.data.as_slice(), index: 0 })
        self.data.clear()
        return leaked
    }
}
fn bad() -> u8 {
    let mut c = PackedLanes { data: Vec[u8].with_capacity(SIZE) }
    fill(mut c.data)
    let leaked = c.project(|row: RowView| -> []u8 { return row.bytes })
    return leaked[0]
}
""", encoding="utf-8")
    invoke(kova, "check", source, reject="E0712")


def main():
    kova = Path(os.environ["KOVA_BIN"]).resolve()
    with tempfile.TemporaryDirectory(prefix="kov2013-") as tmp:
        source = Path(tmp) / "comparison.kova"
        source.write_text(program(), encoding="utf-8")
        binary = Path(tmp) / ("comparison.exe" if os.name == "nt" else "comparison")
        invoke(kova, "build", source, "--release", "-o", binary)
        check_windows(kova, Path(tmp))
        report = {}
        for mode in MODES:
            report[mode] = measure(binary, mode, "full", ROWS)
            measure(binary, mode, "empty", 0)
            measure(binary, mode, "stop", 6, 1)
            measure(binary, mode, "error", 6, 2)
            measure(binary, mode, "limit", 10)
            if mode in ("owned", "reuse"):
                measure(binary, mode, "take", 10 * WIDTH)
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
