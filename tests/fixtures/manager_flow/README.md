# Manager and resource flow baseline (KOV-2129)

Run `python -B tests/cli/test_manager_resource_flow.py <kova-executable>` from the repository root. `baseline.json` separates intended behavior (`expected`) from the Windows compiler's diagnostic codes (`observed`) and execution results (`run`). The snapshot records pre-enforcement observations. The nine 302 blocks now require the intended diagnostic. No common Manager trait is assumed.

Ordinary and nested HTTP-style objects run without provider privileges. The policy fixture checks a typed `PolicyMgr.new` factory and runs the `MemPolicy` callbacks directly. The separate concrete probe passes a `QuotaArenaMgr` through the factory: checking succeeds but lowering fails on the `MemManager` vtable. This is **not** a successful end-to-end policy run. The full `custom_managers_demo.kova` already fails checking with E0724 and E0713.

**302 / KOV-2130:** All nine blocks previously checked successfully, including the forged provider. Each must now fail with exactly one E0223. The older `tests/test_stage1_v044.py` extracts them only after running the demo and is not registered here. This suite checks each independently, never executes them, and excludes the separate multi-file E0202 case. A same-named local trait does not exempt a restricted call from E0224; that does not prove provider identity enforcement.

**307 / KOV-2135:** Direct `MaybeUninit.assume_init` requires local `unsafe`; the public free function accepts a safe caller and performs the unsafe operation internally. Never run either uninitialized probe. The historical snapshot used a copied std module and included an unrelated missing-sibling E0200. The active probe defines a local PolicyMgr implementing the imported std.mem.MemManager. It requires one E0223 on the impl declaration and exactly E0724 and E0224 on the unrelated method in the same file. Plain public reset/destroy declarations are distinct from unsafe blocks at call sites.

Only the Windows win-rel CLI with the Keel LLVM SDK was observed. Other platforms and backends remain unverified. Review any diagnostic or lowering change before updating the snapshot.
