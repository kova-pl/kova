# B7 JSON, German String SSO, and MVS copy-on-write

Compares Kova `-O3`, Go, Rust release (`opt-level=3`), and Apple Clang `-O3` on native macOS arm64. Builds require Python 3, the four compilers, and Kova's companion `libkeel_rt.a`. When the compiler package also provides `libkeel_rt_compact.a`, provenance records both runtime archive paths and SHA-256 hashes. The suite uses only local sources and standard libraries.

```sh
python3 benchmarks/b7_json_string_cow/run.py --rounds 3 --out-dir /tmp/bench-b7
python3 benchmarks/b7_json_string_cow/run.py --smoke --out-dir /tmp/bench-smoke-b7
python3 benchmarks/b7_json_string_cow/run.py --verify-sync --out-dir /tmp/bench-smoke-b7
python3 -m unittest benchmarks/b7_json_string_cow/test_run.py
```

Use `--kova PATH` to select a compiler. The driver otherwise checks `KOVA_BIN`, then `build/kova` and `build/macos-arm64-release/kova` relative to the repository. Set `KOVA_ROOT` to add an alternate checkout's build directories. The default report directory is this suite. Smoke mode uses one measured round and smaller inputs. Each workload and profile gets one warmup process, and the driver runs measurements serially.

Use `--serde-json` to include the optional Rust `serde_json` rival specimen. It
uses `serde_json` with insertion-order maps, follows the same fixture
transformation and checksum protocol as the other JSON profiles, and builds
with Cargo in offline mode.

## A. JSON parse, transform, and serialize

The driver creates one deterministic UTF-8 NDJSON fixture with 50,000 orders (2,000 in smoke mode). It mixes keys, currencies, status codes, and tags of up to 23 bytes with descriptions and item payloads longer than 64 bytes. Each order has booleans, signed integers, a tag array, and an item array with a nested zone array per item. Text includes literal UTF-8 and JSON escapes for quotes, backslashes, and newlines.

Each program parses every order into typed fields. It updates the status and description, flips the active flag, appends an audit tag, and compacts the item array to keep the flagged items. Retained items get a quantity adjustment and a payload suffix. An audit item with quantity one and an empty zone list is appended. The numeric sum includes all output IDs, quantities, and zone values. Serialization uses schema field order, no extra whitespace, and one LF per record. The 64-bit FNV-1a checksum includes every serialized byte and LF in order. The output is hashed in memory.

Every profile reads the same fixture. Go uses `encoding/json` and Kova uses `std.json` with per-record arenas. C and Rust use readers and writers specialized to the generated schema, including field order, literal UTF-8, and the fixture's JSON escapes. C uses fixed-size arrays for the bounded fields. Kova asserts that its native `String` is 24 bytes. These implementation choices are part of the comparison.

The JSON rows are end-to-end measurements of four different JSON implementations, not an isolated German-string/short-string optimization (SSO) test. Parser behavior, serializer structure, allocation strategy, and runtime selection all differ. Kova serialization also takes the address of decoded short fields such as currency and tags; that materializes backing storage when the string is inline. The Kova path additionally builds intermediate JSON fragments. The driver's allocation counters have different scopes and overhead by profile, so the JSON results cannot attribute a difference specifically to SSO.

## B. MVS copy-on-write

Each phase uses 1,024 signed 64-bit values and 256 immutable strings, alternating short labels and long payloads. Each phase starts from the same state and executes 1,000,000 operations (50,000 in smoke mode). The checksum samples vector values, string byte lengths, and final string bytes.

| Phase | Operation |
| --- | --- |
| `unique_inplace` | One owner updates a scheduled element and reads it back. Kova passes the vector through an exclusive `mut` borrow. Kova checks that its arena usage stays constant during the loop. |
| `shared_read` | Four sequential consumers read from the same vector and string payload at offset indices. One operation includes all four reads. |
| `fork_write` | A write materializes a private copy of the whole numeric vector and updates one element. The immutable strings are shared. The checksum observes the new value, an adjacent snapshot value, and the original, which must stay intact. |

Each fork implementation validates a complete snapshot once before its timer starts. The check mutates one copied element, verifies every other copied element against the pre-copy state, and verifies that the original vector is unchanged. Go's timed snapshot is also passed through a `//go:noinline` package-level sink so the compiler cannot discard or shrink the copy.

C uses one allocation and `memcpy`. Go uses `slices.Clone`, which copies the backing array in bulk, and the driver requires at least one allocation per fork. Rust uses `Rc::make_mut`, and the driver requires one allocation per fork.

Kova's `std.collections.Vec` exposes `clone()` and `extend()`, but no public owned bulk-copy/clone API. `Vec.clone()` is arena-backed, copies element by element, and cannot be released once per fork iteration. Kova therefore uses `Vec.try_owned_with_capacity(1024)` followed by `extend(values)`. That path performs one owned header allocation, one backing-store allocation, and one `push` per element, so the Kova fork row includes container bookkeeping and an extra allocation. It is not a matched raw-copy measurement. The unique and shared phases use the existing storage.

## Measurements and verification

- The driver measures process wall time with a monotonic clock and gets peak RSS in bytes from `/usr/bin/time -l`. Workload throughput uses each program's monotonic timer. JSON includes fixture loading, parsing, transformation, serialization, and hashing. CoW times the operation loop after setup.
- Go reports the change in runtime mallocs. Rust counts allocator calls on the benchmark thread, including reallocations. C counts explicit benchmark allocations and reallocations. Kova reports no allocation count because the release build has no comparable total for its arena and heap paths. Counter scope and overhead vary by profile.
- Every warmup and measured round must match the independent Python reference. Report files are published only after verification. `results.json` stores per-round values, medians, minima, maxima, checksums, and provenance, including the full and compact Kova runtime hashes when present. `results.md` embeds the SHA-256 of the exact canonical JSON bytes. If publishing Markdown fails or is interrupted, the previous `results.json` is restored while the directory lock is still held. `--verify-sync` re-renders the complete Markdown from the JSON and requires an exact deterministic byte match without running the benchmarks.

Kova provenance also records whether the compact runtime was selected and the values of `KOVA_CRASH_OUT` and `KOVA_BENCH_BUILD`, which can force the full runtime during optimized builds.
