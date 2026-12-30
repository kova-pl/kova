"""Measure process-isolated native compaction probes, not shared-engine capacity."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import resource
import subprocess
import tempfile
import threading
import time

from core import run_open_loop, summarize
from report import make_report, write_report

HERE = Path(__file__).resolve().parent
SOURCE = HERE / 'workloads' / 'mvcc_compaction.kova'
CONFIGS = ((2, 32768, 2), (3, 65536, 3), (4, 131072, 4))
TIERS = ('off', 'default', 'detailed')
SLA = dict(throughput=4, p99_ns=1_000_000_000, p999_ns=1_000_000_000)


def run_case(binary, tier, concurrency, memory, budget, duration, rate):
    env = dict(os.environ, CAP_TELEMETRY=tier, CAP_CONCURRENCY=str(concurrency),
               CAP_MEMORY_BYTES=str(memory), CAP_COMPACTION_BUDGET=str(budget), CAP_CYCLES='3')
    cycle_records = []
    errors = []
    guard = threading.Lock()

    def operation():
        result = subprocess.run([str(binary)], env=env, capture_output=True, text=True, timeout=10)
        if result.returncode:
            with guard:
                errors.append(dict(code=result.returncode, stderr=result.stderr[-2000:]))
            return False
        records = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
        cycles = [r for r in records if 'debt_bytes_peak' in r]
        if len(cycles) != 3 or any(r['debt_bytes_end'] != 0 or r['net_debt_delta'] != 0 for r in cycles):
            with guard:
                errors.append(dict(code='invalid cycles', stdout=result.stdout[-2000:]))
            return False
        with guard:
            cycle_records.append(cycles)
        return True

    count = round(duration * rate)
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = time.monotonic_ns()
    arrivals, valid = run_open_loop(operation, rate, count, 1, 100_000_000)
    remaining = duration - (time.monotonic_ns() - start) / 1e9
    if remaining > 0:
        time.sleep(remaining)
    wall = time.monotonic_ns() - start
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
    config = dict(concurrency=concurrency, memory_bytes=memory, compaction_budget=budget)
    case = dict(configuration=config, generator_valid=valid,
                summary=summarize(arrivals, duration, 1_000_000_000, 100_000_000),
                cycles=[], debt_dimensions=[])
    raw = dict(tier=tier, configuration=config, wall_ns=wall, child_cpu_seconds=cpu,
               process_cycles=cycle_records, errors=errors)
    return case, raw


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler', required=True)
    parser.add_argument('--output-dir', required=True)
    parser.add_argument('--duration', type=float, default=2)
    parser.add_argument('--rate', type=float, default=5)
    args = parser.parse_args()
    count = round(args.duration * args.rate)
    if args.duration <= 0 or args.rate <= 0 or count < 1 or count / args.rate != args.duration:
        parser.error('duration times rate must be a positive whole number')
    output = Path(args.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    compiler = Path(args.compiler).resolve()
    samples = []
    with tempfile.TemporaryDirectory(prefix='g0c-mvcc-') as temp:
        binary = Path(temp) / 'mvcc'
        with open(Path(temp) / 'build.log', 'w+') as log:
            build = subprocess.run([str(compiler), 'build', '--release', str(SOURCE), '-o', str(binary)],
                                   stdout=log, stderr=subprocess.STDOUT, timeout=280)
            if build.returncode:
                log.seek(0)
                raise RuntimeError('build failed:\n' + ''.join(log.readlines()[-80:]))
        for tier in TIERS:
            cases = []
            for concurrency, memory, budget in CONFIGS:
                case, raw = run_case(binary, tier, concurrency, memory, budget, args.duration, args.rate)
                cases.append(case)
                samples.append(raw)
                print(f'{tier} readers={concurrency} on-time={case["summary"]["on_time_per_second"]}', flush=True)
            write_report(make_report(cases, SLA), output / f'mvcc-{tier}.json', output / f'mvcc-{tier}.md')
    metadata = dict(compiler_sha256=hashlib.sha256(compiler.read_bytes()).hexdigest(),
                    source_sha256=hashlib.sha256(SOURCE.read_bytes()).hexdigest(),
                    duration_seconds=args.duration, arrival_rate=args.rate,
                    note='Each operation starts a fresh process with independent budgets and three cycles; '
                         'these do not establish continuous shared-engine debt stability. CPU includes process startup.',
                    measurements=samples)
    (output / 'mvcc-measurements.json').write_text(json.dumps(metadata, indent=2, allow_nan=False) + '\n')


if __name__ == '__main__':
    main()
