# Capacity and rejected insertions (KOV-1963)

`reserve(extra)` targets at least `len + extra`; `reserve_total(count)` targets at least `count`, not an exact allocation. With three elements and capacity four, `reserve_total(4)` needs no growth; `reserve(4)` needs seven slots. Use `try_reserve` or `try_reserve_total` when failure is possible, especially for fixed storage. A successful reservation is not a write: only the logical prefix `[0, len)` is valid (in logical order for a ring). Inserting one element commits one write and increments length once. Spare capacity is not readable data.

## Migration table

| Container | Existing insertion | Recommended fallible insertion | After reservation | Limit |
| --- | --- | --- | --- | --- |
| `Vec[T]` | `push` returns void | `try_push` | `push_reserved` | heap growth |
| `SmallVec[T]` | `push` returns void | `try_push` | `push_reserved` | inline then heap |
| `ArrayVec[T]` | `push` returns a result | `try_push` | `push_reserved` | fixed inline |
| `RingBuf[T]` | `push` returns a result; `push_back` and `push_front` assert on full | `try_push_back` or `try_push_front` | `push_reserved` at back | fixed; `push_overwrite` returns the displaced element as `Some`, not a rejection |
| `Bytes` | `push_byte` returns a result | `push_byte` | `push_byte` after successful reserve | byte growth; no dedicated reserved insertion or owned rejection payload |

For an owned element, handle the error rather than dropping the result. The moved binding is no longer available; ownership comes back through `value`. For example, with a ring and a caller-provided recovery function:

```kova
ring.try_push_back(move ticket) catch rejected {
    recover(move rejected.value)
}
```

For a batch, reserve before moving anything. In a void function, for example:

```kova
items.try_reserve(1) catch {
    recover(move ticket)
    return
}
items.push_reserved(move ticket) catch rejected {
    recover(move rejected.value)
}
```

`push_reserved` does not grow. Rejection leaves existing elements and length unchanged. For `Bytes`, retain the copyable byte and handle `BytesErr` instead. Do not substitute overwrite for rejection: on a full nonempty ring it replaces the oldest element without extending length.

Check signed inputs before conversion to `usize`; reject negative counts, overflowing sums and impossible byte sizes before allocating. Signature migration belongs to 205 (KOV-2037), construction slots to 239, and projection invalidation on reserve/grow/clear to 268 (KOV-2100).

## Native verification limits

The native containers_unique.kova test verifies that overwriting a full dynamic ring returns the old owner, leaves the replacement available to pop, and drops each ticket exactly once. Import std.collections.ring_buf.{RingBuf} explicitly rather than the fixed-size RingBuf[T, N] from std.collections.

With the win-rel compiler, vec_bytes_unique.kova still reports E0219 because Ticket.drop uses string interpolation under Vec.push_reserved's no-allocation contract. The independent container_capacity_reject.kova uses a nonallocating drop counter instead.
