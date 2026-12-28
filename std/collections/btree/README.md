# Deterministic B-Tree Collections

`std.collections.btree` provides an ordered `BTreeMap[K, V]` and
`BTreeSet[T]` backed by an indexed minimum-degree-4 B-tree. Nodes hold between
3 and 7 keys, except for the root. Splits, sibling borrows, merges, and root
collapse preserve ordered traversal and uniform leaf depth.

## Import

```kova
import std.cmp.{Eq, Ord, Ordering, PartialEq, PartialOrd}
import std.collections.btree.{BTreeMap, BTreeSet}
```

Keys implement the canonical total-order trait `std.cmp.Ord` (`Eq + PartialOrd`)
with `@no_suspend` non-consuming comparisons returning `std.cmp.Ordering`:

```kova
pub trait Ord: Eq + PartialOrd {
    @no_suspend
    fn cmp(self, other: Self) -> Ordering
}
```

`std.cmp` provides implementations for `i8`, `i16`, `i32`, `i64`, `i128`,
`isize`, `u8`, `u16`, `u32`, `u64`, `u128`, `usize`, `bool`, `char`, and
`String`. `std.collections` provides `Ord` for `ByteKey`, `PairKey[A, B]`, and
`OrderedStableKey[T]` for `T: StableOrdKey`. Its equality follows `stable_cmp`.
Use `StableKey[T]` for keys implementing both `StableHashKey` and `StableOrdKey`.
For these keys, `stable_equal` must agree with `stable_cmp`.

Types that implement only `PartialOrd` (such as `f32` and `f64`, where `NaN`
breaks totality and reflexivity) are rejected at compile time.

## BTreeMap

Core operations:

- `insert(move key, move value) -> Option[V]` returns the previous value. On
  duplicate-key replacement, the originally stored key stays in the tree and
  the incoming duplicate key is dropped.
- `upsert(move key, move value) -> Option[UpsertReplaced[K, V]]` returns both
  the unadopted incoming key and the replaced value on duplicate keys.
- `replace(move key, move value)` replaces an existing entry or returns the
  unconsumed key and value in `ReplaceRejected`.
- `get(key) -> Option[[]V]`, `get_mut(key) -> Option[[]mut V]`,
  `contains(key)`, `index_get(key)`.
- `remove(key) -> Option[V]`, `remove_entry(key) -> Option[BTreeEntryView[K, V]]`.
- `len`, `is_empty`, `clear`.
- `first_key`, `last_key`, `min`, `max`.
- `first_ge` / `lower_bound`, `first_gt` / `upper_bound`, `last_le`, `last_lt`.
- `range(start, end)` is half-open `[start, end)`; `range_inclusive(start, end)`
  is closed `[start, end]`. Both prune subtrees outside the requested bounds in
  `O(log n + k)` comparisons.
- `entries`, `rev_entries`, `keys`, `rev_keys`, and `values` return ordered
  snapshots (ascending or descending).
- `iter_get(index)` selects an entry by its zero-based ascending rank.
- `validate` checks key ordering, separator bounds, node occupancy, child
  counts, subtree lengths, and uniform leaf depth without copying keys.
- `btree_get_bytes(mut tree, bytes)` probes a `BTreeMap[String, V]` with
  borrowed UTF-8 bytes (`ByteKey`) in `O(log n)` with zero allocations.

## Projection Invalidation and Key Immutability (R20)

- `get_mut(key)` returns `Option[[]mut V]`, granting exclusive mutable access
  to the value only. Stored keys are never exposed mutably, so in-place value
  mutation cannot alter key ordering.
- Borrowed value projections (`[]V`, `[]mut V`) remain valid only until the
  next structural mutation (`insert`, `remove`, `clear`, `drop` — including
  operations that trigger node splits, sibling borrows, or merges) and must not
  be retained across structural updates.
- Explicit cursors (`next()`) check `state.version` on every step. Inserting a
  new key, removing an existing key, or clearing a non-empty map (including all
  splits and merges) increments the version and invalidates active cursors.
  Replacing an existing value preserves the version.

## Ownership and Non-Copy Keys/Values (R25)

`BTreeMap[K, V]` and `BTreeSet[T]` are `@unique` owning containers. Satisfying
`Ord` does not grant `Copy` or `Clone`:

- Keys move uniquely between node slots during splits, sibling borrows, merges,
  and predecessor/successor rotations without allocating or cloning extra key
  objects.
- Values live exclusively in the internal `SlotMap[V]`; tree nodes store only
  generation-checked `SlotKey` handles so rebalancing never copies `V`.
- Non-Copy `@unique` keys and values are supported across `insert`, `upsert`,
  `replace`, `insert_observed`, `get`, `get_mut`, `contains`, `remove`,
  `remove_entry`, `clear`, `validate`, and automatic RAII `Drop`.
- Key snapshots (`keys`, `rev_keys`, `first_key`, `last_key`) require `K: Copy`.
  Entry snapshots, ranges, and `values` require both `K: Copy` and `V: Copy`.
  Missing bounds produce `E0210`. Set snapshots require `T: Copy`.
- For non-Copy keys, borrow `let slot = tree.key_slot_at(rank)` and inspect
  `if let Some(key) = slot[0]` in place. Use `value_at` or `value_at_mut` for
  values, or `drain` to transfer ownership of all items in ascending order.
- Even if a custom `Ord` implementation violates totality, antisymmetry, or
  transitivity (for example, a cyclic order), structural operations maintain
  node-slot bounds and 1-to-1 bijection with value slots without out-of-bounds
  access, use-after-free, double-free, or infinite loops.

`clear_with`, `clear_with_keyed`, `clear_keys_with`, `destroy_with`,
`destroy_with_keyed`, and `destroy_keys_with` run explicit cleanup callbacks in
ascending key order with borrowed keys or values before clearing the tree.

## BTreeSet

`BTreeSet[T]` wraps `BTreeMap[T, bool]` and preserves the same `Ord`-based
ordered iteration, range pruning, bulk set operations (`union`, `intersection`,
`difference`), validation, and unique ownership semantics. `insert` returns
whether membership changed; `insert_or_return` returns an unconsumed duplicate
member as `Some(value)`.

## Tests

Run `tests/dwu/043/run_tests.sh`, `tests/std_units/collections/btree_ord_migration_test.kova`,
and `tests/kov2059/btree_ord_negative.py`.

See `btree_contract.kova` for the reference-only Kova surface.

See [map and set traversal](../ITERATION.md) for read-only key slots,
exclusive value views and ownership transfer in ascending order.
