# DWU w3-041: Kovar Unix-domain sockets

This gate covers the Unix-domain socket capability under `std/net/unix/`:

- `UnixAddr` pathname, abstract-name, and unnamed representations with
  platform-specific `sockaddr_un.sun_path` byte limits;
- `UnixListener.bind`, `accept`, linear `close`, stale-path reclamation, and
  opt-in close-time pathname cleanup;
- `UnixStream.connect`, bounded `read`, `read_bytes`, `write`, `write_all`,
  half-close/full-close `shutdown`, and linear `close`;
- capability reporting for non-Unix targets and Linux-only abstract sockets;
- clean mapping for missing paths, stale endpoints, connection refusal,
  occupied paths, unnamed addresses, and permission denial;
- descriptor-relative staging with restrictive umasks, maximum-length paths,
  parent renames before and after native bind, and inode exhaustion with an
  occupied pathname.
- Linux staged binds with fork forbidden and `waitpid` denied, including
  procfs validation, descriptor lifetime, and fallback when the fd directory
  is missing or pathname lookup is denied, under default, ignored, and
  `SA_NOCLDWAIT` SIGCHLD dispositions.
- macOS rollback after a denied `waitpid` and helper exit while an unrelated
  child is alive, under the same SIGCHLD dispositions.

Path limits are 103 bytes on macOS and 107 bytes on Linux because the trailing
NUL must fit in the native address structure. Linux abstract names allow up to
107 bytes and are reported as `Unsupported` on other hosts.

`UnixListener.bind` leaves an existing pathname alone. `bind_cleanup` unlinks
the bound pathname on close, but only while the directory entry still has the
device/inode identity recorded at bind time. `bind_reclaim` removes an
`AddrInUse` pathname only when `lstat` reports a socket and a nonblocking
connect confirms the endpoint is stale; ordinary files and live listeners
remain untouched. Cleanup is best-effort against concurrent replacement, so
use a directory under exclusive control when race-free removal is required.

All socket and permission fixtures live under a per-run directory reported to
the test processes as `DWU041_TMPDIR`. The runner removes only directories it
created itself.

Run the gate from the repository root:

```sh
tests/dwu/041/run_tests.sh
```

The runner uses `KEELC` when set, then `build/keelc`, then the local development
checkout, then `PATH`. It checks formatting and types, builds each test in a
fresh temporary directory, and removes temporary artifacts on exit. On macOS
and Linux it uses `CC` (default `cc`) to build a fault-injection library for
the staging regressions.

Expected final line:

```text
DWU 041 Unix sockets PASS
```
