# WH_Helper

独立的文华财经 6（WH6）桌面只读探测、操作验证与策略桥接项目。

## 目录结构

- `src/online_trader/dsv_core/`：从 OnlineTrader 抽离的纯 DSV 策略逻辑层（`entry_rules`、`price_rules`、`protection_rules`、`sizing_rules`、`transition`、`business_statistics`）及其纯标准库依赖（`domain/values.py`、`errors.py`）。
- `src/wh6_bridge/`：WH6 桌面执行桥接与安全护栏包（待在此基础上继续实现）。
- `tools/wh6_inspector/`：WH6 只读 Win32 / UIA 控件树探测与连续监控工具（说明见 [README](tools/wh6_inspector/README.md)）。
- `docs/wh6-operation-manual.md`：WH6 Ver6.8.964 模拟版操作手册与现场验证清单（当前 67 项中已验证 49 项、部分验证 11 项、待验证 7 项）。

## 快速验证

```powershell
$env:PYTHONPATH = "src"
python -X utf8 -m compileall -q src tools
python -X utf8 -c "import online_trader.dsv_core as dsv, wh6_bridge; print('OK')"
```

## v0.1 开发与发布规范

参见 [v0.1 开发规范与发布计划](docs/v0.1/README.md)，包含架构、关键数据流、交易时序、Bridge 自恢复及打包验收要求（待实现和验收）。
