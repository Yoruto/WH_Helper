# v0.1 复审回归与发布清单

返回 [测试与验收](../testing.md) · [打包与交付](../delivery.md) · [自动运行能力重建方案](automatic-runtime-recovery.md)。

> **发布条件升级（V01-AUTO-RECOVERY）**：除定向回归外，V0.1 发布必须满足连续无人值守运行门槛（两小时模拟盘冒烟 + 完整日盘 + 完整夜盘实机证据、可恢复故障自动自愈无人工干预、与 17 日基准 `3dd304ab` 正常路径耗时无显著退化、与 OnlineTrader 同输入策略一致）。

状态：全部待执行。本文只增补缺陷回归，不替代原 R01～R19 和发布门槛，不代表测试通过。

## 1. 定向回归

| 用例 | 对应修复 | 操作及可核验结果 |
| --- | --- | --- |
| RR01 | FIX-R01 | S07 无确认框、S08 有确认框分别产生无合同号瞬态行：UNKNOWN/保留 pending，不映射为已确认；后续唯一 ID 可协调 |
| RR02 | FIX-R01 | 确认框不匹配、取消成功/失败、委托迟到：同一意图边界回调与首次交易点击最多一次，不重写基线，不误清状态 |
| RR03 | FIX-R01 | 多候选、历史同向单、可关联明确拒绝、正常全成/部分成交：不误绑，正确状态 |
| RR04 | FIX-R02 | 撤单选中行不符/不可读、确认框取消未关闭、越界异常：无错误点击，未知保留责任并暂停；正常已撤/全成/在途状态区别处理 |
| RR05 | FIX-R02 | 撤单前状态保存失败、部分成交后撤单、迟到回报和重启：失败不点击；已越界责任不丢，累计成交不重复 |
| RR06 | FIX-R03 | Tick 开仓/平仓、无 Tick 强平、超时撤单、分腿执行分别在准备后和发送前停止：不新增交易动作；已越界当前操作完成协调 |
| RR07 | FIX-R04 | WH6 dry_run 若仍可调用，注入免确认行为：0 可能交易的点击、0 发送边界回调、0 真实订单状态修改 |
| RR08 | FIX-R05 | WH6 模拟端用户改选持仓行、删合约、改手数/价格、抢焦点：验证正确目标及参数，安全恢复或中止 |
| RR09 | FIX-R06 | 未知弹窗、锁占用、仅 Bridge 断开超时、发送后写盘失败、行情进程异常：有界退出/诊断，未知交易不重报 |
| RR10 | FIX-R07 | Mock 使用默认路径跑完整生命周期并重启，WH6 原状态内容保持不变；切回 WH6 正常读取 |
| RR11 | 配置约束 | 若实际切换日夜盘清单，旧清单未终结委托/持仓/未知状态不可失管；若仅测试预设则记录固定配置/空仓约束 |

优先扩展现有 tests/bridges/test_wh6_operation_recovery.py、tests/test_m1_v01_fixes.py、tests/strategy_core/、tests/workbench/test_services.py、tests/integration/test_workbench_mock.py、tests/test_m4_packaging_and_config.py 等相应测试，不为了编号建立新框架。用 Mock/故障注入精确断言点击次数、状态变化和回调次数，不依赖固定 sleep 证明成功。

## 2. GATE-R08：真实便携包与行情 IPC

基线 release/WH_Helper.spec 设置 console=False；ctp_adapter.py 以同一 exe 的 --ctp-worker 启动子进程，ctp_worker.py 依赖 sys.stdin/stdout。父进程有 PIPE 重定向，不能仅凭源码断言失败，也不能以 monkeypatch sys.frozen 的测试宣称打包通过。

- 使用现有锁定依赖构建 Windows x64 便携包；记录实际 commit、版本、构建环境、依赖版本和包 SHA256。
- 在无开发环境 Python/OnlineTrader 依赖的目标 Windows 环境，从包含中文和空格的解压目录、不同 CWD 运行程序。检查 UI map、配置、CTP 原生库、凭证模板，禁止带入 .local 私人数据或开发机路径。
- 运行实际打包产物：验证 --verify-runtime 可取得结果/错误、--smoke-test 能离线加载；若 GUI 子系统不能输出到控制台，给出简单可读的诊断出口或改构建模式。不得把源代码自检代替 EXE 验收。
- 实际启动 GUI -> CTP worker，确认 INIT、订阅、状态及报价 IPC 通路，观察多条报价进入策略内核；验证 STOP 和异常重连。行情子进程不得提交委托；不使用真实账户。
- 若现有方式有效则不改 IPC；若失败优先采用可用的控制台构建/隐藏子进程窗口或最小独立 worker 构建方式，保持原有协议。不为此引入 Socket/HTTP。

