# DWU w3-042: Kovar TCP split halves

This gate covers split TCP stream ownership under `std/net/tcp_halves/`:

- `TcpHalves.split(TcpStream)` consumes the stream and returns coordinated
  linear `TcpReadHalf` and `TcpWriteHalf` handles over one descriptor;
- a heap-owned coordination record tracks both roles and in-flight operations;
  final close wakes parked I/O, and the last operation releases the descriptor
  and the record exactly once;
- adoption configures an already-open socket as nonblocking before either half
  can use it, so pending reads remain cancellation- and deadline-aware;
- `shutdown_write` performs a TCP write half-close, so the peer observes FIN
  while this side continues receiving until the peer closes;
- `recv_bytes` returns `None` for clean peer EOF, and maps local close,
  cancellation, bounded-limit violations, and I/O failures distinctly;
- closing either half first leaves the other direction usable, while connection
  churn cannot redirect a parked read to a recycled descriptor.

The halves are `@unique`: ownership transfers explicitly with `move`, and
closing a role consumes it. This is what makes reclaiming the shared record
safe instead of leaving a tombstone alive for possible stale copies.

Run the gate from the repository root:

```sh
tests/dwu/042/run_tests.sh
```

The runner resolves `KEELC`, then `build/keelc`, then the local development
checkout, then `PATH`. It formats and checks the new sources, builds and runs
the acceptance corpus in a temporary directory, and removes that directory on
exit.

Expected final line:

```text
DWU 042 TCP halves PASS
dirty_files=0
```
