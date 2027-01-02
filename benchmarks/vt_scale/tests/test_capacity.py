import importlib.util
from pathlib import Path
import sys
import unittest

path = Path(__file__).resolve().parents[1] / 'capacity' / 'core.py'
spec = importlib.util.spec_from_file_location('capacity_core', path)
core = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = core
spec.loader.exec_module(core)


class CapacityTests(unittest.TestCase):
    def test_schedule_and_lag(self):
        self.assertEqual(core.scheduled_arrivals(10, 2, 3), [10, 500000010, 1000000010])
        clean = [core.Arrival(10, 11, 20, True)]
        self.assertTrue(core.generator_valid(clean, 1))
        self.assertFalse(core.generator_valid(clean, 0))

    def test_schedule_materialized_before_clock_start(self):
        from unittest.mock import patch
        original = core.scheduled_arrivals
        def slow(*args):
            import time
            time.sleep(.03)
            return original(*args)
        with patch.object(core, "scheduled_arrivals", side_effect=slow):
            _, valid = core.run_open_loop(lambda: True, 1, 1, 1, 20_000_000)
        self.assertTrue(valid)

    def test_partial_thread_start_is_cleaned_up(self):
        from unittest.mock import patch
        original = core.threading.Thread.start
        started = []
        def start(thread):
            if started:
                raise RuntimeError("thread limit")
            original(thread)
            started.append(thread)
        with patch.object(core.threading.Thread, "start", start):
            with self.assertRaisesRegex(RuntimeError, "thread limit"):
                core.run_open_loop(lambda: True, 1, 1, 2, 1)
        self.assertFalse(started[0].is_alive())

    def test_open_loop_retains_rejections(self):
        import time
        results, valid = core.run_open_loop(lambda: (time.sleep(.02) or True), 1000, 10, 1, 100_000_000)
        self.assertTrue(valid)
        self.assertEqual(len(results), 10)
        self.assertGreater(sum(not a.success for a in results), 0)

    def test_summary_preserves_and_validates_measurement_parameters(self):
        summary = core.summarize([], 0.5, 100, 25)
        self.assertEqual((summary["window_ns"], summary["deadline_ns"], summary["max_lag_ns"]), (500_000_000, 100, 25))
        for duration, deadline, lag in [(0, 1, 0), (float("nan"), 1, 0), (1, 0, 0), (1, 1, -1)]:
            with self.assertRaises(ValueError):
                core.summarize([], duration, deadline, lag)

    def test_debt_growth_invalidates_low_latency(self):
        arrivals = [core.Arrival(0, 0, 1, True)] * 10
        summary = core.summarize(arrivals, 1, 10, 5)
        sla = dict(throughput=10, p99_ns=10, p999_ns=10)
        self.assertFalse(core.sustainable(summary, True, [{'bytes': 1}, {'bytes': 2}, {'bytes': 3}], ['bytes'], sla))
        self.assertTrue(core.sustainable(summary, True, [{'bytes': 3}, {'bytes': 2}, {'bytes': 1}], ['bytes'], sla))
        self.assertFalse(core.sustainable(summary, True, [], ['bytes'], sla))


if __name__ == '__main__':
    unittest.main()

class ReverseSizingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(path.parent))
        import report
        cls.report = report

    def test_select_requires_stable_debt(self):
        summary = core.summarize([core.Arrival(0, 0, 1, True)] * 10, 1, 10, 5)
        sla = dict(throughput=10, p99_ns=10, p999_ns=10)
        bad = dict(configuration=dict(concurrency=1, memory_bytes=1, compaction_budget=1),
                   generator_valid=True, summary=summary, cycles=[{'bytes': 1}, {'bytes': 2}, {'bytes': 3}], debt_dimensions=['bytes'])
        good = dict(bad, configuration=dict(concurrency=2, memory_bytes=2, compaction_budget=1), cycles=[{'bytes': 3}, {'bytes': 2}, {'bytes': 1}])
        self.assertEqual(self.report.select([bad, good], sla), good['configuration'])
        self.assertIsNone(self.report.select([bad], sla))

    def test_json_schema(self):
        import json
        from schema_validation import validate
        schema = json.loads((path.parent / 'report.schema.json').read_text())
        result = self.report.make_report([], dict(throughput=1, p99_ns=10, p999_ns=10))
        validate(result, schema)
        try:
            import jsonschema
        except ImportError:
            jsonschema = None
        if jsonschema is not None:
            jsonschema.validate(result, schema)
        result['sla']['p99_ns'] = -1
        with self.assertRaises(ValueError):
            validate(result, schema)
        if jsonschema is not None:
            with self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate(result, schema)

    def test_write_rejects_stale_selection_and_evidence(self):
        import tempfile
        summary = core.summarize([core.Arrival(0, 0, 1, True)] * 10, 1, 10, 5)
        sla = dict(throughput=10, p99_ns=10, p999_ns=10)
        case = dict(configuration=dict(concurrency=1, memory_bytes=1, compaction_budget=1),
                    generator_valid=True, summary=summary, cycles=[{'bytes': 1}] * 3,
                    debt_dimensions=['bytes'])
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'report.json'
            md = Path(directory) / 'report.md'
            result = self.report.make_report([case], sla)
            self.report.write_report(result, output, md)
            result['cases'][0]['cycles'] = [{'bytes': 1}, {'bytes': 2}, {'bytes': 3}]
            with self.assertRaises(ValueError):
                self.report.write_report(result, output, md)
            result = self.report.make_report([], sla)
            result['selected'] = case['configuration']
            with self.assertRaises(ValueError):
                self.report.write_report(result, output, md)
            result['selected'] = None
            result['evidence'] = 'measured'
            with self.assertRaises(ValueError):
                self.report.write_report(result, output, md)

    def test_schema_requires_measurement_parameters(self):
        import json
        from schema_validation import validate
        schema = json.loads((path.parent / 'report.schema.json').read_text())
        summary = core.summarize([], 1, 1, 0)
        case = dict(configuration=dict(concurrency=1, memory_bytes=1, compaction_budget=1),
                    generator_valid=False, summary=summary, cycles=[], debt_dimensions=[])
        result = self.report.make_report([case], dict(throughput=1, p99_ns=1, p999_ns=1))
        validate(result, schema)
        for field in ('window_ns', 'max_lag_ns', 'deadline_ns'):
            removed = summary.pop(field)
            with self.assertRaises(ValueError):
                validate(result, schema)
            summary[field] = removed

class HttpAdapterTests(unittest.TestCase):
    def test_http_measurement_cannot_claim_capacity_without_debt(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        sys.path.insert(0, str(path.parent))
        import http_adapter
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'ok')
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            result = http_adapter.measure(f'http://127.0.0.1:{server.server_port}/',
                                          50, 3, 2, 100_000_000, 1_000_000_000, 1024, 0,
                                          dict(throughput=1, p99_ns=1_000_000_000, p999_ns=1_000_000_000))
            self.assertEqual(result['cases'][0]['summary']['rejected_or_failed'], 0)
            self.assertIsNone(result['selected'])
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

class NativeCompactionProbeTests(unittest.TestCase):
    def test_snapshot_pins_hold_segments_until_readers_finish(self):
        import os
        import subprocess
        import tempfile
        compiler = os.environ.get('KOVA_BIN')
        if not compiler:
            self.skipTest('set KOVA_BIN and KOVA_STD_DIR to compile the native probe')
        source = path.parent / 'workloads' / 'mvcc_compaction.kova'
        with tempfile.TemporaryDirectory() as directory:
            binary = str(Path(directory) / 'probe')
            subprocess.run([compiler, 'build', '--release', str(source), '-o', binary],
                           check=True, capture_output=True, timeout=240)
            import json
            for tier, readers, budget in [('off', 2, 2), ('default', 3, 3), ('detailed', 4, 4)]:
                env = dict(os.environ, CAP_TELEMETRY=tier, CAP_CONCURRENCY=str(readers),
                           CAP_MEMORY_BYTES=str(readers * 4096), CAP_COMPACTION_BUDGET=str(budget))
                result = subprocess.run([binary], env=env, check=True, capture_output=True, text=True, timeout=30)
                self.assertIn('file_snapshot_compaction_probe_ok', result.stdout)
                records = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
                cycles = [record for record in records if 'debt_bytes_peak' in record]
                self.assertEqual(len(cycles), 3)
                for cycle in cycles:
                    self.assertEqual(cycle['debt_bytes_peak'], sum(len(f'version-{i}\n') for i in range(budget)))
                    self.assertEqual((cycle['debt_bytes_start'], cycle['debt_bytes_end'], cycle['net_debt_delta']), (0, 0, 0))
                    self.assertEqual(cycle['timed_ns'] == 0, tier == 'off')

