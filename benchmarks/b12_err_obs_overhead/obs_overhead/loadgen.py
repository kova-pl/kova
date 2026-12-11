#!/usr/bin/env python3
"""HTTP/1.1 keep-alive load generator used when Go is unavailable."""
import argparse
import asyncio
import json
import time


def fixture(i):
    ident, qty, unit = 100000 + i, 10 + i % 9, 10000 + i % 500
    return (f'{{"id":{ident},"sku":"sku-{i}","qty":{qty},"unit":{unit}}}',
            f'{{"id":{ident},"sku":"sku-{i}","total":{qty * unit}}}')


async def exchange(reader, writer, body, expected, status):
    payload = body.encode()
    writer.write(b'POST /orders HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n'
                 + f'Content-Length: {len(payload)}\r\n\r\n'.encode() + payload)
    await writer.drain()
    header = await reader.readuntil(b'\r\n\r\n')
    lines = header.split(b'\r\n')
    fields = {}
    for line in lines[1:-2]:
        key, value = line.split(b':', 1)
        fields[key.lower()] = value.strip().lower()
    length = int(fields.get(b'content-length', b'-1'))
    if (not lines[0].startswith(f'HTTP/1.1 {status} '.encode()) or
            fields.get(b'connection', b'keep-alive') == b'close' or
            (status == 201 and fields.get(b'content-type') != b'application/json') or
            length < 0 or length > 1024 or
            await reader.readexactly(length) != expected.encode()):
        raise ValueError('unexpected HTTP response')


async def run(port, workers, requests, warmup):
    clients = []
    async def connect():
        client = await asyncio.open_connection('127.0.0.1', port)
        clients.append(client[1])
        return client
    try:
        reader, writer = await connect()
        await exchange(reader, writer, '{"id":000000,"sku":"sku-a","qty":10,"unit":10000}', 'invalid order', 400)
        writer.close()
        await writer.wait_closed()
        pairs = await asyncio.gather(*(connect() for _ in range(workers)))
        async def prepare(index, reader, writer):
            for i in range(warmup):
                await exchange(reader, writer, *fixture((i * workers + index) % requests), 201)
        await asyncio.gather(*(prepare(i, *pair) for i, pair in enumerate(pairs)))
        latencies = []
        async def measure(index, reader, writer):
            for i in range(index, requests, workers):
                before = time.monotonic_ns()
                await exchange(reader, writer, *fixture(i), 201)
                latencies.append(time.monotonic_ns() - before)
        start = time.monotonic_ns()
        await asyncio.gather(*(measure(i, *pair) for i, pair in enumerate(pairs)))
        elapsed = time.monotonic_ns() - start
        latencies.sort()
        rank = lambda p: latencies[(len(latencies) * p + 999) // 1000 - 1]
        return {'requests': requests, 'workers': workers, 'elapsed_ns': elapsed,
                'p50_ns': rank(500), 'p99_ns': rank(990), 'p999_ns': rank(999),
                'max_ns': latencies[-1], 'errors': 0, 'new_connections': 0,
                'qps': requests * 1e9 / elapsed}
    finally:
        for writer in clients:
            writer.close()
        await asyncio.gather(*(writer.wait_closed() for writer in clients), return_exceptions=True)


def main():
    parser = argparse.ArgumentParser()
    for name in ('port', 'workers', 'requests', 'warmup'):
        parser.add_argument('-' + name, type=int, required=True)
    args = parser.parse_args()
    if not (1 <= args.port <= 65535 and 1 <= args.workers <= 256 and
            args.workers <= args.requests <= 900000 and args.warmup >= 1):
        parser.error('invalid load generator parameters')
    print(json.dumps(asyncio.run(asyncio.wait_for(
        run(args.port, args.workers, args.requests, args.warmup), timeout=110))))


if __name__ == '__main__':
    main()
