# WH_Helper 开发规范

WH_Helper 是独立的 Windows 文华财经 6（WH6）模拟交易工作台项目。策略语义参考 OnlineTrader（基线 SHA 见 [release/build_portable.py](release/build_portable.py) 中 `ONLINE_TRADER_REF_SHA`），严禁将开发机私有路径、`.local/` 凭据或实盘账户配置提交到仓库或打入便携包。

> [!IMPORTANT]
> **当前最高优先级行为合同**：在用户明确启动策略后的无人值守连续运行、自动连接与心跳、自动数据查询及常见故障自动恢复，以 [docs/v0.1/automatic-runtime-recovery.md](docs/v0.1/automatic-runtime-recovery.md)（已于提交 `6d48e96` 落地）为准。

---

## 1. 运行路径

- **默认生产路径（WH6 模拟版）**：源码 `python -X utf8 scripts/run_wh6_workbench.py` 或便携版双击 `WH_Helper.exe`。默认读取 `config/runtime.json`，连接 CTP 只读行情（`--ctp-worker` 子进程）与文华财经 6 模拟终端（`bridges/wh6/`）。
- **离线诊断路径（Mock）**：显式传入 `--bridge mock`，使用 `bridges/mock/` 与独立隔离的状态文件（`.local/mock-bridge/state.json`），严禁与 `wh6` 状态文件混用。
- **CLI 与探测脚本**：`scripts/run_wh6_sim.py` 与 `scripts/probe_wh6_fast_input.py` 仅用于命令行调试与控件探测。

---

## 2. 按任务定位文档与源码

| 任务类型 | 必读文档 | 说明 |
| --- | --- | --- |
| 项目交接与全局上手 | [HANDOVER.md](docs/HANDOVER.md) | 启动入口、任务导航、未决事项与版本核实 |
| 架构与模块边界 | [architecture.md](docs/architecture.md) | 分层结构、模块入口与禁止越权边界 |
| 运行时、恢复与执行 | [runtime.md](docs/runtime.md) · [automatic-runtime-recovery.md](docs/v0.1/automatic-runtime-recovery.md) | 心跳/重连、三类超时、`UNKNOWN` 自动协调、非阻塞策略 |
| WH6 UI 自恢复与控件 | [bridge-recovery.md](docs/v0.1/bridge-recovery.md) · [wh6-operation-manual.md](docs/wh6-operation-manual.md) · [wh6-ui-tree.md](docs/wh6-ui-tree.md) | 分步恢复、发送边界、PopupGuard 与现场控件 |
| DSV 策略规则与参数 | [strategy.md](docs/strategy.md) | 规则模块、参数基准、交易时段与 OnlineTrader 对齐 |
| PySide6 工作台与合约编辑 | [workbench.md](docs/workbench.md) | Shell/Service/View 分层、`view_state`、`symbol_io` |
| 配置、路径、凭证与状态 | [storage.md](docs/storage.md) | App Root 锚定、拆分配置、单写者 `StateStore` |
| 测试与验收 | [testing.md](docs/testing.md) · [review-release-checklist.md](docs/v0.1/review-release-checklist.md) | 编译检查、回归矩阵、差分测试与实机验收 |
| 打包与交付 | [delivery.md](docs/delivery.md) | 便携打包、Inno Setup 安装器、审计与自检 |
| 诊断与排障 | [diagnostics.md](docs/diagnostics.md) · [tools/wh6_inspector/README.md](tools/wh6_inspector/README.md) | 日志、控件探测、弹窗采样与故障排查链路 |

> [!IMPORTANT]
> 若发现文档合同与当前源码冲突，立即标记 `CONFLICT / NEEDS_REVIEW`，不得静默采用旧结论或通过改文档掩盖源码缺陷。

---

## 3. 交易业务与安全红线

1. **仅限 WH6 模拟版**：`WH_Helper` 只支持文华财经 6（WH6）模拟版终端，强制校验模拟身份与已绑定模拟账号；严禁接入实盘账户或绕过验证码/服务端认证。
2. **用户启动授权与连接准备分离**：启动工作台默认不开启策略交易；用户主动停止或关闭软件后，心跳可维持只读状态，但不得自动重新授权报撤单。
3. **单终端串行 UI 操作与只读行情隔离**：
   - 同一 WH6 终端在任一时刻最多执行一个可能操作交易 UI 的动作；超时不是旧操作已结束的证据。
   - CTP 行情子进程（`--ctp-worker`，`src/strategy_core/market/ctp_worker.py`）仅创建 `MdApi`，严禁创建 `TraderApi`、严禁下单或访问交易状态。
