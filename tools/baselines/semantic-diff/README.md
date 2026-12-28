# Semantic differential evidence

This tool records source-scoped evidence from the numeric matrix, E1, G1 and
evaluation traces. A successful invocation means that a report was written;
it does not mean all consumers agree. Each upstream case outside the explicit
mapping is retained under its own `numeric.*` or `e1.*` identity. The default
run executes the complete upstream numeric and E1 suites and may take a long
time. A selected case limits collection to its mapped sources.

```sh
KOVA_BIN=/path/to/kova
python3 -B tools/baselines/semantic-diff/run_diff.py \
  --kova "$KOVA_BIN" --case i64.min_rem_neg_one --output-dir /tmp/semantic-diff
python3 -B tools/baselines/semantic-diff/run_diff.py \
  --input-dir /tmp/semantic-diff --validate-only
```

The JSON contains raw verifier goals and subprocess results, evidence from
upstream runners, hashes and a report integrity digest; the Markdown is a
summary. `--validate-only` checks the saved report and digest offline; it does
not rerun a compiler, authenticate the report, or establish that inputs still
match the current checkout. Exit codes are 0 for a generated or valid report,
2 for invalid input, and 3 when no observations were collected.

Results from distinct source programs are not automatically classified as
matching. In particular, `i64.min_rem_neg_one` keeps the numeric executions,
G1 proof, E1 reference and Z3 model, and TLC result separate. The explicit
RFC draft expectation does not replace the numeric oracle or existing proof
model. A failed proof does not establish runtime reachability. Unsupported,
unknown, missing or fallback consumers remain gaps; never interpret a report
with gaps as a parity pass.
