# 历史评测数据（归档）

这里存放的是 Harbor / Terminal-Bench / SWE-bench 的评测数据与任务集：

- `analysis/`：人工评测分析报告
- `records/`：评测记录（原 `python -m agent_runtime.harness record` 的输出）
- `swe_bench/`：SWE-bench 任务集与数据集构建脚本
- `terminal_bench/`：Terminal-Bench 任务清单

**这些文件是历史记录，不再使用，不再更新，仅作归档。**

当前代码不再读取它们；运行时（`webui` / CLI）只使用 `harnesses/` 下的 harness。
