# DWU w5-101: HTTP concurrency limiting

Run from the repository root:

```sh
tests/dwu/101/run_tests.sh
```

The middleware keeps one token in a bounded channel per available request
slot. `try_acquire` rejects immediately when saturated, while `acquire`
provides cancellation-aware backpressure. Releasing a copied permit is
idempotent, and both HTTP entry points hold the permit with `defer`.

`main.keel` covers:

- saturation rejection and bounded admission;
- constructor capacity overflow and allocation failures without leaks;
- repeated admissions without per-request release-state leaks;
- capacity return on normal completion and handler errors;
- concurrent holder saturation with a 429 response;
- blocking backpressure waking when capacity returns;
- cancellation while waiting for a permit;
- permit return after an outer cancellation shield deadline expires;
- permit return after arithmetic traps, panics and request cancellation;
- idempotent permit release and balanced limiter counters.

The runner checks formatting, single-file compilation, regular execution,
`--sanitize=mem` execution, `git diff --check`, and trailing whitespace.

Expected final lines:

```text
DWU 101 concurrency limit PASS
DWU 101 concurrency limit PASS
dirty_files=0
```
