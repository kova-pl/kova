# AArch64 Tier 1 publication matrix

Run `python3 -B -m unittest tests/herd7/fv_tier1/test_fv_tier1_herd7.py`.
The offline checks cover the entire program and predicate, including register
bindings and ordering instruction encodings. Set HERD7 to a local executable
or place herd7 on PATH to additionally check the observations with aarch64.cat.
For the baseline Docker image, run from the repository root with

    docker run --rm --network none -v "$PWD:/repo:ro" kov1945-m1 \
        python3 -B -m unittest tests/herd7/fv_tier1/test_fv_tier1_herd7.py

Each positive exists query asks for a successful handoff followed by a stale
read. Forbid means Never with a reachable handoff. Allowed means Sometimes.
`matrix.json` lists the complete expected register tuples in each variant.
The only extra state in each control must be the queried stale read. Live
checks compare all tuples, independent of their order and witness multiplicity.
The matrix models ordering obligations only. It cannot establish compiler
lowering, runtime equivalence or hardware behavior.

| Family | Forbid | Allowed | Source correspondence |
| --- | --- | --- | --- |
| lazy | STLR ready, LDAR ready | STR, LDR | LazyLock.force delegates to OnceLock.get_or_init in std/sync/locks.kova. |
| byte | STLR tail, LDAR tail | STR, LDR | One FIFO slot models the payload and tail under the resource gate in std/sync/byte_channel.kova. The actual queue uses linked nodes. |
| drop | LDADDL −1 twice, DMB ISH before destroy | omit DMB | Both old counts must be 2 then 1. The requested split ordering is a proxy. std/sync/arc.kova uses AcqRel and std/collections/cmap/swap_box.kova waits on SeqCst reader counts. |
| park | publish cancel before successful wake CASAL | publish cancel after wake | runtime/native/rt_stackless_park.c exchanges the bit before notification. runtime/coro/stackless.kova checks rearm under the scheduler lock. One CAS models wake publication and a plain store represents the cancel write. |

The existing baseline matrix has a closed inventory. This extension has its
own manifest and runner, separate from that inventory.
