# WH_Helper 自动更新与可选 DeepSeek 受控运维模块设计说明（v0.6.0 实施基线）

返回 [架构文档](../architecture.md) · [打包与交付](../delivery.md) · [诊断指南](../diagnostics.md)。

---

## 1. 架构定位与硬边界

本能力由两个**彻底解耦的轨道**构成，仅共享外部启动器退出码协议（[lifecycle.py](../../src/contracts/lifecycle.py)）：

1. **Track A（核心内置）：绿色包自动更新**
   - 外部纯标准库引导安装器：[release/bootstrap_updater.py](../../release/bootstrap_updater.py)（随受控绿色包放入 `runtime/bootstrap_updater.py`，不依赖 `src/`，确保坏版本崩溃时仍可回滚）；
   - 工作台后台检查与下载服务：[src/workbench/services/update_service.py](../../src/workbench/services/update_service.py)（零 `PySide6` 依赖，支持 JiHuLab / GitLab Generic Package Registry + Releases、HTTPS 域名白名单跳转与跨域剥离 Token、断点续传、SHA256 + 临时目录解包预检）；
   - 轻载荷打包与发布：[release/build_green.py](../../release/build_green.py)（`--managed-updates` / `--update-source` / `--update-payload-only`）与 [release/publish_update.py](../../release/publish_update.py)。
2. **Track B（完全可选，默认关闭，零阻塞）：DeepSeek 受控运维代理**
   - 实现于 [src/workbench/services/ai_supervisor/](../../src/workbench/services/ai_supervisor/__init__.py)（纯 Python 标准库、零 `PySide6`、零新增 `requirements-green.lock` 依赖）；
   - 默认模式为 `disabled`（装配 `NullSupervisor`）；缺失、关闭、无 Key、断网或超时均静默降级，**绝不阻塞工作台、策略、Bridge 恢复或自动更新**；
   - 物理隔离报撤单、策略修改与 `state.json` 写权限，仅开放 10 个分级白名单工具，并由 [guardrails.py](../../src/workbench/services/ai_supervisor/guardrails.py) 在本地代码层强制执行优先级仲裁、在途发单（`WRITE_SEND`）保护、不可重启错误黑名单与持久化熔断配额。

---

## 2. 优先级仲裁与退出码协议

全局硬性优先级：`自动更新安装/重启` > `用户主动停止/关闭` > `交易热路径 (WRITE_SEND)` > `确定性恢复` > `可选 AI 运维`。

| 退出码 | 常量 | 含义与启动器动作 |
| --- | --- | --- |
| `0` | `EXIT_OK` | 正常退出 |
| `3` | `EXIT_INSTANCE_CONFLICT` | 单实例锁冲突退出 |
| `36` | `RESTART_FOR_UPDATE` | 安全更新并重启（外部启动器获取排他租约 → 离线自检 → 切换 `active.json` → 120s `ready` 校验，失败自动回滚 `previous` 并熔断坏版本） |
| `37` | `RESTART_FOR_RECOVERY` | AI/守护触发的故障恢复重启（优先检查是否存在待安装更新；受启动器侧二次重启上限保护；v0.7 起：若重启前策略处于用户已授权运行中，将凭 120s 一次性 `recovery_resume_token.json` 在通过全部安全门禁后自动续跑，否则保持待机） |
| `38` | `SHUTDOWN_FOR_RECOVERY` | 不可自愈异常的安全关闭（不自动拉起，退出前推送钉钉告警） |

---

## 3. 安全与隐私约束

- **零覆盖用户目录**：`app-green` 更新载荷严禁包含 `.local/`、`config/`、`runtime/`、`versions/`、`updates/`、`wh6_credentials*.json`、`*.bak` 与缓存文件；通过 `runtime_manifest.json` 比对 `python_major_minor` 与 `requirements_sha256`。
- **零明文密钥落盘**：DeepSeek API Key 仅经共享 [WindowsVault](../../src/contracts/vault.py) 存入 Windows 凭据管理器（`WH_Helper/ai_supervisor/deepseek`），绝不写入 `.local/ai_supervisor.json`、诊断包或任何发布包。
- **审计可追溯**：AI 运维事件与工具调用结果均经脱敏写入 `.local/ai_remediation.log`；`ai_supervisor.json`、`ai_remediation_state.json`、`ai_remediation.log` 已纳入绿色包与便携包隐私排除审计。
