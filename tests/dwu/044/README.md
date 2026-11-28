# DWU 044: LRU cache

Acceptance coverage for `std/collections/lru/**`:

- recency order, `get` promotion, and non-promoting `peek`;
- capacity zero, capacity one, and capacity-N eviction;
- overwrite returning the replaced pair and retaining recency;
- equal owning-key overwrite replacing the stored key and releasing it once;
- `remove`, `clear`, `drain`, and post-clear reuse;
- shared recency state across copied cache handles;
- last-entry removal without a capacity-sized bucket sweep;
- exact release counts for overwrite, eviction, removal, drain, clear, and
  destroy, with no double release;
- `put_evacuated` deep-copy admission for scratch-island `String` and
  `Vec[String]` values after the source island is destroyed;
- arena-backed cache storage and `is_arena_backed`;
- a negative compile gate rejecting values without an evacuation contract.

Run the gate from the repository root:

```sh
tests/dwu/044/run_tests.sh
```

The runner resolves the compiler in this order: explicit `KEELC`, the
repository's `build/keelc`, the shared `/Users/jihuayu/code/keel/build/keelc`,
then `keelc` on `PATH`. It keeps every compiler temporary under one `mktemp`
directory and removes that directory on exit, including failure paths.

Expected final line:

```text
dwu/044: all fixtures passed
```
