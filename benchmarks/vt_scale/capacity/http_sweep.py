"""Run fixed-rate native HTTP measurements; samples are not reclaim boundaries."""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import resource
import subprocess
import tempfile
import time

from http_adapter import measure
from report import make_report, write_report

HERE = Path(__file__).resolve().parent
SOURCE = HERE / 'workloads' / 'http_server.kova'
SLA = dict(throughput=80, p99_ns=1_000_000_000, p999_ns=1_000_000_000)
CONFIGS = ((4, 32768), (8, 65536), (16, 131072))
TIERS = ('off', 'default', 'detailed')


def metrics(port):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
    try:
        conn.request('GET', '/metrics', headers={'Connection': 'close'})
        response = conn.getresponse()
        body = response.read()
        if response.status != 200:
            raise RuntimeError(f'metrics HTTP status {response.status}')
        data = json.loads(body)
        required = ('active_connections', 'memory_debt_bytes', 'completed_reclaims',
                    'rejected', 'timed_requests', 'timed_ns')
        if any(not isinstance(data.get(key), int) or isinstance(data[key], bool) or data[key] < 0
               for key in required):
            raise ValueError('invalid HTTP metrics')
        return data
    finally:
        conn.close()


def run_case(binary, tier, concurrency, memory, duration, rate, log):
    env = dict(os.environ, CAP_TELEMETRY=tier, CAP_CONCURRENCY=str(concurrency),
               CAP_MEMORY_BYTES=str(memory))
    prior = resource.getrusage(resource.RUSAGE_CHILDREN)
    server = subprocess.Popen([str(binary)], stdout=log, stderr=subprocess.STDOUT, env=env)
    try:
        deadline = time.monotonic() + 10
        while True:
            log.flush()
            log.seek(0)
            line = log.readline().decode('utf-8', 'replace').strip()
            if line.startswith('ready '):
                port = int(line.split()[1])
                break
            if server.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError(f'server failed to start: {line}')
            time.sleep(.02)
        before = metrics(port)
        started = time.monotonic_ns()
        result = measure(f'http://127.0.0.1:{port}/', rate, round(duration * rate),
                         concurrency, 100_000_000, 1_000_000_000, memory, 0, SLA)
        wall_ns = time.monotonic_ns() - started
        after = metrics(port)
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=10)
    now = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu_s = now.ru_utime + now.ru_stime - prior.ru_utime - prior.ru_stime
    case = result['cases'][0]
    return case, dict(tier=tier, configuration=case['configuration'],
                      metrics_before=before, metrics_after=after,
                      wall_ns=wall_ns, server_cpu_seconds=cpu_s,
                      server_exit=server.returncode)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler', required=True)
    parser.add_argument('--output-dir', required=True)
    parser.add_argument('--duration', type=float, default=2)
    parser.add_argument('--rate', type=float, default=100)
    args = parser.parse_args()
    if args.duration <= 0 or args.rate <= 0 or round(args.duration * args.rate) < 1:
        parser.error('duration and rate must yield at least one request')
    output = Path(args.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    compiler = Path(args.compiler).resolve()
    measurements = []
    with tempfile.TemporaryDirectory(prefix='g0c-http-') as temp:
        binary = Path(temp) / 'http-server'
        with open(Path(temp) / 'build.log', 'w+') as log:
            build = subprocess.run([str(compiler), 'build', '--release', str(SOURCE), '-o', str(binary)],
                                   stdout=log, stderr=subprocess.STDOUT, timeout=280)
            if build.returncode:
                log.seek(0)
                raise RuntimeError('build failed:\n' + ''.join(log.readlines()[-80:]))
        for tier in TIERS:
            cases = []
            for concurrency, memory in CONFIGS:
                with tempfile.TemporaryFile() as log:
                    case, sample = run_case(binary, tier, concurrency, memory,
                                            args.duration, args.rate, log)
                cases.append(case)
                measurements.append(sample)
                print(f'{tier} concurrency={concurrency} rate={case["summary"]["on_time_per_second"]}', flush=True)
            report = make_report(cases, SLA)
            write_report(report, output / f'http-{tier}.json', output / f'http-{tier}.md')
    metadata = dict(compiler_sha256=hashlib.sha256(compiler.read_bytes()).hexdigest(),
                    source_sha256=hashlib.sha256(SOURCE.read_bytes()).hexdigest(),
                    duration_seconds=args.duration, arrival_rate=args.rate,
                    note='Metrics are snapshots, not complete reclaim-cycle boundary evidence; CPU includes startup and shutdown.',
                    measurements=measurements)
    (output / 'http-measurements.json').write_text(json.dumps(metadata, indent=2, allow_nan=False) + '\n')


if __name__ == '__main__':
    main()
