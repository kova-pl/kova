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
zero-dependency validator and checks selection and evidence before writing.
Its input must be real measured cases; it does not collect or authenticate them.

The MVCC sweep drives one shared native engine per case after warm-up; the HTTP
sweep records request reclaim boundaries and excludes its metrics connection
from the debt snapshot. Both sample live-process CPU around the measured
window. The recorded fixed-rate selections and the telemetry guardrail result
are in `reports/g11/0c/`; the runs do not establish maximum throughput.
