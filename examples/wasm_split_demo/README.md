# WebAssembly split demo

The entry package `split_demo` boots a sample report. The `editor` package
calculates a wrapped preview, and `exporter` computes the report's CSV checksum.
The browser records each function on its first call and reports the share of
profiled function body bytes that the session has yet to touch.

Run these four steps from a Kova checkout with Node.js and a built `kova`.
Set `KOVA` to the absolute path of your compiler before starting if it is
outside your `PATH`.

1. **Build the trace and eager layout.** Work from a copy so the plan can edit
   the sample freely.

   ```sh
   repo="$(git rev-parse --show-toplevel)"
   KOVA="${KOVA:-$(command -v kova)}"
   demo="$repo/examples/wasm_split_demo"
   mkdir -p "$repo/build"
   work="$(mktemp -d "$repo/build/wasm-split-demo.XXXXXX")"
   cp -R "$demo/mod.kova" "$demo/src" "$work/"
   cd "$work"
   mkdir dist
   "$KOVA" build src/main.kova --target=wasm32-unknown-unknown -Oz --wasm-trace -o dist/trace.wasm
   "$KOVA" build src/main.kova --target=wasm32-unknown-unknown -Oz --wasm-chunks=layered -o dist/eager
   ```

2. **Record browser interactions.** Start the local server in the background.
   Open [the demo](http://127.0.0.1:4173/), click **Boot**, then **Open Editor**
   and **Run Export**. Select **Export trace** and save the download as **kova-wasm-trace.json** in the demo
   working directory shown by `pwd`. If the browser saves it to Downloads,
   copy it from there.

   ```sh
   node "$demo/serve_demo.mjs" "$PWD/dist" &
   pwd
   ```

3. **Analyze the captured trace.** The report explains which packages were
   first touched in each phase. The recommended plan defers the editor and
   exporter imports.

   ```sh
   "$KOVA" wasm analyze-trace kova-wasm-trace.json \
     --symbols dist/trace.wasm.symbols.json \
     --out wasm-profile-report.json --plan-out wasm-split-plan.json
   ```

4. **Apply the plan and measure the new layout.** The build rewrites
   `src/main.kova` in your working copy. In the browser, click **Refresh sizes**
   to compare raw startup bytes from the two import maps. Expand **Profile-guided
   chunk sizes** to see startup and deferred chunks individually.

   ```sh
   "$KOVA" build src/main.kova --target=wasm32-unknown-unknown -Oz --wasm-chunks=layered \
     --wasm-split-plan=wasm-split-plan.json --apply-plan -o dist/split
   ```

The chart compares the eager and split layered builds. The compiler's split
report uses its monolithic baseline for the before value.
