"""Exercise the public OBS CLI against CRC-protected, multi-worker KBND files."""
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
import zlib


def bundle(workers):
    sections = []
    rows = bytearray()
    for worker in workers:
        header = bytearray(256)
        struct.pack_into("<4sBBHHBBI", header, 0, b"KOBS", 3, 0, 256, 1, 0, 0, 3)
        struct.pack_into("<QQQ", header, 56, 10**9, 2, 100)
        struct.pack_into("<IIQHHI", header, 104, worker, 256, 0, 32, 1, 1)
        struct.pack_into("<QQQI", header, 128, 0, 100, 2**64 - 1, 1)
        struct.pack_into("<QQQQQIIII", header, 192, 1, 1, 1, 0, 300, 1, 2, 2, 2)
        struct.pack_into("<I", header, 252, zlib.crc32(header))
        events = struct.pack("<IHHIIQQ", 0, 0x1002, 0, 0, 4, 51000, 1)
        events += struct.pack("<IHHIIQQ", 100, 0x100C, 0x2000, 0, 4, 125000 + worker*1000, 2)
        sections.append((1, worker, 1, header + events + bytes(2 * (64 + 80))))
        rows += struct.pack("<IIQQQII", worker, 1, 1, 0, 2, 0x30000, 1)
    coverage = bytearray(96)
    struct.pack_into("<4sHHQIIIII", coverage, 0, b"COV3", 1, 96, 1, *([len(workers)] * 5))
    sections.append((2, 0, 0, coverage + rows + rows))
    sections.append((3, 0, 0, struct.pack("<QQQQ", 100, 1700000000000000000, 1, 0)))
    data = bytearray(64 + 32*len(sections))
    for i, (kind, worker, binding, section) in enumerate(sections):
        struct.pack_into("<HHIIIQQ", data, 64 + i*32, kind, 0, worker, binding,
                         zlib.crc32(section), len(data), len(section))
        data.extend(section)
    struct.pack_into("<4sHH16sQIIQ", data, 0, b"KBND", 1, 0, bytes(16), 1, len(sections), 32, len(data))
    struct.pack_into("<I", data, 60, zlib.crc32(data[:64]))
    return data


class BundleProfile(unittest.TestCase):
    def test_worker_selection_and_poll_units(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "poll.kbnd")

            def cli(*args, error=None):
                p = subprocess.run([os.environ["KOVA_BIN"], "obs", *args], text=True,
                                   capture_output=True, timeout=240)
                if error:
                    self.assertNotEqual(p.returncode, 0)
                    self.assertIn(error, p.stderr + p.stdout)
                    return
                self.assertEqual(p.returncode, 0, p.stderr)
                return json.loads(p.stdout)

            path.write_bytes(bundle([1, 7]))
            cli("export-profile", path, error="select one KBND worker")
            cli("export-profile", path, "--worker", "2", error="worker unavailable")
            profile = cli("export-profile", path, "--worker=7")
            self.assertEqual(profile["sample_counts"]["latency_samples"], 2)
            self.assertEqual(profile["peaks"]["peak_latency_us"], 132)
            path.write_bytes(bundle([1]))
            self.assertEqual(cli("export-profile", path)["peaks"]["peak_latency_us"], 126)
            card = cli("decode", path, "--card=auto", "--format", "json")
            self.assertEqual((card["samples"], card["p50_us"], card["p99_us"]), (2, 51, 126))


if __name__ == "__main__":
    unittest.main()
