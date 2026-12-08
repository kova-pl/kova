# DWU 054 observability integration gate

The gate runs the pure-Kova `keel-obsd` and the public `keelc obs` or `kova obs`
command as separate processes. A deterministic local instance supplies the
manifest, lease replies and scheduler evidence through the daemon's normal
instance routing. Tests exercise TLS 1.3 authentication, credential rejection,
request framing, bounded I/O, catalog and instance overview, drill-down, lease
admission and replay, audit and cursor continuation.

Configure the standalone test project with Python 3, an OpenSSL
executable for generating test certificates, and absolute paths to the two
Kova executables. The test processes also need the OpenSSL libraries supported
by their native TLS runtime.

```sh
cmake -S tests/dwu/054 -B <isolated-test-dir> \
  -DKEELC_EXECUTABLE=<absolute-path-to-keelc-or-kova> \
  -DKEEL_OBSD_EXECUTABLE=<absolute-path-to-keel-obsd> \
  -DOPENSSL_EXECUTABLE=<absolute-path-to-openssl>
ctest --test-dir <isolated-test-dir> --output-on-failure
```

The cursor suite can also run directly.

```sh
python3 -B tests/migrated_l3/test_obs_client_cursor.py \
  --keelc <absolute-path-to-keelc-or-kova> \
  --obsd <absolute-path-to-keel-obsd> --openssl <absolute-path-to-openssl>
```

The C++ probe formerly covered scheduler allocation injection and internal
runtime listener counters. This gate exercises the public CLI and daemon wire
behavior. The C99 socketpair fixture remains available for the Windows runtime
listener's BIO deadlines and two-phase shutdown checks.

## Checkpoints and lease failures

Use the same target, credentials, lease ID, request tag and `--audit` path when
passing a returned `--cursor` to `causal-slice`. Checkpoints beside the audit file
carry authenticated public rows, the original lease deadline and the remaining
page budget. A successful continuation consumes its cursor. A denied request
with a smaller budget leaves the cursor available for retry.

If a lease opens and the local checkpoint write fails, the CLI attempts to
close the remote lease. A failed rollback reports the lease ID on stderr.
Explicit close asks the daemon first and removes the local lease checkpoint
after an OK reply. A failed remote close leaves the checkpoint available for a
retry. If local cleanup fails after the daemon closes the lease, the CLI
returns an error that identifies the closed lease.

## Phase 2B integration

Import `host_obs_cli` from `compiler/keelc_s1.keel` and call
`pub fn host_obs_cli(argv: Vec[String]) -> Option[i64]` at command dispatch.
Pass the full vector with the executable at index 0 and the command at index 1.
Return the exit status when the handler returns `Some`. Continue normal
dispatch when it returns `None`.

The `keel-obsd` build target must generate the native executable from
`compiler/obsd_main.keel` using the bootstrapped Kova compiler and its standard
library and runtime. Include the Stage-1 source dependencies and
`keel_rt_obs_stub` in the target dependencies. Link the C99 archive via
`--link-lib=$<TARGET_FILE:keel_rt_obs_stub>` for instance routing and stop
signals.

```sh
"$KEELC_EXECUTABLE" build compiler/obsd_main.keel \
  --link-lib="$KEEL_OBS_STUB_ARCHIVE" -o "$KEEL_OBSD_EXECUTABLE"
```

Register the migrated cursor test as a direct Python invocation with
`--keelc`, `--obsd` and optionally `--openssl`. The old generated
`keel_l3_obs_cursor_probe` target and its runner branches can be removed.

For `tests/obsd_windows/register.cmake`, pass `KEEL_OBSD_EXECUTABLE` as the
generated executable path when `keel-obsd` is a custom target. The registration
can use the integrated build's `_keel_public_exe` for the compiler. Native
Windows acceptance requires a Windows build of the pure-Kova daemon with
instance routing. The current `compiler/obsd_main.keel` entry point uses POSIX
directory, socket and signal primitives, so the gate requires a Windows port
of the daemon.
