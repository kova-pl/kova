# DWU 035: Bounded compression streams

Acceptance coverage for `std/compress/bounded_stream/**`.

The suite covers:

- Deflate and gzip chunked read/write round trips at 1-byte, prime-size, and
  larger chunk boundaries.
- Stored multi-block Deflate input and multi-block gzip input.
- Compressed-input, expanded-output, chunk, member, header, and expansion-ratio
  limits, including sticky failures.
- Deflate back-reference window enforcement with a narrow configured window.
- Strict truncation and trailing-byte rejection.
- gzip single-member versus concatenated-member policy and member ceilings.
- Corrupted gzip CRC32 and ISIZE trailers.
- Cancellation, idempotent close, and runtime live-byte/live-handle release.

Run the suite:

```sh
./tests/dwu/035/run_tests.sh
```

The runner resolves the compiler in this order:

1. `KEELC` from the environment
2. `$ROOT/build/keelc`
3. `/Users/jihuayu/code/keel/build/keelc`
4. `keelc` on `PATH`

It forwards extra flags such as `--sanitize=mem`, compiles every
`*_test.keel` file in this directory, and uses a temporary directory that is
removed on exit.
