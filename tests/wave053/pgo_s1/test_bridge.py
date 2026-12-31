"""Independent wire reader for the frozen S3 fixture. Requires Python blake3."""
import json
from pathlib import Path
import struct
import unittest

from blake3 import blake3

HERE = Path(__file__).parent


def read(data):
    pos = 0

    def take(fmt):
        nonlocal pos
        fmt = "<" + fmt
        fields = struct.unpack_from(fmt, data, pos)
        pos += struct.calcsize(fmt)
        return fields

    magic, v, h, flags, anchor, endian, width, size = take("4sHHIHBBQ")
    if (magic, v, h, flags, anchor, endian, width, size) != (
        b"KPGO", 2, 160, 0x01 | 0x08 | 0x40, 2, 1, 8, len(data)
    ):
        raise ValueError("header")
    if take("IIIIHHI") != (1, 6, 5, 1, 7, 2, 1):
        raise ValueError("dimensions")
    _, digest, _, dropped, pad = take("32s32s32sQQ")
    if dropped or pad or digest != blake3(data[:80] + bytes(32) + data[112:]).digest():
        raise ValueError("checksum")
    if take("7s2s") != (b"aarch64", b"v1"):
        raise ValueError("target")
    runs = [take("32s32s32sIBBHQ") for _ in range(5)]
    if sorted(set(runs)) != runs or sum(r[3] for r in runs) != 7:
        raise ValueError("provenance")
    _, _, _, first, count, a, b = take("32s32s32sIIHH")
    pkg, symbol = take(f"{a}s{b}s")
    sites = []
    for i in range(first, first + count):
        owner, ordinal, kind, source, _, length, _, obs, lost = take("IIBBHI16sQQ")
        if (owner, ordinal, kind, source, obs, lost) != (0, i, i + 1, 1, 24, 0):
            raise ValueError("site")
        end = pos + length
        row = dict(ordinal=i, kind=kind)
        if kind == 3:
            n, = take("I")
            row["permutation"] = list(range(n))
            counts = take(f"{n}Q")
        elif kind == 4:
            total, other, n = take("QQQ")
            targets = [take("32sQ") for _ in range(n)]
            if n > 4 or targets != sorted(targets, key=lambda r: (-r[1], r[0])):
                raise ValueError("ICP ordering")
            row["targets"] = [dict(sym_hash=name.hex(), calls=calls) for name, calls in targets]
            counts = [total, other]
            if other + sum(calls for _, calls in targets) != total:
                raise ValueError("ICP conservation")
        elif kind == 6:
            counts = take("3Q")
            if take("H") != (65,):
                raise ValueError("buckets")
            row["nonzero_buckets"] = {str(j): x for j, x in enumerate(take("65Q")) if x}
        else:
            counts = take({1: "Q", 2: "QQ", 5: "QQQ"}[kind])
        if pos != end:
            raise ValueError("extent")
        row["counts"] = list(counts)
        sites.append(row)
    if take("BBHIII12Q") != (0, 1, 0, 0xffffffff, 0xffffffff, 0, *([0] * 12)) or pos != len(data):
        raise ValueError("unknown measurements")
    return dict(schema="kova.kpgo-plan.fixture.v2", package=pkg.decode(),
                symbol=symbol.decode(), source=1, flags=flags, sites=sites)


class Bridge(unittest.TestCase):
    def test_fixture(self):
        data = bytes.fromhex((HERE / "bridge.kpgo.hex").read_text())
        self.assertEqual(read(data), json.loads((HERE / "bridge.json").read_text()))
        for end in range(len(data)):
            with self.assertRaises((ValueError, struct.error)):
                read(data[:end])


if __name__ == "__main__":
    unittest.main()
