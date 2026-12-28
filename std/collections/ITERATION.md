# Map and set traversal

RFC-0004, RFC-0043 and RFC-0062 use the same ownership rules here as for
sequence projections. Under R20 a view borrows its owner. Under R25 equality,
hashing and ordering grant neither copying nor cloning.

| Collection | Order | Shared access at rank i | Exclusive value | Item transferred by drain |
| --- | --- | --- | --- | --- |
| HashMap | Each live entry once, unspecified order | `entry_at(i)` | `value_at_mut(i)` | `MapEntryView[K, V]` |
| HashSet | Each live member once, unspecified order | `member_at(i)` | None | `T` |
| IndexMap | Current index order | `entry_at(i)` | `value_at_mut(i)` | `MapEntryView[K, V]` |
| BTreeMap | Ascending by Ord | `key_slot_at(i)`, `value_at(i)` | `value_at_mut(i)` | `BTreeEntryView[K, V]` |
| BTreeSet | Ascending by Ord | `key_slot_at(i)` | None | `T` |

Use ranks in `0..collection.iter_len()`. Holes and tombstones have no rank.
IndexMap appends new keys, preserves the original position on replacement,
and preserves survivor order on ordinary removal. Explicit sorting and swap
removal change the current index order. Compare hash results by membership,
including after growth or reseeding.

## Borrowing

`entry_at` yields an optional `MapEntryRef` containing one-element read-only
slices `key` and `value`. The set equivalent yields an optional read-only slice.
A tree exposes a one-element read-only slice of occupied optional key slots,
or an empty slice outside the tree. Match the slot in place. Rank selection
walks subtree counts in O(log n) and keeps the key in its node.

```kova
for i in 0..tree.iter_len() {
    let slot = tree.key_slot_at(i)
    if let Some(key) = slot[0] { inspect(key) }
    if let Some(value) = tree.value_at_mut(i) { value[0].count += 1 }
}
```

The exclusive projection yields `Option[[]mut V]`. End a view before
taking a conflicting borrow, clearing, removing, inserting or draining.
The loan lasts through the last use of the view. Separate rank lookups
do not freeze the collection between calls. To change a key or member,
remove it and insert its replacement. Keep comparison inputs stable
throughout membership.

## Snapshots and transfers

`iter_get` and indexed collection loops yield snapshots and require Copy
keys and values (members for sets). The legacy B-tree `next()` snapshot cursor
also checks its version at runtime between calls. Use the borrowed projections
above for non-Copy data and compile-time loan checking.

`drain()` eagerly empties its receiver and moves the live owners into a Vec.
The vector uses O(n) additional storage. Hash and index drains pop from the
dense tail, skipping holes. Map drains reverse that batch to restore index
order. Tree drains remove successive minima in O(n log n) time. No user
key comparison, clone or copy is needed to remove a minimum.

```kova
let mut items = into_iter[MapEntryView[K, V]](map.drain())
while let Some(move entry) = items.next() {
    consume(move entry)
    if finished() { break }
}
```

Import `std.iter.generic` for `into_iter`. This hands the batch to the same
VecIntoIter used for sequences. Each successful next transfers one owner.
Dropping the iterator releases only the remaining suffix, including when
abandoned before the first call. Dropping a batch directly releases all
its items. The empty source can be reused independently.