## 3. 严格 OnlineTrader 对照

固定 OnlineTrader 基线 dde3f10148a11b7e8507a871ce0e46f686e1149d，与现有 M3 一致。准备参考仓库及现有 fakedata fixture；在 PowerShell 设置 WH_REQUIRE_PARITY=1、ONLINE_TRADER_ROOT（必要时 ONLINE_TRADER_FIXTURE_DB）。使用仓库现有 unittest/测试入口运行严格 parity 和工作台 E2E；参考仓库/fixture 缺失、SHA 不匹配均不能记为通过。重点验证无 Tick 定时退出、几何过滤、迟滞、夜盘延续、部分成交、撤单、平仓路由和交易日切换。仅修正实际偏差，不扩大策略需求。记录通过/失败/跳过；严格对照项不允许跳过。Linux 可运行的纯逻辑测试与 Windows 专属测试分别报告。

## 4. WH6 模拟现场验收

只允许文华6模拟账户，显式核对进程、账户身份和目标合约；不运行正式账户，不使用实际资金。现场由具备权限的操作者执行最小模拟委托，验证开/平、撤、正常回报、部分成交（可用受控故障注入补足难以现场制造的条件）、恢复及停止策略。重点回归 RR08 和现有 R02～R19 中规定的实机用例；难以制造的场景用受控测试补充并写明局限，不能声称实机通过。核对终端实际委托、成交、持仓与 Core 状态；UNKNOWN 后人工核对再解除暂停；重启不重放旧意图。

## 5. 交付记录与裁决

| 项目 | 结果（待填写） |
| --- | --- |
| 候选 commit / 版本 / 包 SHA256 | 待执行 |
| Python / Windows / WH6 版本 / 测试环境 | 待执行 |
| 定向回归 RR01～RR11 | 待执行 |
| 原回归 R01～R19 与发布门槛 | 待执行 |
| 严格策略对照 / 参考 SHA / fixture | 待执行 |
| 真实 EXE 行情 IPC / 运行路径 / 退出 | 待执行 |
| WH6 模拟现场验收及替代测试说明 | 部分执行（`2026-12-21` 全天，`文华模拟 - 131*****959`）：上午 `10:18–11:30`（`28c7c4d`）+87 成交、`0` `STATE_DRIFT`；下午 `13:36–15:00:47`（`c09d3a2`）+121 成交记录，已实机验证 `CONFIRMED_NO_DIALOG` `128/128`（100%）、交易时段 `UNKNOWN_NO_ORDER_ID` `0`、`S04_PRICE:PRICE_DRIFT:actual='对手价'` `0`、`STATE_DRIFT` `0`；`15:00:30` `al2702` 平仓（`2L3S797768`）后归零；遗留 `au2702` `UNKNOWN` 冻结全下午及 `sc2702` 孤立 `LONG×1`（`2L3H736029`）待新代码实机复验（可见确认弹窗分支因勾选“不再提示”尚未命中） |
| 通过 / 失败 / 跳过、日志及复现步骤 | 离线（`c09d3a2` + 未提交 OnlineTrader 对齐改动）：`compileall` 与导入 `OK`，`pytest -q` 为 `216 passed, 53 subtests passed, 1 failed`（`test_b05_wh6_terminal_fixed_lock_blocks_copied_dir` 因在线工作台持有 `wh6_terminal` 互斥锁）；全套实机夜盘浸泡与真实 EXE IPC 待补齐 |
| 暂缓非阻塞项及理由 | 待执行 |
| 发布裁决 | 未验收 |

发布只以实际证据为准。FIX-R01～R04 与 R05/GATE-R08 的阻塞验收未完成则不发布正式版；其余已确认的实际安全/运行阻塞也必须关闭。本文 PR 只记录整改与验收要求，不修改生产代码、不合并 main、不构建或发布包。
