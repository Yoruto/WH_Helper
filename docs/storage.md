# 配置、路径锚定与状态持久化

核心实现：[src/contracts/paths.py](../src/contracts/paths.py) 与 [src/strategy_core/state/store.py](../src/strategy_core/state/store.py)。

---

## 1. App Root 路径锚定

`app_root()` 的解析顺序（永远不依赖进程当前工作目录 CWD）：
1. 环境变量 `WH_HELPER_ROOT`（便于测试或自定义目录）；
2. 冻结模式（`sys.frozen == True`）：`sys.executable` 所在目录（便携包根目录）；
3. 源码模式：仓库根目录（`src/contracts/paths.py` 向上两级）。

`bundle_root()` 用于定位内部打包资源（如 `wh6_ui_map.json`、`build_info.json`）：冻结模式下为 `sys._MEIPASS`（`_internal/`），源码模式下为 `src/`。所有相对路径统一通过 `resolve_app_path()` 解析，支持含中文与空格的 Windows 路径。

---

## 2. 拆分配置结构（`config/`）

| 文件 | 职责 | 写回方式 |
| --- | --- | --- |
| `config/runtime.json` | 运行环境、`bridge` 类型、`ctp_front`、`broker_id`、`state_file`、WH6 `exe_path` / `credentials_file` / `expected_account` 及 `recovery` 参数 | 运行配置加载/保存 |
| `config/trade.json` | DSV 全局策略参数 | 工作台「保存参数」独立原子写回（tmp + `replace`） |
| `config/symbols.json` | 默认日盘监控合约清单 | 工作台增删改/导入后独立原子写回 |
| `config/symbols_night.json` | 夜盘监控合约清单预设（通过 `--symbols config/symbols_night.json` 切换） | 同上 |
| `config/wh6_credentials.example.json` | 脱敏凭证模板（**严禁填入真实密码**） | 仅模板 |

> 仍兼容旧单文件配置 `config/symbols_sim.json`（当 `config/runtime.json` 不存在时自动回落）。若 `config/` 为配置文件父目录，则相对路径锚定到 `config/` 的上级目录；独立临时测试文件锚定到其自身所在目录。

---

## 3. 本机私有目录（`.local/`，已 gitignore）

| 路径 | 用途 | 分发规则 |
| --- | --- | --- |
| `.local/wh6_credentials.json` | 本机文华 6 模拟账号与密码（及可选 `exe_path`） | 严禁提交 Git、严禁随包分发 |
| `.local/wh6_credentials_release.json` | 客户默认绿色包（[build_green.py](../release/build_green.py)）与可选安装器（[WH_Helper.iss](../release/WH_Helper.iss)）构建引用的 WH6 模拟版默认凭证 | 仅通过获准私有渠道使用，严禁提交 Git 或打印明文 |
| `.local/wh6_local.json` | 本机自动探测缓存的 WH6 模拟版 `exe_path`（保持 `config/runtime.json` 干净） | 严禁提交 Git、严禁随包分发 |
| `.local/wh6-bridge/state.json` | WH6 模式 `StateStore` 持久化状态 | 严禁提交 Git、严禁与 Mock 混用 |
| `.local/mock-bridge/state.json` | Mock 模式隔离状态（`resolve_bridge_state_path()` 自动隔离） | 严禁提交 Git |
| `.local/workbench_runtime.log` | 工作台滚动运行日志（默认 10 MB × 5 备份，自动脱敏） | 严禁随包分发 |
| `.local/ctp_worker.log` / `.local/crash.log` | CTP 行情子进程日志与 `faulthandler` 崩溃日志 | 严禁随包分发 |
| `.local/dingtalk.json` | 钉钉机器人通知回退配置（优先存 Windows 凭据管理器 `WH_Helper/notifications/dingtalk`） | 严禁提交 Git、严禁随包分发 |
| `.local/locks/` | 单实例互斥锁持有者元信息（PID/启动时间） | 运行期自动维护 |

---

## 4. `StateStore` 单写者原子持久化与单实例锁

- `strategy_core` 是策略状态的唯一写入者，通过带 `fsync` 的临时文件 + 滚动 `.bak`（最多 3 份）+ 原子 `replace` 更新 `state.json`，并内置进程内路径级写入串行锁。
- 状态文件采用带 `schema_version`（当前版本 `2`，在 `v1` 基础上新增持久化 `close_plan` 减仓计划与子单进度）与 `updated_at` 的信封格式，自动兼容并幂等迁移旧版 `v0` / `v1` 格式（若旧状态缺失原始减仓基准且存在历史减仓痕迹，自动标为 `RECONCILING` 优先只读核对，绝不盲猜基准或重发）；遇 JSON 损坏或高于当前支持版本时抛出 `StateStoreError`（fail-closed，附带可用 `.bak` 提示），**严禁静默返回空 dict 或自动覆写主文件**。
- `InstanceLock`（Windows 命名互斥体 `CreateMutexW`，锚定 `app_root + state_file`）防止双开争抢同一 WH6 终端或状态文件，同时允许隔离的 `mock` 与 `wh6` 并行诊断；`--ctp-worker`、`--verify-runtime`、`--smoke-test` 与 `--init-config` 不受该锁阻塞。
- `resolve_bridge_state_path()` 强制将 `mock` 模式的默认 WH6 路径隔离到 `.local/mock-bridge/state.json`，防止离线测试或诊断污染真实模拟盘状态。
- 正常使用与故障恢复**禁止要求用户手动编辑 `state.json`**；历史 `pending_order` 由启动和运行期的自动协调逻辑处理。
- 写入使用 `utf-8` 编码，读取兼容 `utf-8-sig`（带 BOM）。
