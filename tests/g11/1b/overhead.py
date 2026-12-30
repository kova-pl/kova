"""Alternating wall-clock samples in ns/poll. Report short polls separately."""
from pathlib import Path
from statistics import median
import subprocess
import sys

build = Path(sys.argv[1]).resolve()
for size in (0, 65536):
    samples = [[], []]
    checksums = set()
    for trial in range(12):
        for version in (trial % 2, 1 - trial % 2):
            exe = build / ("g11_1b_default", "g11_1b_metered")[version]
            ns, checksum = subprocess.check_output([exe, str(size)], text=True).split()
            checksums.add(checksum)
            if trial >= 2:
                samples[version].append(float(ns))
    if len(checksums) != 1:
        raise SystemExit("different continuation results")
    before, after = map(median, samples)
    print(f"{size} B/poll {before:.1f} -> {after:.1f} ns ({after/before-1:+.2%})")
