# Large-value copy costs

Use the entry package's typed copy sites to review implicit aggregate copies.

```sh
kova query --copy-costs --file example.kova
kova query --copy-costs --file example.kova --threshold=1024 --pointer-width=32 --json
KOVA_COPY_THRESHOLD_BYTES=1024 kova lint example.kova --perf-hints --deny-warnings
```

The inclusive warning threshold defaults to the target's 64-byte copy budget.
The query flag overrides the environment setting. The pointer width override
projects the layout after type and borrow checking. It does not select a code
generation target. Use the ordinary lint preset, CI and baseline controls for
W1207. A function or loop with `@allow(W1207, reason: "deliberate snapshot")`
keeps its query rows with `suppressed=true`.

## Reading kova.copy-costs/1

Each site includes a file, line, column and token range. The collector follows
the performance lint traversal of source bodies. It covers aggregate place
reads in bindings, assignments, explicit returns and calls, snapshot-marked
call operands, and value captures. It skips imported bodies, specialized
duplicates and types without positive Copy evidence.

* `logical_bytes` is the target layout size per evaluation, including padding.
  A single site has count `"1"` per evaluation. A loop or unknown invocation
  has count `"unknown"`. There is no inferred whole-program byte total.
* `backend_materialization` describes pre-optimization evidence. A
  `cbpir_copy` snapshot can also have `passing=by_address_candidate`.
  A closure environment holds captures. The final ABI and optimized code
  require backend inspection. In particular, `optimized_copy=unknown` does
  not imply that the temporary survived. The CLI test compares the same
  function in O0 and O2 LLVM IR to check elimination.
* `observed_traffic=unmeasured` and `observed_bytes=null` indicate that
  no runtime counters were collected. Neither IR nor logical size measures
  memory traffic.

The warning does not classify ownership, require allocation, or offer an
automatic rewrite. Changing argument ownership can change old-value reads
and destructor behavior.
