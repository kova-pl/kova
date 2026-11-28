# DWU-070 Mount Routing Gate

This suite exercises `std.fs.mount.MountFs` through a deterministic in-memory
`Fs` backend. It performs no host filesystem I/O. The checked-in sources remain
`.keel` while the current bridge compiler is used.

## Run

```sh
bash tests/dwu/070/run_tests.sh
```

The runner resolves the compiler in this order:

1. `KEELC` when set
2. `$ROOT/build/keelc`
3. `/Users/jihuayu/code/keel/build/keelc`
4. `keelc` on `PATH`

It checks formatting, type-checks the router and suite, runs the suite in a
private temporary directory, compares stdout, repeats the run with
`--sanitize=mem` when the compiler supports it, removes the temporary
directory, and reports `dirty_files=0` after a successful run.

Expected output:

```text
dwu-070 mount routing PASS
dirty_files=0
```

## Vector Coverage

- Root fallback and longest-prefix selection across multiple and nested mounts
- Clean segment-boundary matching, including `a` versus `ab`
- Prefix stripping at mount roots and through nested child paths
- Unmounted-path `NotFound` behavior without a root fallback
- Strict normalization for `..`, absolute paths, NUL bytes, empty paths,
  trailing separators, repeated separators, and non-POSIX path styles
- Read-only mount rejection for opens, mutations, and positional writes, while
  reads and sync remain available
- Same-mount rename delegation and deterministic cross-mount `CrossMount`
  errors with no partial mutation on either side
- Wrapper-issued file and directory handles in the negative token domain,
  mount binding, issuer isolation across router instances, live-handle
  compaction across repeated opens and closes, idempotent close, and
  closed-handle errors
- Child `Unsupported` capability gaps and per-handle `PermissionDenied`
  failures preserved through mount delegation
- Direct-child mount exposure in `read_dir`, including replacement of an
  underlying same-name file and nested mount overlays
- Descendant-mount protection for directory removal and rename preflight,
  including unchanged routing after a rejected mutation
- Bounded merged snapshots, over-limit `LimitExceeded`, negative bounds,
  closed directory handles, and continued reads after a failed bounded call
- Compile-time rejection of copying the move-only `ReadDir` snapshot
