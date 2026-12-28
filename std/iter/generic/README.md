# Kova Generic Iterators

Generic lazy iterators for [Kova](https://github.com/kova-pl/kova).

This directory replaces the legacy integer-only iterator model with a generic
single-pass sequence contract and lazy adapters.

## Import

```kova
import std.iter.generic
```

The entry module `generic.kova` loads the contract and sources (`core.kova`),
lazy adapters (`adapters.kova`), structural adapters (`combinators.kova`), and
terminal consumers (`consumers.kova`).

## Contract

Kova expresses `Iterator[T]` through an associated item because the current
bootstrap compiler does not accept generic parameters on trait declarations:

```kova
pub trait Iterator {
    type Item
    fn next(mut self) -> Option[Self.Item]
}
```

Every implementation is monomorphized. A `None` result is latched by the source
or adapter, so all later `next()` calls return `None` without polling exhausted
state again. Owned inputs drop automatically.

## Sources

Choose the traversal by the item you need. Each cursor takes O(1) space.

| Item | From a vector `v` | From a slice `s` |
| --- | --- | --- |
| Snapshot `T: Copy` | `from_slice[T](v.as_slice())` | `from_slice[T](s)` |
| Shared view `[]T` | `iter[T](v.as_slice())` | `iter[T](s)` |
| Exclusive view `[]mut T` | `iter_mut[T](v.as_mut_slice())` | `iter_mut[T](s)` requires `[]mut T` |
| Owned `T` | `into_iter[T](move v)` | Unavailable |

`from_values` is another spelling of `from_slice`. Both return a `SliceIter`.
For resources such as `File`, use `SliceViewIter` or `SliceMutIter` to access
the original element through a one-element slice. These cursors allocate
nothing and never clone elements. All three slice cursors report the exact
remaining count through `len()` and both bounds of `size_hint()`.

Keep the backing storage and its manager alive until the last use of the
cursor and its items. During that time, avoid growing, shrinking, clearing,
reordering or moving the vector. An exclusive cursor is unique. Each pull
removes the first element from its remaining slice. Finish using that item
before the next pull. To modify two items together, first use `split_at_mut`
and iterate the two disjoint slices independently.

- `into_iter[T](move values: Vec[T])` delegates to `from_vec[T]`, which moves the vector's backing
  owner behind an internal `[head, tail)` cursor in O(1) time. Construction moves
  no elements, performs no per-element clones, and allocates no second backing
  buffer. The iterator retains the original `Vec` backing storage, capacity
  (including excess capacity), and allocation domain, yields source order, and
  drops only the unconsumed suffix exactly once in `drop()` (O(remaining) drop
  cost). Any custom memory manager backing the input `Vec` must remain valid
  until the iterator is dropped.
- `range(start, end) -> RangeIter` yields an ascending half-open `i64` range.
- `std.iter.IntRange` also implements Iterator. Its cursor is inline. Use
  `source.take(n)` and `source.skip(n)` for the fallible IntIter adapters
  so they can coexist with generic `take` and `skip`.

## Lazy adapters

- `map(input, transform)`
- `filter(input, predicate)`
- `filter_map(input, transform)`
- `take(input, count)`
- `skip(input, count)`
- `take_while(input, predicate)`
- `skip_while(input, predicate)`
- `enumerate(input)` yields `IndexedValue[T]`
- `zip(left, right)` yields `IterPair[T, U]`
- `chain(first, second)`
- `flat_map(input, transform)` expands one inner iterator at a time
- `peekable(input)` adds `peek()` without consuming the lookahead

Adapters move their inputs at construction. Use `move source` for an owning iterator. Each `next()` pulls only the input needed
to produce one result.

`filter` and `filter_map` expose no exact length. Their `size_hint()` returns
`(0, None)` until a pull observes exhaustion, then `(0, Some(0))` permanently.

## Terminal consumers

- `fold(input, init, combine)`
- `reduce(input, combine)`
- `collect(input) -> Vec[T]`
- `count(input) -> i64`
- `any(input, predicate)`
- `all(input, predicate)`
- `find(input, predicate)`
- `for_each(input, action)`

`any`, `all`, and `find` short-circuit immediately after the deciding item.

## Bounded fallible collection

`collect` consumes its iterator and stores every item, including any `Result`
values. Other ordinary consumers also treat a source error carried as an item
as data. For `Item = Result[T, E]`, use
`try_collect_into[T, E, I](source, output)` with a mutable iterator and a
caller-owned `BoundedVec[T]`. It appends without growing or clearing the buffer.

| Next event | Result | Cursor and ownership |
| --- | --- | --- |
| None | `Ok(written)` | Count for this call, including zero at end |
| Err(e) | `Err(CollectErr.Source(e))` | Error transferred to caller even if full |
| Ok(value) without room | `Err(CollectErr.OutputFull)` | Rejected value dropped once |

The output keeps its prefix. Retry with space on the same iterator to read
the event **after** the failure. To recover a rejected value, pull manually
and use `BoundedVec.try_push`, which returns ownership in `CapacityRejected`.

The integer slice API `std.iter.try_collect` retains its shared `IterErr`
channel. An upstream `IterErr.OutputFull` passes through unchanged and has
the same tag as local capacity exhaustion.

## Example

```kova
import std.iter.generic

let mut values = map[i64, i64, SliceIter[i64]](
    from_slice[i64]([1, 2, 3, 4]),
    |value| { return value * 10 },
)
assert_eq(values.next() ?? 0, 10)
```

See `iterator_contract.kova` for the reference surface and
`tests/dwu/004/**` for executable fixtures.

## Tests

Run `tests/dwu/004/run_tests.sh` to check and execute every DWU 004 fixture.
The runner uses an explicit `KOVA` override first, then `./build/kova`, then
`kova` from `PATH`. It exits immediately when no compiler can be resolved.

See [map and set traversal](../../collections/ITERATION.md) for borrowed
key and value projections, ordered drains and transfer to `VecIntoIter`.
