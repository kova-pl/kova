# B9 UI, SSR, and Web benchmarks

Run from the repository root with Python 3.11+, a prebuilt Keel compiler and runtime, Clang++, Go, rustc, Node.js 26+, and Chrome. The suite uses local toolchains and standard libraries. It uses no npm, Cargo, or pip packages.

```sh
python3 benchmarks/b9_ui_ssr_web/run.py --keelc ./build/macos-arm64-release/kova --smoke --out-dir /tmp/bench-smoke-b9
python3 benchmarks/b9_ui_ssr_web/run.py --verify-sync --out-dir /tmp/bench-smoke-b9
python3 -m unittest benchmarks/b9_ui_ssr_web/test_run.py
```

A regular run measures three rounds by default. Use `--rounds N` to change that count. Each workload warms up once before measurement. Smoke runs one measured round at the sizes below. Without `--keelc`, the runner checks `KOVA_BIN`, then `build/kova`, `build/macos-arm64-release/kova`, `build/keelc`, and `build/macos-arm64-release/keelc` relative to the repository, plus any `KOVA_ROOT` or `KEEL_ROOT` checkout. Chrome is discovered at the macOS app path or on PATH.

The runner builds into a temporary directory, uses loopback ports allocated by the OS, and checks output parity before publishing. `--out-dir` defaults to this directory. Both reports are replaced atomically under a shared directory lock and `--verify-sync` checks the Markdown against the JSON digest, provenance, and rendered metrics. Keep run output out of Git until the coordinated reference run.

## A. Streaming SSR

All renderers produce the same semantic 1,000-row table in separate keyed and unkeyed profiles. Every row renders a distinct ID and the literal payload `<script>&"'` in both its cell text and `aria-label`. The driver compares every renderer's bytes against an independent reference and records each SHA-256.

- **Keel** compiles ViewHIR once and uses `render_ssr_stream` with caller-provided output and scratch storage. A sink maps the fixture's fixed native tags to table tags and preserves Keel's anchors, key handling, and escaping. A verified KVW1 artifact with an HTML section is generated before the timed renders. The public streaming API takes a compiled ViewHIR program. The driver links the prebuilt backend when available and can compile the backend sources into the temporary directory.
- **Go** runs both `html/template` and a direct, escaped `strings.Builder` renderer. The template renderer uses Go's contextual escape for the attribute, normalizes its double-quote entity, and uses a text escaper to match Keel's quote policy in text nodes.
- **Rust** streams escaped bytes into a reusable release-mode `String`. **Node** uses a dependency-free V8 string renderer in the style of Solid or React SSR and materializes UTF-8 bytes before stopping the timer.

Each process prepares input once, warms for one batch, and records individual render latencies for 301 renders (7 in smoke). Go and Node allocate a new output per render. Keel and Rust reuse output storage. Reports include median µs/render, its reciprocal in renders/s, maximum process RSS across measured rounds, Keel C++ `operator new` calls per render, and each renderer's output storage policy (`reused` or `fresh`). RSS is the OS high-water mark and includes process startup and fixture preparation. Build time, hashing, and output file I/O are outside the render timer.

## B. Chrome WASM and DOM

Node serves the verified keyed table over HTTP and drives real headless Chrome over its built-in WebSocket CDP client. Both cold pages start with 1,000 SSR rows and a cache-disabled navigation. Resume indexes the existing DOM using the repository's `keel-ui-resume.mjs`. Its first trusted click downloads and instantiates a Keel-compiled WASM handler. The full-rehydration baseline walks the existing 1,000 SSR rows, binds their row, cell, and text nodes, and attaches its JS handler without replacing the server-rendered DOM. Both profiles assert that every SSR row node identity survives boot, and Chrome checks the decoded SSR payload.

FCP comes from Paint Timing. The TTI proxy is navigation-to-boot plus two animation frames. CDP sends a real click once the page reaches that milestone. The report includes event-to-handler time and HTML parse completion (`domInteractive`) to handler execution, which includes CDP scheduling. Transfer metrics use Chrome Resource Timing. They include the gzip loader body, loader and WASM transfer sizes, and total page transfer through the first interaction.

Both profiles then create 1,000 rows (200 in smoke), update every 10th row, swap two existing rows, select one, and clear the table. The resume profile applies real loader mount batches. The baseline mutates the corresponding DOM directly. Timings cover synchronous mutation and mutation through the second `requestAnimationFrame`, a paint opportunity that includes frame scheduling. Chrome verifies the resulting rows, their labels and selected state, checks identity after the swap, and compares a SHA-256 for every operation between profiles.

## C. Fast Refresh

The runner creates a local Keel module with 50 or 200 packages (20 or 50 in smoke) and a matching graph of ESM modules. It edits a leaf view's text and padding through an atomic save. The real `keelc ui dev --agent-stream` polls the workspace and publishes a Path 0 patch through its zero-LLVM view path. The runner parses SSE frames through a fixed deadline, skips heartbeat and comment lines, verifies the matching generation, and decodes the dirty KVW1 HTML/CSS payload. A Node `fs.watch` baseline rebundles the generated modules and emits a generation and SHA-256 after atomically publishing the bundle. The verifier imports each bundle to check the edited view and unchanged siblings. Both engines must yield the same semantic patch checksums.

The timer starts immediately before the save. It stops only after the driver receives the matching published bytes: Keel after the SSE event and KVW1 patch fetch, and Node after the bundle receipt. Payload decoding and bundle import verification run outside that interval. The daemon's polling and the baseline's OS notification are part of the measured paths. Each round measures 20 saves (3 in smoke). The report shows pooled P50, nearest-rank P95, and maximum latency. JSON also contains per-round statistics and individual saves.
