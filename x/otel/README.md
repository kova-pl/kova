# `x.otel` — Cloud-Native Interoperability & Stage-B SLO Package

`x.otel` is an independent pure-Kova extension package (`package x.otel`) with **zero invasion into Core-23 or the C runtime**.

## Dual-Track Observability Architecture

| Track | Package | Scope | Guarantees |
| --- | --- | --- | --- |
| **Track 1 (Native Flight Recorder)** | `std.obs` + `TaskEnvelope64` | High-frequency local task suspend, heap allocation, scheduler stall heartbeats | Zero-alloc, bounded ring buffers, deterministic causal capture |
| **Track 2 (Cloud-Native Interop)** | `x.otel` | W3C TraceContext, relative Deadline TTL headers, coarse OTLP/HTTP JSON spans, low-cardinality Prometheus metrics, K8s probes | Anti-explosion guard, clock-skew immunity, zero restart storms |

## Modules

- `w3c.kova`: W3C `traceparent` / `tracestate` parsing, formatting, HTTP header extract/inject, and 1:1 bridge with `TaskEnvelope64` (128-bit `trace_id_hi`/`trace_id_lo`, 64-bit `span_id`, shared atomic `retry_budget_ptr`).
- `deadline.kova`: Cross-process relative remaining Deadline TTL propagation (`kova-deadline-ttl-ms` and `grpc-timeout`) <-> local monotonic `deadline_mono_ns`. Handles expiry, negative values, saturation caps, parent deadline tightening, and is completely immune to inter-host wall-clock skew.
- `otlp.kova`: Lightweight pure-Kova OTLP/HTTP JSON (`ExportTraceServiceRequest`) batch exporter. Enforces `SpanGranularity` so fine-grained runtime events (`TaskSuspend`, `HeapAlloc`, `SchedulerTick`) are statically/explicitly rejected with `OtlpExportErr.ForbiddenFineGrainedSpan`.
- `prom.kova`: Prometheus text exposition (0.0.4) exporter with static/runtime rejection of high-cardinality label keys (`task_id`, `task_id_gen`, `trace_id`, `span_id`, `request_id`, `session_id`, `user_id`, `uuid`, `correlation_id`, `occurrence_id`) and bounded series budget.
- `probes.kova`: Kubernetes health probe state machine & `std.http` adapter:
  - `/startupz`: 503 during initialization, 200 once started.
  - `/readyz`: bound to admission control capacity and `Draining` lifecycle phase for zero-drop graceful scale-down.
  - `/livez`: bound strictly to local scheduler progress heartbeat (`std.obs.ProgressProvider`), never to downstream I/O or overload shedding.
- `slo_bench.kova`: Stage-B **Open-Loop** SLO Goodput benchmark harness (eliminating Coordinated Omission) for AI Gateway, GooseDB, and Terrim profiles, outputting `R1 (App-Layer)` vs `R2/R3 (Runtime-Sunk)` A/B JSON reports and `/readyz` + `Draining` zero-drop verification.

## Explicit Non-Goals

- Never export 1:1 task suspend or heap allocation events as OTel Spans.
- Never write high-cardinality `task_id` or `trace_id` labels into Prometheus metrics.
- Never pull Protobuf or heavy HTTP export dependencies into Core-23 or the C runtime.
- Never build proprietary service discovery, cluster autoscaling algorithms, or cross-node feedback protocols that oscillate with Envoy or Kubernetes HPA.

## Running Tests & Demo

```bash
kova check x/otel/otel.kova
kova test tests/x_otel/x_otel_test.kova
kova run tests/x_otel/slo_goodput_demo.kova
```
