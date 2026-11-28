# Deterministic B-Tree Collections

`std.collections.btree` provides an ordered `BTreeMap[K, V]` and
`BTreeSet[T]` backed by an indexed minimum-degree-4 B-tree. Nodes hold between
3 and 7 keys, except for the root. Splits, sibling borrows, merges, and root
collapse preserve ordered traversal and uniform leaf depth.

## Import

```kova
import std.collections.btree.{BTreeMap, BTreeSet}
```

Keys implement `BTreeKey.compare`:

```kova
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
- `entries`, `keys`, and `values` return ascending snapshots.
- `iter_get(index)` selects an entry by its zero-based ascending rank.
- `validate` checks key ordering, separator bounds, node occupancy, child
  counts, subtree lengths, and uniform leaf depth.

Lookup and rank selection take O(log n). Destroy snapshot vectors after their
last use. Each native `for entry in map` loop uses an independent,
allocation-free cursor and checks the shared version before fetching the next
entry. Inserting a new key, removing an existing key, or clearing a nonempty
map invalidates active cursors, including cursors on aliases. Replacing a
value preserves active cursors. For manual traversal, call `next()` on a
mutable copy of the map. Use `len()` for the entry count.

## Ownership

Stored keys and values are ordinary Kovar value copies. A map copy shares the
node and state vectors with every other copy. Mutations through one copy
are visible through the others, so callers must serialize use.

Call exactly one of these after the last use of every map copy:

- `dispose()` destroys structural storage without invoking cleanup callbacks.
- `dispose_with(on_value)` runs a callback for every live value first.
- `dispose_with_keyed(on_key, on_value)` cleans up both keys and values.
- `dispose_keys_with(on_key)` cleans up keys only.

`clear` retains recyclable node capacity. `clear_with`, `clear_with_keyed`, and
`clear_keys_with` add explicit cleanup callbacks before clearing.

The map's vectors use its creation allocator for all nodes, including nodes
added during a split. `is_arena_backed()` reports whether that storage belongs
to an arena. Keep the map and its aliases within that arena's lifetime.
Stored keys and values must remain valid for as long as the map uses them.
For evacuable maps, `arena.evacuate(map)` copies the structure and live entries
to the destination scope. A split reserves space before changing the tree,
so a caught allocation trap preserves the map.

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
invariants, ordered queries and ranges, string keys, set behavior, ownership
callbacks, allocator scope, evacuation, allocation failure, and iterator
invalidation. The runner removes temporary compiler state on exit.

See `btree_contract.kova` for the reference-only Kovar surface.
