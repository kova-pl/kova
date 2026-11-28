# LRU Cache

`std.collections.lru` provides a fixed-capacity least-recently-used cache with
constant-time lookup, promotion, and eviction. The hash index maps a key to a
node index; the node arena maintains an intrusive MRU/oldest list and a free
list, so neither promotion nor eviction walks the cache.

```keel
import std.collections.lru.{LruCache}

let mut cache = LruCache[i64, i64].with_capacity(2)
let _ = cache.put(1, 10)
let _ = cache.put(2, 20)
assert_eq(cache.get(1) orelse 0, 10)
assert_eq(cache.peek(2) orelse 0, 20)
let evicted = cache.put(3, 30)
assert_msg(match evicted { Some(entry) => entry.value == 20, None => false }, "evicts the LRU pair")
cache.destroy()
```

## Recency

`get` promotes a hit to most-recently used. `peek` returns the value without
changing recency, so a hot read path can inspect entries without perturbing
eviction order. `peek_newest` and `peek_oldest` expose both ends of the list.

## Ownership

The cache never releases keys or values implicitly. `put`/`insert` return the
displaced pair, including the old pair on overwrite, the LRU pair on capacity
eviction, or the offered pair for a zero-capacity cache. `remove` and `drain`
return pairs as well. `put_with`, `remove_with`, `clear_with`, and
`destroy_with` invoke an explicit release callback exactly once per pair.

A call to `clear` resets cache structure only; use `clear_with` or `drain`
when values own external resources. `destroy` releases the index and node
storage and must be called once per cache.

## Memory scope and evacuation

The cache is a value handle whose index, node arena, free list, and recency
metadata allocate from the active `context.mem`. Copies alias the same storage,
including the recency endpoints and the replaceable index holder, so use the
cache serially and destroy it once.

Keys must be immutable value keys whose memory scope outlives the cache. A
value allocated in a short-lived arena or `MutIsland` must be evacuated before
admission. `put_evacuated` is constrained to values implementing
`Evacuable`; call it while the cache's destination memory scope is active,
then destroy the source scope. `is_arena_backed` reports whether the cache's
own storage belongs to an arena so callers can refuse to move that handle into
a longer-lived scope by mistake.

See `lru_contract.kova` for the reference surface and invariants, and
`tests/dwu/044/**` for executable acceptance coverage.
