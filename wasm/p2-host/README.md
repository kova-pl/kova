# WASI Preview 2 component host

The host links the repository's pinned WASI 0.2.0 command and proxy interfaces
using Wasmtime's Component Model API. It resolves signatures and resource
identities from the same WIT and lowering plans as `wasm/wit-bindgen`. It
accepts subsets of the pinned imports and checks their parameter types, result
types, and resource identities before instantiation.

Install the dependency and put `wasm/p2-host` on `PYTHONPATH` when embedding
from a checkout. Each component gets its own host and store.

```python
from pathlib import Path

from p2_host import Host
from p2_host.cli import CliConfig
from p2_host.engine import instantiate
from p2_host.filesystem import Preopen, Root
from p2_host.io import Output
from contracts.authority.authority import grant_from_file

output = bytearray()
host = Host(
    grant=grant_from_file("grant.json"),
    cli=CliConfig(arguments=("guest",), stdout=Output(output.extend), allow_exit=True),
    preopens=[Preopen("/workspace", Root({"config.txt": b"hello"}))],
)
with instantiate(host, Path("guest.wasm").read_bytes()) as guest:
    status = guest.run()
```

- **CLI and clocks.** The embedder supplies arguments, environment, initial
  working directory, and stdio. Environment and working directory visibility
  also require scoped authority. Denied stdio produces a stream error with an
  owned `wasi:io/error`. Exit permission is component-local and maps to an exit
  status or a structured trap. Wall and monotonic clocks produce nanosecond
  timestamps and monotonic pollable timers.
- **Filesystem.** A preopen names a bounded virtual tree of files and
  directories. Each open rechecks the concrete guest path against the
  `wasi` authority grant and the base descriptor's rights. The implementation
  follows the rooted and positional I/O rules from `std.fs.capability` and the
  POSIX component conventions from `std.path.components`. Virtual roots take
  bytes supplied by the embedder and have no ambient filesystem access, links,
  or nested mount traversal. Writes update the virtual tree for its lifetime.
  `Host(fs_handle_limit=128)` sets the component-wide limit for live preopens,
  descriptors, directory snapshots, and file streams. Dropping a handle frees
  a slot. Fallible operations return `insufficient-space` at the limit, and
  `get-directories` traps if its full result cannot fit.
- **HTTP.** An embedder passes inbound messages to
  `guest.handle(listener, port, Request(...))` after receiving them on its
  listener. The host checks `net.listen` and invokes the component's
  `incoming-handler` export with an incoming request and a response outparam.
  For egress, configure `Host(transport=...)`. The transport receives a
  `Destination`, a finalized `Request`, and `RequestOptions` after a scoped
  `net.connect` check. The request and response bodies use bounded buffers and
  the guest accesses them through WASI streams. The host enforces the
  first-byte deadline and cancels overdue broker work while the guest is idle.
- **Transport contract.** The transport callable starts work without blocking
  and returns a `Transfer` with a `concurrent.futures.Future` of `Response`
  and an idempotent cancellation callback that releases its work. A broker
  that performs DNS or dials an address uses
  `Destination.permits_resolution()` and `Destination.permits_address(ip)`
  before those operations. It uses the authorized destination directly.
  The host processes no redirects. The embedder owns listener and wire
  transport setup.
- **I/O and cancellation.** Guest imports, exports, and teardown run serially
  on the component's owning thread. Another thread can call `host.cancel()`
  to wake I/O waits, cancel outstanding HTTP work, and interrupt guest
  computation. Asynchronous stdio adapters signal readiness changes through
  `host.wakeup.notify()`. Resource drops release owned handles. Children
  must be dropped before a parent is dropped or transferred. Leaving the
  component context releases all resources still live in the store.

Pass an optional `manifest` and `auditor` to `Host` for static declaration
checks and structured authorization events from the shared authority evaluator.

## Verification

```sh
python3 -m venv /tmp/keel-p2-venv
/tmp/keel-p2-venv/bin/python -m pip install -r wasm/p2-host/requirements.txt
PYTHON=/tmp/keel-p2-venv/bin/python KEELC=/path/to/keelc tests/dwu/166/run_tests.sh
```

The runner checks Keel files individually, runs the filesystem contract fixture
with and without memory sanitization, and executes command and proxy components
through the host. It also checks every pinned import and resource type ID
against the generated handle metadata.
