# DWU w3-042: Kovar TCP split halves

This gate covers split TCP stream ownership under `std/net/tcp_halves/`:

- `TcpHalves.split(TcpStream)` consumes the stream and returns coordinated
  `TcpReadHalf` and `TcpWriteHalf` handles over one descriptor;
- a shared mutation gate and scoped ownership record release the descriptor
  exactly once, after both the read and write roles close;
- `shutdown_write` performs a TCP write half-close, so the peer observes FIN
  while this side continues receiving until the peer closes;
- `recv_bytes` returns `None` for clean peer EOF, and maps local close,
  cancellation, bounded-limit violations, and I/O failures distinctly;
- closing either half first leaves the other direction usable, including
  copied handles that repeat an idempotent close.

The halves follow `std.net.TcpStream`'s copy-based model: each role is a
coordination handle rather than a compiler-enforced linear token. The shared
control cell is owned by the calling memory scope, which keeps repeated close
and post-close inspection safe without risking a use-after-free.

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
