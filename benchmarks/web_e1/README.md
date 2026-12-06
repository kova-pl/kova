# Web E1 三模式四夹具与性能预算基线（KOV-715）

本套件在复用 `benchmarks/b9_ui_ssr_web` 与 `benchmarks/b11_wasm_runtime` 度量准则的基础上，建立面向 `SSG / SSR / SPA` 三种渲染模式与四类典型负载的统一实验室基准与预算校验：

1. `f1_article_ssg`：纯静态文章页（零客户端初始 JS，被动浏览会话 `INP` 显式记为 `null` 而非 `0ms`）。
2. `f2_personalized_mixed_ssr`：静态壳 + 个性化请求状态快照 + 渐进接管交互。
3. `f3_editor_workbench_spa`：常驻 Web SPA 编辑工作台，并与非 Web 原生 SPA 状态机做 SHA-256 语义对齐。
4. `f4_heavy_compute_wasm`：按需加载 `wasm32` 数值计算核与画布工作台。

## 复跑命令

```sh
python3 benchmarks/web_e1/run_e1_baseline.py --rounds 30 --seed 20261206 --out-json /tmp/web_e1_report.json
python3 -m unittest discover -s tests/web_kova -p 'test_web_e1_*.py' -v
```
