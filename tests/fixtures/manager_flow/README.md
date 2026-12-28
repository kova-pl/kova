# Manager and resource flow baseline (KOV-2129)

Run `python -B tests/cli/test_manager_resource_flow.py <kova-executable>` from the repository root. `baseline.json` separates intended behavior (`expected`) from the Windows compiler's diagnostic codes (`observed`) and execution results (`run`). The snapshot records pre-enforcement observations. The nine 302 blocks now require the intended diagnostic. No common Manager trait is assumed.

Ordinary and nested HTTP-style objects run without provider privileges. The policy fixture checks a typed `PolicyMgr.new` factory and runs the `MemPolicy` callbacks directly. The separate concrete probe passes a `QuotaArenaMgr` through the factory: the historical 301 snapshot records a missing vtable. The active 303 probe requires successful lowering and execution using the admitted imported implementation. The full `custom_managers_demo.kova` retains its E0724 and E0713 diagnostics and also rejects both unsupported `err` bindings with E0202.

**302 / KOV-2130:** All nine blocks previously checked successfully, including the forged provider. Each must now fail with exactly one E0223. Early reset and early destruction also require E0712 because the allocation is still live. The older `tests/test_stage1_v044.py` extracts them only after running the demo and is not registered here. This suite checks each independently, never executes them, and excludes the separate multi-file E0202 case. A same-named local trait does not exempt a restricted call from E0224; that does not prove provider identity enforcement.

**307 / KOV-2135:** Direct `MaybeUninit.assume_init` requires local `unsafe`; the public free function accepts a safe caller and performs the unsafe operation internally. Never run either uninitialized probe. The historical snapshot used a copied std module and included an unrelated missing-sibling E0200. The active probe defines a local PolicyMgr implementing the imported std.mem.MemManager. It requires one E0223 on the impl declaration and exactly E0724 and E0224 on the unrelated method in the same file. Plain public reset/destroy declarations are distinct from unsafe blocks at call sites.

Only the Windows win-rel CLI with the Keel LLVM SDK was observed. Other platforms and backends remain unverified. Review any diagnostic or lowering change before updating the snapshot.

## 303 / KOV-2131 storage and policy contract

Run `kova run --opt=0 tests/fixtures/manager_flow/policy_transfer.kova` and
`python3 -B tests/cli/test_kov2131_policy_boundary.py <kova-executable>`
with a compiler built from this checkout. The second suite only checks source.
The first runs a consumer with nested adapters, a one-entry FIFO and an
ObjectPool that owns the current slot generations.

* Existing MemPolicy implementations keep both signatures. PolicyMgr normalizes
  nonpositive size and alignment to one, calls admit, then records one outcome
  per visited layer on normal return. A veto skips all deeper layers. Positive
  non-power-of-two alignments now fail even with admission, including direct
  PoolMgr and QuotaArenaMgr requests. The pool still caps alignment at 16.
* External raw implementations must migrate to MemPolicy over an admitted
  provider. Verification requires the exact defining package, trait, owner
  and implementation. A policy can store its own manager but gets no implicit
  unsafe region. Calls to record can falsify metrics, never storage accounting.
  Recompile generic relays with this compiler to preserve manager slots across
  packages. Historical name-only templates lack the required definition.
* Batch limits and queue pressure are advisory snapshots. Only a successful
  push transfers responsibility. On full, retain the rejected value and retry
  or retire it once. Validate the generation in the owning ObjectPool before
  returning a slot. A PoolMgr address alone cannot detect reuse after free.
  The fixture checks occupancy, retries, stale handles and final zero balance.

### Human review before unsafe operations

1. Keep provider state, policy state and every borrowed adapter alive for the
   whole call and all mounted scopes. Serialize shared access and prevent
   reentrant reclamation from callbacks. Check allocation failure before use.
   Successful regions must be writable, aligned, disjoint and stable for the
   requested lifetime.
2. For free_slot prove current ownership of the exact occupied slot base and
   quiescence of all users. Retire outstanding handles before reuse. For reset
   (including erased dispatch), stop every borrower, queued user, callback and
   mounted scope first. Destroy only once after teardown, including aliases.
3. For custom_mem_alloc and custom_mem_used verify a live bridge state of the
   correct domain. For custom_mem_destroy also require exclusive final ownership
   and quiescence. Lexical unsafe acknowledges these obligations. It cannot
   establish them or admit another provider.
