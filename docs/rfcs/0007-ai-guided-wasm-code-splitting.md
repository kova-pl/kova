# RFC-0007 — Profile-guided and AI-guided WASM code splitting

- **Status** Active draft. The trace runtime, recorder, profile analysis, plan validator, and source rewriter are implemented as standalone components. Compiler instrumentation, CLI entry points, and loader wiring are integration work.
- **Depends on** [RFC-0002 deterministic WASM chunking](0002-deterministic-wasm-chunking.md)

## 1. Capture real interactions

A profiling build opts in with `keelc build <entry> --wasm-trace`. The compiler assigns build-local `uint32_t` function IDs and emits `wasm-trace-symbols.json` with schema `keel.wasm-trace-symbols.v1`. The BLAKE3 build ID binds the symbol table to the profiled artifacts. The symbol table records package names and layers, function and artifact byte sizes, source import sites and fingerprints, and the static call graph with source locations and `@no_suspend` annotations.

Instrumentation calls `keel_wasm_trace_enter(fn_id)` at function entry, saves the returned caller ID in the activation, and restores it with `keel_wasm_trace_leave(caller_id)` on exit and suspension. Resuming re-establishes the active function. The profiling build must share a single trace state across instrumented chunks on one executing WASM stack. Call sites at explicit asynchronous dispatch boundaries are marked by the compiler. The compiler must account for indirect calls and initializers when producing the graph.

The trace runtime uses a 65,536-bit, 8 KiB first-touch bitset. A bit's first transition calls the host import `keel:trace.hit(fn_id, caller_id)`. The no-caller ID is `4294967295`. An executed function ID at or above 65,536 sets the overflow flag, which the profiling runner checks before accepting the capture. Reset between scenarios with the exported `keel_wasm_trace_reset()` while the WASM stack is idle, and give each scenario a fresh recorder. Instrumented artifacts use a profiling cache identity so release chunk contents and cache keys retain the RFC-0002 guarantees.

In a browser or Node.js, create a recorder with `createTraceRecorder({ symbols })`, provide its `imports()` to WASM instantiation, and mark phases immediately before the measured interactions.

```js
const trace = createTraceRecorder({symbols})
const {instance} = await WebAssembly.instantiate(bytes, trace.imports())

instance.exports.boot()
trace.markPhase("open-settings")
instance.exports.open_settings()
trace.markPhase("export-pdf")
instance.exports.export_pdf()

const json = trace.exportTrace()
```

The recorder starts in `boot`. Browser tooling can call `installBrowserGlobal()` to expose `__keelTrace.markPhase`, `exportTrace`, and `downloadTrace`. Save the result as `keel-wasm-trace.json`. Schema `keel.wasm-trace.v1` contains `build_id`, `phases[]` with relative monotonic `start_ms` and `end_ms`, and `hits[]` with `fn_id`, zero-based `first_call_order`, `first_call_ms`, `phase`, zero-based `phase_index`, `caller_fn_id`, and `hit_count`. The index identifies the interval when phase names and timestamps repeat. Older traces can omit it when the interval is unambiguous. `total_unique_functions` equals the number of hit records. `hit_count` counts delivered host events, typically one per function with first-touch instrumentation.

## 2. Analyze the trace and propose a plan

```sh
keelc wasm analyze-trace --symbols wasm-trace-symbols.json \
  --trace keel-wasm-trace.json --output wasm-profile-report.json
```

The analyzer requires matching build IDs. Schema `keel.wasm-profile-report.v1` partitions functions and packages into `boot_hot`, `deferred_by_phase`, and `cold_never_called`. Function classification uses the first observed call and package classification uses its earliest observed function. The report retains the dynamic caller ID so an agent can follow the first-touch edge. Byte totals and percentages use separate denominators for function bodies and whole package artifacts. Cold means unobserved in the captured scenario.

`L0` and `L0Std` packages carry `immutable_static: true`. Runtime packages and `std_core` are on the first load. Optional `L0Std` and `L1` chunks reached exclusively through deferred packages can follow those packages as dependencies, with their existing layer and content identity. The report marks such chunks with `deferred_dependency`.

