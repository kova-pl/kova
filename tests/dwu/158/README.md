# DWU 158 acceptance tests

These tests cover the self-contained WASI Preview 2 WIT world and binding
fixture implementation under `wasm/wit-bindgen/`.

Run from any directory:

```sh
bash tests/dwu/158/run_tests.sh
```

The suite verifies:

- exact SHA-256 pins for every WIT source and world;
- required `wasi:io`, `wasi:clocks`, `wasi:cli`, `wasi:filesystem`, and
  `wasi:http` interfaces and the CLI/proxy world exports;
- source-located rejection of unknown types, duplicate functions, unresolved
  world interfaces, invalid `own`/`borrow` targets, cyclic includes, and bad
  result arity;
- byte-identical generation to `wasm/wit-bindgen/golden/` for every world;
- process/hash-seed determinism, reversed source-file order, canonical resource
  and function ordering, and per-world checksums;
- import/export Keel and C symbol agreement, strict C11 syntax, status/result
  lowering, resource alias handles, and drop-only-owned handles;
- double-drop, leaked-owned-handle, and borrow-outlives-owner rejection through
  both the Python API and the CLI.

All generated and temporary files stay in process memory or a temporary
directory. A passing run does not modify the worktree.
