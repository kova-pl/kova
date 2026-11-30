# DWU-024 benchmark suite inventory

This test pins the benchmark suite registry and result-report ownership policy:

- B9 (`b9_ui_ssr_web`) is retired from the orchestrator; its archived sources may remain present.
- Generated `b*` reports remain untracked runner-owned artifacts unless explicitly published as canonical pairs by a coordinated reference run.
- Repository Git ignore rules do not hide benchmark result paths; machine-local excludes do not affect this check.
- The post-flight commit gate excludes untracked `benchmarks/**/results.*` artifacts from auto-commit.
- The canonical `cross_lang` reports remain tracked baselines.

Regression cases use temporary Git repositories to check staged canonical
publication, global/local excludes, and root/nested repository ignore rules.

Run from any working directory:

```sh
python3 -B tests/dwu/024/run_tests.py
```