4. **三类操作超时分级与 `UNKNOWN` 铁律（含 OnlineTrader 对齐修订）**：
   - 只读查询超时：标记暂不可用并恢复读取，**严禁生成交易 `UNKNOWN`**，也不得清除已有未知责任。
   - 明确尚未越过发送边界：有限重试/回退或放弃本次意图，不生成 `UNKNOWN`。
   - 已越过或无法确定是否越过发送边界：持久化保留本次 `pending_order` 责任并持续自动查询协调，**严禁盲目重放原意图**。
   - **短 TTL 释放与防重冷却（对齐 OnlineTrader `dde3f10`）**：仅当 `pending_order` **无已绑定真实 `order_id`**、无多候选歧义且在新鲜完整快照中仍不可见时，才在短 TTL 后以 `local_ttl_expiry=True` 归档（未确认 `UNKNOWN`/`SEND_POSSIBLE`/减仓 `8s`，未确认 `CALL_RETURNED OPEN` `30s`），并进入防重冷却（`OPEN` `60s` / `REDUCE` `8s`）；**严禁伪造 `DEFINITELY_NOT_SENT`**。已绑定真实 `order_id` 的委托不得 TTL 释放（须走撤单/终态对账）。若已归档记录后续出现迟到委托或成交，立即撤销 `local_ttl_expiry` 重绑，对迟到 `OPEN` 置 `day_stop=True`（禁追开，保留止损/止盈/强平保护）。
   - **目标持仓与事实持仓分离收敛**：WH6 为单账号终端且本工程无人工开仓场景（仅可能存在人工介入平仓）。策略运行且无在途 `pending_order` 时，若事实持仓出现相对策略目标持仓的孤立多余持仓或反向持仓，通过 `CONVERGE_EXCESS_POS` 自动收敛平仓；策略停止时绝不发收敛单。局部合约 `UNKNOWN` 不得无条件冻结其他可安全执行的合约。
5. **`StateStore` 单写者与 Bridge 状态隔离**：`strategy_core` 为策略状态唯一写入者，通过原子写回持久化 `.local/wh6-bridge/state.json`；`mock` 与 `wh6` 状态路径必须隔离；工作台视图与人工入口不得直接覆写 `state.json`。
6. **自动恢复优先（非阻塞原则）**：可自动查询的数据由程序主动查询，可恢复的故障（读取失败、窗口最小化、普通已验证通知弹窗、网络波动等）不得升级为永久人工暂停；只有身份不符、认证失效或确实无法确认的阻断才提示人工介入。
7. **隐私与路径安全**：`.local/` 下的个人凭证（`wh6_credentials.json`、`wh6_credentials_release.json`）、状态文件和日志严禁提交到 Git、严禁打印明文、严禁随脱敏便携包（`WH_Helper_v*-win64.zip` / `WH_Helper_v*-green-win64.zip`）分发；仅面向终端客户私有渠道交付的完整绿色包（`release/build_green.py` -> `WH_Helper_v<version>-green-with-sim-account.zip`）及可选安装器（`release/WH_Helper.iss` -> `WH_Helper_v<version>_Setup.exe`）按 §5.3 约定内置 **WH6 模拟版**默认账号（`wh6_credentials_release.json`）。配置中禁止写入开发机硬编码路径。

---

## 4. 用户授权范围

**无需本次会话额外授权即可执行**：
- 启动并登录现有 Bridge 支持的 **WH6 模拟版**交易终端（`bridges/wh6/`，`mytrader_wh.exe`），仅用于只读查询、控件/UI 探测与状态核验（仍须强制校验模拟身份与已绑定模拟账号，严禁接入实盘或绕过验证码/服务端认证）。

**以下操作均须本次会话用户的明确授权**：
- 在真实/模拟交易终端执行报撤单；
- 改动或删除现有 `.local/` 状态文件以“跳过”未知订单；
- 构建发布包、安装器或对外发布 Release。

---

## 5. 测试与交付约束

### 5.1 日常静态检查

```powershell
$env:PYTHONPATH = "src"
python -X utf8 -m compileall -q src scripts tools tests
python -X utf8 -c "import contracts, strategy_core, bridges.mock, bridges.wh6, workbench; print('OK')"
```

### 5.2 离线回归与独立验收

完整测试矩阵见 [docs/testing.md](docs/testing.md)。离线单测、Mock 仿真与 WH6 模拟盘实机验收必须分别报告，严禁将离线通过混写为实机或最终制品通过。

### 5.3 交付与审计