class LiveProcessCpuTests(unittest.TestCase):
    def test_live_process_cpu_is_monotonic(self):
        import os
        sys.path.insert(0, str(path.parent))
        from process_cpu import process_cpu_ns
        import time
        before = process_cpu_ns(os.getpid())
        reference = time.process_time_ns()
        sum(i * i for i in range(2_000_000))
        elapsed = process_cpu_ns(os.getpid()) - before
        expected = time.process_time_ns() - reference
        self.assertGreater(elapsed, expected * .7)
        self.assertLess(elapsed, expected * 1.3)

    def test_cpu_comparison_matches_configuration_and_handles_zero(self):
        sys.path.insert(0, str(path.parent))
        from process_cpu import cpu_comparisons
        a = dict(concurrency=1, memory_bytes=4096, compaction_budget=0)
        b = dict(concurrency=2, memory_bytes=8192, compaction_budget=0)
        samples = [dict(tier='off', configuration=a, steady_cpu_ns=100),
                   dict(tier='off', configuration=b, steady_cpu_ns=0),
                   dict(tier='default', configuration=b, steady_cpu_ns=5),
                   dict(tier='default', configuration=a, steady_cpu_ns=104)]
        result = cpu_comparisons(samples)
        self.assertIsNone(result[0]['passes_3_percent'])
        self.assertAlmostEqual(result[1]['default_vs_off_percent'], 4)
        self.assertFalse(result[1]['passes_3_percent'])

class NativeHttpProbeTests(unittest.TestCase):
    def test_charge_failure_releases_permits_and_reclaim_boundaries_are_ordered(self):
        import http.client
        import json
        import os
        import socket
        import subprocess
        import tempfile
        import time
        from concurrent.futures import ThreadPoolExecutor

        compiler = os.environ.get('KOVA_BIN')
        if not compiler:
            self.skipTest('set KOVA_BIN and KOVA_STD_DIR to compile the native HTTP probe')

        with tempfile.TemporaryDirectory() as directory:
            binary = str(Path(directory) / 'server')
            subprocess.run([compiler, 'build', '--release', str(path.parent / 'workloads' / 'http_server.kova'),
                            '-o', binary], check=True, capture_output=True, timeout=240)

            def run_server(concurrency, memory, exercise):
                log_path = Path(directory) / 'server.log'
                env = dict(os.environ, CAP_CONCURRENCY=str(concurrency), CAP_MEMORY_BYTES=str(memory))
                with log_path.open('w') as log:
                    server = subprocess.Popen([binary], stdout=log, stderr=subprocess.STDOUT, env=env)
                    try:
                        deadline = time.monotonic() + 10
                        while True:
                            lines = log_path.read_text().splitlines()
                            if lines and lines[0].startswith('ready '):
                                break
                            self.assertIsNone(server.poll(), lines)
                            self.assertLess(time.monotonic(), deadline, lines)
                            time.sleep(.01)
                        exercise(int(lines[0].split()[1]), log_path)
                    finally:
                        server.terminate()
                        server.wait(timeout=10)

            def metrics(port):
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
                try:
                    conn.request('GET', '/metrics')
                    return json.loads(conn.getresponse().read())
                finally:
                    conn.close()

            def charge_failure(port, log_path):
                held = socket.create_connection(('127.0.0.1', port), timeout=3)
                try:
                    # Each subsequent connection must fail its charge while the first holds it.
                    time.sleep(.1)
                    for _ in range(6):
                        with socket.create_connection(('127.0.0.1', port), timeout=3) as rejected:
                            rejected.settimeout(3)
                            self.assertEqual(rejected.recv(1), b'')
                finally:
                    held.close()
                deadline = time.monotonic() + 5
                while True:
                    try:
                        data = metrics(port)
                        break
                    except (OSError, http.client.HTTPException):
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.02)
                self.assertGreaterEqual(data['rejected'], 6)

            def concurrent_boundaries(port, log_path):
                # Leave one of the four server workers available for the metrics probe.
                held = [socket.create_connection(('127.0.0.1', port), timeout=3) for _ in range(3)]
                try:
                    deadline = time.monotonic() + 5
                    while metrics(port)['active_connections'] < len(held) + 1:
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.02)
                    time.sleep(.1)  # The metrics connection is not a reclaim cycle.
                    with ThreadPoolExecutor(max_workers=len(held)) as pool:
                        list(pool.map(lambda conn: conn.close(), held))
                    deadline = time.monotonic() + 5
                    while True:
                        records = [json.loads(line) for line in log_path.read_text().splitlines()
                                   if line.startswith('{')]
                        if len(records) >= len(held):
                            break
                        self.assertLess(time.monotonic(), deadline, records)
                        time.sleep(.01)
                    self.assertEqual([r['reclaim_cycle'] for r in records], list(range(1, 4)))
                    self.assertEqual([r['end_debt_bytes'] for r in records],
                                     [4096 * n for n in range(2, -1, -1)])
                    self.assertTrue(all(r['start_debt_bytes'] == r['end_debt_bytes'] and
                                        r['net_debt_delta'] == 0 for r in records))
                finally:
                    for conn in held:
                        conn.close()

            run_server(3, 4096, charge_failure)
            run_server(16, 65536, concurrent_boundaries)

    def test_connection_accounting_and_telemetry_tiers(self):
        import http.client
        import json
        import os
        import select
        import socket
        import subprocess
        import tempfile
        import time
        compiler = os.environ.get('KOVA_BIN')
        if not compiler:
            self.skipTest('set KOVA_BIN and KOVA_STD_DIR to compile the native HTTP probe')
        with tempfile.TemporaryDirectory() as directory:
            binary = str(Path(directory) / 'server')
            subprocess.run([compiler, 'build', '--release', str(path.parent / 'workloads' / 'http_server.kova'),
                            '-o', binary], check=True, capture_output=True, timeout=240)
            for tier in ('off', 'default', 'detailed'):
                with self.subTest(tier=tier):
                    env = dict(os.environ, CAP_TELEMETRY=tier)
                    server = subprocess.Popen([binary], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                              text=True, env=env)
                    try:
                        self.assertTrue(select.select([server.stdout], [], [], 10)[0], 'server failed to start')
                        port = int(server.stdout.readline().split()[1])
                        with socket.create_connection(('127.0.0.1', port), timeout=3):
                            deadline = time.monotonic() + 5
                            while True:
                                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
                                conn.request('GET', '/metrics')
                                response = conn.getresponse()
                                data = json.loads(response.read())
                                conn.close()
                                if data['active_connections'] >= 2 and data['completed_reclaims'] >= 1:
                                    break
                                self.assertLess(time.monotonic(), deadline, data)
                                time.sleep(.02)
                            self.assertGreaterEqual(data['memory_debt_bytes'], 8192)
                            self.assertEqual(data['rejected'], 0)
                            if tier == 'off':
                                self.assertEqual(data['timed_requests'], 0)
                            else:
                                self.assertGreaterEqual(data['timed_requests'], 1)
                    finally:
                        server.terminate()
                        server.wait(timeout=10)
                        server.stdout.close()
                    sys.path.insert(0, str(path.parent))
                    from http_sweep import run_case
                    with tempfile.TemporaryFile() as log:
                        case, sample = run_case(binary, tier, 4, 32768, .25, 20, log)
                    self.assertEqual(sample['metrics_before']['reclaim_debt_bytes'], 0)
                    self.assertEqual(sample['metrics_after']['reclaim_debt_bytes'], 0)
                    self.assertEqual(len(sample['cycle_records']), 5)
                    self.assertEqual(len(case['cycles']), 6)
                    self.assertTrue(all(r['start_debt_bytes'] == r['end_debt_bytes'] == 0
                                        for r in sample['cycle_records']))

