# Manager and resource flow baseline (KOV-2129)

Run `python -B tests/cli/test_manager_resource_flow.py <kova-executable>` from the repository root. `baseline.json` separates intended behavior (`expected`) from the Windows compiler's diagnostic codes (`observed`) and execution results (`run`). A passing test reproduces the snapshot, not necessarily the intended contract. No common Manager trait is assumed.

Ordinary and nested HTTP-style objects run without provider privileges. The policy fixture checks a typed `PolicyMgr.new` factory and runs the `MemPolicy` callbacks directly. The separate concrete probe passes a `QuotaArenaMgr` through the factory: checking succeeds but lowering fails on the `MemManager` vtable. This is **not** a successful end-to-end policy run. The full `custom_managers_demo.kova` already fails checking with E0724 and E0713.

**302 / KOV-2130:** All nine E0223 blocks from the demo currently check successfully, including the forged provider. The older `tests/test_stage1_v044.py` extracts them only after running the demo and is not registered here. This suite checks each independently, never executes them, and excludes the separate multi-file E0202 case. A same-named local trait does not exempt a restricted call from E0224; that does not prove provider identity enforcement.

**307 / KOV-2135:** Direct `MaybeUninit.assume_init` requires local `unsafe`; the public free function accepts a safe caller and performs the unsafe operation internally. Never run either uninitialized probe. The unrelated-method probe edits only a temporary copy of `std/mem/mem.kova`; E0224 appears alongside E0724 and E0200. The copy cannot establish canonical module trust in isolation. Plain public reset/destroy declarations are distinct from unsafe blocks at call sites.

Only the Windows win-rel CLI with the Keel LLVM SDK was observed. Other platforms and backends remain unverified. Review any diagnostic or lowering change before updating the snapshot.
