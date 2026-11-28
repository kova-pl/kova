# Deterministic B-Tree Collections

`std.collections.btree` provides an ordered `BTreeMap[K, V]` and
`BTreeSet[T]` backed by an indexed minimum-degree-4 B-tree. Nodes hold between
3 and 7 keys, except for the root. Splits, sibling borrows, merges, and root
collapse preserve ordered traversal and uniform leaf depth.

## Import

```keel
import std.collections.btree.{BTreeMap, BTreeSet}
```

Keys implement `BTreeKey.compare`:

```keel
pub trait BTreeKey {
    fn compare(self, other: Self) -> i64
}
```

Implementations return a negative number, zero, or a positive number for
less-than, equal, and greater-than respectively. The package provides
implementations for `i64`, `i32`, `u32`, `u64`, `usize`, `isize`, `bool`, and
`String`.

## BTreeMap

Core operations:

- `insert(key, value) -> Option[V]` returns the previous value.
- `get(key) -> Option[V]`, `contains(key)`, `index_get(key)`.
- `remove(key) -> Option[V]`, `remove_entry(key) -> Option[BTreeEntryView[K, V]]`.
- `len`, `is_empty`, `clear`.
- `first_key`, `last_key`, `min`, `max`.
- `first_ge`, `first_gt`, `last_le`, `last_lt`.
- `range(start, end)` is half-open; `range_inclusive(start, end)` is closed.
- `entries`, `keys`, `values`, `iter_len`, and `iter_get` visit ascending order.
- `validate` checks key ordering, separator bounds, node occupancy, child
  counts, entry count, and uniform leaf depth.

Lookup is O(log n). `entries`, `keys`, and `values` allocate an owned `Vec`
snapshot; destroy that vector after its last use.

## Ownership

Stored keys and values are ordinary Keel value copies. A map copy shares the
node arena and state header with every other copy. Mutations through one copy
are visible through the others, so callers must serialize use.

Call exactly one of these after the last use of every map copy:

- `dispose()` destroys structural storage without invoking cleanup callbacks.
- `dispose_with(on_value)` runs a callback for every live value first.
- `dispose_with_keyed(on_key, on_value)` cleans up both keys and values.
- `dispose_keys_with(on_key)` cleans up keys only.

`clear` retains recyclable node capacity. `clear_with`, `clear_with_keyed`, and
`clear_keys_with` add explicit cleanup callbacks before clearing.

Inside `with (mem: arena)`, the map's vectors may be arena-backed. The map,
its arena-backed keys and values, and every alias of the map must remain inside
the arena lifetime. Evacuate long-lived data before destroying the arena.
`is_arena_backed()` reports whether the map's node or free-list storage belongs
to an arena.

## BTreeSet

`BTreeSet[T]` wraps `BTreeMap[T, bool]` and preserves the same ordered
iteration, range, query, validation, and cleanup behavior. `insert` and
`remove` return whether membership changed.

## Tests

Run `tests/dwu/043/run_tests.sh`. The runner resolves the compiler in this
order:

1. executable named by `KEELC`
2. `$ROOT/build/keelc`
3. `/Users/jihuayu/code/keel/build/keelc`
4. `keelc` on `PATH`

Fixtures cover a 6,000-operation differential model, split/merge/rebalance
invariants, ordered queries and ranges, string keys, set behavior, and explicit
ownership callbacks. Temporary compiler state is removed on exit.

See `btree_contract.kova` for the reference-only Kovar surface.
