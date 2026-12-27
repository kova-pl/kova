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

- `from_slice[T](values: []T) -> SliceIter[T]` borrows without allocation.
- `from_values[T](values: []T)` mirrors the legacy spelling.
- `from_vec[T](move values: Vec[T]) -> VecIntoIter[T]` moves the vector's backing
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

Keep borrowed slices alive until traversal ends.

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
