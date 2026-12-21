# Kubernetes & Argo Rollouts Templates for Kova Services

Production-ready Kubernetes manifests designed around `x.otel` health probes, low-cardinality Prometheus metrics, and `kova obs diff` progressive delivery gates.

> **Note (`kova-pl/ops` sync)**: These templates are maintained in-repo under `templates/k8s/` as the canonical Stage-B reference and can be synchronized directly into `kova-pl/ops` for cluster-wide GitOps reuse.

## Included Templates

- `deployment.yaml`: Standard `Deployment` wiring `/startupz`, `/readyz` (admission + `Draining`), `/livez` (scheduler heartbeat only — decoupled from downstream I/O), `preStop` EndpointSlice drain delay, `terminationGracePeriodSeconds`, and relative-TTL OTLP env vars.
- `service-pdb.yaml`: `Service` exposing app (`8080`) and admin/probe/metrics (`9090`) ports, plus a `PodDisruptionBudget` (`minAvailable: 80%`) protecting SLO Goodput during voluntary drains.
- `hpa.yaml`: `HorizontalPodAutoscaler` (`autoscaling/v2`) driven strictly by low-cardinality metrics (`kova_admission_inflight_ratio`, `kova_slo_goodput_deficit`, CPU) with a 300s scale-down stabilization window to prevent autoscaler oscillation.
- `argo-rollout.yaml`: Argo Rollouts `Rollout` + `AnalysisTemplate` (`kova-obs-diff-canary-gate`) starting at **5% canary traffic**, gating promotion on `kova obs diff` regression checks (p99 latency, error rate, and scheduler stall delta) before advancing 5% -> 25% -> 50% -> 100%.

## Non-Goals

These templates delegate traffic shifting, endpoint discovery, and horizontal scaling to standard Kubernetes, Envoy/Gateway API, HPA, and Argo Rollouts—no proprietary cluster control loops or cross-node feedback protocols are introduced.
