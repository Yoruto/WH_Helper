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
| v0.7 DeepSeek 自治运维（M1–M4 已落地，M5 验收） | [v0.7 自治运维规范](v0.7/deepseek-autonomy.md) · [v0.6.0 自动更新与 AI 基线](v0.6.0/auto-update-and-ai-supervisor.md) |
| v0.5.0 工程瘦身（已落地归档） | [实施总览](v0.5.0/README.md) · [首批清理清单](v0.5.0/S01-unused-code.md) · [验收与复现](v0.5.0/acceptance.md) |
| v0.4.0 执行一致性审查（根因修复已实施，待实机验收） | [审查证据](v0.4.0/README.md) · [修复建议](v0.4.0/remediation.md) · [复现与验收](v0.4.0/acceptance.md) |
| v0.3.1 修复计划（核心修复已合入） | [实施顺序与范围](v0.3.1/README.md) · [交易执行](v0.3.1/M1-runtime.md) · [账户与配置](v0.3.1/M2-recovery.md) · [验收](v0.3.1/M3-acceptance.md) |
| 运行时、自动连接、心跳与恢复 | [运行时](runtime.md) · [自动运行能力重建方案](v0.1/automatic-runtime-recovery.md) |
| WH6 UI 分步恢复与现场控件 | [Bridge 自恢复](v0.1/bridge-recovery.md) · [WH6 操作手册](wh6-operation-manual.md) · [UI 空间树](wh6-ui-tree.md) |
| DSV 策略规则与 OnlineTrader 对齐 | [策略](strategy.md) |
| PySide6 工作台与合约编辑/导入导出 | [工作台](workbench.md) |
| 拆分配置、凭证与状态持久化 | [存储与配置](storage.md) |
| 回归测试与独立验收 | [测试与验收](testing.md) · [复审回归与发布清单](v0.1/review-release-checklist.md) |
| 绿色免安装包、便携打包与交付审计 | [交付与打包](delivery.md) |
| 现场故障、弹窗采样与日志排查 | [诊断与排障](diagnostics.md) · [WH6 探测器](../tools/wh6_inspector/README.md) |

## 未决事项

- **OnlineTrader 对齐改造实机复验与夜盘浸泡**：`2026-12-21` 全天已完成 WH6 模拟盘实测（上午 `10:18–11:30` 基于 `28c7c4d`；下午 `13:36–15:00:47` 基于 `c09d3a2`）。下午盘已验证 `CONFIRMED_NO_DIALOG` `128/128`（100%）、交易时段 `UNKNOWN_NO_ORDER_ID` `0`、`S04_PRICE:PRICE_DRIFT:actual='对手价'` `0`、`STATE_DRIFT` `0`（仅 `15:00:30` 闭市后 `al2702` 平仓有 1 次）；但暴露出 `au2702` 未确认 `UNKNOWN` 冻结全下午及 `sc2702` 孤立 `LONG×1`（`2L3H736029`）未自动收敛。当前工作树已按 OnlineTrader（`dde3f10`）落地 `local_ttl_expiry` + `CONVERGE_EXCESS_POS` + `SCHEDULED_CLOSE` 优先调度 + `native_offset="OPEN"` 修复，待完成**带新代码实机复验**（含可见确认弹窗点击路径）与完整夜盘浸泡（清单见 [review-release-checklist.md](v0.1/review-release-checklist.md) 与 [automatic-runtime-recovery.md §11](v0.1/automatic-runtime-recovery.md#11-测试矩阵与验收标准)）。
- **可选同账户只读查询 API 评估**：当前 CTP Worker 仅创建 `MdApi`；若模拟柜台支持同账户只读查询且验证一致性无冲突，再考虑作为补充核对来源。
- **默认客户交付物切换为完整绿色包**：已新增 `release/build_green.py` 与 `release/requirements-green.lock`，默认交付物统一为 `dist/WH_Helper_v<version>-green-with-sim-account.zip`（官方 Python Embeddable + 精简依赖 + 默认配置 + WH6 模拟版默认账号，无自编译 EXE / 无 `使用说明.txt` / 无 `排查故障.bat`）；`release/build_portable.py` 保留用于脱敏 PyInstaller 便携包，`release/WH_Helper.iss` 保留为备选。`config/runtime.json` 本地开发路径已清理（`exe_path` 为空），待授权正式出包并在干净 Windows 环境完成解压实测。
- **v0.1 文档整合**：已删除/合并与顶层文档重复的 `docs/v0.1/{architecture,runtime,delivery-testing,review-remediation}.md`，现行规范统一以 `docs/*.md`、`docs/v0.1/automatic-runtime-recovery.md`、`docs/v0.1/bridge-recovery.md` 与 `docs/v0.1/review-release-checklist.md` 为准。

## 核实版本与交付状态

源码以 `git rev-parse HEAD` 与 `git status --short` 确认提交和未提交差异。构建元数据保存在绿色包根目录 `build_info.json`（或 PyInstaller 便携包 `_internal/build_info.json`），含 `version`、`commit`、`built_at`，参考 OnlineTrader 基线 SHA 记录在 [release/build_portable.py](../release/build_portable.py) 中。交付制品时核对 ZIP 内容、SHA-256 校验文件以及对应测试/验收记录。
