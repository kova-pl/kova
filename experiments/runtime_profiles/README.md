# Runtime 观测构建档位与压力对照实验（KOV-389）

本目录提供 `KOV-389` 的预登记实验清单（`manifest.json`）与可复现对比脚本（`run.py`），直接复用现有 `src/runtime/rt_obs_stub.c` 与 E16 / `KOV-320` 指标口径，不引入第二套基准测试框架，也不修改 `CMakeLists.txt` 或生产运行时源码。

## 文件说明

- `manifest.json`：预登记构建档位（`minimal` / `production` + 可选编译能力 `inspectable`）、运行期采集等级（`baseline` / `targeted` / `capture`）、样本量与停止条件、5 项组合静态预算上界，以及待 `KOV-295` / `KOV-396` / `KOV-398` 补齐数据的配置模板。
- `run.py`：在仓库外临时可执行目录编译链接 `src/runtime/rt_obs_stub.c`，运行 7 组对照（关闭态、基础常驻闲置态、有界概览轮询态、未命中风暴、慢消费者丢包、采集器断联退化、合法最大 32 指令计划），同时按 `KOV-320` 口径采集目标文件 `.text` 体积、编译耗时、子进程最大 RSS 与输出 inode 数量。

## 复现命令

```bash
python3 experiments/runtime_profiles/run.py
```

若宿主机 `/tmp` 挂载为 `noexec`，可通过 `--scratch-dir` 指定具备执行权限的仓库外临时目录，并通过 `--out` 导出原始 JSON：

```bash
python3 experiments/runtime_profiles/run.py --scratch-dir /var/tmp --out /var/tmp/kov389_report.json
```

## 关键不变量检查

`run.py` 在每一轮重复实验中强制核对 `owner_cleanup_preserved == true`：无论处于 `capture_miss_storm`、`capture_slow_reader`、`capture_collector_disconnected` 还是 `capture_max_legal_plan_32_insns`，预算耗尽或环形缓冲满仅影响观测计数（`dropped` / `throttled` / `KEEL_OBS_PARTIAL`），模拟业务槽位的 `owner`、代数与析构清理次数必须 100% 完整保留。
