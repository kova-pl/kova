# Capacity primitives (G0C incomplete)

`core.py` supplies a periodic open-loop scheduler and conservative accounting.
Each scheduled request gets a dispatch timestamp; a full bounded queue records
an unsuccessful request instead of hiding it. A run is invalid if any dispatch
lag exceeds its configured tolerance. Latency is measured from scheduled time.
Each summary records the validated `window_ns`, `max_lag_ns`, and
`deadline_ns` supplied by the caller; these fields are required in reports. The
queue holds up to `concurrency` waiting requests in addition to active workers.
The operation callback must finish; there is no timeout or cancellation support.

The debt classifier expects measurements at successive complete post-warm-up
reclaim-cycle boundaries, with at least two complete cycles and the full set
of debt dimensions supplied by the workload. Missing debt makes a run
ineligible. The selector orders qualifying fixed configurations by memory,
concurrency, then compaction budget; it does not perform a sweep itself.
`report.write_report` validates against `report.schema.json` using the bundled
zero-dependency validator and checks selection and evidence before writing. Its input must be real measured
cases; it does not collect or authenticate them.

This is not yet a complete G0C benchmark: the HTTP adapter has no debt sampler,
and the native workload has no file I/O or compaction. CPU amplification,
telemetry-tier comparison, and the integrated sweep are not implemented. In particular, there is no evidence for a sustainable
capacity or the telemetry guardrail. See `reports/g11/0c/` for the observed
workload and compiler blockers.
