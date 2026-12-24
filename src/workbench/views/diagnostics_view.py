"""Section 4 View: Runtime Logs & Bridge/Feed Diagnostics (pure View)."""

from __future__ import annotations

from typing import Sequence

from PySide6.QtCore import Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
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
