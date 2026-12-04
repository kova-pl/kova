# C1 既有标量探针预算、并发与未命中成本实验（KOV-387）

本目录提供针对固定合流基线 `8bea5cd6179acd7510cce291e7e3dad055606f1b` 中 `src/runtime/rt_obs_stub.c`（32 指令无指针标量 VM、单详细租约与三层预算账本）的独立 C11/C++23 实测 Harness，不修改顶层 `CMakeLists.txt` 或任何在途运行时实现。

## 文件说明

- `cases.json`：实验前锁定的分片数、Ring 容量、尝试额度、配对样本数、输出体积硬顶与裁决阈值；
- `harness.cpp`：直接调用 `keel_obs_init`、`keel_obs_emit`、`keel_obs_request`、`keel_obs_health` 与 `keel_obs_pred_verify` 的配对基准与安全反例校验器；
- `run.py`：独立编译并运行 `rt_obs_stub.c + harness.cpp`，输出带工具链与环境元数据的 JSON 结果；
- 完整分析报告与移交 `KOV-390` 的结论见 `docs/experiments/obs_capture_c1_results.md`。

## 复现命令

```bash
python3 experiments/obs_capture/c1_scalar_baseline/run.py
```
