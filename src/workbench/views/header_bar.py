"""Top header toolbar, live status pills, and funds summary strip (pure View)."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from workbench.view_state import (
    AccountBannerState,
    AlertBannerState,
    BridgeBannerState,
    FeedBannerState,
    FundsStripState,
)
from workbench.views.common import make_divider, make_status_pill, repolish
from workbench.widgets import ElidedLabel


class WorkbenchHeaderBar(QWidget):
    """Pure-rendering header bar + funds strip emitting user intent signals."""

    bridge_changed = Signal(str)
    launch_requested = Signal()
    start_requested = Signal()
    stop_requested = Signal()
    refresh_account_requested = Signal()
    diagnostics_requested = Signal()
    resume_pause_requested = Signal()
    reconcile_now_requested = Signal()

    def __init__(
        self,
        *,
        default_bridge: str,
        custom_bridge: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._custom_bridge = custom_bridge
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        # --- Top two-row responsive header bar ---
        header = QFrame()
        header.setObjectName("workspaceTop")
        header_col = QVBoxLayout(header)
        header_col.setContentsMargins(10, 5, 10, 5)
        header_col.setSpacing(5)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        brand = QLabel("WH_Helper")
        brand.setObjectName("brand")
        top_row.addWidget(brand)

        ver = QLabel("DSV 策略工作台")
        ver.setObjectName("brandVersion")
        top_row.addWidget(ver)

        top_row.addStretch(1)

        top_row.addWidget(QLabel("Bridge:"))
        self.bridge_combo = QComboBox()
        self.bridge_combo.addItem("文华6 (wh6)", "wh6")
        self.bridge_combo.addItem("离线模拟 (mock)", "mock")
        idx = self.bridge_combo.findData(default_bridge.lower())
        if idx >= 0:
            self.bridge_combo.setCurrentIndex(idx)
        if custom_bridge:
            self.bridge_combo.setEnabled(False)
        else:
            self.bridge_combo.currentIndexChanged.connect(
                lambda _i=0: self.bridge_changed.emit(str(self.bridge_combo.currentData()))
            )
        top_row.addWidget(self.bridge_combo)

        self.launch_btn = QPushButton("一键启动终端")
        self.launch_btn.clicked.connect(lambda _checked=False: self.launch_requested.emit())
        top_row.addWidget(self.launch_btn)

        self.start_btn = QPushButton("启动策略 (F5)")
        self.start_btn.setObjectName("strategyStart")
        self.start_btn.clicked.connect(lambda _checked=False: self.start_requested.emit())
        top_row.addWidget(self.start_btn)

        self.stop_btn = QPushButton("停止策略 (F6)")
        self.stop_btn.setObjectName("strategyPause")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(lambda _checked=False: self.stop_requested.emit())
        top_row.addWidget(self.stop_btn)

        self.refresh_btn = QPushButton("刷新账户")
        self.refresh_btn.setToolTip("刷新账户资金、持仓、委托与连接状态（不触发重连、解除暂停或启动策略）")
        self.refresh_btn.clicked.connect(lambda _checked=False: self.refresh_account_requested.emit())
        top_row.addWidget(self.refresh_btn)

        header_col.addLayout(top_row)

        h_line = QFrame()
        h_line.setObjectName("headerDivider")
        h_line.setFrameShape(QFrame.Shape.HLine)
        header_col.addWidget(h_line)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(6)

        self.bridge_account_btn = QPushButton("账户 · 检测中")
        self.bridge_account_btn.setObjectName("workspaceAccount")
        self.bridge_account_btn.setProperty("connState", "idle")
        self.bridge_account_btn.setToolTip("点击查看用户账户连接与终端诊断详情")
        self.bridge_account_btn.clicked.connect(lambda _checked=False: self.diagnostics_requested.emit())
        status_row.addWidget(self.bridge_account_btn)

        self.account_dot, self.account_label = make_status_pill("账户检测: 检测中...", elided=True)
        self.bridge_dot, self.bridge_label = make_status_pill("Bridge: 检测中...", elided=True)
        self.feed_dot, self.feed_label = make_status_pill("行情: STOPPED", elided=False)

        status_row.addWidget(self.account_dot)
        status_row.addWidget(self.account_label, 3)
        status_row.addWidget(make_divider())
        status_row.addWidget(self.bridge_dot)
        status_row.addWidget(self.bridge_label, 2)
        status_row.addWidget(make_divider())
        status_row.addWidget(self.feed_dot)
        status_row.addWidget(self.feed_label)

        header_col.addLayout(status_row)
        root.addWidget(header)

        # --- Funds summary strip ---
        funds_bar = QFrame()
        funds_bar.setObjectName("workspaceFunds")
        funds_layout = QHBoxLayout(funds_bar)
        funds_layout.setContentsMargins(10, 4, 10, 4)
        funds_layout.setSpacing(6)
        self.funds_label = ElidedLabel("权益: -- | 可用: -- | 风险度: --", min_width=140)
        self.funds_label.setObjectName("fundMetric")
        self.margin_label = ElidedLabel("保证金: -- | 冻结: --", min_width=100)
        self.margin_label.setObjectName("fundMetric")
        self.strategy_summary_label = ElidedLabel("监控合约: --", min_width=90)
        self.strategy_summary_label.setObjectName("fundMetric")

        funds_layout.addWidget(self.funds_label, 3)
        funds_layout.addWidget(make_divider())
        funds_layout.addWidget(self.margin_label, 2)
        funds_layout.addWidget(make_divider())
        funds_layout.addWidget(self.strategy_summary_label, 1)
        root.addWidget(funds_bar)

        # --- Explicit pause / unknown / untracked risk alert bar ---
        self.alert_bar = QFrame()
        self.alert_bar.setObjectName("workspaceAlert")
        self.alert_bar.setProperty("level", "warn")
        alert_layout = QHBoxLayout(self.alert_bar)
        alert_layout.setContentsMargins(10, 4, 10, 4)
        alert_layout.setSpacing(8)
        self.alert_label = ElidedLabel("", min_width=180)
        self.alert_label.setObjectName("alertBannerText")
        self.resume_pause_btn = QPushButton("核对并解除暂停")
        self.resume_pause_btn.setObjectName("resumePauseBtn")
        self.resume_pause_btn.clicked.connect(lambda _checked=False: self.resume_pause_requested.emit())
        self.resume_pause_btn.setVisible(False)
        self.reconcile_now_btn = QPushButton("立即核对")
        self.reconcile_now_btn.setObjectName("resumePauseBtn")
        self.reconcile_now_btn.setToolTip("立即触发策略内核重新查询账户并自动核对未确认委托")
        self.reconcile_now_btn.clicked.connect(lambda _checked=False: self.reconcile_now_requested.emit())
        self.reconcile_now_btn.setVisible(False)
        alert_layout.addWidget(self.alert_label, 1)
        alert_layout.addWidget(self.resume_pause_btn)
        alert_layout.addWidget(self.reconcile_now_btn)
        self.alert_bar.setVisible(False)
        root.addWidget(self.alert_bar)

    def render_account_banner(self, banner: AccountBannerState, *, detail_tooltip: str = "") -> None:
        self.bridge_account_btn.setText(banner.pill_text)
        self.bridge_account_btn.setProperty("connState", banner.conn_state)
        self.bridge_account_btn.setToolTip(banner.tooltip)
        repolish(self.bridge_account_btn)

        self.account_label.setText(banner.status_text)
        self.account_label.setToolTip(detail_tooltip or banner.status_text)
        self.account_dot.setProperty("state", banner.dot_state)
        repolish(self.account_dot)

    def render_bridge_banner(self, banner: BridgeBannerState) -> None:
        self.bridge_label.setText(banner.text)
        self.bridge_label.setToolTip(banner.tooltip)
        self.bridge_dot.setProperty("state", banner.dot_state)
        repolish(self.bridge_dot)

    def render_feed_banner(self, banner: FeedBannerState) -> None:
        self.feed_label.setText(banner.text)
        self.feed_dot.setProperty("state", banner.dot_state)
        repolish(self.feed_dot)

    def render_funds(self, funds: FundsStripState) -> None:
        self.funds_label.setText(funds.funds_text)
        self.margin_label.setText(funds.margin_text)

    def render_alert_banner(self, alert: AlertBannerState) -> None:
        self.alert_bar.setVisible(alert.visible)
        if not alert.visible:
            self.resume_pause_btn.setVisible(False)
            self.resume_pause_btn.setEnabled(False)
            self.reconcile_now_btn.setVisible(False)
            return
        self.alert_bar.setProperty("level", alert.level)
        self.alert_label.setText(alert.text)
        self.alert_label.setToolTip(alert.tooltip or alert.text)
        self.resume_pause_btn.setVisible(alert.can_resume_pause)
        self.resume_pause_btn.setEnabled(alert.can_resume_pause)
        self.reconcile_now_btn.setVisible(alert.can_reconcile_now and not alert.can_resume_pause)
        repolish(self.alert_bar)

    def set_strategy_summary(self, text: str) -> None:
        self.strategy_summary_label.setText(text)

    def set_running_state(self, running: bool) -> None:
        if running:
            self.bridge_combo.setEnabled(False)
            self.start_btn.setEnabled(False)
            self.stop_btn.setEnabled(True)
        else:
            if not self._custom_bridge:
                self.bridge_combo.setEnabled(True)
            self.start_btn.setEnabled(True)
            self.stop_btn.setEnabled(False)
