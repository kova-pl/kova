# KOV-1908: two-manager close and lease witness

Baseline: origin/main cb700b51991ddd4e9539717f11bea70e86f6081d.
The executable model and [JSON handoff](../../tests/verify/kov1908_dual_manager.witness.json)
extend the scoped ownership and generation witnesses in
[KOV-1875](manager-lifecycle-witness.md) and the explicit manual/unknown
boundary of [KOV-1905](../trust-manifest.md). They do not change default semantics.

ManagerA and ManagerB are ordinary distinct objects, with no shared trait.
The caller owns the payload until adoption; A owns it afterwards. B owns its
control block and the storage reuse decision. An A-to-B lease is an access
window, not ownership of B. B's wait for A exit is a cleanup relation.

The shortest known cycle is A exit waiting for B cleanup, while B cleanup
waits for A exit. The missing edge is A releasing its B lease before A exits
and before B waits for exit. Independently, callback -> synchronous close ->
wait for callback exit is self-deadlock. A reentrant close must request close
and return; a separate drain happens after callback exit, lease release and A
exit. Closing admission is not quiescence, even if calls occur in order.

The model checks four combinations: storage-only/adopted and generation
available/exhausted. Manager payload drops are 0/1 respectively; control block
frees are exactly 1; B's reuse count is 1 for available generation and 0 for
exhausted generation, which retires the slot. Repeated cleanup and a late old
token cannot cause another destroy or access. Storage-only leaves the caller
responsible for the payload; no caller destructor is modeled.

Manual guarantees: real synchronization and atomicity; scheduler progress;
correct actual destructor, allocator and callback lifetime; external completion
token enforcement; and refinement from this model to production. The model
simulates a delayed callback and cleanup counters, not actual allocation,
threads, FFI, or destructor execution. The artificial generation maximum is 2.
These examples do not prove arbitrary managers.

Run with a built Kova executable (on Windows also add the LLVM SDK bin to PATH):

```sh
python -B -m unittest -v tests/cli/test_kova_dual_manager_witness.py
ctest --test-dir <build> --output-on-failure -R ^kova_dual_manager_witness$
```

Set KOVA_BIN to the executable. The JSON contains explicit downstream
handoffs for KOV-2007 (182), KOV-2114 (282), KOV-2127 (299), and KOV-2135
(307); its facts are model claims, not independently verified external facts.
