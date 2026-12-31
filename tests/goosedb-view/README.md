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
  with the system allocator and native benchmark wrapping enabled. The copy path must register at
  least one allocation per lane. The generic runtime audit counter misses
  direct Vec allocations. Payload accounting sums materialized lengths and
  counts one pre-sized scratch buffer per construction.
- Each arena pass creates and destroys one 32 KiB arena. Each lane uses
  Bytes.with_capacity_in and checks its backing before copying.
- The pool owns two 16 KiB slots for the manager header and page storage.
  The Vec retains the page across passes and releases its slots before pool
  destruction. Both pool and ordinary source construction precede timing.
  The pool uses the same borrowed scanner. Its benefit here is page lifetime.
- RSS is the process high-water mark through the timed scan, including setup
  and runtime overhead. Separate processes isolate the four high-water marks.

## KOV-2013 · row delivery and batch limits (RFC-0062 R1 / RFC-0043 R20)

Run with the same environment as above, substituting `test_scan.py`.
The driver prepends the shared prefix of `packed.kova` to `scan.kova` in a
temporary directory. Both executables use the same PackedLanes definition,
fill loop and nibble decoder. Real cursor integration belongs to the external
`goosedb-kova` project.

Each consumer checks all four fields against the id formula at the next
expected position. Python checks the prefix length and weighted checksum
independently. One pass gives 1,003,641,408 in each mode. The batch producer
caps each refill at the remaining row limit. Both batch paths check each
length at delivery. LIMIT 10 yields 4 + 4 + 2 rows and writes 320 payload
bytes. Taking ten batches yields 10 × 4 rows and writes 1,280 bytes.

The empty case includes a previously populated scratch vector. Stopping
after six accepted rows and returning a consumer error on the seventh both
unwind inside batch two. Eight snapshots have already been filled in either
batch mode. Each invocation owns one pool slot as a scan pin. Its Drop
reports the live-slot decrement and the caller verifies zero outstanding
slots, including on error. The count covers this pin only.

### KOV-2106 evidence

One macOS arm64 release run, separate process per mode, 4,096 rows.

| Mode | First row ns | Peak RSS bytes | Peak decoded payload bytes | Decoded bytes written | Pin releases |
| --- | ---: | ---: | ---: | ---: | ---: |
| Independent snapshot | 1,000 | 1,966,080 | 32 | 131,072 | 1 |
| Scoped scan | 4,000 | 1,982,464 | 0 | 0 | 1 |
| Owned batch | 1,000 | 1,982,464 | 128 | 131,072 | 1 |
| Caller scratch | 1,000 | 1,966,080 | 128 | 131,072 | 1 |

Timing starts before pin acquisition, after page and caller scratch setup,
and ends at entry to the first consumer. A single observation can be zero
at clock resolution. Use repeated runs before drawing performance conclusions.
RSS includes process setup. A zero runtime reading becomes JSON null.
Portable payload accounting counts four i64 fields per materialized row,
excluding descriptors, transient scalar arguments, allocator slack and
compiler-generated moves. The peak counts live output rows. The packed
baseline reports null heap calls without macOS/Linux native wrapping.
The row test uses no allocator hooks.

### Lending boundary

Consider a generic adapter that advances a reusable cursor, projects a
borrowed field, and returns that field to its caller. The caller could
hold the first field, advance again and then read the first field after
its storage was overwritten. A fixed iterator item type cannot tie each
returned view to that individual mutable borrow. Expressing that generic
contract would require a lending item family (GAT or equivalent).

Here the scoped callback consumes the view before advancing, with zero
decoded payload storage. Retaining an independent snapshot costs 32 bytes
per row. Owned delivery constructs 1,024 vectors of four rows per pass.
Reuse fills one caller vector 1,024 times and requires consumption before
refill. Both write the same 131,072 bytes.

Negative checks cover reentrant reset (E0944), task capture (E0933) and
returning a callback projection across source clear (E0712). The tested
prebuilt stage1 accepted assignment of a RowView to a captured outer
variable. That separate writeback case remains a compiler gap.
