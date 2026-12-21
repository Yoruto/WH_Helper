# WH_Helper 项目交接

## 启动与开发环境

- **源码开发入口（Python ≥ 3.11）**：
  ```powershell
  $env:PYTHONPATH = "src"
  python -X utf8 scripts/run_wh6_workbench.py
  ```
  常用选项：`--config <路径>`、`--symbols config/symbols_night.json`、`--bridge mock`、`--pid <PID>`、`--auto-start`。
- **便携版 / 安装版**：双击 `WH_Helper.exe`。程序默认不自动开启策略交易，需核对账户状态后再点击「启动策略」。
- 完整依赖见 [pyproject.toml](../pyproject.toml) 与 [release/requirements-portable.lock](../release/requirements-portable.lock)。

## 按任务定位

| 任务 | 业务合同与工作入口 |
| --- | --- |
| 设计方案与模块边界 | [架构](architecture.md) · [开发规范](../AGENTS.md) |
| 运行时、自动连接、心跳与恢复 | [运行时](runtime.md) · [自动运行能力重建方案](v0.1/automatic-runtime-recovery.md) |
| WH6 UI 分步恢复与现场控件 | [Bridge 自恢复](v0.1/bridge-recovery.md) · [WH6 操作手册](wh6-operation-manual.md) · [UI 空间树](wh6-ui-tree.md) |
| DSV 策略规则与 OnlineTrader 对齐 | [策略](strategy.md) |
| PySide6 工作台与合约编辑/导入导出 | [工作台](workbench.md) |
| 拆分配置、凭证与状态持久化 | [存储与配置](storage.md) |
| 回归测试与独立验收 | [测试与验收](testing.md) · [复审回归与发布清单](v0.1/review-release-checklist.md) |
| 便携打包、安装器与交付审计 | [交付与打包](delivery.md) |
| 现场故障、弹窗采样与日志排查 | [诊断与排障](diagnostics.md) · [WH6 探测器](../tools/wh6_inspector/README.md) |

## 未决事项

- **完整日盘 + 夜盘实机浸泡验收**：提交 `6d48e96` 已落地 V01-AUTO-RECOVERY 与夜盘缺陷修复，`v0.2` 修复已推进至 `28c7c4d`；`2026-12-21` 上午已完成 72 分钟 WH6 模拟盘实测（`soak_02`，新增 `87` 笔成交、`0` `STATE_DRIFT`），待 `13:30` 下午盘继续复验 `S05_ACTION` 持仓行重置价格修复、`S07_CONFIRM` 确认弹窗提速修复，以及 `SHFE.au2702` 上午收盘边界 `UNKNOWN` 自动协调与 `UNKNOWN_NO_ORDER_ID`（82 次）根因排查（清单见 [review-release-checklist.md](v0.1/review-release-checklist.md) 与 [automatic-runtime-recovery.md §11](v0.1/automatic-runtime-recovery.md#11-测试矩阵与验收标准)）。
- **可选同账户只读查询 API 评估**：当前 CTP Worker 仅创建 `MdApi`；若模拟柜台支持同账户只读查询且验证一致性无冲突，再考虑作为补充核对来源。
- **安装器与凭证管理**：`release/WH_Helper.iss` 已就绪，需确认发布时是否默认内置模拟凭证及对应的私有分发渠道约束。
- **v0.1 文档整合**：已删除/合并与顶层文档重复的 `docs/v0.1/{architecture,runtime,delivery-testing,review-remediation}.md`，现行规范统一以 `docs/*.md`、`docs/v0.1/automatic-runtime-recovery.md`、`docs/v0.1/bridge-recovery.md` 与 `docs/v0.1/review-release-checklist.md` 为准。

## 核实版本与交付状态

源码以 `git rev-parse HEAD` 与 `git status --short` 确认提交和未提交差异。便携包构建元数据保存在 `_internal/build_info.json`（含 `version`、`commit`、`built_at`），参考 OnlineTrader 基线 SHA 记录在 [release/build_portable.py](../release/build_portable.py) 中。交付制品时核对 ZIP 内容、安装器、SHA-256 校验文件以及对应测试/验收记录。
