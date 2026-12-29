# Bounded std/sync protocols

Run from the repository root with Python 3 and the Python bindings from
`z3-solver` installed.

    python3 -B -m unittest tests/verify/fv_sync_bmc/test_fv_sync_bmc.py

Each model specifies guarded commands, invariants, reachability goals and
named transition mutations. Like Track 3A, the checker searches prefixes
incrementally. It uses Z3 directly to unroll the symbolic state updates and
frame conditions. At every depth the frontier must be SAT and the disjunction
of property violations and deadlock UNSAT. Where a terminal predicate is
specified, an unfinished execution at the bound must also be UNSAT. Only
terminal executions may idle in these finite workloads.

Concrete Python BFS uses the same protocol definitions with unbounded
integers. It checks shortest fault distances and supplies reachability depths
for symbolic witness queries. This cross-check tests the encoding and search,
not the specification itself. Eight-bit signed words suffice for these small
domains (all counters and action indices stay below 128). Each mutant must
produce a shortest SAT trace with its designated fault. Call
`verify(model, mutation)` for the replayed list of action names and states.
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
