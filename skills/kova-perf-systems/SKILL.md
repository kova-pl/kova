---
name: kova-perf-systems
description: Systems performance engineering and optimization playbook for Kova — hot-loop 4-piece kit, zero-allocation buffers, SIMD, multiversioning, scoped parallelism, assembly/PMU inspection, and fair A/B benchmarking. Use when optimizing Kova hot paths, writing SIMD/parallel kernels, or benchmarking Kova against Rust/C/C++.
---

# Kova Systems & Performance Playbook

Practical guide to writing native-fast Kova kernels, diagnosing codegen and allocations, and running fair cross-language benchmarks.

## 1. Measure First: Verified Profiling & Inspection CLI

Always establish a baseline before tuning and inspect generated machine code rather than guessing:

```sh
# Save a native-CPU baseline report
kova bench <file|package> --cpu native --json --out base.json

# Compare against baseline, inspect disassembly, PMU counters, and native allocations
kova bench <file|package> --compare base.json --asm <SYMBOL> --cpu native --pmu --track-alloc=native

# Machine-readable disassembly for automated agent analysis
kova bench <file|package> --asm <SYMBOL> --asm-json --cpu native

# Memory sanitizer pass before claiming a speedup
kova test --sanitize=mem <file|package>
```

## 2. The Hot-Loop 4-Piece Kit

When a tight numeric, parsing, or hashing loop lags C/Rust, apply these four levers in order:

### Piece 1: Arithmetic (`wrapping_*` and explicit reductions)
Kova checks integer overflow by default; overflow trap branches inside loops can prevent LLVM from auto-vectorizing.
- Use `.wrapping_add`, `.wrapping_sub`, and `.wrapping_mul` for counters, hash mixers, and modular accumulators when modular arithmetic is intended.
- For equal-length `[]f64` dot products, opt in to `std.math.fast.dot`. It uses four grouped accumulators with separately rounded multiplication and addition; its result can differ from a sequential reduction. Mismatched lengths trap.
- Ordinary floating-point expressions remain strict. Use explicit SIMD or FMA operations only when their numerical behavior is appropriate for the application.

```kova
import std.math.fast.{dot}

@no_alloc
@no_suspend
pub fn energy(xs: []f64) -> f64 {
    return dot(xs, xs)
}
```

### Piece 2: Zero-Alloc & Uninitialized Writes (`Vec.with_capacity`, `[]mut T`, `MaybeUninit`, `WriteBuf`)
Eliminate per-iteration heap growth and eager `memset(0)` on scratch buffers:
- Preallocate with `Vec.with_capacity(n)` or `.reserve(additional)` and write directly through `[]mut T` (`.as_mut_slice()`).
- Use `std.mem.maybe_uninit` (`uninit_array`, `array_as_mut_slice`, `slice_assume_init_mut`) for stack scratch buffers with zero initialization cost.
- Use `std.io.WriteBuf` (`WriteBuf.uninit`, `WriteBuf.new`, `append`, `put_byte`, `filled`) for safe high-water-mark byte formatting without zero-filling unused tail capacity.

```kova
import std.io.{WriteBuf}
import std.mem.maybe_uninit.{uninit_array, array_as_mut_slice}

@no_alloc
@no_suspend
pub fn pack_frame(payload: []u8) -> usize {
    let mut raw = uninit_array[u8, 2048]()
    let mut wb = WriteBuf.uninit(array_as_mut_slice[u8, 2048](mut raw))
    let _ = wb.put_byte(0x5a)
    let _ = wb.append(payload)
    return wb.filled_len()
}
```

### Piece 3: Specialization & Branching
Give LLVM static constants, clean inlining, and cold-path separation:
- Parameterize tile sizes, inline capacities, and unroll factors with `const N: usize` generics and `const` lookup tables.
- Annotate tiny hot helpers with `@inline(always)`, hot entry kernels with `@hot`, and error/slow paths with `@cold`.
- Annotate skewed branches with `if @likely(cond)` and `if @unlikely(cond)` so the fast path stays straight-line in the instruction cache.

### Piece 4: Explicit SIMD, Hardware Bits, Multiversioning & Parallelism
When auto-vectorization is not enough or data-parallel throughput is needed:
- **Explicit SIMD (`std.simd`):** `u8x16`, `i32x8`, `f32x8`, `f64x4`, `u64x4` with `splat_*`, `load_*`, `store_*`, `movemask_*`, `fma_f32x4`, `fma_f32x8`, `fma_f64x4`, and `reduce_sum_*`.
- **Hardware bit ops (`std.bits`):** `count_ones_u64`, `leading_zeros_u64`, `trailing_zeros_u64`, `rotate_left_u64`, `byte_swap_u64` (plus `u8`/`u16`/`u32` variants) lower directly to single hardware instructions.
- **Runtime ISA dispatch (`@multiversion`):** Annotate `@no_suspend` non-generic top-level functions with `@multiversion` (or explicit targets like `@multiversion(x86_64 = ["v2", "v3"], aarch64 = ["neon", "dotprod"])`), and benchmark local native ISA with `kova bench --cpu native`.
- **Scoped fork-join parallelism (`std.par`):** Use `join`, `for_range`, `chunks`, and `map_reduce` (wrap sequences in `with_executor` to reuse worker threads, and align shared counters with `std.sync.cache_padded.CachePadded[T]` to prevent false sharing).

