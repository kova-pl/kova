"""Measure HTTP arrivals; debt must be supplied by a workload-specific sampler."""
import argparse
import http.client
from urllib.parse import urlsplit

from core import run_open_loop, summarize
from report import make_report, write_report


def measure(url, rate, count, concurrency, max_lag_ns, deadline_ns, memory_bytes,
            compaction_budget, sla):
    target = urlsplit(url)
    if target.scheme != 'http' or not target.hostname or target.username or target.password:
        raise ValueError('an HTTP URL without credentials is required')
    path = target.path or '/'
    if target.query:
        path += '?' + target.query

    def operation():
        conn = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=deadline_ns / 1e9)
        try:
            conn.request('GET', path, headers={'Connection': 'close'})
            response = conn.getresponse()
            response.read()
            return 200 <= response.status < 300
        finally:
            conn.close()

    arrivals, valid = run_open_loop(operation, rate, count, concurrency, max_lag_ns)
    summary = summarize(arrivals, count / rate, deadline_ns, max_lag_ns)
    case = dict(configuration=dict(concurrency=concurrency, memory_bytes=memory_bytes,
                                   compaction_budget=compaction_budget),
                generator_valid=valid, summary=summary, cycles=[], debt_dimensions=[])
    return make_report([case], sla)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('url')
    p.add_argument('--rate', type=float, required=True)
    p.add_argument('--count', type=int, required=True)
    p.add_argument('--concurrency', type=int, required=True)
    p.add_argument('--memory-bytes', type=int, required=True, help='configured server memory budget, not RSS')
    p.add_argument('--compaction-budget', type=float, default=0)
    p.add_argument('--max-lag-ns', type=int, required=True)
    p.add_argument('--deadline-ns', type=int, required=True)
    p.add_argument('--sla-throughput', type=float, required=True)
    p.add_argument('--sla-p99-ns', type=int, required=True)
    p.add_argument('--sla-p999-ns', type=int, required=True)
    p.add_argument('--json', required=True)
    p.add_argument('--markdown', required=True)
    a = p.parse_args()
    if a.count <= 0 or a.deadline_ns <= 0:
        p.error('count and deadline must be positive')
    result = measure(a.url, a.rate, a.count, a.concurrency, a.max_lag_ns, a.deadline_ns,
                     a.memory_bytes, a.compaction_budget,
                     dict(throughput=a.sla_throughput, p99_ns=a.sla_p99_ns, p999_ns=a.sla_p999_ns))
    write_report(result, a.json, a.markdown)


if __name__ == '__main__':
    main()
