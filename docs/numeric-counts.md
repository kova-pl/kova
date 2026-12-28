# Signed standard library counts (KOV-2037)

The 68 reservation methods and two Buf constructors take `i64`. Vec counts
elements. Buf, Bytes and WriteBuf count bytes, including embedded zeroes.
Pass an additional count to `try_reserve` or a minimum total to
`try_reserve_total`. Check a native length with `builtin.try_to[i64]` before
calling. EntityId indices are signed and go through SlotMap validation.

Negative requests fail before a no-op. Check the remaining range before
adding, then check the backing limit before multiplying. Vec uses the
native address bound, tag bit, alignment, manager prefix and element stride.
Bytes also deducts BYTES_PREFIX. Buf uses the runtime u32 text limit and
the native bound including a terminator. SlotMap allows at most 2^32 slots
and deducts reusable slots before requesting fresh ones.

## Failure and ownership

PriorityQueue and SlotMap compute growth for each vector, allocate empty
temporary owners, then transfer each initialized prefix. The old allocation
returns to the empty temporary for release. BTreeMap stages nodes before
reserving slots. LruCache stages links and values before reserving the
index and publishes its limit last. HashMap prepares replacement buckets
before growing entries. A failed entry allocation frees the replacement.
A successful growth can invalidate outstanding views.

Run `tests/collections/test_r14_priority_oom.py` with the native archives
and LLVM objcopy. It intercepts malloc in the Kova object. The runtime
audit hook alone cannot inject failures into those calls. The harness
covers queue allocations 1–3, slot allocations 1–5, tree allocations 1–6
and cache vector allocations 1–2. A rejected unique slot value is retried
and both owners drop exactly once. The native KOV-2037 fixture uses the
typed-buffer audit hook for hash allocation failures 1–3.

## Conversion inventory

The 202 scanner ran on std, compiler and runtime at 3844b40dc and after
migration. GooseDB was unavailable. Use
`python3 -B tools/baselines/numeric-boundaries/run.py --repo-root . --output-dir /tmp/counts`.

| Static symbol | Before | After | Loop sites before and after |
| --- | ---: | ---: | ---: |
| Vec | 1018 | 1027 | 557 |
| Buf | 42 | 44 | 0 |
| Bytes | 405 | 405 | 96 |
| Slice | 1 | 1 | 0 |
| Batch.take | 0 | 0 | 0 |
| lossy_to group | 596 | 596 | 359 |
| Total | 2062 | 2073 | 1012 |

The scanner groups multiple conversion spellings and misses nested calls.
Its 552 intentional and 44 unknown classifications remain heuristic.
Counting literal occurrences with
`git grep -oF 'builtin.lossy_to[' HEAD -- 'std/*.kova' 'compiler/*.kova' 'runtime/*.kova' | wc -l`
gives 2810 before and 2759 after. This includes source comments.
The following table accounts for the 28 remaining calls in the modified
container, formatting and WriteBuf implementations. Unrelated conversions
in other callers and runtime internals remain outside this audit.

| File and lines | Reason |
| --- | --- |
| fmt/buf 123, 136 | Reconstruct the runtime data pointer and pass the source pointer to the span ABI. |
| collections/array_vec 11, 27 | Obtain inline storage and uninitialized array addresses for pointer loads. |
| collections/vec 791 | Preserve a source address across alias detection during slice extension. |
| collections/map 116, 1012 | Reconstruct typed entry pointers from the allocated base and bounded stride offsets. |
| collections/map 1206, 1210, 1220 | Recover a typed-buffer handle in cleanup and register the order and scratch handles as native cookies. |
| bytes/bytes 46, 85, 86, 151 | Pass the input, destination, source and copied slice addresses to raw memory helpers. |
| bytes/bytes 222, 237, 350 | Reconstruct mutable data pointers and publish the native data address. |
| bytes/bytes 279, 351, 352 | Publish native descriptor length, copied count and capacity. All fit the checked allocation after deducting the prefix. |
| bytes/bytes 411, 466, 475 | Preserve the append source address and pass prefix and suffix pointers to memcmp. |
| bytes/bytes 467, 476 | memcmp takes a native extent. Both slice lengths are bounded by the allocated byte count. |
| io/write_buf 162, 163, 208 | Pass destination and source addresses to memmove and the uninitialized suffix address to memset. Offsets use checked native conversion. |

Reader and Writer retain their native progress protocol. WriteBuf checks
progress before updating its signed cursors. DMA pin sizes and external
capsule extents remain native because they describe transferred memory.

## Verification and follow-up

The prebuilt main-rel stage1 compiler passed the KOV-2037 fixture, Buf
snapshots, Vec blocks, WriteBuf, iterator tests and API inventory. wasm32
and i686 were type-checked only. Native tests exercise u32 range boundaries
and the Vec growth limit without allocating a maximum block.

The same prebuilt tool reported 82 failures on the base and 79 after the
change across the combined 130, Vec/Bytes, Vec traps, 204, collection cost
and iterator trace suite. All 79 also failed on the base (69 conversion
and 10 Vec/Bytes cases). The complete containers_unique fixture timed out
during native compilation on both revisions. SQL demo and s3fifo still
have pre-existing ownership errors. Entity slot resolution type-checks
but native lowering rejects a complex variant subpattern on both revisions.

* KOV-2043 (211) should check batch-local widths and repeat hot-loop
  measurements on a real GooseDB checkout.
* KOV-2051 (219) can use Buf and WriteBuf signed byte lengths and the
  embedded-NUL UTF-8 snapshot case in the KOV-2037 fixture.
* KOV-2104 (272) should retain the take/skip extreme-count tests and
  specify the consumed position on bounded collection failure.
