import os
from pathlib import Path
import socketserver
import subprocess
import tempfile
import threading
import unittest


ROOT = Path(__file__).resolve().parents[2]
CLIENT = r'''
package main
import std.http.{HttpClient, HttpClientConn, HttpClientPool, PoolConfig, PoolErr, HttpOutboundRequest, HttpRequestPath, HttpTargetUrl, HttpMethod, HttpErr}

fn run() -> Result[void, HttpErr] {
    let url = HttpTargetUrl { value: "http://127.0.0.1:PORT/send?q=1" }
    let request = HttpOutboundRequest.create(HttpMethod.Post).with_content_type("text/plain").with_body("hello")
    let pool = HttpClientPool.new(PoolConfig.defaults())
    let invalid = request.with_headers("bad header")
    assert(match HttpClient.execute(url, invalid) { Ok(_) => false, Err(_) => true })
    assert(match pool.execute(url, invalid) { Ok(_) => false, Err(_) => true })
    let direct = HttpClient.execute(url, request)?
    let legacy = HttpClient.post_url(url.value, "text/plain", "hello")?
    assert(match pool.execute(url, request) { Ok(_) => true, Err(_) => false })
    assert(pool.stats().active == 0 && pool.stats().idle == 1)
    assert(match pool.request(HttpMethod.Post, url.value, "", "text/plain", "hello") { Ok(_) => true, Err(_) => false })
    assert(match pool.execute(HttpTargetUrl { value: "http://127.0.0.1:PORT/fail" }, request) { Ok(_) => false, Err(_) => true })
    assert(pool.stats().active == 0 && pool.stats().idle == 0)
    let conn = HttpClientConn.connect_addr("127.0.0.1", "fixture.invalid", PORT)?
    let response = conn.execute(HttpRequestPath { value: "/send?q=1" }, request.with_headers("X-Test: separate\r\n"))?
    return Ok(void)
}

fn main() {
    assert(match run() { Ok(_) => true, Err(_) => false })
}
'''


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(10)
        while line := self.rfile.readline():
            headers = []
            while (header := self.rfile.readline()) not in (b'\r\n', b''):
                headers.append(header)
            size = next((int(field.split(b':')[1]) for field in headers
                         if field.lower().startswith(b'content-length:')), 0)
            self.server.requests.append((line, headers, self.rfile.read(size)))
            if b' /fail ' in line:
                return
            self.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')


class Server(socketserver.ThreadingTCPServer):
    def get_request(self):
        client = super().get_request()
        self.connections += 1
        return client