class RecordedCapacityReportsTests(unittest.TestCase):
    def test_recorded_reverse_sizing_reports_validate_and_are_consistent(self):
        import json
        sys.path.insert(0, str(path.parent))
        import report
        from schema_validation import validate
        schema = json.loads((path.parent / 'report.schema.json').read_text())
        root = path.parents[3] / 'reports' / 'g11' / '0c'
        for workload in ('http', 'mvcc'):
            for tier in ('off', 'default', 'detailed'):
                with self.subTest(workload=workload, tier=tier):
                    measured = json.loads((root / f'{workload}-{tier}.json').read_text())
                    validate(measured, schema)
                    expected = report.make_report(measured['cases'], measured['sla'])
                    self.assertEqual(measured['selected'], expected['selected'])
                    self.assertEqual(measured['evidence'], expected['evidence'])
                    raw = json.loads((root / f'{workload}-measurements.json').read_text())
                    samples = [m for m in raw['measurements'] if m['tier'] == tier]
                    self.assertEqual(len(samples), len(measured['cases']))
                    for case, sample in zip(measured['cases'], samples):
                        self.assertEqual(sample['configuration'], case['configuration'])
                        cycles = sample['cycle_records']
                        self.assertGreaterEqual(len(cycles), 4)
                        dimension = 'segment_bytes' if workload == 'mvcc' else 'connection_bytes'
                        start = 'debt_bytes_start' if workload == 'mvcc' else 'start_debt_bytes'
                        end = 'debt_bytes_end' if workload == 'mvcc' else 'end_debt_bytes'
                        self.assertEqual(case['cycles'][0][dimension], cycles[0][start])
                        self.assertEqual([c[dimension] for c in case['cycles'][1:]],
                                         [c[end] for c in cycles])
                        self.assertTrue(all(c['net_debt_delta'] == c[end] - c[start] for c in cycles))