```kova
import std.simd.{splat_f32x8, load_f32x8, fma_f32x8, reduce_sum_f32x8}

@multiversion
@hot
@no_alloc
@no_suspend
pub fn dot_f32x8(a: []f32, b: []f32) -> f32 {
    let n = if a.len() < b.len() { a.len() } else { b.len() }
    let mut acc: f32x8 = splat_f32x8(0.0)
    let mut i: i64 = 0
    while i + 8 <= n {
        if let Some(va) = load_f32x8(a, i) {
            if let Some(vb) = load_f32x8(b, i) {
                acc = fma_f32x8(va, vb, acc)
            }
        }
        i = i.wrapping_add(8)
    }
    let mut sum = reduce_sum_f32x8(acc)
    while i < n {
        sum = sum + a[i] * b[i]
        i = i.wrapping_add(1)
    }
    return sum
}
```

## 3. Zero-Allocation Layout, Endian & Arena Hygiene

- **Stack-first containers:** Prefer `SmallVec[T, const N: usize]` for small fan-out lists, inline `RingBuf[T, const N: usize]` (`import std.collections.{RingBuf}`) for bounded FIFOs, and `ObjectPool[T]` (`std.mem.object_pool.ObjectPool`) for fixed-size object reuse.
- **Zero-alloc endian & hashing:** Use `std.mem.{Le16, Le32, Le64, Be16, Be32, Be64}` (stack `[2]u8`/`[4]u8`/`[8]u8` structs) or direct integer bit-mixing (`wrapping_mul` + shifts/rotates via `std.bits`). **Never** allocate heap `Bytes` per element in a hash or encode loop.
- **Arena loop hygiene:** Inside per-batch or per-request loops, use `ScopeArena.scoped(budget_bytes, || { ... })` or `arena.step(|| { ... })` / `arena.reset()` to avoid `W0952` (`arena_loop_growth`) and `W0953` (`unbounded_ambient_arena`).
- **POD layout:** Pair `@repr(.c)` with `@derive(BitwiseCopy, AnyBitPattern, NoPadding)` for zero-copy binary structs.

## 4. Assembly, PMU & Allocation Triage

| Observation (`--asm` / `--pmu` / `--track-alloc=native`) | Likely Root Cause | Fix |
| --- | --- | --- |
| Overflow panic calls / trap branches in loop body | Checked `+`, `-`, `*` on indices or accumulators | Switch hot-loop integer ops to `.wrapping_add` / `.wrapping_sub` / `.wrapping_mul` |
| `memset` / zeroing loop in function prologue | Large zero-initialized local array | Use `uninit_array` + `WriteBuf.uninit` or `slice_assume_init_mut` |
| Scalar FP instructions instead of vector FMA | Strict IEEE FP semantics or generic target CPU | Use an explicit grouped kernel when its rounding contract fits, or use `std.simd` (`fma_f32x8`/`fma_f64x4`) when fused arithmetic is intended; benchmark with `--cpu native` or `@multiversion` |
| Unexpected native heap allocs in `--track-alloc=native` | Per-element `Bytes`/temp `Vec` or growing container | Preallocate (`with_capacity`/`reserve`), use `SmallVec`, `Le64`, or `ScopeArena.scoped` |
| High branch-miss rate in `--pmu` | Cold error path interleaved in hot loop | Outline with `@cold` + `if @unlikely(...)`, or branchless bit ops (`std.bits`) |
| Cross-core cache-line bouncing in `std.par` | Adjacent mutable counters sharing a cache line | Wrap per-worker slots in `std.sync.cache_padded.CachePadded[T]` |

## 5. Fair A/B Benchmarking Rubric

When comparing Kova against Rust, C, or C++, separate architectural overhead from language/compiler codegen:

1. **Kernel-vs-Kernel:** Benchmark equivalent flat-slice hot kernels (`[]i64` in Kova vs `&[i64]` in Rust) with identical algorithm, input distribution, data layout, and target CPU flags (`kova bench --cpu native` vs `RUSTFLAGS="-C target-cpu=native"`).
2. **Full-Engine-vs-Full-Engine:** Benchmark end-to-end systems only when both sides implement the same multi-type operator dispatch, error handling, allocation policy, and safety checks.
3. **Never mix tiers:** Do **not** compare a full multi-type Kova operator framework against a bare monomorphic Rust loop and attribute the latency gap to Kova codegen.
4. **Verify before reporting:** Confirm both binaries use release optimization, inspect `--asm <SYMBOL>` on the hottest symbol, check `--track-alloc=native` for hidden heap traffic, and run `kova test --sanitize=mem`.

## 6. `kova query` Performance Cheat Sheet

```sh
kova query <symbol> --format=agent
kova query --how "<problem>" --format=agent
kova query --recipe <id> --format=agent
```

| Module / Symbol | Query Command |
| --- | --- |
| `HashMap` / `Vec` | `kova query std.collections.HashMap --format=agent` / `kova query std.collections.Vec --format=agent` |
| Heap `RingBuf` | `kova query std.collections.ring_buf.RingBuf --format=agent` |
| `ScopeArena` / `Le64` | `kova query std.mem.scope_arena.ScopeArena --format=agent` / `kova query std.mem.Le64 --format=agent` |
| `std.simd` | `kova query std.simd --format=agent` |
| `std.bits` | `kova query std.bits --format=agent` |
| `std.sync` / `OnceLock` | `kova query std.sync.OnceLock --format=agent` |
| `std.io` | `kova query std.io --format=agent` |

> **Note:** `SmallVec` (`std/collections/small_vec.kova`), inline `RingBuf[T, const N: usize]` (`std/collections/ring_buf_inline.kova`), and `std.par` (`std/par/par.kova`) are not yet indexed in `query_files`; inspect those files directly if `kova query` returns no hits.