1. **默认客户交付绿色包（面向电脑新手，解压即用，必带模拟版默认账号，无黑框 `WH_Helper.exe` 启动器）**：
   - 经由 `release/build_green.py`（依赖锁文件 `release/requirements-green.lock` + 官方 Python Windows Embeddable）生成 `dist/WH_Helper_v<version>-green-with-sim-account.zip` 与 `.sha256`；
   - 维持现有扁平根目录结构（`WH_Helper.exe`、`runtime/`、`src/`、`scripts/`、`config/`、`.local/`、`build_info.json`），其中 `WH_Helper.exe` 为 Windows 内置 `csc.exe` 编译的极简无黑框启动器（直接拉起 `runtime\pythonw.exe runtime\launch_green.py`，**保留 `app-green` 轻载荷热更新**，启动阶段自动检查/下载更新并弹出进度条），**不附带** `启动WH_Helper.bat`、`使用说明.txt`、`排查故障.bat` 或 `README.txt`；
   - 构建前强制确认版本号一致、`.local/wh6_credentials_release.json` 存在且含有效字段（**仅限 WH6 模拟版测试账号**，严禁实盘、严禁打印明文、严禁提交到 Git），写入包内 `.local/wh6_credentials.json`，并审计 `.local/` 仅含该文件、无任何状态/日志/备份/缓存与开发机硬编码路径；
   - **默认交付给客户的文件固定为 `dist/WH_Helper_v<version>-green-with-sim-account.zip`**（仅限获准私有渠道分发）；若需无凭证脱敏绿色包，显式传入 `--without-credentials` 输出 `dist/WH_Helper_v<version>-green-win64.zip`。
2. **脱敏 PyInstaller 便携包（无凭证底层包）**必须经由 `release/build_portable.py`，自动执行以下审计：
   - 不含 `.local`、`wh6_credentials.json`、`wh6_credentials_release.json`、`dingtalk.json`、`alerts.json`、`state.json`、`workbench_runtime.log`、`ctp_worker.log`、`crash.log`、其他 `wh6_credentials*.json`（豁免 `wh6_credentials.example.json`）与 `*.bak`；
   - `config/` 五个标准配置文件齐全且无开发机硬编码路径；
   - `_internal/bridges/wh6/ui_tree/wh6_ui_map.json` 与 `_internal/build_info.json` 齐全；
   - 生成 `dist/WH_Helper_v<version>-win64.zip` 与 `.sha256` 校验文件。
3. **可选 Inno Setup 安装器（保留备选，非默认交付）**：若确需安装器，通过 `release/WH_Helper.iss` 生成 `dist/WH_Helper_v<version>_Setup.exe`，同样仅允许内置 `.local/wh6_credentials_release.json`（保留 `onlyifdoesntexist`，升级时不覆盖用户已修改的账号）。
4. **极狐（`jihulab.com`）`app-green` 轻载荷热更新发布**：
   - 构建：`python -X utf8 release/build_green.py --tag v<version> --update-payload-only`；
   - 上传：通过 `python -X utf8 release/publish_update.py --host jihulab.com --project-id 389806 --version <version> --archive dist/WH_Helper_v<version>-app-green.zip --ref main --token-file .local/jihulab_publish_token.txt --publish`；
   - 本机发布写令牌仅保存在已被 `.gitignore` 忽略的 `.local/jihulab_publish_token.txt`（单行纯文本，仅限本项目本机使用），严禁写入受跟踪文件、严禁打印明文、严禁打入任何发布包或安装器。

---

## 6. 编码与架构规范

1. **Python 版本与依赖**：要求 Python ≥ 3.11；核心 `contracts` 与 `strategy_core`（除 `ctp_worker`/`ctp_adapter` 行情依赖外）保持最小依赖。
2. **工作台分层守卫**（由 `tests/workbench/test_architecture_boundaries.py` 强制校验）：
   - `view_state.py`、`reasons.py`、`services/models.py`、`services/config_service.py`、`services/params_schema.py`、`services/account_service.py` 及 `services/symbol_io.py` 严禁导入 `PySide6`。
   - `views/*.py` 保持纯渲染，严禁导入 `bridges`、`contracts`、`strategy_core.state`、`workbench.services`。
3. **语义明确**：严禁混淆 `None`（不可读/未知）、`[]`（已读且为空）、`0` 与 `False`；路径拼接统一通过 `contracts.paths.resolve_app_path()` 锚定到 `app_root()`，不得依赖进程当前工作目录（CWD）。
4. **文档更新要求**：仅当代码修改改变了其他开发者需要遵守的架构合同、业务规则，或改变了用户需要了解的使用/测试/交付方式时，同步更新对应的 `docs/*.md`。