Starting from each `@no_suspend` function, the analyzer walks synchronous call paths up to compiler-proven suspendable boundaries. It reports each protected package cut with the annotated caller's name, file, and line, and the immediate cut's file and line. This analysis includes unobserved functions. The deterministic `recommended_plan` keeps existing lazy routes and proposes additional cuts only when validation succeeds and the cut reduces the initial load while retaining boot-hot packages. An agent can refine the plan using the same schema and compiler checks.

## 3. Plan contract

```json
{
  "schema": "keel.wasm-split-plan.v1",
  "build_id": "<build ID from wasm-trace-symbols.json>",
  "entry": "app",
  "lazy_packages": ["app.settings"],
  "eager_packages": [],
  "package_groups": {"settings": ["app.settings", "app.settings_model"]},
  "prefetch_hints": {"open-settings": ["app.settings"]},
  "rewrite_imports": [
    {"file": "app/main.keel", "target_package": "app.settings", "make_lazy": true}
  ],
  "rationale": "Settings is first touched after the open-settings interaction."
}
```

`lazy_packages` identifies L2 routes and `eager_packages` adds initial preload roots. `package_groups` maps chunk group IDs to packages fetched together, retaining each physical chunk and its byte size. `prefetch_hints` adds packages to a route's prefetch set. Hints keyed by the entry package participate in the initial load. `rewrite_imports` sets the desired mode of every matching import in the named project-relative file. The plan accounts for all incoming imports of each lazy package. `rationale` is review context.

## 4. Validate, preview, and apply

```sh
keelc build <entry> --wasm-chunks=layered --wasm-split-plan=plan.json
keelc build <entry> --wasm-chunks=layered --wasm-split-plan=plan.json --apply-plan --dry-run
keelc build <entry> --wasm-chunks=layered --wasm-split-plan=plan.json --apply-plan
```

The compiler validates every plan against the matching symbol snapshot. A normal build can use a validated plan for the requested layout. `--apply-plan` persists explicit source edits and `--dry-run` previews them without writing source files. The compiler must recheck the transformed sources and their effect constraints before accepting an applied plan.

| Diagnostic | Rejected plan |
| --- | --- |
| `E0920` | An annotated caller reaches a lazy target directly or transitively without a proven suspendable boundary. |
| `E_SPLIT_IMMUTABLE` | A plan moves, groups, or changes the import mode of a static chunk. |
| `E_SPLIT_CYCLE` | The projected eager dependency graph contains a cycle. |
| `E_SPLIT_ENTRY` | The plan changes the entry or marks it lazy. |
| `E_SPLIT_UNKNOWN_PKG` | A plan names a package absent from compiler metadata. |

Validation returns `ok` and structured errors with `code`, `package`, `file`, `line`, `message`, and `hint`. The byte report combines measured monolithic application and eager standard-library bytes for `before_first_load_bytes`. It sums each unique layered artifact in the runtime, `std_core`, entry, and startup preload closure for `after_first_load_bytes`. `saved_bytes` is the signed difference and `saved_pct` expresses that difference as a percentage of the before total. These are raw WASM bytes from the supplied artifact measurements. A finished build reports its actual artifact sizes.

The source rewriter locates imports with the Keel lexer and parser. It inserts or removes the `lazy` modifier while preserving aliases, selectors, comments, and line breaks. It reparses the result and checks it with the canonical formatter. A preview reports `file`, `line`, `package`, exact `before` and `after` text, `applied`, and `blocked_reason` per edit. Files already in the requested mode require no edit. A failed plan or source precondition prevents publication. Each file replacement is atomic. A later write failure triggers restoration of earlier writes and reports the outcome per file.

Rebuild the release artifacts and replay the same interactions before adopting the plan. Compare the measured first-load size, verify deferred routes load successfully, and compare static chunk hashes under the same release ABI and optimization settings. Repeat capture and analysis when the build or the startup interaction sequence changes.
