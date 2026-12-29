# Bounded std/sync protocols

Run from the repository root with Python 3 and the Python bindings from
`z3-solver` installed.

    python3 -B -m unittest tests/verify/fv_sync_bmc/test_fv_sync_bmc.py

Each model specifies guarded commands, invariants, reachability goals and
named transition mutations. Like Track 3A, the checker searches prefixes
incrementally. It uses Z3 directly to unroll the symbolic state updates and
frame conditions. At every depth the frontier must be SAT and the disjunction
of property violations must be UNSAT. The checker includes deadlock at each
prefix and unfinished work at the bound. Only terminal executions may idle.

Concrete Python BFS uses the same protocol definitions with unbounded
integers. It checks shortest fault distances. For each coverage scenario,
Z3 must also find a witness at the first depth reached by BFS. The cross-check
tests the encoding and search. The specification requires separate review.
Eight-bit signed words suffice for these small domains. Each mutant must
produce a shortest SAT trace with its designated fault. Call
`symbolic(protocol, mutation)` for the replayed list of action names and states.
Ordered source fragments guard against implementation drift. They do not
establish equivalence to compiled code.

Bounds count productive protocol steps. We assume scheduling of enabled
work, successful allocation, non-reentrant initializers and normal execution
of deferred cleanup. Infinite starvation, arbitrary repeated failures,
machine integer overflow and weak memory are outside these checks.

## OnceLock and LazyLock

At k=10 two callers race. At most one initialization unwinds, after which
a retry succeeds. Atomic claim and release publication model
`std.sync.once_lock`. The mutex variant models `std.sync.OnceLock` and
`LazyLock.force` with a separate fast-path miss, locked recheck, store,
release publication and guard drop. The payload is a presence bit. Both
callers must finish with one write and a published payload. The mutations
publish early, retain ownership on unwind or allow a second initialization.

## ByteBoundedChannel

At k=16 each of two producers owns a distinct allocated node (one or two
bytes). A two-byte limit forces backpressure. A three-byte limit permits
both FIFO orders. Only one producer can be waiting for quota. The resource
gate serializes reservation, unlink, send, pop and close. Publication lets
an eligible waiter retry. The consumer may cancel once and resumes draining
until Closed. Destruction follows the join. The checker tracks the individual
frees separately from byte charges and requires every sent node to be taken.
Each claim must match the next node in the history of successful sends.
At the three-byte limit a control prepends the second node instead of appending it.
Pop and quota publication are grouped. The private claim stays live until
payload extraction, so close and quota reuse can race with the final free.
Controls omit reader or producer notification, double-free a popped node,
discard a claim on cancellation, check closure before pop or omit outstanding
reservations from the capacity check.

## SingleFlight

At k=10 the key has a leader and two registered followers. Each semaphore
acquire and each gate-protected copy/decrement are separate actions. Success
returns a shared value. Panic and cancellation are modeled as unwind through
the deferred failed finish. Assuming subsequent work succeeds, both followers
must finish, either by sharing a retry or leading successive calls. Epoch
numbers tag values. A new call may start before the old slot can be retired.
Each caller records its expected epoch at claim or join. After the last
copy, a subsequent call may recycle the value index before a follower
returns. Controls release too few permits, retire a referenced entry,
return an earlier epoch or delay the copy until after unlock.

## Watch

At k=12 one sender publishes two tagged values and two readers poll
`recv_if_changed`. Unchanged polls are omitted. The model splits each
operation at the two cell accesses and retains the gate across both.
Both readers must reach the latest version, with matching value and version
even if a reader skips an intermediate update. Controls allow a send between
the two reads, omit the version increment or incorrectly report no change.
The last control misses the completion bound while work remains enabled.

## Broadcast

At k=12 four sends can overwrite both slots in a width-two ring. Under the
gate, send writes the sequence tag and advances head. One representative
subscriber may lag independently, drain after close or drop at any time.
Its cursor must equal delivered items plus the sum of Lagged reports. The
checker compares the actual slot tag with the requested sequence. One receive
may park and holds a temporary reference through the gate-protected recheck.
On wake, taking a value, reporting lag or returning Closed releases that
reference in the same step. Drop during a wait defers retirement to the
return path. The publisher remains alive. Controls bypass lag handling,
miscount skipped items, retire a live completion, omit the close wake or
return before the recheck.
