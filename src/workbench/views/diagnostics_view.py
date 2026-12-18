"""Section 4 View: Runtime Logs & Bridge/Feed Diagnostics (pure View)."""

from __future__ import annotations

from typing import Sequence

from PySide6.QtCore import Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QPushButton,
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
        self.check_account_btn = QPushButton("检测用户账户连接")
        self.check_account_btn.clicked.connect(lambda _c=False: self.check_account_requested.emit())
        self.resume_pause_btn = QPushButton("核对并解除暂停")
        self.resume_pause_btn.setEnabled(False)
        self.resume_pause_btn.clicked.connect(lambda _c=False: self.resume_pause_requested.emit())
        refresh_diag_btn = QPushButton("刷新诊断")
        refresh_diag_btn.clicked.connect(lambda _c=False: self.refresh_diagnostics_requested.emit())
        diag_btn_row.addStretch(1)
        diag_btn_row.addWidget(self.check_account_btn)
        diag_btn_row.addWidget(self.resume_pause_btn)
        diag_btn_row.addWidget(refresh_diag_btn)
        diag_card.addLayout(diag_btn_row)
        self.addTab(diag_page, "连接诊断")

    def append_log_line(self, line: str) -> None:
        self.log_view.append(line)

    def render_diagnostics(self, rows: Sequence[tuple[str, str]]) -> None:
        fill_table_rows(self.diag_table, rows)

    def set_resume_pause_enabled(self, enabled: bool) -> None:
        self.resume_pause_btn.setEnabled(enabled)
