#!/usr/bin/env python3
"""Admit a build using live memory pressure and compiler RSS, then run it.

Usage: python3 scripts/build_with_mem_budget.py cmake --build build --target kova
All cooperating worktrees share a host-wide lock in the temporary directory.
"""
import ctypes
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

MIN_FREE = float(os.getenv('KOVA_BUILD_MIN_FREE_PCT', '38'))
BUDGET = float(os.getenv('KOVA_BUILD_BUDGET_GB', '32')) * 1024**3
ESTIMATE = float(os.getenv('KOVA_BUILD_EST_GB', '10')) * 1024**3
MAX_SWAP = float(os.getenv('KOVA_BUILD_MAX_SWAP_GB', '6.0')) * 1024**3
MAX_COMP = float(os.getenv('KOVA_BUILD_MAX_COMP_GB', '12.0')) * 1024**3
STAGGER = float(os.getenv('KOVA_BUILD_STAGGER_SEC', '2'))
HEAVY = re.compile(r'(^|[/\\\s])(kova(?:-seed(?:-boot)?)?|__internal_llvm_worker|clang(?:\+\+)?(?:-\d+)?|(?:ld\.)?lld)(?:[\s.]|$)')


def available_percent():
    if sys.platform == 'darwin':
        output = subprocess.check_output(['memory_pressure'], text=True)
        match = re.search(r'System-wide memory free percentage:\s*(\d+)%', output)
        if not match:
            raise RuntimeError('memory_pressure did not report free percentage')
        return float(match.group(1))
    if sys.platform.startswith('linux'):
        values = {}
        for line in Path('/proc/meminfo').read_text().splitlines():
            key, _, rest = line.partition(':')
            if key in ('MemTotal', 'MemAvailable'):
                values[key] = int(rest.split()[0])
        return 100 * values['MemAvailable'] / values['MemTotal']
    if os.name == 'nt':
        class MemoryStatus(ctypes.Structure):
            _fields_ = [('length', ctypes.c_ulong), ('load', ctypes.c_ulong)] + [(x, ctypes.c_ulonglong) for x in ('total', 'available', 'page_total', 'page_available', 'virtual_total', 'virtual_available', 'extended')]
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise OSError('GlobalMemoryStatusEx failed')
        return 100 * status.available / status.total
    raise RuntimeError('unsupported platform')


def heavy_rss():
    if os.name == 'nt':
        import csv
        import io
        rows = csv.reader(io.StringIO(subprocess.check_output(['tasklist', '/FO', 'CSV', '/NH'], text=True)))
        return sum(int(re.sub(r'\D', '', row[4]) or 0) * 1024 for row in rows if len(row) > 4 and HEAVY.search(row[0]))
    lines = subprocess.check_output(['ps', '-A', '-o', 'rss=', '-o', 'comm='], text=True).splitlines()
    total = 0
    for line in lines:
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and HEAVY.search(parts[1]):
            total += int(parts[0]) * 1024
    return total


def parse_size(value):
    match = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*([KMGT]?)(?:i?B)?\s*', value, re.I)
    if not match:
        raise ValueError(f'invalid memory size: {value!r}')
    return float(match.group(1)) * 1024 ** (' KMGT'.index(match.group(2).upper()))


def parse_swap_usage(output):
    match = re.search(r'\bused\s*=\s*(\d+(?:\.\d+)?\s*[KMGT]?(?:i?B)?)', output, re.I)
    if not match:
        raise ValueError('sysctl did not report swap used')
    return parse_size(match.group(1))


def parse_top(output):
    match = re.search(r'\b(\d+(?:\.\d+)?\s*[KMGT]?(?:i?B)?)\s+compressor\b', output, re.I)
    if not match:
        raise ValueError('top did not report compressor memory')
    compressor = parse_size(match.group(1))
    processes = {}
    in_table = False
    for line in output.splitlines():
        if re.match(r'^\s*PID\s+MEM\s*$', line):
            in_table = True
            continue
        if in_table:
            parts = line.split()
            if len(parts) >= 2 and parts[0].isdigit():
                processes[int(parts[0])] = parse_size(parts[1].rstrip('+-'))
    if not in_table:
        raise ValueError('top did not report PID and MEM columns')
    return compressor, processes


def macos_memory():
    swap = parse_swap_usage(subprocess.check_output(['sysctl', 'vm.swapusage'], text=True))
    compressor, footprints = parse_top(subprocess.check_output(
        ['top', '-l', '1', '-s', '0', '-o', 'mem', '-n', '40', '-stats', 'pid,mem'], text=True))
    lines = subprocess.check_output(['ps', '-A', '-o', 'pid=', '-o', 'rss=', '-o', 'comm='], text=True).splitlines()
    used = 0
    count = 0
    for line in lines:
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and HEAVY.search(parts[2]):
            used += max(footprints.get(int(parts[0]), 0), int(parts[1]) * 1024, 4 * 1024**3)
            count += 1
    return swap, compressor, used, count


def macos_admit(free, swap, compressor, used, count):
    return (free >= MIN_FREE and swap < MAX_SWAP and compressor < MAX_COMP
            and (used + ESTIMATE <= BUDGET or count == 0))


def lock(file):
    if os.name == 'nt':
        import msvcrt
        file.seek(0)
        while True:
            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_LOCK, 1)
                return
            except OSError:
                time.sleep(1)
    else:
        import fcntl
        fcntl.flock(file, fcntl.LOCK_EX)


def unlock(file):
    if os.name == 'nt':
        import msvcrt
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(file, fcntl.LOCK_UN)


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    if not 0 <= MIN_FREE <= 100 or BUDGET <= 0 or ESTIMATE <= 0 or STAGGER < 0 or ESTIMATE > BUDGET or MAX_SWAP <= 0 or MAX_COMP <= 0:
        sys.exit('Invalid memory budget configuration')
    path = Path(tempfile.gettempdir()) / 'kova-build-memory-admission.lock'
    with path.open('a+b') as gate:
        while True:
            lock(gate)
            try:
                free = available_percent()
                if sys.platform == 'darwin':
                    swap, compressor, used, count = macos_memory()
                    admitted = macos_admit(free, swap, compressor, used, count)
                    detail = (f'{used / 1024**3:.1f} GiB compiler footprint, '
                              f'{swap / 1024**3:.1f} GiB swap, {compressor / 1024**3:.1f} GiB compressor')
                else:
                    used = heavy_rss()
                    admitted = free >= MIN_FREE and used + ESTIMATE <= BUDGET
                    detail = f'{used / 1024**3:.1f} GiB compiler RSS'
                if admitted:
                    child = subprocess.Popen(sys.argv[1:])
                    time.sleep(STAGGER)
                    break
                print(f'build waiting: {free:.1f}% available, {detail}', file=sys.stderr, flush=True)
            finally:
                unlock(gate)
            time.sleep(max(2, STAGGER))
        return child.wait()


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        sys.exit(f'build admission failed: {exc}')
