# 打包、安装器与交付审计

---

## 1. 交付产物与脚本

| 文件 | 职责 |
| --- | --- |
| [release/entry.py](../release/entry.py) | 统一 Windows 引导入口（默认工作台、`--ctp-worker`、`--verify-runtime`、`--smoke-test`） |
| [release/WH_Helper.spec](../release/WH_Helper.spec) | PyInstaller `onedir` 打包配置 |
| [release/build_portable.py](../release/build_portable.py) | 依赖核验、构建 `dist/WH_Helper_<tag>/`、自动安全审计、生成 ZIP 与 `.sha256` |
| [release/requirements-portable.lock](../release/requirements-portable.lock) | 便携构建锁定依赖清单 |
| [release/WH_Helper.iss](../release/WH_Helper.iss) | Inno Setup Windows x64 安装器脚本（输出 `dist/WH_Helper_<version>_Setup.exe`） |
| [release/README_PORTABLE.txt](../release/README_PORTABLE.txt) | 随便携包分发的终端用户说明模板 |

---

## 2. 构建便携包

在已安装 `PySide6`、`pywin32`、`comtypes`、`psutil`、`openctp-ctp` 与 `PyInstaller` 的独立虚拟环境中执行：

```powershell
python -X utf8 release/build_portable.py --tag v0.1.0
```

产出：
- `dist/WH_Helper_v0.1.0/`（含 `WH_Helper.exe`、`_internal/`、`config/`）
- `dist/WH_Helper_v0.1.0-win64.zip`
- `dist/WH_Helper_v0.1.0-win64.zip.sha256`

支持 `--skip-zip` 仅构建目录与审计。

---

## 3. 自动安全与完整性审计

`release/build_portable.py` 的 `_audit_portable_tree()` 会在打包后强制检查：
1. **隐私/状态零泄露**：产物中严禁出现 `.local`、`wh6_credentials.json`、`state.json`、`workbench_runtime.log`。
2. **配置文件齐全且脱敏**：`config/` 必须包含 `runtime.json`、`trade.json`、`symbols.json`、`symbols_night.json`、`wh6_credentials.example.json`，且不得包含开发机硬编码路径（`D:\wh6模拟版`、`E:\online-trader`、`E:\WH_Helper`）。
3. **关键资源齐全**：`_internal/bridges/wh6/ui_tree/wh6_ui_map.json` 与 `_internal/build_info.json` 必须存在。

> [!WARNING]
> [release/WH_Helper.iss](../release/WH_Helper.iss) 默认引用 `..\.local\wh6_credentials_release.json` 作为可选随包模拟凭证（`MyCredentialsFile`）。构建安装器前务必确认凭证内容仅限模拟账号，且生成的安装器只能经由获准私有渠道分发。

---

## 4. 便携版 EXE 自检命令

GUI 子系统 EXE 在无控制台时可将结果写入文件（`--output`），或在 PowerShell 管道查看：

```powershell
# 运行环境、依赖、UI 映射、配置与 ASCII flow 目录自检
.\WH_Helper.exe --verify-runtime --output verify_runtime.json
.\WH_Helper.exe --verify-runtime | Out-String

# 离线加载冒烟自检
.\WH_Helper.exe --smoke-test --output smoke_test.json

# 离线 Mock 启动
.\WH_Helper.exe --bridge mock

# 切换夜盘合约清单启动
.\WH_Helper.exe --symbols config\symbols_night.json
```

---

## 5. 交付前核对

1. 核对 `_internal/build_info.json` 中的 `version`、`commit`、`built_at` 与目标 SHA 一致。
2. 核对 ZIP 归档内容与 `.sha256` 校验值。
3. 在非仓库目录（建议含中文/空格路径）解压执行 `--verify-runtime` 与 `--smoke-test`。
4. 明确标注本次交付前测试覆盖情况，未执行的实机验收项不得宣称已通过。
