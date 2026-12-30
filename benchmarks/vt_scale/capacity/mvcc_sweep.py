"""Measure scheduled compaction cycles on one warmed shared engine per case."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from core import run_open_loop, summarize
from report import make_report, write_report
from process_cpu import cpu_comparisons, process_cpu_ns

HERE = Path(__file__).resolve().parent
SOURCE = HERE / 'workloads' / 'mvcc_compaction.kova'
CONFIGS = ((2, 32768, 2), (3, 65536, 3), (4, 131072, 4))
TIERS = ('off', 'default', 'detailed')
SLA = dict(throughput=4, p99_ns=1_000_000_000, p999_ns=1_000_000_000)


def run_case(binary, tier, concurrency, memory, budget, duration, rate):
    env = dict(os.environ, CAP_TELEMETRY=tier, CAP_CONCURRENCY=str(concurrency),
               CAP_MEMORY_BYTES=str(memory), CAP_COMPACTION_BUDGET=str(budget), CAP_INTERACTIVE='1')
    cycles = []
    with tempfile.TemporaryFile(mode='w+') as errors:
        engine = subprocess.Popen([str(binary)], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=errors, text=True, bufsize=1)
        try:
            if engine.stdout.readline().strip() != 'ready':
                raise RuntimeError('shared engine failed to start')

            def operation():
                engine.stdin.write('r')
                engine.stdin.flush()
                while True:
                    line = engine.stdout.readline()
                    if not line:
                        raise RuntimeError('shared engine exited during cycle')
                    record = json.loads(line)
                    if 'debt_bytes_peak' in record:
                        cycles.append(record)
                        return True

            for _ in range(4):
                operation()
            cycles.clear()
            before_cpu = process_cpu_ns(engine.pid)
            start = time.monotonic_ns()
            arrivals, valid = run_open_loop(operation, rate, round(duration * rate), 1, 100_000_000)
            remaining = duration - (time.monotonic_ns() - start) / 1e9
            if remaining > 0:
                time.sleep(remaining)
            wall = time.monotonic_ns() - start
            cpu = process_cpu_ns(engine.pid) - before_cpu
        finally:
            if engine.poll() is None:
                try:
                    engine.stdin.write('q')
                    engine.stdin.flush()
                    engine.wait(timeout=10)
                except (BrokenPipeError, subprocess.TimeoutExpired):
                    engine.kill()
                    engine.wait(timeout=10)
            engine.stdin.close()
            engine.stdout.close()
        if engine.returncode:
            errors.seek(0)
            raise RuntimeError(f'shared engine failed ({engine.returncode}): {errors.read()[-2000:]}')
    config = dict(concurrency=concurrency, memory_bytes=memory, compaction_budget=budget)
    boundaries = ([dict(segment_bytes=cycles[0]['debt_bytes_start'])] +
                  [dict(segment_bytes=c['debt_bytes_end']) for c in cycles]) if len(cycles) >= 4 else []
    case = dict(configuration=config, generator_valid=valid,
                summary=summarize(arrivals, duration, 1_000_000_000, 100_000_000),
                cycles=boundaries, debt_dimensions=['segment_bytes'] if boundaries else [])
    raw = dict(tier=tier, configuration=config, wall_ns=wall, steady_cpu_ns=cpu,
               warmup_cycles=4, cycle_records=cycles)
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
                    note='One shared engine per case; four warm-up cycles precede the measured window. '
                         'CPU is sampled on the live engine around that window.',
                    cpu_comparisons=cpu_comparisons(samples), measurements=samples)
    (output / 'mvcc-measurements.json').write_text(json.dumps(metadata, indent=2, allow_nan=False) + '\n')


if __name__ == '__main__':
    main()
