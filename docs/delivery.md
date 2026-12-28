# 打包、绿色版与交付审计

---

## 1. 交付产物与脚本

| 文件 | 职责 |
| --- | --- |
| [release/build_green.py](../release/build_green.py) | **默认客户绿色包**构建、审计与运行时自检脚本（官方 Python Embeddable，支持 `--managed-updates` 受控多版本结构与 `--update-payload-only` 轻载荷） |
| [release/bootstrap_updater.py](../release/bootstrap_updater.py) | 受控绿色包纯标准库引导安装器（`active.json` 切换、离线自检、120s `ready` 回滚与退出码 `36`/`37`/`38` 调度） |
| [release/publish_update.py](../release/publish_update.py) | `app-green` 轻载荷更新包本地审计与 JiHuLab / GitLab Generic Package 发布脚本 |
| [release/requirements-green.lock](../release/requirements-green.lock) | 绿色包精简运行时锁定依赖清单（`PySide6-Essentials` 等，不含 `WebEngine`/`Pdf`/打包工具） |
| [release/entry.py](../release/entry.py) | PyInstaller 便携版统一 Windows 引导入口（默认工作台、`--ctp-worker`、`--verify-runtime`、`--init-config`、`--smoke-test`） |
| [release/WH_Helper.spec](../release/WH_Helper.spec) | PyInstaller `onedir` 打包配置 |
| [release/build_portable.py](../release/build_portable.py) | PyInstaller 脱敏便携包依赖核验、构建、安全审计与 ZIP/`.sha256` 生成 |
| [release/requirements-portable.lock](../release/requirements-portable.lock) | PyInstaller 便携构建锁定依赖清单 |
| [release/WH_Helper.iss](../release/WH_Helper.iss) | 可选 Inno Setup Windows x64 安装器脚本（备选，非默认交付） |
| [release/README_PORTABLE.txt](../release/README_PORTABLE.txt) | 仅随脱敏 PyInstaller 便携包分发的说明模板 |

---

## 2. 构建默认客户绿色包（推荐，解压即用）

> [!IMPORTANT]
> **面向电脑新手的默认交付约定**：终端客户默认交付产物为 **`dist/WH_Helper_v<version>-green-with-sim-account.zip`**（附带 `.sha256`），采用官方 Python Windows Embeddable + 精简依赖 + 源码与默认配置 + 极简无黑框原生启动器 **`WH_Helper.exe`**（由 Windows 内置 `csc.exe` 编译，仅数 KB，**不含** `启动WH_Helper.bat`、`使用说明.txt`、`排查故障.bat` 或 `README.txt`），解压后双击 `WH_Helper.exe` 即可无黑框启动，受控包启动阶段自动弹出进度条检查并下载 `app-green` 轻载荷更新。
>
> 默认包内置 **WH6 模拟版**测试账号（`.local/wh6_credentials_release.json` → `.local/wh6_credentials.json`），仅经由获准私有渠道分发；严禁将 `wh6_credentials_release.json` 与 `dist/` 提交到 Git，严禁使用实盘账号。

在 Python 3.12 环境下执行（需联网首次拉取官方 Embeddable ZIP，或通过 `--embed-zip` 指定本地缓存）：

```powershell
python -X utf8 release/build_green.py --tag v0.5.0
```

产出目录结构（解压后得到 `WH_Helper_v0.5.0/`，维持现有扁平结构）：

```text
WH_Helper_v0.5.0/
├─ WH_Helper.exe            # 唯一双击入口（无黑框原生启动器，兼容中文/空格路径）
├─ config/                  # 默认配置（5 个标准文件，首次启动自动探测 WH6 路径）
├─ .local/                  # 仅客户包包含：wh6_credentials.json（WH6 模拟版默认账号）
├─ runtime/                 # 官方 Python Embeddable、精简 site-packages、python312._pth、launch_green.py
├─ src/                     # 业务源码与 wh6_ui_map.json（不含 __pycache__/*.pyc）
├─ scripts/                 # run_wh6_workbench.py
└─ build_info.json          # version / tag / commit / built_at / python / package_kind / online_trader_ref_sha
```

