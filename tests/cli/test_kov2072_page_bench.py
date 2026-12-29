"""Compare page payload stores, excluding cursor metadata and allocator traffic."""
import json
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
SIZE = 16384


def check_ir(compiler):
    ir = subprocess.run([compiler, "check", ROOT / "std/io/write_buf.kova",
                         "--emit-llvm", "--opt=2"], check=True, stdout=subprocess.PIPE,
                        text=True, timeout=120, encoding="utf-8").stdout
    body = re.search(r"^define [^\n]*WriteBuf\.fill_pinned\(.*?^}", ir, re.M | re.S)
    assert body, "missing optimized read adapter"
    # The false edge must go straight to the read block. The true edge
    # contains one buffer-sized zero fill with the same address and extent.
    code = body.group()
    edge = re.search(r"br i1 %prezero[\w.]*, label %([\w.]+), label %([\w.]+)", code)
    assert edge, code
    zero, direct = edge.groups()
    before, read = code.split("\n" + direct + ":", 1)
    zero_path = before.split("\n" + zero + ":", 1)[1]
    memset = re.search(r"@memset\(i64 ([^,]+), i32 0, i64 ([^)]+)\)", zero_path)
    if memset:
        assert code.count("@memset(") == 1, code
        address, extent = memset.groups()
    else:
        imemset = re.search(r"@llvm\.memset\.p0\.i64\(ptr [^%]*?(%[\w.]+), i8 0, i64 ([^,]+), i1 false\)", zero_path)
        assert imemset, code
        ptr_reg, extent = imemset.groups()
        p2i = re.search(r"(%[\w.]+) = ptrtoint ptr " + re.escape(ptr_reg) + r" to i64", code)
        assert p2i, code
        address = p2i.group(1)
    call = next(line for line in read.splitlines() if "@keel_osfs_read_fd(" in line)
    assert "i64 {}, i64 {})".format(address, extent) in call, call
    assert code.count("@keel_osfs_read_fd(") == 1
    return {"function": "WriteBuf.fill_pinned", "zero_block": zero, "read_block": direct}


def main():
    compiler = Path(sys.argv[1]).resolve()
    report = {"ir": check_ir(compiler)}
    with tempfile.TemporaryDirectory() as tmp:
        exe = Path(tmp) / "page.exe"
        source = ROOT / "tests/object_storage/kov2072_page_bench.kova"
        subprocess.run([compiler, "build", source, "--opt=2", "-o", exe],
                       check=True, timeout=120)
        page = Path(tmp) / "page.bin"
        page.write_bytes(b"KV\x01\x06\x11\x00" + bytes(SIZE - 7) + b"\x11")
        with page.open("rb") as data:
            result = subprocess.run([exe], stdin=data, text=True, check=True,
                                    stdout=subprocess.PIPE, timeout=60, encoding="utf-8")
    values = [int(n) / 64 for n in result.stdout.splitlines()]
    assert len(values) == 24 and min(values) > 0, values
    for mode, zero in (("prezero", 1), ("direct", 0)):
        # Alternate order, discarding the first two warm-up pairs.
        samples = [values[2 * i + ((i + 1 + zero) % 2)] for i in range(2, 12)]
        report[mode] = {"median_ns": round(statistics.median(samples), 1),
                        "payload_memsets": zero, "read_bytes": SIZE,
                        "logical_page_write_bytes": SIZE * (1 + zero)}
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
