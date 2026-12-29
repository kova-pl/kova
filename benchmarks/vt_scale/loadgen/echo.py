"""Loopback load generator. One outstanding exchange per persistent stream."""

import asyncio
import sys
from time import perf_counter_ns

FRAME = (32).to_bytes(4, "big")
POST = (
    b"POST /echo HTTP/1.1\r\nHost: localhost\r\nContent-Length: 32\r\n"
    b"Connection: keep-alive\r\n\r\n"
)


async def exchange(pair, token, http):
    reader, writer = pair
    payload = f"{token:032x}".encode("ascii")
    start = perf_counter_ns()
    writer.write((POST if http else FRAME) + payload)
    await writer.drain()
    if http:
        headers = (await reader.readuntil(b"\r\n\r\n")).lower().split(b"\r\n")
        if (
            headers[0].split()[:2] != [b"http/1.1", b"200"]
            or b"content-length: 32" not in headers
        ):
            raise ValueError(f"bad response headers {headers!r}")
    elif await reader.readexactly(4) != FRAME:
        raise ValueError("bad frame length")
    data = await reader.readexactly(32)
    elapsed = perf_counter_ns() - start
    if data != payload:
        raise ValueError(f"echo mismatch at {token}")
    return elapsed, int(data, 16)


async def measure(case, port, count, requests):
    http = case == "I2"
    pairs = []

    async def connect():
        pair = await asyncio.open_connection("127.0.0.1", port)
        pairs.append(pair)

    async def drive(index, pair):
        for r in range(requests):
            samples.append(await exchange(pair, r * count + index + 1, http))

    try:
        # Bound SYN bursts. Prove every stream is usable before starting.
        for i in range(0, count, 64):
            await asyncio.gather(*(connect() for _ in range(min(64, count - i))))
        await asyncio.gather(*(exchange(pair, 0, http) for pair in pairs))
        samples = []
        start = perf_counter_ns()
        await asyncio.gather(*(drive(i, pair) for i, pair in enumerate(pairs)))
        elapsed = perf_counter_ns() - start
        print("result", elapsed, len(samples), sum(token for _, token in samples))
        for latency, _ in samples:
            print(latency)
    finally:
        for _, writer in pairs:
            writer.close()
        await asyncio.gather(
            *(writer.wait_closed() for _, writer in pairs), return_exceptions=True
        )


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(measure(sys.argv[1], *map(int, sys.argv[2:])), 210))
