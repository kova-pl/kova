## APPLIES_WHEN

Changing transport, HTTP/TLS, or SQL state and verifying the driver contract.

## INVARIANTS & FORBIDDEN_ANTIPATTERNS

- Trace HTTP behavior through `std/http/wire.keel` and `runtime/abi/include/keel/runtime/rt_http_tls.h`. Check partial frames, clean EOF, timeout, and teardown. Framing or I/O errors retire the HTTP connection. Preserve TLS stream ownership when opening a wire, including the allocation failure path.
- Exercise real loopback and SQL fixtures when behavior crosses the stdlib/runtime boundary. Cover retry and cleanup only where the handle contract permits them.
- Follow `tests/test_rt_http_tls.cpp` and `tests/test_rt_net_tls.cpp` for port 0. Read the assigned port from the live listener and keep it bound. For an external harness using fixed ports, give each worker a disjoint range and pass its assigned `CODEX_SWARM_PORT_BASE` to the harness if supported. These CTest suites bind their own ports.
- Use a worker-local build and `TMPDIR` for writable fixtures and caches. The stdlib parity script sets its own temporary working directory under the build directory.

## CANONICAL_COMMANDS

From the repo root, set `b` to the worker's configured build directory.

```sh
cmake --build "$b" --target keelc_rt_net_tls_tests keelc_rt_http_tls_tests keelc_rt_sql_tests
(
  tmp=$(mktemp -d /tmp/keel-protocol.XXXXXX) || exit
  trap 'cmake -E rm -r "$tmp"' EXIT
  TMPDIR="$tmp" ctest --test-dir "$b" --output-on-failure --no-tests=error \
    -R '^keelc_rt_(net_tls|http_tls|sql)_tests$'
)
cmake --build "$b" --target keelc
bash scripts/verify_stage1_parity.sh "$b" --gate=stdlib-batteries
```

The parity gate runs `tests/fixtures/std_net_demo.keel`, `tests/fixtures/std_http_sse_test_demo.keel`, and `tests/fixtures/std_sql_real_demo.keel` among its cases.

## EXIT_CHECKLIST

- Verified the affected state transitions and single-owner cleanup across error, timeout and close paths.
- Recorded fixture results and confirmed workers used independent writable paths and listeners.
