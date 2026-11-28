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
  occupied paths, unnamed addresses, and permission denial.

Path limits are 103 bytes on macOS and 107 bytes on Linux because the trailing
NUL must fit in the native address structure. Linux abstract names allow up to
107 bytes and are reported as `Unsupported` on other hosts.

`UnixListener.bind` leaves an existing pathname alone. `bind_cleanup` unlinks
the bound pathname on close. `bind_reclaim` additionally removes a stale
socket after `AddrInUse` before retrying, and then enables close-time cleanup.

Run the gate from the repository root:

```sh
tests/dwu/041/run_tests.sh
```

The runner uses `KEELC` when set, then `build/keelc`, then the local development
checkout, then `PATH`. It formats and type-checks the new sources, builds each
test in a fresh temporary directory, and removes temporary artifacts on exit.

Expected final line:

```text
DWU 041 Unix sockets PASS
```
