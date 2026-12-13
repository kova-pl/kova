#!/usr/bin/env python3
"""Asyncio fallback for B8 when Go is unavailable; results identify the client."""
import argparse
import asyncio
import json
import math
import socket
import struct
import time


async def run(port, connections, per_active):
    active = (connections + 4) // 5
    idle = connections - active
    clients = []
    semaphore = asyncio.Semaphore(32)

    async def exchange(reader, writer, target, body):
        writer.write(f"GET {target} HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\n\r\n".encode())
        await writer.drain()
        headers = await reader.readuntil(b"\r\n\r\n")
        if len(headers) > 4096:
            raise ValueError("response headers too large")
        lines = headers.split(b"\r\n")
        if lines[0] != b"HTTP/1.1 200 OK":
            raise ValueError("unexpected status")
        fields = {}
        for line in lines[1:-2]:
            name, value = line.split(b":", 1)
            name = name.lower()
            if name == b"content-length" and name in fields:
                raise ValueError("repeated content length")
            fields[name] = value.strip()
        if (fields.get(b"content-type") != b"application/json" or
                fields.get(b"transfer-encoding") is not None or
                fields.get(b"connection", b"keep-alive").lower() != b"keep-alive" or
                int(fields.get(b"content-length", b"-1")) != len(body) or
                await reader.readexactly(len(body)) != body):
            raise ValueError("unexpected response framing or body")

    async def setup():
        async with semaphore:
            reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 10)
            clients.append((reader, writer))
            # Release ephemeral ports immediately between benchmark rounds.
            writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            await asyncio.wait_for(exchange(reader, writer, "/heartbeat", b'{"ok":true}'), 30)
            return reader, writer

    try:
        ordered = await asyncio.gather(*(setup() for _ in range(connections)))
        start = time.monotonic_ns()
        stop = asyncio.Event()
        latencies = []

        async def requests(index, reader, writer):
            checksum = 0
            for i in range(per_active):
                seed = 12345 + (index + i) % 8
                value = (seed * 6789 + 17) % 1000003
                before = time.monotonic_ns()
                await asyncio.wait_for(exchange(reader, writer, f"/io?{seed}",
                                                f'{{"checksum":{value}}}'.encode()), 30)
                latencies.append(time.monotonic_ns() - before)
                checksum += value
            return checksum

        async def heartbeat(index, reader, writer):
            next_tick = start / 1e9 + 0.1 * (index + 1) / idle
            count = missed = 0
            while True:
                try:
                    await asyncio.wait_for(stop.wait(), max(0, next_tick - time.monotonic()))
                    break
                except asyncio.TimeoutError:
                    pass
                late = max(0, int((time.monotonic() - next_tick) / 0.1))
                missed += late
                next_tick += late * 0.1
                await asyncio.wait_for(exchange(reader, writer, "/heartbeat", b'{"ok":true}'), 30)
                count += 1
                next_tick += 0.1
                if time.monotonic() >= next_tick:
                    late = int((time.monotonic() - next_tick) / 0.1) + 1
                    missed += late
                    next_tick += late * 0.1
            if not count:
                raise ValueError("no heartbeat completed during measurement")
            return count, missed

        heartbeats = [asyncio.create_task(heartbeat(i, *client)) for i, client in enumerate(ordered[active:])]
        try:
            checksums = await asyncio.gather(*(requests(i, *client) for i, client in enumerate(ordered[:active])))
        finally:
            stop.set()
        heartbeat_results = await asyncio.gather(*heartbeats)
        elapsed = time.monotonic_ns() - start
        latencies.sort()
        percentile = lambda p: latencies[math.ceil(len(latencies) * p / 1000) - 1] / 1000
        count = sum(row[0] for row in heartbeat_results)
        return {"connections": connections, "active_connections": active, "idle_connections": idle,
                "requests": len(latencies), "heartbeats": count,
                "missed_heartbeat_ticks": sum(row[1] for row in heartbeat_results), "errors": 0,
                "response_checksum": sum(checksums), "elapsed_ns": elapsed,
                "qps": (len(latencies) + count) * 1e9 / elapsed,
                "active_qps": len(latencies) * 1e9 / elapsed,
                "p50_us": percentile(500), "p99_us": percentile(990),
                "p999_us": percentile(999), "max_us": percentile(1000)}
    finally:
        for _, writer in clients:
            writer.close()
        await asyncio.gather(*(writer.wait_closed() for _, writer in clients), return_exceptions=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("-port", type=int, required=True)
    parser.add_argument("-connections", type=int, required=True)
    parser.add_argument("-requests-per-active", type=int, required=True)
    args = parser.parse_args()
    if not (1 <= args.port <= 65535 and 2 <= args.connections <= 10000 and
            32 <= args.requests_per_active <= 1000):
        parser.error("invalid load generator parameters")
    print(json.dumps(asyncio.run(run(args.port, args.connections, args.requests_per_active))))


if __name__ == "__main__":
    main()
