DWU 054 adds a Windows runtime loopback mTLS listener. Include
`src/runtime/obs_windows/transport.h`, initialize the ordinary runtime stub, and
call `keel_obs_windows_listen` with server PEM certificate/key, an explicit client
CA, the expected client CN, a loopback port (zero for an ephemeral port), and a
connection timeout. Use `keel_obs_serve_once` on the serialized control thread;
stop after it returns with `keel_obs_windows_stop`, or destroy the stub. Stop is
idempotent and permits restarting the listener. Windows now supplies a default
QPC monotonic clock compatible with the runtime and shared client.

TLS requires OpenSSL 3 DLLs in the executable directory or the trusted locations
used by the existing shared mTLS client. No OpenSSL development headers, new
runtime link libraries, system trust roots, environment credentials, or plaintext
fallback are used. TLS 1.3, client certificate validation and exact CN matching
precede every wire request. Normal instance token/build ID checks remain in the
existing request handler. One connection has one bounded request/reply and a
bounded two-phase TLS shutdown. Serialize stop/destroy after serving and after
worker calls have stopped, as required by the stub's lifecycle contract.
Serving returns zero only after both TLS shutdown phases complete. An early TCP
close or missing shutdown acknowledgement returns -1 even if the reply was sent.

Run the focused standalone gate on Windows (MSVC developer shell, OpenSSL 3 and
Python available) or macOS:

```sh
cmake -S tests/dwu/054 -B <isolated-build-dir> -G Ninja
cmake --build <isolated-build-dir>
ctest --test-dir <isolated-build-dir> --output-on-failure
```

The loopback gate uses the existing C++ `MtlsClientTransport` and `Client` against
the new runtime server, plus Python TLS for certificate and framing checks. It
covers untrusted/missing/expired credentials, wrong/duplicate CNs, wrong EKU,
server CA/hostname/expiry verification, TLS 1.2 rejection, lease admission/replay,
token/build ID denial, malformed/fragmented frames, stalled peers, close_notify,
restart and destruction with an active handshake. Fixtures are generated in a
temporary directory with explicit expiration dates; no private keys are checked in.
Shutdown regressions check the server result for an acknowledged close, a peer
that closes without acknowledging, and a peer that keeps TCP open until the
deadline. They also check that the shared C++ client's early close returns -1
on the server while the client still receives valid replies.
On Windows it also relocates the executable and OpenSSL DLL pair to a Unicode
directory, verifies that both modules loaded from that directory, and repeats
an authenticated exchange, credential rejection and shutdown there.

On POSIX, `dwu054_socketpair` additionally exercises the same context and accepted
socket implementation with real TLS over socket pairs. This verifies authentication,
wire authorization, fragmentation, timeout and close_notify even in sandboxes
that deny TCP binds. It does not replace execution of the Windows loopback gate.
Its BIO regression checks that expired reads and writes fail even with queued
input and a writable socket, while leaving that input and output untouched.
The top-level acceptance presets remain owned by the host; no shared build files
or existing tests are changed by this unit.
