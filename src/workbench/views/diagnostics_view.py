"""Section 4 View: Runtime Logs & Bridge/Feed Diagnostics (pure View)."""

from __future__ import annotations

from typing import Sequence

from PySide6.QtCore import Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from workbench.views.common import configure_table, fill_table_rows
from workbench.widgets import make_card


class DiagnosticsSectionView(QTabWidget):
    """Pure-rendering Section 4 (日志与诊断)."""

    check_account_requested = Signal()
    refresh_diagnostics_requested = Signal()
    resume_pause_requested = Signal()
    export_bundle_requested = Signal()
    dingtalk_save_requested = Signal(dict)
    dingtalk_test_requested = Signal(dict)
    update_check_requested = Signal()
    update_restart_requested = Signal()
    ai_save_requested = Signal(dict)
    ai_diagnose_requested = Signal()
    ai_ask_requested = Signal(str, bool)
    ai_rollback_requested = Signal()
    ai_open_reports_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("workspaceSection")

        log_page = QWidget()
        log_layout = QVBoxLayout(log_page)
        log_layout.setContentsMargins(0, 8, 0, 0)
        log_card = make_card("运行与策略日志", log_layout, stretch=1)
        self.log_view = QTextEdit()
        self.log_view.setObjectName("runtimeLog")
        self.log_view.setReadOnly(True)
        self.log_view.setFont(QFont("Consolas", 9))
        log_card.addWidget(self.log_view, 1)
        log_btn_row = QHBoxLayout()
        clear_log_btn = QPushButton("清空日志")
        clear_log_btn.clicked.connect(self.log_view.clear)
        log_btn_row.addStretch(1)
        log_btn_row.addWidget(clear_log_btn)
        log_card.addLayout(log_btn_row)
        self.addTab(log_page, "运行日志")

        diag_page = QWidget()
        diag_layout = QVBoxLayout(diag_page)
        diag_layout.setContentsMargins(0, 8, 0, 0)
        diag_card = make_card("Bridge 与行情诊断", diag_layout, stretch=1)
        self.diag_table = QTableWidget(0, 2)
        self.diag_table.setHorizontalHeaderLabels(["诊断项", "当前值"])
        configure_table(self.diag_table)
        self.diag_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.diag_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        diag_card.addWidget(self.diag_table, 1)
        diag_btn_row = QHBoxLayout()
        self.check_account_btn = QPushButton("检测并尝试连接")
        self.check_account_btn.setToolTip("立即检测用户账户连接状态；未连接时尝试连接交易终端并读取完整快照")
        self.check_account_btn.clicked.connect(lambda _c=False: self.check_account_requested.emit())
        self.resume_pause_btn = QPushButton("核对并解除暂停")
        self.resume_pause_btn.setEnabled(False)
        self.resume_pause_btn.clicked.connect(lambda _c=False: self.resume_pause_requested.emit())
        self.export_bundle_btn = QPushButton("导出脱敏诊断包")
        self.export_bundle_btn.clicked.connect(lambda _c=False: self.export_bundle_requested.emit())
        refresh_diag_btn = QPushButton("刷新诊断")
        refresh_diag_btn.clicked.connect(lambda _c=False: self.refresh_diagnostics_requested.emit())
        diag_btn_row.addStretch(1)
        diag_btn_row.addWidget(self.check_account_btn)
        diag_btn_row.addWidget(self.resume_pause_btn)
        diag_btn_row.addWidget(self.export_bundle_btn)
        diag_btn_row.addWidget(refresh_diag_btn)
        diag_card.addLayout(diag_btn_row)
        self.addTab(diag_page, "连接诊断")

        # Tab 3: DingTalk robot notification settings (pure view, ref OnlineTrader)
        dingtalk_page = QWidget()
        dt_outer = QVBoxLayout(dingtalk_page)
        dt_outer.setContentsMargins(0, 8, 0, 0)
        dt_card = make_card("钉钉机器人通知", dt_outer, stretch=0)
        form = QFormLayout()
        self.dingtalk_enabled = QCheckBox("启用钉钉推送")
        form.addRow(self.dingtalk_enabled)
        self.dingtalk_webhook = QLineEdit()
        self.dingtalk_webhook.setObjectName("dingtalkWebhook")
        self.dingtalk_webhook.setEchoMode(QLineEdit.EchoMode.Password)
        self.dingtalk_webhook.setPlaceholderText("填写钉钉群机器人的 HTTPS Webhook")
        form.addRow("Webhook", self.dingtalk_webhook)
        self.dingtalk_mobiles = QLineEdit()
        self.dingtalk_mobiles.setObjectName("dingtalkMobiles")
        self.dingtalk_mobiles.setPlaceholderText("逗号分隔，可留空")
        form.addRow("通知手机号", self.dingtalk_mobiles)
        self.dingtalk_throttle = QSpinBox()
        self.dingtalk_throttle.setRange(0, 86400)
        self.dingtalk_throttle.setValue(10)
        form.addRow("推送节流（秒）", self.dingtalk_throttle)
        self.dingtalk_secret = QLineEdit()
        self.dingtalk_secret.setObjectName("dingtalkSecret")
        self.dingtalk_secret.setEchoMode(QLineEdit.EchoMode.Password)
        self.dingtalk_secret.setPlaceholderText("使用加签时填写")
        form.addRow("加签密钥", self.dingtalk_secret)
        dt_card.addLayout(form)

        dt_btn_row = QHBoxLayout()
        self.dingtalk_test_btn = QPushButton("测试推送")
        self.dingtalk_test_btn.clicked.connect(
            lambda _c=False: self.dingtalk_test_requested.emit(self.dingtalk_form_values())
        )
        self.dingtalk_save_btn = QPushButton("保存通知设置")
        self.dingtalk_save_btn.clicked.connect(
            lambda _c=False: self.dingtalk_save_requested.emit(self.dingtalk_form_values())
        )
        dt_btn_row.addWidget(self.dingtalk_test_btn)
        dt_btn_row.addWidget(self.dingtalk_save_btn)
        dt_btn_row.addStretch(1)
        dt_card.addLayout(dt_btn_row)

        self.dingtalk_status_label = QLabel("未启用（仅在 Windows 凭据管理器中保存，不写入仓库或诊断包）")
        self.dingtalk_status_label.setWordWrap(True)
        dt_card.addWidget(self.dingtalk_status_label)
        dt_outer.addStretch(1)
        self.addTab(dingtalk_page, "钉钉通知")

        # Tab 4: Managed green-package auto-update controls (pure view)
        update_page = QWidget()
        upd_outer = QVBoxLayout(update_page)
        upd_outer.setContentsMargins(0, 8, 0, 0)
        upd_card = make_card("软件自动更新", upd_outer, stretch=0)
        self.update_version_label = QLabel("当前版本：--    更新渠道：--")
        self.update_version_label.setWordWrap(True)
        upd_card.addWidget(self.update_version_label)
        self.update_status_label = QLabel("正在读取本地更新状态…")
        self.update_status_label.setWordWrap(True)
        upd_card.addWidget(self.update_status_label)
        upd_btn_row = QHBoxLayout()
        self.update_check_btn = QPushButton("立即检查更新")
        self.update_check_btn.clicked.connect(lambda _c=False: self.update_check_requested.emit())
        self.update_restart_btn = QPushButton("安全更新并重启")
        self.update_restart_btn.setEnabled(False)
        self.update_restart_btn.clicked.connect(lambda _c=False: self.update_restart_requested.emit())
        upd_btn_row.addWidget(self.update_check_btn)
        upd_btn_row.addWidget(self.update_restart_btn)
        upd_btn_row.addStretch(1)
        upd_card.addLayout(upd_btn_row)
        upd_note = QLabel(
            "后台下载不会中断行情、委托或持仓保护，也不会覆盖 config/ 与 .local/ 中的账号、参数和状态文件；"
            "仅在策略停止后由外部启动器执行切换，并在新版启动异常时自动回滚。"
        )
        upd_note.setWordWrap(True)
        upd_card.addWidget(upd_note)
        upd_outer.addStretch(1)
        self.addTab(update_page, "软件更新")

        # Tab 5: Optional DeepSeek AI remediation supervisor (pure view, disabled by default)
        ai_page = QWidget()
        ai_outer = QVBoxLayout(ai_page)
        ai_outer.setContentsMargins(0, 8, 0, 0)
        ai_card = make_card("AI 辅助运维（可选旁路模块，默认关闭）", ai_outer, stretch=1)
        ai_form = QFormLayout()
        self.ai_mode_combo = QComboBox()
        self.ai_mode_combo.addItem("关闭（完全不启用，零网络请求）", "disabled")
        self.ai_mode_combo.addItem("仅诊断（仅手动点击分析故障）", "diagnose_only")
        self.ai_mode_combo.addItem("演练模式 Dry-Run（记录建议，不执行恢复/重启）", "dry_run")
        self.ai_mode_combo.addItem("受控自愈 Active Safe（仅基础恢复与兜底重启）", "active_safe")
        self.ai_mode_combo.addItem("极致全自动 Active Full（闭环自愈 + 自动备份可回滚）", "active_full")
        self.ai_mode_combo.addItem("兼容模式 Active（等同 Active Safe）", "active")
        ai_form.addRow("运行模式", self.ai_mode_combo)
        self.ai_base_url = QLineEdit()
        self.ai_base_url.setPlaceholderText("https://api.deepseek.com/v1")
        ai_form.addRow("API Base URL", self.ai_base_url)
        self.ai_model = QLineEdit()
        self.ai_model.setPlaceholderText("deepseek-chat")
        ai_form.addRow("模型名称", self.ai_model)
        self.ai_api_key = QLineEdit()
        self.ai_api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ai_api_key.setPlaceholderText("留空表示保持已存凭据或清空（保存在 Windows 凭据管理器）")
        ai_form.addRow("API Key", self.ai_api_key)
        ai_card.addLayout(ai_form)

        ai_btn_row = QHBoxLayout()
        self.ai_save_btn = QPushButton("保存 AI 运维设置")
        self.ai_save_btn.clicked.connect(lambda _c=False: self.ai_save_requested.emit(self.ai_form_values()))
        self.ai_diagnose_btn = QPushButton("立即 AI 诊断当前状态")
        self.ai_diagnose_btn.clicked.connect(lambda _c=False: self.ai_diagnose_requested.emit())
        self.ai_rollback_btn = QPushButton("一键回滚上次 AI 配置变更")
        self.ai_rollback_btn.setEnabled(False)
        self.ai_rollback_btn.clicked.connect(lambda _c=False: self.ai_rollback_requested.emit())
        self.ai_open_reports_btn = QPushButton("打开改码诊断包目录")
        self.ai_open_reports_btn.clicked.connect(lambda _c=False: self.ai_open_reports_requested.emit())
        ai_btn_row.addWidget(self.ai_save_btn)
        ai_btn_row.addWidget(self.ai_diagnose_btn)
        ai_btn_row.addWidget(self.ai_rollback_btn)
        ai_btn_row.addWidget(self.ai_open_reports_btn)
        ai_btn_row.addStretch(1)
        ai_card.addLayout(ai_btn_row)

        self.ai_status_label = QLabel(
            "未启用（该模块完全可选，缺失或故障均不会阻塞交易与自动更新；物理隔离所有下单与策略权限）"
        )
        self.ai_status_label.setWordWrap(True)
        ai_card.addWidget(self.ai_status_label)

        self.ai_metrics_label = QLabel("今日配额：事件 0/30 · 调用 0/120 · 深度推理 0/20")
        self.ai_metrics_label.setWordWrap(True)
        ai_card.addWidget(self.ai_metrics_label)

        ai_qa_row = QHBoxLayout()
        self.ai_question_input = QLineEdit()
        self.ai_question_input.setPlaceholderText(
            "输入排障问题或指令（例如：为什么今天没开仓？ / 检查并修复行情与 WH6 连接）"
        )
        self.ai_question_input.returnPressed.connect(self._emit_ai_ask)
        self.ai_deep_checkbox = QCheckBox("深度排查 (Reasoner)")
        self.ai_ask_btn = QPushButton("发送提问")
        self.ai_ask_btn.clicked.connect(self._emit_ai_ask)
        ai_qa_row.addWidget(self.ai_question_input, 1)
        ai_qa_row.addWidget(self.ai_deep_checkbox)
        ai_qa_row.addWidget(self.ai_ask_btn)
        ai_card.addLayout(ai_qa_row)

        ai_quick_row = QHBoxLayout()
        for label, prompt in (
            ("为什么没开仓？", "请检查各监控合约状态、交易时段、最近拒单与 day_stop 原因，告诉我为什么没有开仓。"),
            ("检查行情与终端", "请巡检 WH6 模拟终端进程/窗口/弹窗与 CTP 行情连通性，如有异常请按权限自动修复。"),
            ("分析最近报错", "请查阅最近 workbench / ctp_worker / crash 日志，判断是否存在需要改代码的缺陷。"),
        ):
            chip = QPushButton(label)
            chip.clicked.connect(lambda _c=False, p=prompt: self._emit_quick_prompt(p))
            ai_quick_row.addWidget(chip)
        ai_quick_row.addStretch(1)
        ai_card.addLayout(ai_quick_row)

        self.ai_audit_view = QTextEdit()
        self.ai_audit_view.setReadOnly(True)
        self.ai_audit_view.setFont(QFont("Consolas", 9))
        self.ai_audit_view.setPlaceholderText("AI 诊断结论、交互排障回答与受控工具调用审计记录将显示在此处…")
        ai_card.addWidget(self.ai_audit_view, 1)
        self.addTab(ai_page, "AI 自治运维")

    def append_log_line(self, line: str) -> None:
        self.log_view.append(line)

    def render_diagnostics(self, rows: Sequence[tuple[str, str]]) -> None:
        fill_table_rows(self.diag_table, rows)

    def set_check_account_busy(self, busy: bool) -> None:
        self.check_account_btn.setEnabled(not busy)
        self.check_account_btn.setText("正在检测连接..." if busy else "检测并尝试连接")

    def set_resume_pause_enabled(self, enabled: bool) -> None:
        self.resume_pause_btn.setEnabled(enabled)
        self.resume_pause_btn.setToolTip(
            "重新读取账户快照并在确认后解除暂停隔离"
            if enabled
            else "当前无需人工解除暂停（自动恢复类状态无需人工操作）"
        )

    def dingtalk_form_values(self) -> dict[str, object]:
        return {
            "enabled": bool(self.dingtalk_enabled.isChecked()),
            "webhook": self.dingtalk_webhook.text(),
            "secret": self.dingtalk_secret.text(),
            "mobiles": self.dingtalk_mobiles.text(),
            "throttle_seconds": int(self.dingtalk_throttle.value()),
        }

    def set_dingtalk_form_values(self, values: dict[str, object]) -> None:
        self.dingtalk_enabled.setChecked(bool(values.get("enabled", False)))
        self.dingtalk_webhook.setText(str(values.get("webhook", "")))
        self.dingtalk_secret.setText(str(values.get("secret", "")))
        self.dingtalk_mobiles.setText(str(values.get("mobiles", "")))
        raw_throttle = values.get("throttle_seconds", 10)
        throttle = int(raw_throttle) if isinstance(raw_throttle, (int, float, str)) else 10
        self.dingtalk_throttle.setValue(throttle)

    def set_dingtalk_status(self, text: str) -> None:
        self.dingtalk_status_label.setText(text)

    def render_update_state(self, state: dict[str, object], *, checking: bool = False) -> None:
        cur = str(state.get("current_version") or "--")
        channel_raw = str(state.get("channel") or "--")
        channel_cn = {"stable": "稳定", "preview": "预览"}.get(channel_raw, channel_raw)
        pending = state.get("pending_version")
        pending_text = f"    待安装：{pending}" if pending else ""
        self.update_version_label.setText(f"当前版本：{cur}    更新渠道：{channel_cn}{pending_text}")
        self.update_status_label.setText(str(state.get("message") or ""))
        managed = bool(state.get("managed"))
        configured = bool(state.get("configured"))
        self.update_check_btn.setEnabled(managed and configured and not checking)
        self.update_check_btn.setText("正在检查更新…" if checking else "立即检查更新")
        self.update_restart_btn.setEnabled(bool(state.get("can_restart_to_update")) and not checking)

    def ai_form_values(self) -> dict[str, object]:
        return {
            "mode": str(self.ai_mode_combo.currentData() or "disabled"),
            "base_url": self.ai_base_url.text().strip(),
            "model": self.ai_model.text().strip(),
            "api_key": self.ai_api_key.text().strip(),
        }

    def set_ai_form_values(self, values: dict[str, object]) -> None:
        mode = str(values.get("mode") or "disabled")
        idx = self.ai_mode_combo.findData(mode)
        self.ai_mode_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.ai_base_url.setText(str(values.get("base_url") or "https://api.deepseek.com/v1"))
        self.ai_model.setText(str(values.get("model") or "deepseek-chat"))
        self.ai_api_key.setText("")
        has_key = bool(values.get("has_api_key"))
        self.ai_api_key.setPlaceholderText(
            "已保存 API Key（留空保持不变，输入新值可覆盖）"
            if has_key
            else "输入 DeepSeek API Key（存入 Windows 凭据管理器）"
        )

    def _emit_ai_ask(self) -> None:
        text = self.ai_question_input.text().strip()
        if not text:
            return
        self.ai_question_input.clear()
        self.ai_ask_requested.emit(text, bool(self.ai_deep_checkbox.isChecked()))

    def _emit_quick_prompt(self, prompt: str) -> None:
        self.ai_ask_requested.emit(prompt, bool(self.ai_deep_checkbox.isChecked()))

    def set_ai_status(self, text: str, *, busy: bool = False) -> None:
        self.ai_status_label.setText(text)
        self.ai_diagnose_btn.setEnabled(not busy)
        self.ai_diagnose_btn.setText("正在诊断…" if busy else "立即 AI 诊断当前状态")
        self.ai_ask_btn.setEnabled(not busy)
        self.ai_ask_btn.setText("分析中…" if busy else "发送提问")

    def render_ai_metrics(self, text: str) -> None:
        self.ai_metrics_label.setText(text)

    def set_ai_rollback_enabled(self, enabled: bool, *, tooltip: str = "") -> None:
        self.ai_rollback_btn.setEnabled(bool(enabled))
        if tooltip:
            self.ai_rollback_btn.setToolTip(tooltip)

    def append_ai_audit_line(self, line: str) -> None:
        self.ai_audit_view.append(line)