class OutboundTest(unittest.TestCase):
    def build(self, source, directory, expect_error=False):
        path = Path(directory) / 'main.kova'
        path.write_text(source, encoding='utf-8')
        binary = path.with_suffix('.exe' if os.name == 'nt' else '')
        result = subprocess.run([os.environ['KOVA_BIN'], 'build', str(path), '-o', str(binary)],
                                cwd=ROOT, capture_output=True, text=True, timeout=120,
                                env=dict(os.environ, KOVA_STD_DIR=str(ROOT / 'std'), KEEL_FRONTEND_CACHE='0'))
        if expect_error:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return binary

    def test_argument_mixups(self):
        for original, replacement in [
            ('HttpClient.execute(url, invalid)', 'HttpClient.execute(HttpRequestPath { value: "/" }, invalid)'),
            ('HttpOutboundRequest.create(HttpMethod.Post)', 'HttpOutboundRequest.create(HttpMethod.Post, "hello", "text/plain")'),
        ]:
            with self.subTest(replacement=replacement), tempfile.TemporaryDirectory() as directory:
                self.assertIn(original, CLIENT)
                source = CLIENT.replace('PORT', '8080').replace(original, replacement)
                self.build(source, directory, expect_error=True)

    def test_loopback(self):
        with tempfile.TemporaryDirectory() as directory, Server(('127.0.0.1', 0), Handler) as server:
            server.connections = 0
            server.requests = []
            port = server.server_address[1]
            binary = self.build(CLIENT.replace('PORT', str(port)), directory)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                result = subprocess.run([str(binary)], capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr, server.requests))
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(server.connections, 4)
        self.assertEqual(len(server.requests), 6)
        for index, (line, headers, body) in enumerate(server.requests):
            self.assertEqual(line, b'POST /fail HTTP/1.1\r\n' if index == 4 else b'POST /send?q=1 HTTP/1.1\r\n')
            self.assertEqual(body, b'hello')
            host = 'fixture.invalid' if index == 5 else '127.0.0.1'
            self.assertIn(f'Host: {host}:{port}\r\n'.encode(), headers)
            self.assertIn(b'Content-Type: text/plain\r\n', headers)
        self.assertIn(b'X-Test: separate\r\n', server.requests[-1][1])

    def test_r1_review_contract_regressions(self):
        client = (ROOT / "std/http/client.kova").read_text(encoding="utf-8")
        wire = (ROOT / "std/http/wire.kova").read_text(encoding="utf-8")
        pool = (ROOT / "std/http/client_pool.kova").read_text(encoding="utf-8")
        runtime_send = (ROOT / "runtime/http/send.kova").read_text(encoding="utf-8")
        runtime_wire = (ROOT / "runtime/http/wire.kova").read_text(encoding="utf-8")

        self.assertIn("HTTP_FLAG_SEND_DEADLINE", wire)
        self.assertIn("fn set_absolute_send_deadline", wire)
        self.assertIn("SEND_ABSOLUTE_FLAG", runtime_send)
        self.assertIn("if !absolute", runtime_send)

        self.assertIn("base: Mutex[HttpTimeouts]", client)
        self.assertIn("stored.read_header_ns = timeouts.read_header_ns", client)
        self.assertIn("stored.idle_ns = timeouts.idle_ns", client)
        self.assertIn("fn restore_base_timeouts(self, timeouts: HttpTimeouts)", wire)

        self.assertIn("with_limits(HttpLimits { body_bytes: max_body_bytes() })", client)
        self.assertGreaterEqual(client.count("let _ = budget.check()?"), 2)
        self.assertIn("conn.close_until(budget.deadline)", client)
        self.assertIn("HTTP_FLAG_CLOSE_DEADLINE", wire)
        self.assertIn("WIRE_FLAG_CLOSE_DEADLINE", runtime_wire)

        self.assertIn("fn finish(move self) -> Result[Option[IdleConn], PoolErr]", pool)
        self.assertIn("let idle = reserved.finish()", pool)
        reserve_body = pool.split("fn reserve(", 1)[1].split("fn finish(", 1)[0]
        self.assertNotIn(".drop()", reserve_body)

    def test_r1_otel_review_contracts(self):
        otlp = (ROOT / "x/otel/otlp.kova").read_text(encoding="utf-8")
        manifest = (ROOT / "contracts/x_otel_pilot_manifest.json").read_text(encoding="utf-8")

        # Distinct oversized-request error, kept out of the response-rejection counter.
        self.assertIn("PayloadTooLarge", otlp)
        self.assertIn("if builtin.to[i64](byte_len(payload)) > HttpLimits.defaults().body_bytes", otlp)
        self.assertIn("if resp.body.len() > self.bounds.max_response_bytes", otlp)
        self.assertIn("self.rejected_response_too_large += 1", otlp)

        # Authored Retry-After/backoff that fits the remaining deadline.
        self.assertIn("otlp_retry_after_ns(resp.headers) ?? otlp_backoff_ns(retries)", otlp)
        self.assertGreaterEqual(otlp.count("if !otlp_retry_fits(deadline, wait) { return Err(OtlpExportErr.TimedOut) }"), 3)
        self.assertIn("otlp_sleep_ns(wait)?", otlp)

        # Real shared concurrency gate (cross-exporter admission), not a per-exporter counter.
        self.assertIn("struct OtlpConcurrencyGate", otlp)
        self.assertIn("fn try_begin(self) -> Result[void, OtlpExportErr]", otlp)
        self.assertIn("with_shared_gate", otlp)

        # One authoritative queue limit honoring a mutated max_batch_size.
        self.assertIn("let queue_cap = if self.max_batch_size > 0 && self.max_batch_size < self.bounds.max_queue_spans", otlp)

        # Manifest entrypoint matches the actual consumed std API.
        self.assertIn("std.collections.Vec.iter_get", manifest)
