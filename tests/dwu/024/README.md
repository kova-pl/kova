# DWU-024 benchmark suite inventory

This test pins the benchmark suite registry and result-report ownership policy:

- B9 (`b9_ui_ssr_web`) is retired from the orchestrator; its archived sources may remain present.
- Generated `b*` reports remain untracked runner-owned artifacts.
- No broad Git ignore rule hides benchmark result paths.
- The post-flight commit gate excludes untracked `benchmarks/**/results.*` artifacts from auto-commit.
- The canonical `cross_lang` reports remain tracked baselines.

Run from any working directory:

```sh
python3 -B tests/dwu/024/run_tests.py
```
