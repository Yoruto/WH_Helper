# v0.1 发布前复审整改与验收

> **规范修订说明（V01-AUTO-RECOVERY）**：根据 [自动运行能力重建方案](automatic-runtime-recovery.md)，撤销本文中“无差别全局隔离（所有 UNKNOWN/超时一律全局暂停 Bridge）”、“自动核对成功后仍强制人工点击解除暂停”及“所有账户字段一次性完整才允许启动引擎”的要求；保留发送边界前持久化、防重复报单、正确账户校验及真实交易事实核对等必要安全约束。

状态：待实现、待回归、待现场验收（本文不是修复完成报告）。
审查基线：[c0db8f8](https://github.com/Yoruto/WH_Helper/commit/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0)，2026-12-18。
关联：[开发规范](README.md)、[运行时](runtime.md)、[Bridge 恢复](bridge-recovery.md)、[原验收矩阵](delivery-testing.md)。

## 1. 范围与裁决

本次整合两轮内部审核及外部审核 AUD-01～19 的复审。以固定基线源码为事实依据；外部报告正文未获完整授权读取，AUD 编号来自已读取目录和原始论证，不将外部测试结果视为独立验收。本文补充 M1～M4，不另设架构重构阶段。若与旧规范在发送后的**同一意图自动重试**或干运行语义上冲突，以本文较保守的整改要求为准。

保持单机、单个 WH6 模拟账户、独立工作台、独立策略内核和 Bridge、CTP 只读行情。允许鼠标/键盘偶发干扰后的有限恢复；不支持正式账户。不得为精简而删除已明确需要的功能。禁止新增通用工作流、事件总线、数据库、多账户框架、AI 异常操作。优先复用现有方法并增加针对性测试。

| ID | 优先级 | 任务 | 来源 |
| --- | --- | --- | --- |
| FIX-R01 | 发布阻塞 | 统一下单结果与发送边界 | AUD-01、03 |
| FIX-R02 | 发布阻塞 | 撤单结果、目标复核与暂停一致性 | AUD-04、05 |
| FIX-R03 | 发布阻塞 | 停止策略对全部自动交易路径生效 | AUD-10 |
| FIX-R04 | 发布阻塞（若保留可调用 dry_run） | 非发送模式语义收口 | AUD-02、07 |
| FIX-R05 | 发布阻塞（实际行为验收） | 平仓选中行及真实 UI 干扰验证 | AUD-08 |
| FIX-R06 | 低成本修正 | 未知弹窗、退出、锁、保存异常、行情诊断 | AUD-06、09、11、12、14 |
| FIX-R07 | 低成本修正 | Mock 与 WH6 状态隔离 | 内部审核 |
| GATE-R08 | 发布阻塞（测试优先） | Windows 便携包实际行情、严格策略对照与模拟交易 | 内部审核 |

## 2. FIX-R01：下单结果与发送边界

**证据**：基线 [executor.py:1351–1404](https://github.com/Yoruto/WH_Helper/blob/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0/src/bridges/wh6/executor.py#L1351-L1404) 超时可返回 ORDER:已发:；[S08 对账出口](https://github.com/Yoruto/WH_Helper/blob/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0/src/bridges/wh6/executor.py#L2129-L2166) 未检查合同号；[status.py](../../src/bridges/wh6/status.py) 解析为 SUBMITTED；[runner.py:527–556](https://github.com/Yoruto/WH_Helper/blob/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0/src/strategy_core/runtime/runner.py#L527-L556) 可写入 CALL_RETURNED / ALIVE 且 order_id 为空。另 [executor.py:2050–2102](https://github.com/Yoruto/WH_Helper/blob/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0/src/bridges/wh6/executor.py#L2050-L2102) 在确认框不符后清除 ctx.send_possible 并重跑；单次无新增行并不能排除迟到回报。

**最小整改**：
- 合并或复用 S07 无确认框和 S08 正常确认的结果判定；唯一关联且合同号非空才能作为确定的活动委托。无合同号、多个候选、未知状态、读取失败均返回 UNKNOWN，保留原 client_order_id、基线及 pending 责任。明确且可关联的拒绝证据仍可判 REJECTED，不强制要求拒单有合同号。禁止将未知状态或缺失标识误当成交。
- Bridge 映射再做必要的防御性校验，UNKNOWN 返回与越界异常走一致隔离处理；复用现有 recovery 状态，不只设置 reconcile_required 而漏 paused。不得读到列表即自动解除；核对原委托/成交/持仓后按现有明确解除流程操作。
- S01–S06 保留继续、回退、重启和共同时间预算；首次可能发送点击前同步持久化 SEND_POSSIBLE，失败不点击。S07 异常后同一操作不自动返回准备阶段，不清除 send_possible 来重试，不覆盖首次发送基线。正常 S07 确认属于本次操作且字段一致时仍允许 S08 确认一次。
- 若能够满足现有明确未发送白名单（归属本次的确认框成功取消、关闭且基线核对，或明确的本次前置拒绝且基线核对），返回该结果给 Core；是否再发由后续新鲜策略条件决定，不由 Executor 重放旧意图。任何证据有歧义或可能迟到，则保留 UNKNOWN 并暂停；单次空表或缺少确认框不算未发送。保持 Core 单写者，不新增持久化层。

```mermaid
flowchart TD
  A[S01-S06 准备与整体回读] --> B{字段与许可有效}
  B -->|否 尚未发送| A
  B -->|是| C[Core 落盘 SEND_POSSIBLE]
  C -->|失败| D[中止 不点击]
  C -->|成功| E[S07 首次可能发送]
  E --> F{本次确认框有效}
  F -->|是| G[S08 确认至多一次]
  F -->|否或异常| H[S09 核对实际结果]
  G --> H
  H --> I{证据}
  I -->|明确已发送或终态| J[返回事实]
  I -->|明确未发送| K[返回 Core 重新评估]
  I -->|不确定| L[UNKNOWN 保留责任并暂停]
```

**验收**：S07/S08 分别注入空合同号后迟到 ID、多个匹配、拒绝、无确认框、确认框不符且迟到委托。断言对账不误绑、同一意图边界回调及首次交易点击至多一次、确认按钮至多一次、UNKNOWN 不清 pending、不重复下单。重启保留待核对责任；明确未发送路径也不得由 Executor 重报。覆盖 R10/R11/R16/R18。

## 3. FIX-R02：撤单结果和安全边界

**证据**：[bridge.py:930–985](https://github.com/Yoruto/WH_Helper/blob/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0/src/bridges/wh6/bridge.py#L930-L985) 越界异常仅设 in_flight_uncertain/reconcile_required，且普通 UNKNOWN 结果未统一暂停；[executor.py:2310–2447](https://github.com/Yoruto/WH_Helper/blob/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0/src/bridges/wh6/executor.py#L2310-L2447) 选中行不可读时放行、取消对话框后未复核即返回 definitely_not_sent=True。

**最小整改**：
- 复用既有隔离方法：越界异常或真正不确定的撤单结果设置 paused、requires_manual、reconcile_required 等一致状态和原因；明确 CANCEL_REQUESTED/仍待回报且可关联的正常在途撤单不要误作终态或一律暂停。
- 点击前读取目标选中行合同号，无法核实则有限重选或中止；不能因为 UIA 读不到就默认正确，必要时用现有可定向控件读取方案。确认框核对目标身份；确认至多一次。
- 取消/不匹配确认框后，核对窗口关闭及原订单状态、累计成交；无法确认则 UNKNOWN，禁止声称 definitely_not_sent 或已撤销。撤单的责任与原订单标识保持关联，不额外发明撤单数据库。
- 核查 Core 在途撤单状态的落盘与恢复；如果当前实现没有在首次可能撤单前记录责任，则复用现有 pending/cancel 字段及边界前回调实现，不另造状态机。持久化失败不点击。后续协调实际订单终态、迟到成交及累计成交，禁止因失败盲目重复撤单。

**验收**：错误/不可读选中行不点击；取消框关闭失败、越界异常、迟到部分成交、已全成、已撤、正常 CANCEL_REQUESTED、无确认框及读表失败；断言未确认时不释放责任、暂停可见、累计量不重复/回退，恢复后不盲目重撤。覆盖 R14/R16/R19。

## 4. FIX-R03：停止策略执行许可

**证据**：[runner.py:1700–1745](https://github.com/Yoruto/WH_Helper/blob/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0/src/strategy_core/runtime/runner.py#L1700-L1745) Tick 分支传递许可，due_contracts 漏传；[_dispatch_close:761–828](https://github.com/Yoruto/WH_Helper/blob/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0/src/strategy_core/runtime/runner.py#L761-L828) 同样漏传；[自动撤单:1005–1050](https://github.com/Yoruto/WH_Helper/blob/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0/src/strategy_core/runtime/runner.py#L1005-L1050) 无对应门禁。

遵循 runtime.md：用户停止后不再主动开仓、平仓或撤单，不隐式强平，也不保证保护继续运行；提示持仓/委托仍存在。已越界操作完成事实核对，不中断或重报，不因停机将其视为未发送。

**最小整改**：从 EngineWorker 的已有许可传递至 run_once 的 Tick 和时钟分支、所有 _dispatch_close 调用及自动撤单；在各操作首次可能发送前检查（长时间准备、局部恢复和分腿执行均需重新检查）。已进入正常确认流程时仅完成当前操作的安全收尾，不能开启新意图。保留停止后显式人工报撤单的既有独立入口，不误套自动策略的 stop_flag。停止、关闭窗口或重启均不得启动第二发送者。

**验收**：开仓、Tick 平仓、无 Tick 定时平仓、自动撤单、分腿、准备时停止、落盘前停止及已越界时停止；断言停止后不产生新的交易点击，已发送责任仍协调，且未停止时原有策略行为不变。覆盖 R13/R18，增加平仓/撤单门禁回归。

## 5. FIX-R04：dry_run 语义

**证据**：[executor.py:1925–1940](https://github.com/Yoruto/WH_Helper/blob/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0/src/bridges/wh6/executor.py#L1925-L1940)、[2352–2433](https://github.com/Yoruto/WH_Helper/blob/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0/src/bridges/wh6/executor.py#L2352-L2433)：dry_run 在真实点击之后才取消确认框，免确认模式下可能已发出模拟交易。

优先确认调用方（脚本、测试及工作台）：如果正式路径不需要 WH6 dry_run，就删除/禁用该入口，离线策略使用 Mock，实际 UI 操作使用明确的 WH6 模拟账户；不要求为了删除参数而大范围破坏现有测试。如果保留 dry_run，必须在任何可能发单/撤单的点击之前结束，不落盘 SEND_POSSIBLE，不把检查通过伪装为 CANCELED/FILLED 或已完成交易；调用方明确区分诊断与执行，不进入真实订单状态生命周期。默认 dry_run=False 本身不是缺陷：维持工作台人工启动策略、模拟身份校验、禁止正式账户，不新增重复解锁按钮。

**验收**：免确认模拟路径注入；dry_run 不触发任何可能交易的按钮、边界回调、实际委托或 Core 交易状态修改；Mock 离线验证仍可执行；默认启动仅显示工作台，不自动交易。

## 6. FIX-R05：平仓行与实际 WH6 现场验证

基线 [executor.py:1442–1527](https://github.com/Yoruto/WH_Helper/blob/c0db8f8ff9a7c120c6a10d2bb813e719ecb632c0/src/bridges/wh6/executor.py#L1442-L1527) 的 S06 仅检查目标持仓存在，未核实 S05 选中的行。原规范本已要求目标行校验。先确认目标版本 WH6 按钮是否依赖高亮行，以及选择变化是否改变合约、方向、数量或路由；若依赖，必须在 S06/点击前验证实际选中行、可平数量及现有终端路由，读取不明确不放行。若现场能证明按钮不依赖高亮行，则保留可复现证据，继续验证实际交易字段，无需另造选中行框架。

现场覆盖：合约被 Delete 删除、手数修改、焦点转移、平仓选中行变化、已知/未知弹窗、确认框出现或消失。有限恢复后准确执行一次，或在无法确定时停止并核对；不得为了测试接入正式账户。R02～R05、R07～R12、R14/R15/R19 按已有验收矩阵执行。

## 7. FIX-R06：低成本稳定性与诊断

| 子项 | 证据与最小实现 | 验收 |
| --- | --- | --- |
| R06-a AUD-06 | engine_controller.py:307–352：两个 QThread 均退出而 disconnect=False 时无 finished 信号触发重试。使用现有 Qt 定时机制有界重试关闭；仍失败则明确提示并允许人工重试，保留引用，不强杀线程 | 仅 Bridge 超时随后恢复可关窗；持续失败不假报退出、不新启动 |
| R06-b AUD-09 | executor.py S07/S09：UNKNOWN 弹窗未及时记录。复用 PopupGuard BLOCK_AND_ALERT，记录非敏感标题/原因；边界后按 UNKNOWN 协调，不点击未知窗口 | 未知弹窗不确认、不误判拒绝，工作台告警 |
| R06-c AUD-11 | bridge.py:986–1005：watchlist 使用无界锁。复用有界锁及现有 watchdog/隔离策略；不为只读缓存增加重型恢复 | 锁被占用可有界返回；正常同步不受影响 |
| R06-d AUD-12 | runner.py:687–691：发单后 store.save 异常被吞；step 末尾另有保存，不保证成功。记录可见错误、保留 pending，阻止后续不安全发送，直到可靠保存并核对；不要把发送后失败映射为未发送 | 注入发送前/后写失败，前者不点击、后者不重报且告警；恢复写盘后核对 |
| R06-e AUD-14 | ctp_market.py:341：stderr=DEVNULL。优先复用本地日志，保留有界可诊断信息；如果用 PIPE 必须持续消费，禁止新增堵塞点；不记录凭证 | 子进程异常能定位原因，正常 IPC 不阻塞 |

保持已有 JSON replace 和 Core 单写者；不为假设的并发写或断电场景全面改造 StateStore。发送前落盘失败不得继续；如现场有 Windows 文件占用，针对性短退避且不得跨过发送许可/截止点。

## 8. FIX-R07：状态隔离与配置约束

默认 runtime.json state_file 指向 .local/wh6-bridge/state.json，--bridge mock 未同步改变。按实际 Bridge 隔离默认路径，Mock 使用 .local/mock-bridge/state.json 或显式临时文件；测试注入路径仍可用但不得默认复用 WH6。工作台展示、删除合约检查、runner 与重启读取采用同一已解析路径。切换 Bridge 不迁移或覆盖真实状态，旧线程退出后才切换。验收：Mock 启动/运行/停止后 WH6 状态文件内容不变，切回 WH6 仍恢复原状态。

日夜盘配置不强制合并：正式运行固定使用同一清单；若需要实际切换，先检查旧清单之外的活动持仓/挂单/未确认状态，存在则拒绝启动或保留管理；不能只凭空状态推断无实际委托。仅测试预设且确认空仓/无挂单时允许切换。混合 trade 覆盖、旧格式兼容、硬编码路径扫描不扩大整改，正式发行配置遵循单一参数来源，打包时人工核查实际内容。

## 9. 暂不实施的建议与复审追踪

| AUD | 裁决 |
| --- | --- |
| 01、03 | R01 |
| 02、07 | R04；不把默认非 dry_run 当缺陷 |
| 04、05 | R02 |
| 06、09、11、12、14 | R06；06 非不可恢复的线程死锁，按退出缺口修复 |
| 08 | R05；根据现场事实确认 |
| 10 | R03；扩大到全部自动平仓/撤单 |
| 13 | 不全面重写持久化；仅关键边界的实际问题纳入 R02/R06 |
| 15 | 先测 UI 卡顿/延迟/锁竞争，未证明瓶颈不增加缓存 |
| 16 | 不为行数拆分 Executor，仅消除造成缺陷的重复结果判断 |
| 17 | 不全面替换 assert 或重构包；若跨平台测试因 Windows 测试归类失败，最小隔离或移入现有桥接测试，报告跳过原因 |
| 18 | 无实测依赖/体积问题不裁剪；打包失败再处理实际依赖 |
| 19 | 保持两项目独立，不抽共享包；固定参考版本及严格对照 |

## 10. 发布门槛及实施顺序

详见 [复审回归与发布清单](review-release-checklist.md)。优先 R01～R04，再 R05～R07 和候选包现场验证。可以提前打候选包以发现环境问题，不新增 RC 版本规划；所有阻塞项关闭且原发布门槛通过后才发布 v0.1.0。低成本改进若经复现证明影响实际启动/交易/安全退出，则升级为阻塞；否则可明确记录暂缓原因，不因理论风险无限扩张。
