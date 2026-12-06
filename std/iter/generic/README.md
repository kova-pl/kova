# Kova Generic Iterators

Generic lazy iterators for [Kova](https://github.com/kova-pl/kova).

This directory replaces the legacy integer-only iterator model with a generic
single-pass sequence contract and lazy adapters.

## Import

```kova
import std.iter.generic
```

The entry module `generic.keel` loads the contract and sources (`core.keel`),
lazy adapters (`adapters.keel`), structural adapters (`combinators.keel`), and
terminal consumers (`consumers.keel`).

## Contract

Kova expresses `Iterator[T]` through an associated item because the current
bootstrap compiler does not accept generic parameters on trait declarations:

```kova
pub trait Iterator {
    type Item
    fn next(mut self) -> Option[Self.Item]
    fn dispose(mut self) -> void
}
```

Every implementation is monomorphized. A `None` result is latched by the source
or adapter, so all later `next()` calls return `None` without polling exhausted
state again. `dispose()` is idempotent and releases any storage or resources
owned by the iterator chain.

## Sources

- `from_slice[T](values: []T) -> SliceIter[T]` copies a borrowed slice.
- `from_values[T](values: []T)` mirrors the legacy spelling.
- `from_vec[T](values: Vec[T])` adopts vector storage without copying elements.
- `range(start, end) -> RangeIter` yields an ascending half-open `i64` range.

`from_slice` and `from_values` copy into storage owned by the iterator. That
storage is destroyed exactly once when the source reaches exhaustion or when
the iterator chain is disposed. `from_vec` keeps the caller's vector handle
shared instead, so its storage remains the caller's responsibility.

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

Adapters do no work when constructed. Each `next()` pulls only the input needed
to produce one result. Disposing an adapter disposes its inputs, and adapters
that finish early (`take`, `take_while`, `zip`) dispose inputs they can no
longer reach.

Call `dispose()` if you stop consuming an iterator before exhaustion. Terminal
consumers handle this automatically, including their short-circuit paths.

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
Every terminal consumer disposes its input before returning, including those
short-circuit paths.

## Example

```kova
import std.iter.generic

let mut values = map[i64, i64, SliceIter[i64]](
    from_slice[i64]([1, 2, 3, 4]),
    |value| { return value * 10 },
)
assert_eq(values.next() orelse 0, 10)
values.dispose()
```

See `iterator_contract.kova` for the reference surface and
`tests/dwu/004/**` for executable fixtures.

## Tests

Run `tests/dwu/004/run_tests.sh` to check and execute every DWU 004 fixture.
The runner uses an explicit `KEELC` override first, then `./build/keelc`, then
`keelc` from `PATH`. It exits immediately when no compiler can be resolved.
