# VXR-12 · History consistency and recovery under chaos

P-KOV-179 · KOV-1676 · Design review

**Decision.** Report replay fidelity, history safety and bounded recovery
separately for each deterministic simulation test (DST). A service can
reproduce a lost write exactly. It can also preserve every acknowledged
write by never serving another request. Neither run earns a recovery pass.

## What the fixtures establish

- The scheduler test compares totals and ordered event triples on two runs
  per seed for seeds 1–200. Its final coverage check sums across seeds
  (`tests/rt_c99/test_rt_carrier_sched.c:580-612`). A particular run still
  needs evidence that its requested fault reached the workload.
- The storage test distinguishes synced pages from dirty data and a file
  whose directory entry was never synced. After reboot it reads the durable
  page and checks delivery of a fresh packet with payload 40
  (`tests/rt_c99/test_rt_core_mem.c:1025-1035`). That witnesses storage and
  transport behavior within the simplified page model
  (`runtime/abi/include/kova/runtime/rt_sim.h:22-44`).
- The WAL example covers one scripted order (`examples/raftkv_ref/main.kova:1-2`).
  The conformance fixture checks `committed_index <= persisted_index`
  immediately after a stale completion and **before** assigning both indices
  to 2. Otherwise a fresh write could erase the evidence
  (`tests/stage1_conformance/v05_pos_db_chaos_dst_gates.kova:47-52`,
  `tests/stage1_conformance/v05_pos_db_chaos_dst_gates.kova:70-96`).
  Those assignments alone establish no client-visible recovery.

## Proposed history oracle

Freeze the sequential specification, initial state, durability promise and
fault assumptions before generating traffic. Record an ordered event stream
with logical step and tie-break sequence, client, request and attempt IDs,
transaction, node and incarnation, call arguments, response or error, read
versions, writes, commit/abort and persistence events. Include the affected
subject and observed effect of every fault and heal. Keep one history across
restarts, including operations spanning a fault.

| Property | Acceptance condition on that history | Minimal negative control |
| --- | --- | --- |
| Linearizability | Find a legal sequential order of operations reproducing results. If A returns before B is invoked, A precedes B. Overlapping calls may take either legal order. | With x initially 0, an acknowledged durable put(x,1) precedes a read returning 0 after reboot, with no intervening write. |
| Serializability | Find one serial order of whole committed transactions reproducing reads, including own writes, and final effects. Aborts publish nothing. Include range reads when claimed. | Starting at x=y=0, T1 reads x=0 and writes y=1 while T2 reads y=0 and writes x=1. Both commit. Neither serial order explains both reads. |
| Strict serializability | Also respect real-time precedence between non-overlapping transactions. | A read-only transaction begun after a committed write sees the prior value. Plain serializability could order the reader first. |

Search legal orders in stable ID order, pruning on mismatched responses.
Treat a lost reply as indeterminate. Explore legal completions or omissions
of pending calls consistent with durable evidence. Respect the API's retry
and deduplication contract. Never discard an acknowledged success or count a
timeout as a definite abort. Save a witness order on success. Exhausting all
legal orders refutes the property. Hitting a search cap yields inconclusive.

## Deterministic fault drivers

1. Pin the build, specification, seed, inputs, topology, step budget and
   fault plan. Initialize `keel_sim_chaos_t`, set the disabled-by-default
   parts-per-million knobs, attach to one idle owner-thread scheduler and
   capture events without scheduler reentry. Exclude wall-clock inputs and
   foreign producers (`runtime/abi/include/kova/runtime/rt_sim.h:110-139`).
2. Place yield, contention and cancellation checkpoints around the operation
   under test. The quota point also drives budget traps. Isolate it outside
   shared locks. Record observed cancellation and completed isolation
   separately from injection (`runtime/native/rt_sched.c:490-519`,
   `runtime/abi/include/kova/runtime/rt_sim.h:148-165`).
3. Drive directional partitions, drops, delayed delivery, crash and reboot
   through the simulation universe (`runtime/abi/include/kova/runtime/rt_sim.h:89-105`).
   Schedule a durable acknowledgement before the fault, traffic during it,
   then an explicit heal and a fresh client probe. Check invariants after
   each transition, including late completions from the old incarnation.
4. Save decisions alongside observations. Check for dropped records in the
   bounded log (`runtime/abi/include/kova/runtime/rt_sim.h:167-202`). Replay
   from fresh state and compare the ordered history and verdicts. Keep the
   original failure. Accept a smaller trace only after full legal replay at
   the same invariant and failure site
   (`runtime/abi/include/kova/runtime/rt_sim.h:217-235`).

## Recovery verdict for a durable register

Declare a positive logical-step deadline and the required clients or replicas
in advance. Start the recovery window at the last observed heal. Require the
promised healthy conditions to hold through the probe.

| Observation | Proposed verdict |
| --- | --- |
| Any definite safety violation, even transient | **Failed**. Preserve the first bad prefix regardless of later recovery. |
| Fault never fired, heal absent, probe never issued, log incomplete, replay diverged or search unfinished | **Inconclusive**. Record the missing evidence and block a pass. |
| Healthy window fully exercised, fresh probe issued but no required progress by the deadline | **Failed bounded recovery**. This alone cannot establish infinite starvation. |
| Fault witnessed and healed, complete matching replay, history accepted and all required probes succeed within budget | **Recovered within bound** for this scenario only. |

For a passing probe, read back the last uncontested durable value through the
affected service, acknowledge a fresh uniquely tagged write, then read its
value through the public API. Require current-incarnation responses and
clean teardown. A cached reply, a drained queue or zero checked operations
cannot satisfy this sequence. Before adoption, run the passing control and
mutants that skip injection, suppress probes, stall replies, lose the durable
value and accept a stale completion. Require the verdict above for each
mutant and report coverage per fault class.
