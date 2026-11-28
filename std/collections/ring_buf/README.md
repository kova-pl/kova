# RingBuf

`std.collections.ring_buf` provides `RingBuf[T]`, a bounded circular buffer in
the Kovar standard library. Storage is allocated once by `with_capacity` and
never grows. Head and tail positions wrap modulo the fixed capacity, so pushes
and pops across the physical end preserve logical front-to-back order.

## API

- `with_capacity`, `new`, and `create` construct a buffer with an exact logical
  capacity. Zero-capacity buffers are valid and permanently full.
- `push_back` and `push_front` assert when full. `try_push_back` and
  `try_push_front` reject the value by returning `false`.
- `push_overwrite` appends at the back when full, evicts the oldest front
  element, and returns that element as `Some`. On a non-full buffer it returns
  `None`. `push_overwrite_back` is an explicit alias.
- `push_overwrite_front` keeps the new value at the front and evicts the old
  front value when full.
- `pop_front`, `pop_back`, `peek_front`, and `peek_back` use logical order.
- `len`, `capacity`, `remaining`, `is_empty`, and `is_full` report bounded
  state.
- `drain` returns a `Vec[T]` in front-to-back order. `clear` drops the logical
  contents. `clear_with` and `drain_with` run an explicit release callback over
  every live element and return the exact release count.
- `destroy` releases the fixed storage and bookkeeping allocation.

Kovar has no user-defined implicit destructor. Evicted or drained resources are
therefore transferred explicitly: use the `Option[T]` returned by an overwrite,
the `Vec[T]` returned by `drain`, or a `*_with` release callback. This keeps the
release count exact and avoids hidden double-drops.

The compilable implementation is `ring_buf.keel`; design notes and future
contract sketches use the `.kova` extension.