常用选项：
- `--without-credentials`：生成无凭证脱敏绿色包 `dist/WH_Helper_v<version>-green-win64.zip`（严禁包含 `.local/`）。
- `--embed-zip <path>` / `--embed-sha256 <hex>`：离线指定并校验官方 Embeddable ZIP。
- `--no-zip`：仅生成目录与审计，不压缩 ZIP。
- `--skip-verify`：跳过打包后嵌入式运行时离线导入/配置自检。

`release/build_green.py` 自动执行以下审计与防护：
1. **版本与账号前置校验**：核对 `--tag`、`APP_VERSION` 与 `pyproject.toml` 一致；含账号模式下校验 `wh6_credentials_release.json` 存在、含非空 `wh6_account`/`wh6_password`、未标记为实盘、且 `exe_path` 不含开发机硬编码路径（不打印任何明文）。
2. **结构与缓存审计**：禁止根节点残留 `启动WH_Helper.bat`、`README.txt`、`使用说明.txt`、`排查故障.bat`；禁止 `src/`、`scripts/`、`config/` 残留 `__pycache__`/`*.pyc`/`*.pyo`；校验 `runtime/python312._pth` 含 `../src` 与 `import site`；校验 `wh6_ui_map.json`、`build_info.json` 与 5 个标准配置齐全。
3. **隐私/状态与路径审计**：禁止日志、状态文件、`wh6_credentials_release.json`、`dingtalk.json`、`alerts.json`、`*.bak` 与开发机硬编码路径（`D:\wh6`、`D:\wh6模拟版`、`E:\online-trader`、`E:\WH_Helper`）；含账号模式下 `.local/` **只允许存在 `wh6_credentials.json` 一个文件**，脱敏模式下严禁存在任何 `.local/` 或凭证文件。
4. **运行保护与自检**：`runtime/launch_green.py` 在压缩包预览临时目录直接双击或目录不可写时弹出中文提示，并在启动异常时记录日志并弹窗；构建末尾默认用包内 `runtime\python.exe -B -X utf8` 在无关中文/空格工作目录验证依赖导入、UI 映射、配置加载、`pythonw.exe`→`python.exe` 子进程回退与 ASCII flow 目录创建。

---

## 3. 构建脱敏 PyInstaller 便携包（无凭证底层包）

在已安装 `PySide6`、`pywin32`、`comtypes`、`psutil`、`openctp-ctp` 与 `PyInstaller` 的独立虚拟环境中执行：

```powershell
python -X utf8 release/build_portable.py --tag v0.5.0
```

产出：`dist/WH_Helper_v0.5.0/`、`dist/WH_Helper_v0.5.0-win64.zip`、`dist/WH_Helper_v0.5.0-win64.zip.sha256`（支持 `--no-zip` 仅构建目录与审计）。

`_audit_portable_tree()` 会在打包后强制检查：
1. **隐私/状态零泄露**：产物中严禁出现 `.local`、`wh6_credentials.json`、`wh6_credentials_release.json`、`dingtalk.json`、`alerts.json`、`state.json`、`workbench_runtime.log`、`ctp_worker.log`、`crash.log`、其他 `wh6_credentials*.json`（豁免 `wh6_credentials.example.json`）及 `*.bak`/`*.bak.*`。
2. **配置文件齐全且脱敏**：`config/` 必须包含 `runtime.json`、`trade.json`、`symbols.json`、`symbols_night.json`、`wh6_credentials.example.json`，且不得包含开发机硬编码路径（`D:\wh6模拟版`、`E:\online-trader`、`E:\WH_Helper`）。
3. **关键资源齐全**：`_internal/bridges/wh6/ui_tree/wh6_ui_map.json` 与 `_internal/build_info.json` 必须存在。

### 便携版 EXE 自检命令

```powershell
.\WH_Helper.exe --verify-runtime --output verify_runtime.json
.\WH_Helper.exe --smoke-test --output smoke_test.json
.\WH_Helper.exe --bridge mock
.\WH_Helper.exe --symbols config\symbols_night.json
```

---

## 4. 交付前核对

1. 核对 `build_info.json`（绿色包根目录或便携包 `_internal/`）中的 `version`、`commit`、`built_at` 与目标 SHA 一致。
2. 核对 ZIP 归档内容与 `.sha256` 校验值。
3. 在非仓库目录（含中文/空格路径）及未安装 Python 的干净 Windows 环境实测启动与连接。
4. 明确标注本次交付前测试覆盖情况，未执行的实机验收项不得宣称已通过。
