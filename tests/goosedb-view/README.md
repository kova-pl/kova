# KOV-2012 · RFC-0062 R1 packed column scan

This is a self-contained comparison fixture. The external `goosedb-kova`
repository owns the real PackedLanes format and integration. This test makes
no wire compatibility or database performance claim. The adjacent
`goosedb-numeric` corpus covers numeric comparisons and null selection.

Run from the checkout on macOS or Linux with a native stage1 compiler:

```sh
KOVA_BIN=/path/to/kova KOVA_SOURCE_ROOT="$PWD" KOVA_STD_DIR="$PWD/std" \
  python3 -B tests/goosedb-view/test_packed.py
```

Each process builds the same 8 KiB page of four contiguous lanes of 4096
dictionary ids. Two ids share a byte, low nibble first. A separate untimed
pass checks every decoded id against its input. Python independently checks
the position-weighted sum across 128 passes (2,097,152 values). The bounds
probe checks the final valid id, negative and one-past offsets on both axes,
and a page missing its last byte before projection.

The borrowed path keeps the owning Vec live and projects a read-only subrange
directly inside the loop. Both negative programs require E0712 on this form,
one returning local storage and one clearing the source before reading an
alias. On the tested prebuilt stage1, moving the projection behind a
`PackedLanes.column(self, lane) -> []u8` helper allowed a local return and a
mutation through a reset method. Those indirect cases remain a compiler gap.

## Example release run on macOS

All checksums were 128466100224. Timing and RSS are observations, not gates.

| Strategy | Payload bytes copied | Scratch buffers | Native heap calls | Values/s | Peak RSS bytes |
|---|---:|---:|---:|---:|---:|
| Owned Vec per lane | 1048576 | 512 | 512 | 895071276 | 2048000 |
| Borrowed slice | 0 | 0 | 0 | 960674301 | 1966080 |
| Scoped arena | 1048576 | 512 | 258 | 886745031 | 2129920 |
| Pool-backed page | 0 | 0 | 0 | 959794965 | 2015232 |

- Timing and thread-local malloc/calloc/realloc counts cover the scan loop
  with native benchmark wrapping enabled. The copy path must register at
  least one allocation per lane. The generic runtime audit counter misses
  direct Vec allocations. Payload accounting sums materialized lengths and
  counts one pre-sized scratch buffer per construction.
- Each arena pass includes scope creation and teardown. Fallible Bytes
  construction binds the ambient scope and checks its backing per lane.
- The pool owns two 16 KiB slots for the manager header and page storage.
  The Vec retains the page across passes and releases its slots before pool
  destruction. Both pool and ordinary source construction precede timing.
  The pool uses the same borrowed scanner. Its benefit here is page lifetime.
- RSS is the process high-water mark through the timed scan, including setup
  and runtime overhead. Separate processes isolate the four high-water marks.
