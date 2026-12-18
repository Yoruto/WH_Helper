"""OnlineTrader-styled PySide6 trading workbench exposing Strategy Core & TradingBridge."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import sys
import threading
from typing import Any

from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtGui import QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from contracts import (
    AccountConnectionReport,
    AccountConnectionState,
    AccountSnapshot,
    BridgeError,
    BridgeStatus,
    LaunchableBridge,
    MarketFeed,
    OrderIntent,
    TradingBridge,
    WatchlistBridge,
    WatchlistSyncResult,
    is_terminal_order_status,
)
from strategy_core.runtime import MultiSymbolRunner, default_symbol_spec, resolve_contract_id
from strategy_core.scheduling import TradingCalendar, resolve_session_window
from strategy_core.state import StateStore
from workbench.factory import create_bridge, extract_wh6_contract_map
from workbench.reasons import format_reason_text, status_badge_for_decision
from workbench.strategy_params_panel import StrategyParametersPanel
from workbench.styles import STYLE
from workbench.symbols_panel import compute_symbol_metrics, open_symbol_dialog
from workbench.widgets import ElidedLabel, MinuteCandles, StatusBadge, WorkspaceNavigation, make_card

_BEIJING = timezone(timedelta(hours=8))

_ACCOUNT_STATE_LABELS: dict[AccountConnectionState, str] = {
    AccountConnectionState.CONNECTED: "已连接 (CONNECTED)",
    AccountConnectionState.PARTIAL: "部分就绪 (PARTIAL)",
    AccountConnectionState.NOT_LOGGED_IN: "未登录账户 (NOT_LOGGED_IN)",
    AccountConnectionState.ACCOUNT_MISMATCH: "账号不匹配 (ACCOUNT_MISMATCH)",
    AccountConnectionState.DISCONNECTED: "未连接 (DISCONNECTED)",
    AccountConnectionState.UNHEALTHY: "连接异常 (UNHEALTHY)",
}


def evaluate_account_connection(
    bridge: TradingBridge,
    *,
    status: BridgeStatus | None = None,
    snapshot: AccountSnapshot | None = None,
    error: str | None = None,
) -> AccountConnectionReport:
    """Evaluate whether the active bridge is connected to a user trading account."""
    check_fn = getattr(bridge, "check_account_connection", None)
    if callable(check_fn):
        try:
            report = check_fn(snapshot=snapshot)
            if isinstance(report, AccountConnectionReport):
                if error and report.state == AccountConnectionState.CONNECTED:
                    return AccountConnectionReport(
                        state=AccountConnectionState.UNHEALTHY,
                        account_connected=False,
                        trading_ready=False,
                        account_id=report.account_id,
                        expected_account=report.expected_account,
                        process_running=report.process_running,
                        account_window_open=report.account_window_open,
                        account_window_minimized=report.account_window_minimized,
                        funds_readable=False,
                        positions_readable=False,
                        orders_readable=False,
                        message=error,
                        details={**report.details, "refresh_error": error},
                    )
                return report
        except Exception as exc:
            error = error or str(exc)

    st = status or bridge.get_status()
    acct_id = (st.account_id or "").strip() or None
    if error or not st.connected:
        return AccountConnectionReport(
            state=AccountConnectionState.DISCONNECTED,
            account_connected=False,
            trading_ready=False,
            account_id=None,
            process_running=False,
            message=error or st.message or "未连接到交易终端",
        )
    if not acct_id:
        return AccountConnectionReport(
            state=AccountConnectionState.NOT_LOGGED_IN,
            account_connected=False,
            trading_ready=False,
            account_id=None,
            process_running=True,
            message="终端已连接，但尚未检测到已登录的用户交易账户",
        )
    if not st.ready:
        return AccountConnectionReport(
            state=AccountConnectionState.UNHEALTHY,
            account_connected=bool(st.account_connected or acct_id),
            trading_ready=False,
            account_id=acct_id,
            process_running=True,
            message=st.message or "Bridge 当前未就绪",
        )
    funds_ok = True
    pos_ok = True
    ord_ok = True
    acct_win_open = True
    acct_win_min = False
    if snapshot is not None:
        funds_ok = snapshot.equity is not None or snapshot.available is not None
        pos_ok = snapshot.positions is not None
        ord_ok = snapshot.orders is not None
        acct_win_open = bool(snapshot.extra.get("account_window_open", True))
        acct_win_min = bool(snapshot.extra.get("account_window_minimized", False))
    if acct_win_min or not acct_win_open or not funds_ok or not pos_ok or not ord_ok:
        return AccountConnectionReport(
            state=AccountConnectionState.PARTIAL,
            account_connected=True,
            trading_ready=False,
            account_id=acct_id,
            process_running=True,
            account_window_open=acct_win_open,
            account_window_minimized=acct_win_min,
            funds_readable=funds_ok,
            positions_readable=pos_ok,
            orders_readable=ord_ok,
            message=f"已连接用户账户 {acct_id}，但账户窗口或资金/持仓数据暂未就绪",
        )
    return AccountConnectionReport(
        state=AccountConnectionState.CONNECTED,
        account_connected=True,
        trading_ready=True,
        account_id=acct_id,
        process_running=True,
        account_window_open=acct_win_open,
        account_window_minimized=acct_win_min,
        funds_readable=funds_ok,
        positions_readable=pos_ok,
        orders_readable=ord_ok,
        message=f"已连接用户账户 {acct_id}",
    )


class _AccountRefreshWorker(QThread):
    """Fetch account snapshot and user account connection status off the Qt main thread."""

    snapshot_ready = Signal(object, object, object)
    refresh_failed = Signal(str, object, object)

    def __init__(self, bridge: TradingBridge) -> None:
        super().__init__()
        self._bridge = bridge

    def run(self) -> None:
        try:
            if not self._bridge.get_status().connected:
                self._bridge.connect()
            try_fn = getattr(self._bridge, "try_get_account", None)
            if callable(try_fn):
                snap = try_fn(timeout=0.05)
                if snap is None:
                    return
            else:
                snap = self._bridge.get_account()
            status = self._bridge.get_status()
            report = evaluate_account_connection(self._bridge, status=status, snapshot=snap)
            self.snapshot_ready.emit(snap, status, report)
        except BridgeError as exc:
            report = evaluate_account_connection(self._bridge, error=str(exc))
            status = self._bridge.get_status()
            self.refresh_failed.emit(str(exc), status, report)
        except Exception as exc:
            report = evaluate_account_connection(self._bridge, error=str(exc))
            status = self._bridge.get_status()
            self.refresh_failed.emit(str(exc), status, report)


class _EngineWorker(QThread):
    tick_events = Signal(list)
    feed_status = Signal(dict)
    log_line = Signal(str)
    stopped_cleanly = Signal()

    def __init__(
        self,
        config: dict[str, Any],
        *,
        bridge: TradingBridge,
        market_feed: MarketFeed | None = None,
        calendar: TradingCalendar | None = None,
    ) -> None:
        super().__init__()
        # Copy immutable snapshots so UI edits never race with the strategy thread.
        self.config = {
            **config,
            "symbols": [dict(s) for s in config.get("symbols", [])],
            "trade": dict(config.get("trade", {})),
        }
        self.bridge = bridge
        self.market_feed = market_feed
        self.calendar = calendar
        self._stop_flag = False
        self._runner_lock = threading.Lock()
        self._runner: MultiSymbolRunner | None = None
        self._staged_trade: dict[str, Any] | None = None

    def request_stop(self) -> None:
        self._stop_flag = True

    def update_trade_settings(self, new_trade: dict[str, Any]) -> None:
        """Atomically deliver a fresh trade settings snapshot to the running runner."""
        snap = dict(new_trade)
        with self._runner_lock:
            if self._runner is not None:
                self._runner.update_settings(snap)
            else:
                self._staged_trade = snap

    def run(self) -> None:
        runner: MultiSymbolRunner | None = None
        try:
            with self._runner_lock:
                initial_trade = dict(self._staged_trade or self.config["trade"])
                self._staged_trade = None
            runner = MultiSymbolRunner(
                ctp_front=self.config.get("ctp_front", "tcp://182.254.243.31:30011"),
                symbols=self.config["symbols"],
                settings=initial_trade,
                bridge=self.bridge,
                market_feed=self.market_feed,
                calendar=self.calendar,
                state_path=self.config.get("state_file", ".local/wh6-bridge/state.json"),
                broker_id=self.config.get("broker_id", "9999"),
            )
            with self._runner_lock:
                self._runner = runner
                if self._staged_trade is not None:
                    runner.update_settings(self._staged_trade)
                    self._staged_trade = None
            status = self.bridge.get_status()
            self.log_line.emit(
                f"启动策略引擎: bridge={status.bridge_name} | account={status.account_id or '--'} | "
                f"mode=LIVE | feed={runner.ctp_front}"
            )
            runner.start()
            last_status = 0.0
            last_bridge_warn = 0.0
            while not self._stop_flag:
                try:
                    events = runner.step()
                except BridgeError as exc:
                    now = datetime.now().timestamp()
                    if now - last_bridge_warn >= 5.0:
                        last_bridge_warn = now
                        self.log_line.emit(f"[WARN] Bridge 暂不可用，等待恢复: {exc}")
                    self.msleep(1000)
                    continue
                if events:
                    self.tick_events.emit(events)
                now = datetime.now().timestamp()
                if now - last_status >= 1.0:
                    last_status = now
                    self.feed_status.emit(runner.client.status())
                self.msleep(100)
        except Exception as exc:
            self.log_line.emit(f"[ERROR] 引擎异常退出: {exc}")
        finally:
            with self._runner_lock:
                self._runner = None
            if runner is not None:
                try:
                    runner.stop()
                except Exception as exc:
                    self.log_line.emit(f"[WARN] 停止引擎时发生异常: {exc}")
            self.feed_status.emit({"state": "STOPPED"})
            self.log_line.emit("行情与策略引擎已停止")
            self.stopped_cleanly.emit()


def _configure_table(grid: QTableWidget) -> None:
    grid.setAlternatingRowColors(True)
    grid.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    grid.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    grid.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    grid.verticalHeader().setVisible(False)
    grid.verticalHeader().setDefaultSectionSize(28)
    grid.setShowGrid(False)


def _fmt_price(val: Any) -> str:
    if val is None or val == "":
        return "--"
    try:
        dec = Decimal(str(val))
        return format(dec.normalize(), "f") if dec != 0 else "0"
    except (InvalidOperation, ValueError):
        return str(val)


def _fmt_focus(last_val: Any, triggers: dict[str, str], spec: dict[str, Any]) -> str:
    long_line = triggers.get("LONG")
    short_line = triggers.get("SHORT")
    if not long_line or not short_line:
        return f"开±{spec.get('open_offset', '--')} / 止{spec.get('stop_offset', '--')} / 盈{spec.get('profit_offset', '--')}"
    try:
        if last_val is not None:
            last_d = Decimal(str(last_val))
            l_d = Decimal(long_line)
            s_d = Decimal(short_line)
            dist_l = l_d - last_d
            dist_s = last_d - s_d
            if abs(dist_l) <= abs(dist_s):
                return f"多 {_fmt_price(l_d)} (差 {dist_l:+g})"
            return f"空 {_fmt_price(s_d)} (差 {dist_s:+g})"
    except (InvalidOperation, ValueError):
        pass
    return f"多 {_fmt_price(long_line)} / 空 {_fmt_price(short_line)}"


class StrategyWorkbench(QMainWindow):
    """OnlineTrader-styled PySide6 trading workbench exposing Strategy Core & Bridges."""

    def __init__(
        self,
        config_path: str | Path = "config/symbols_sim.json",
        *,
        bridge_name: str | None = None,
        pid: int | None = None,
        bridge: TradingBridge | None = None,
        market_feed: MarketFeed | None = None,
        calendar: TradingCalendar | None = None,
        auto_refresh_ms: int = 3000,
    ) -> None:
        super().__init__()
        self.config_path = Path(config_path)
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.config.setdefault("trade", {})
        self.config.setdefault("symbols", [])
        self.pid = pid
        self._market_feed = market_feed
        self._calendar_diagnostic: str = "未配置 (使用默认中国期货时段)"
        self._calendar_load_failed: bool = False
        if calendar is not None:
            self._calendar: TradingCalendar | None = calendar
            self._calendar_diagnostic = f"外部注入: {calendar.calendar_id} ({calendar.calendar_version}, complete={calendar.is_complete})"
        else:
            self._calendar = self._load_configured_calendar()
        self._auto_refresh_ms = auto_refresh_ms
        self._worker: _EngineWorker | None = None
        self._account_worker: _AccountRefreshWorker | None = None
        self._closing_pending: bool = False
        self._close_account_wait_ms: int = 2000
        self._close_worker_wait_ms: int = 5000
        self._deferred_close_connected: set[int] = set()
        self._latest_snapshot: AccountSnapshot | None = None
        self._latest_account_report: AccountConnectionReport | None = None
        self._last_account_state: AccountConnectionState | None = None
        self._custom_bridge = bridge is not None
        self._bridge: TradingBridge = bridge or create_bridge(
            bridge_name or self.config.get("bridge", "wh6"),
            self.config,
            pid=pid,
            dry_run=False,
        )
        self._row_by_contract: dict[str, int] = {}
        self._latest_events: dict[str, dict[str, Any]] = {}
        self._saved_states: dict[str, dict[str, Any]] = {}
        self._last_feed_status: dict[str, Any] = {"state": "STOPPED"}
        self._last_logged_reason: dict[str, str] = {}
        log_cfg = self.config.get("log_file")
        self._log_file: Path | None = (
            Path(log_cfg)
            if log_cfg
            else (None if os.environ.get("QT_QPA_PLATFORM") == "offscreen" else Path(".local/workbench_runtime.log"))
        )

        self.setWindowTitle("WH_Helper 策略工作台 (DSV)")
        resolved_bridge_name = (
            self._bridge.get_status().bridge_name
            if self._custom_bridge
            else (bridge_name or self.config.get("bridge", "wh6"))
        )
        self._build_ui(default_bridge=resolved_bridge_name)
        self._apply_initial_geometry()
        self._load_saved_states()
        self._populate_symbols_table()
        self._refresh_session_table()
        self._refresh_diagnostics()
        if self._calendar_load_failed:
            self.append_log(f"[ERROR] 交易日历{self._calendar_diagnostic}，已拒绝将未知日历视为可交易时段")
        self.refresh_account_snapshot()

        self._refresh_timer = QTimer(self)
        self._refresh_timer.timeout.connect(self._schedule_account_refresh)
        if auto_refresh_ms > 0:
            self._refresh_timer.start(auto_refresh_ms)

        self._clock_timer = QTimer(self)
        self._clock_timer.timeout.connect(self._update_clock)
        self._clock_timer.start(1000)
        self._update_clock()

    @staticmethod
    def _invalid_calendar_sentinel() -> TradingCalendar:
        return TradingCalendar.from_record(
            {
                "schema_version": "TRADING_CALENDAR/1",
                "calendar_id": "configured-calendar-load-failed",
                "calendar_version": "invalid",
                "complete": False,
                "coverage_from_utc": "2000-01-01T00:00:00Z",
                "coverage_to_utc": "2000-01-02T00:00:00Z",
                "contracts": [],
            }
        )

    def _load_configured_calendar(self) -> TradingCalendar | None:
        cal_file = self.config.get("calendar_file")
        if not cal_file:
            self._calendar_diagnostic = "未配置 (使用默认中国期货时段)"
            self._calendar_load_failed = False
            return None
        path = Path(str(cal_file))
        if not path.is_absolute():
            path = (self.config_path.parent / path).resolve()
        if not path.exists():
            self._calendar_load_failed = True
            self._calendar_diagnostic = f"加载失败: 文件不存在 ({path})"
            return self._invalid_calendar_sentinel()
        try:
            record = json.loads(path.read_text(encoding="utf-8-sig"))
            cal = TradingCalendar.from_record(record)
            self._calendar_load_failed = False
            self._calendar_diagnostic = f"已加载: {cal.calendar_id} ({cal.calendar_version}, complete={cal.is_complete})"
            return cal
        except Exception as exc:
            self._calendar_load_failed = True
            self._calendar_diagnostic = f"加载失败: {exc} ({path})"
            return self._invalid_calendar_sentinel()

    def _apply_initial_geometry(self) -> None:
        """Size and place the workbench comfortably inside the active screen's available area."""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            # Reserve comfortable headroom for OS window titlebar/frame and taskbar.
            max_w = max(860, avail.width() - 28)
            max_h = max(560, avail.height() - 48)
            target_w = min(1360, max_w)
            target_h = min(780, max_h)
            self.setMinimumSize(min(900, max_w), min(580, max_h))
            self.resize(target_w, target_h)
            pos_x = avail.x() + max(0, (avail.width() - target_w) // 2)
            pos_y = avail.y() + max(0, (avail.height() - target_h - 30) // 2)
            self.move(pos_x, pos_y)
        else:
            target_w = 1280
            self.setMinimumSize(900, 580)
            self.resize(1280, 740)

        if hasattr(self, "_home_hsplit"):
            left_w = max(460, int(target_w * 0.62))
            right_w = max(280, target_w - left_w - 180)
            self._home_hsplit.setSizes([left_w, right_w])

    def _build_ui(self, *, default_bridge: str) -> None:
        panel = QWidget()
        panel.setObjectName("tradingWorkspace")
        panel.setProperty("strategyRunning", False)
        panel.setStyleSheet(STYLE)
        self.setCentralWidget(panel)
        self._workspace_panel = panel

        shell = QVBoxLayout(panel)
        shell.setContentsMargins(8, 0, 10, 6)
        shell.setSpacing(6)

        # --- Top two-row responsive header bar ---
        header = QFrame()
        header.setObjectName("workspaceTop")
        header_col = QVBoxLayout(header)
        header_col.setContentsMargins(10, 5, 10, 5)
        header_col.setSpacing(5)

        # Row 1: Brand + Bridge selector & action controls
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
        if self._custom_bridge:
            self.bridge_combo.setEnabled(False)
        else:
            self.bridge_combo.currentIndexChanged.connect(self._on_bridge_changed)
        top_row.addWidget(self.bridge_combo)

        self.launch_btn = QPushButton("一键启动终端")
        self.launch_btn.clicked.connect(lambda _checked=False: self.launch_terminal())
        top_row.addWidget(self.launch_btn)

        self.start_btn = QPushButton("启动策略 (F5)")
        self.start_btn.setObjectName("strategyStart")
        self.start_btn.clicked.connect(lambda _checked=False: self.start_engine(interactive=True))
        top_row.addWidget(self.start_btn)

        self.stop_btn = QPushButton("停止策略 (F6)")
        self.stop_btn.setObjectName("strategyPause")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(lambda _checked=False: self.stop_engine())
        top_row.addWidget(self.stop_btn)

        self.refresh_btn = QPushButton("检测账户")
        self.refresh_btn.setToolTip("检测用户账户连接状态并刷新资金、持仓与委托")
        self.refresh_btn.clicked.connect(lambda _checked=False: self.refresh_account_snapshot())
        top_row.addWidget(self.refresh_btn)

        header_col.addLayout(top_row)

        h_line = QFrame()
        h_line.setObjectName("headerDivider")
        h_line.setFrameShape(QFrame.Shape.HLine)
        header_col.addWidget(h_line)

        # Row 2: Account connection detection & bridge/feed live status strip
        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(6)

        self.bridge_account_btn = QPushButton("账户 · 检测中")
        self.bridge_account_btn.setObjectName("workspaceAccount")
        self.bridge_account_btn.setProperty("connState", "idle")
        self.bridge_account_btn.setToolTip("点击查看用户账户连接与终端诊断详情")
        self.bridge_account_btn.clicked.connect(lambda _checked=False: self._show_section(3, 1))
        status_row.addWidget(self.bridge_account_btn)

        self.account_dot, self.account_label = self._make_status_pill("账户检测: 检测中...", elided=True)
        self.bridge_dot, self.bridge_label = self._make_status_pill("Bridge: 检测中...", elided=True)
        self.feed_dot, self.feed_label = self._make_status_pill("行情: STOPPED", elided=False)

        status_row.addWidget(self.account_dot)
        status_row.addWidget(self.account_label, 3)
        status_row.addWidget(self._make_divider())
        status_row.addWidget(self.bridge_dot)
        status_row.addWidget(self.bridge_label, 2)
        status_row.addWidget(self._make_divider())
        status_row.addWidget(self.feed_dot)
        status_row.addWidget(self.feed_label)

        header_col.addLayout(status_row)
        shell.addWidget(header)

        QShortcut(QKeySequence("F5"), panel, self.start_btn.click)
        QShortcut(QKeySequence("F6"), panel, self.stop_btn.click)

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
        funds_layout.addWidget(self._make_divider())
        funds_layout.addWidget(self.margin_label, 2)
        funds_layout.addWidget(self._make_divider())
        funds_layout.addWidget(self.strategy_summary_label, 1)
        shell.addWidget(funds_bar)

        # --- Left West navigation tabs ---
        self.nav_tabs = QTabWidget()
        self.nav_tabs.setObjectName("workspaceNavigation")
        self.nav_tabs.setTabBar(WorkspaceNavigation(self.nav_tabs))
        self.nav_tabs.setTabPosition(QTabWidget.TabPosition.West)
        self.nav_tabs.setElideMode(Qt.TextElideMode.ElideNone)
        shell.addWidget(self.nav_tabs, 1)

        self._section_tabs: list[QTabWidget] = []
        self._build_workspace_section()
        self._build_orders_section()
        self._build_strategy_section()
        self._build_diagnostics_section()

        self.clock_label = QLabel()
        self.statusBar().addWidget(self.clock_label)

    @staticmethod
    def _make_status_pill(text: str, *, elided: bool = False) -> tuple[QLabel, QLabel]:
        dot = QLabel()
        dot.setObjectName("statusDot")
        dot.setFixedSize(8, 8)
        dot.setProperty("state", "idle")
        lbl: QLabel = ElidedLabel(text, min_width=60) if elided else QLabel(text)
        lbl.setObjectName("topStatus")
        lbl.setToolTip(text)
        return dot, lbl

    @staticmethod
    def _make_divider() -> QFrame:
        line = QFrame()
        line.setObjectName("fundDivider")
        line.setFrameShape(QFrame.Shape.VLine)
        line.setFixedHeight(16)
        return line

    @staticmethod
    def _repolish(widget: QWidget) -> None:
        style = widget.style()
        style.unpolish(widget)
        style.polish(widget)
        widget.update()

    def _add_section(self, title: str) -> QTabWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 8, 12, 10)
        layout.setSpacing(6)
        sub_tabs = QTabWidget()
        sub_tabs.setObjectName("workspaceSection")
        layout.addWidget(sub_tabs, 1)
        self.nav_tabs.addTab(page, title)
        self._section_tabs.append(sub_tabs)
        return sub_tabs

    def _show_section(self, section_idx: int, sub_idx: int = 0) -> None:
        if 0 <= section_idx < self.nav_tabs.count():
            self.nav_tabs.setCurrentIndex(section_idx)
            sub = self._section_tabs[section_idx]
            if 0 <= sub_idx < sub.count():
                sub.setCurrentIndex(sub_idx)

    # --- Section 1: 交易工作台 ---
    def _build_workspace_section(self) -> None:
        sub = self._add_section("交易工作台")

        # Sub-tab 1: 行情与策略监控
        home = QWidget()
        home_layout = QVBoxLayout(home)
        home_layout.setContentsMargins(0, 8, 0, 0)

        hsplit = QSplitter(Qt.Orientation.Horizontal)
        hsplit.setChildrenCollapsible(False)
        hsplit.setHandleWidth(10)
        home_layout.addWidget(hsplit, 1)

        left_col = QWidget()
        left_layout = QVBoxLayout(left_col)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(8)

        market_card = make_card("监控合约 (DSV 策略实时状态)", left_layout, stretch=3)
        self.sym_table = QTableWidget(0, 6)
        self.sym_table.setObjectName("dashboardGrid")
        self.sym_table.setHorizontalHeaderLabels(
            ["合约 / 品种", "最新价", "当前关注 (触发线与距离)", "策略持仓", "策略状态", "手数 / 偏移"]
        )
        _configure_table(self.sym_table)
        header = self.sym_table.horizontalHeader()
        header.setMinimumSectionSize(58)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.sym_table.setItemDelegateForColumn(4, StatusBadge(self.sym_table))
        self.sym_table.currentCellChanged.connect(self._on_symbol_row_selected)
        market_card.addWidget(self.sym_table, 1)

        quick_row = QHBoxLayout()
        self.quick_toggle_btn = QPushButton("启用/停用选中合约")
        self.quick_toggle_btn.clicked.connect(self._toggle_selected_symbol)
        self.quick_params_btn = QPushButton("调整策略参数 →")
        self.quick_params_btn.clicked.connect(lambda: self._show_section(2, 1))
        self.sync_watchlist_btn = QPushButton("同步自选到终端")
        self.sync_watchlist_btn.clicked.connect(self.sync_watchlist_to_bridge)
        quick_row.addWidget(self.quick_toggle_btn)
        quick_row.addWidget(self.quick_params_btn)
        quick_row.addStretch(1)
        quick_row.addWidget(self.sync_watchlist_btn)
        market_card.addLayout(quick_row)

        candle_card = make_card("分钟线与策略触发位", left_layout, stretch=2)
        candle_hdr = QHBoxLayout()
        self.candle_title_label = ElidedLabel("未选择合约", min_width=100)
        self.candle_title_label.setObjectName("chartTitle")
        self.candle_sub_label = ElidedLabel("1m OHLC · 虚线为实时多/空触发线与止损/止盈位", min_width=80)
        self.candle_sub_label.setObjectName("chartSource")
        self.candle_sub_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        candle_hdr.addWidget(self.candle_title_label, 1)
        candle_hdr.addWidget(self.candle_sub_label, 1)
        candle_card.addLayout(candle_hdr)
        self.candles_widget = MinuteCandles()
        candle_card.addWidget(self.candles_widget, 1)

        right_split = QSplitter(Qt.Orientation.Vertical)
        right_split.setChildrenCollapsible(False)
        right_split.setHandleWidth(8)

        explain_card = make_card("策略解释 (实时推理与边界)", right_split, stretch=3)
        self.decision_status = ElidedLabel("等待启动", min_width=120)
        self.decision_status.setObjectName("decisionStatus")
        self.decision_status.setProperty("tone", "idle")
        self.decision_status.setMinimumHeight(32)
        explain_card.addWidget(self.decision_status)

        self.decision_fields: dict[str, QLabel] = {}
        for field in (
            "多头触发",
            "空头触发",
            "距离最近触发",
            "日内振幅 / 几何上限",
            "持仓 / 止损 / 止盈",
            "最后报价 (买一/卖一)",
        ):
            band = QFrame()
            band.setObjectName("decisionField")
            line = QHBoxLayout(band)
            line.setContentsMargins(8, 3, 8, 3)
            k_lbl = QLabel(field)
            v_lbl = QLabel("--")
            v_lbl.setObjectName("decisionValue")
            v_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            line.addWidget(k_lbl, 1)
            line.addWidget(v_lbl, 1)
            explain_card.addWidget(band)
            self.decision_fields[field] = v_lbl

        self.decision_reason = QLabel("请在左侧选择合约，启动策略后将实时展示 DSV 开仓、过滤与保护状态。")
        self.decision_reason.setObjectName("decisionReason")
        self.decision_reason.setWordWrap(True)
        self.decision_reason.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        explain_card.addWidget(self.decision_reason, 1)

        events_card = make_card("重要事件", right_split, stretch=2)
        self.events_table = QTableWidget(0, 3)
        self.events_table.setObjectName("dashboardGrid")
        self.events_table.setHorizontalHeaderLabels(["时间", "合约", "事件"])
        _configure_table(self.events_table)
        ev_hdr = self.events_table.horizontalHeader()
        ev_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        ev_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        ev_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        events_card.addWidget(self.events_table, 1)

        hsplit.addWidget(left_col)
        hsplit.addWidget(right_split)
        hsplit.setStretchFactor(0, 13)
        hsplit.setStretchFactor(1, 7)
        hsplit.setSizes([820, 400])
        self._home_hsplit = hsplit

        sub.addTab(home, "行情与策略监控")

        # Sub-tab 2: 策略持仓与实盘状态
        pos_page = QWidget()
        pos_layout = QVBoxLayout(pos_page)
        pos_layout.setContentsMargins(0, 8, 0, 0)
        pos_layout.setSpacing(10)

        st_card = make_card("策略引擎持仓与日内风控状态 (StateStore)", pos_layout, stretch=1)
        self.strategy_state_table = QTableWidget(0, 8)
        self.strategy_state_table.setHorizontalHeaderLabels(
            ["合约", "策略持仓", "理论入场价", "止损 / 止盈偏移", "最高浮盈 (peak)", "80%保护 / 半仓", "当日净亏 / 连损", "日停状态"]
        )
        _configure_table(self.strategy_state_table)
        self.strategy_state_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        st_card.addWidget(self.strategy_state_table, 1)

        st_btn_row = QHBoxLayout()
        refresh_state_btn = QPushButton("刷新策略状态")
        refresh_state_btn.clicked.connect(self._load_saved_states)
        st_btn_row.addStretch(1)
        st_btn_row.addWidget(refresh_state_btn)
        st_card.addLayout(st_btn_row)

        real_pos_card = make_card("实际持仓 (Bridge 柜台)", pos_layout, stretch=1)
        self.pos_table = QTableWidget(0, 6)
        self.pos_table.setHorizontalHeaderLabels(["合约", "方向", "总仓", "今仓", "昨仓", "均价"])
        _configure_table(self.pos_table)
        self.pos_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        real_pos_card.addWidget(self.pos_table, 1)
        pos_btn_row = QHBoxLayout()
        self.close_selected_btn = QPushButton("平选中持仓 (1手)")
        self.close_selected_btn.clicked.connect(self._close_selected_position)
        pos_btn_row.addStretch(1)
        pos_btn_row.addWidget(self.close_selected_btn)
        real_pos_card.addLayout(pos_btn_row)

        sub.addTab(pos_page, "策略持仓与实盘")

    # --- Section 2: 委托与成交 ---
    def _build_orders_section(self) -> None:
        sub = self._add_section("委托与成交")

        ord_page = QWidget()
        ord_layout = QVBoxLayout(ord_page)
        ord_layout.setContentsMargins(0, 8, 0, 0)
        ord_card = make_card("实际委托 (Bridge)", ord_layout, stretch=1)
        self.ord_table = QTableWidget(0, 8)
        self.ord_table.setHorizontalHeaderLabels(
            ["时间", "合约", "状态", "买卖", "开平", "委托价", "数量/已成", "委托号"]
        )
        _configure_table(self.ord_table)
        self.ord_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        ord_card.addWidget(self.ord_table, 1)
        ord_btn_row = QHBoxLayout()
        self.cancel_selected_btn = QPushButton("撤选中委托")
        self.cancel_selected_btn.clicked.connect(self._cancel_selected_order)
        ord_btn_row.addStretch(1)
        ord_btn_row.addWidget(self.cancel_selected_btn)
        ord_card.addLayout(ord_btn_row)
        sub.addTab(ord_page, "当前委托")

        trd_page = QWidget()
        trd_layout = QVBoxLayout(trd_page)
        trd_layout.setContentsMargins(0, 8, 0, 0)
        trd_card = make_card("实际成交记录 (Bridge)", trd_layout, stretch=1)
        self.trades_table = QTableWidget(0, 7)
        self.trades_table.setHorizontalHeaderLabels(
            ["成交时间", "合约", "买卖", "开平", "成交价", "手数", "成交号"]
        )
        _configure_table(self.trades_table)
        self.trades_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        trd_card.addWidget(self.trades_table, 1)
        sub.addTab(trd_page, "成交记录")

    # --- Section 3: 策略参数 ---
    def _build_strategy_section(self) -> None:
        sub = self._add_section("策略参数")

        # Sub-tab 1: 监控合约与偏移
        sym_page = QWidget()
        sym_layout = QVBoxLayout(sym_page)
        sym_layout.setContentsMargins(0, 8, 0, 0)

        cfg_card = make_card("监控合约与偏移参数", sym_layout, stretch=1)
        self.cfg_sym_table = QTableWidget(0, 10)
        self.cfg_sym_table.setHorizontalHeaderLabels(
            ["品种", "标准合约", "WH6代码", "开关", "手数", "开仓偏移", "止损偏移", "止盈偏移", "几何上限", "半仓比例"]
        )
        _configure_table(self.cfg_sym_table)
        self.cfg_sym_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.cfg_sym_table.currentCellChanged.connect(self._on_cfg_symbol_selected)
        cfg_card.addWidget(self.cfg_sym_table, 1)

        self.symbol_preview_label = QLabel("选中合约后显示几何过滤上限与单手止损/止盈风险估算")
        self.symbol_preview_label.setObjectName("workspaceNote")
        cfg_card.addWidget(self.symbol_preview_label)

        sym_btn_row = QHBoxLayout()
        self.add_symbol_btn = QPushButton("添加合约")
        self.edit_symbol_btn = QPushButton("编辑偏移与手数")
        self.toggle_symbol_btn = QPushButton("启用/停用")
        self.remove_symbol_btn = QPushButton("删除合约")
        self.add_symbol_btn.clicked.connect(self._prompt_add_symbol)
        self.edit_symbol_btn.clicked.connect(self._prompt_edit_symbol)
        self.toggle_symbol_btn.clicked.connect(self._toggle_selected_cfg_symbol)
        self.remove_symbol_btn.clicked.connect(self._remove_selected_symbol)
        sym_btn_row.addStretch(1)
        sym_btn_row.addWidget(self.add_symbol_btn)
        sym_btn_row.addWidget(self.edit_symbol_btn)
        sym_btn_row.addWidget(self.toggle_symbol_btn)
        sym_btn_row.addWidget(self.remove_symbol_btn)
        cfg_card.addLayout(sym_btn_row)
        sub.addTab(sym_page, "监控合约")

        # Sub-tab 2: 交易策略参数 (OnlineTrader TradeParametersPanel)
        params_page = QWidget()
        params_layout = QVBoxLayout(params_page)
        params_layout.setContentsMargins(0, 8, 0, 0)
        self.strategy_params_panel = StrategyParametersPanel()
        self.strategy_params_panel.load_settings(self.config.get("trade", {}))
        self.strategy_params_panel.save_requested.connect(self._on_trade_params_saved)
        params_layout.addWidget(self.strategy_params_panel, 1)
        sub.addTab(params_page, "交易策略参数")

        # Sub-tab 3: 交易时段与规则
        sess_page = QWidget()
        sess_layout = QVBoxLayout(sess_page)
        sess_layout.setContentsMargins(0, 8, 0, 0)
        sess_card = make_card("合约交易时段解析 (Scheduling)", sess_layout, stretch=1)
        self.session_table = QTableWidget(0, 6)
        self.session_table.setHorizontalHeaderLabels(
            ["品种", "标准合约", "当前交易日", "开盘时间", "收盘时间", "收盘自动强平"]
        )
        _configure_table(self.session_table)
        self.session_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        sess_card.addWidget(self.session_table, 1)
        sess_btn_row = QHBoxLayout()
        refresh_sess_btn = QPushButton("刷新时段解析")
        refresh_sess_btn.clicked.connect(self._refresh_session_table)
        sess_btn_row.addStretch(1)
        sess_btn_row.addWidget(refresh_sess_btn)
        sess_card.addLayout(sess_btn_row)
        sub.addTab(sess_page, "交易时段")

    # --- Section 4: 日志与诊断 ---
    def _build_diagnostics_section(self) -> None:
        sub = self._add_section("日志与诊断")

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
        sub.addTab(log_page, "运行日志")

        diag_page = QWidget()
        diag_layout = QVBoxLayout(diag_page)
        diag_layout.setContentsMargins(0, 8, 0, 0)
        diag_card = make_card("Bridge 与行情诊断", diag_layout, stretch=1)
        self.diag_table = QTableWidget(0, 2)
        self.diag_table.setHorizontalHeaderLabels(["诊断项", "当前值"])
        _configure_table(self.diag_table)
        self.diag_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.diag_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        diag_card.addWidget(self.diag_table, 1)
        diag_btn_row = QHBoxLayout()
        self.check_account_btn = QPushButton("检测用户账户连接")
        self.check_account_btn.clicked.connect(
            lambda _checked=False: self.check_account_connection(attempt_connect=True, blocking=True)
        )
        refresh_diag_btn = QPushButton("刷新诊断")
        refresh_diag_btn.clicked.connect(lambda _checked=False: self._refresh_diagnostics())
        diag_btn_row.addStretch(1)
        diag_btn_row.addWidget(self.check_account_btn)
        diag_btn_row.addWidget(refresh_diag_btn)
        diag_card.addLayout(diag_btn_row)
        sub.addTab(diag_page, "连接诊断")

    # --- Theme & clock helpers ---
    def _set_running_theme(self, running: bool) -> None:
        if self._workspace_panel.property("strategyRunning") == running:
            return
        self._workspace_panel.setProperty("strategyRunning", running)
        themed_names = {"tradingWorkspace", "workspaceTop", "workspaceFunds", "workspacePage", "workbenchScroll"}
        for widget in (self._workspace_panel, *self._workspace_panel.findChildren(QWidget)):
            if not isinstance(widget, QTabWidget) and widget.objectName() not in themed_names:
                continue
            self._repolish(widget)

    def _update_clock(self) -> None:
        now_bj = datetime.now(_BEIJING)
        first_cid = next((resolve_contract_id(s) for s in self.config.get("symbols", [])), None)
        tday = "--"
        if first_cid:
            try:
                tday = resolve_session_window(first_cid, now_bj).trading_day
            except Exception:
                tday = "--"
        self.clock_label.setText(f"北京时间 {now_bj:%H:%M:%S}    交易日 {tday}")

    # --- Events & logs ---
    def append_log(self, msg: str) -> None:
        now_bj = datetime.now(_BEIJING)
        ts = now_bj.strftime("%H:%M:%S")
        self.log_view.append(f"[{ts}] {msg}")
        if self._log_file is not None:
            try:
                self._log_file.parent.mkdir(parents=True, exist_ok=True)
                with self._log_file.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{now_bj:%Y-%m-%d %H:%M:%S}] {msg}\n")
            except Exception:
                pass

    def _record_important_event(self, contract_id: str, text: str) -> None:
        ts = datetime.now(_BEIJING).strftime("%H:%M:%S")
        self.events_table.insertRow(0)
        self.events_table.setItem(0, 0, QTableWidgetItem(ts))
        self.events_table.setItem(0, 1, QTableWidgetItem(contract_id))
        self.events_table.setItem(0, 2, QTableWidgetItem(text))
        while self.events_table.rowCount() > 100:
            self.events_table.removeRow(self.events_table.rowCount() - 1)

    def _on_bridge_changed(self) -> None:
        if self._custom_bridge:
            return
        bridge_name = str(self.bridge_combo.currentData())
        self._bridge.disconnect()
        self._latest_snapshot = None
        self._latest_account_report = None
        self._last_account_state = None
        self._bridge = create_bridge(bridge_name, self.config, pid=self.pid, dry_run=False)
        self.append_log(f"切换 Bridge -> {bridge_name} (实单执行)")
        self.refresh_account_snapshot()
        self._refresh_diagnostics()

    def _is_engine_running(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def _save_config(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(
            json.dumps(self.config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self.config_path)
        refresh_fn = getattr(self._bridge, "refresh_contract_map", None)
        if callable(refresh_fn):
            refresh_fn(extract_wh6_contract_map(self.config))

    def _on_trade_params_saved(self, new_trade: dict[str, Any]) -> None:
        # Swap a complete immutable snapshot atomically rather than clear()+update() in-place.
        snapshot = dict(new_trade)
        self.config["trade"] = snapshot
        if self._worker is not None and hasattr(self._worker, "update_trade_settings"):
            self._worker.update_trade_settings(snapshot)
        self._save_config()
        self.append_log("已保存 DSV 全局策略参数 (trade)")
        self._record_important_event("全局配置", "DSV 策略参数已保存并生效")

    def _load_saved_states(self) -> None:
        state_file = Path(self.config.get("state_file", ".local/wh6-bridge/state.json"))
        if state_file.exists():
            try:
                self._saved_states = StateStore(state_file).load()
            except Exception:
                self._saved_states = {}
        else:
            self._saved_states = {}
        self._refresh_strategy_state_table()

    def _has_open_position_or_order(self, contract_id: str) -> bool:
        target = contract_id.strip().upper()
        snap = self._latest_snapshot
        if snap is not None:
            for pos in snap.positions or []:
                if pos.contract.strip().upper() == target and pos.total_qty > 0:
                    return True
            for order in snap.orders or []:
                if order.contract.strip().upper() == target and not is_terminal_order_status(order.status):
                    return True
        state_file = Path(self.config.get("state_file", ".local/wh6-bridge/state.json"))
        if state_file.exists():
            saved = StateStore(state_file).load()
            sym_st = saved.get(contract_id) or next(
                (v for k, v in saved.items() if k.strip().upper() == target),
                None,
            )
            if sym_st is not None:
                if sym_st.get("position") is not None or sym_st.get("pending_order") is not None:
                    return True
        return False

    # --- Tables & strategy rendering ---
    def _populate_symbols_table(self) -> None:
        symbols = self.config.get("symbols", [])
        self.sym_table.setRowCount(len(symbols))
        self.cfg_sym_table.setRowCount(len(symbols))
        self._row_by_contract = {}
        enabled_count = 0
        running = self._is_engine_running()

        for row, s in enumerate(symbols):
            cid = resolve_contract_id(s)
            self._row_by_contract[cid] = row
            enabled = bool(s.get("enabled", True))
            if enabled:
                enabled_count += 1
            wh6_code = str(s.get("wh6_code") or cid.split(".", 1)[-1])
            ev = self._latest_events.get(cid)
            st = (ev.get("strategy_state") if ev else None) or self._saved_states.get(cid) or {}
            pos = st.get("position")
            pending = st.get("pending_order")
            day_stop = bool(st.get("day_stop"))
            reason = ev["outcome"]["decision"].get("reason") if ev else None
            triggers = ev.get("trigger_prices", {}) if ev else {}
            last_val = ev.get("last") if ev else None

            badge_text, _ = status_badge_for_decision(
                enabled=enabled,
                engine_running=running,
                reason=reason,
                has_position=pos is not None,
                has_pending=pending is not None,
                day_stop=day_stop,
                protected=bool(pos and pos.get("protected")),
            )
            if pos:
                side_cn = "多" if pos.get("direction") == "LONG" else "空"
                pos_text = f"{side_cn} {pos.get('owned', 0)}"
            else:
                pos_text = "0"

            name = str(s.get("name", ""))
            title_text = f"{cid}  {name}" if name else cid
            if not enabled:
                title_text = f"{title_text} [停用]"

            vol = s.get("order_volume", 1)
            vol_text = "自动" if int(vol or 0) == 0 else f"{vol}手"
            off_text = f"{vol_text} | {s['open_offset']}/{s['stop_offset']}/{s['profit_offset']}"
            focus_text = _fmt_focus(last_val, triggers, s)

            main_vals = [
                title_text,
                _fmt_price(last_val),
                focus_text,
                pos_text,
                badge_text,
                off_text,
            ]
            for col, text in enumerate(main_vals):
                item = QTableWidgetItem(text)
                if col == 0:
                    item.setData(Qt.ItemDataRole.UserRole, cid)
                self.sym_table.setItem(row, col, item)

            geom_text, _ = compute_symbol_metrics(s)
            cfg_vals = [
                name,
                cid,
                wh6_code,
                "启用" if enabled else "停用",
                vol_text,
                str(s["open_offset"]),
                str(s["stop_offset"]),
                str(s["profit_offset"]),
                geom_text,
                str(s.get("half_close_ratio", "0.4")),
            ]
            for col, text in enumerate(cfg_vals):
                item = QTableWidgetItem(text)
                if col == 0:
                    item.setData(Qt.ItemDataRole.UserRole, cid)
                self.cfg_sym_table.setItem(row, col, item)

        self.strategy_summary_label.setText(f"监控合约: {enabled_count} 启用 / {len(symbols)} 总计")
        if self.sym_table.rowCount() > 0 and self.sym_table.currentRow() < 0:
            self.sym_table.selectRow(0)
        else:
            self._update_selected_explanation()

    def _refresh_strategy_state_table(self) -> None:
        symbols = self.config.get("symbols", [])
        self.strategy_state_table.setRowCount(len(symbols))
        for row, s in enumerate(symbols):
            cid = resolve_contract_id(s)
            ev = self._latest_events.get(cid)
            st = (ev.get("strategy_state") if ev else None) or self._saved_states.get(cid) or {}
            pos = st.get("position")
            if pos:
                side_cn = "多" if pos.get("direction") == "LONG" else "空"
                pos_txt = f"{side_cn} {pos.get('owned', 0)} 手"
                theory_txt = _fmt_price(pos.get("theory"))
                sl_tp_txt = f"止损 {pos.get('stop')} / 止盈 {pos.get('profit')}"
                peak_txt = _fmt_price(pos.get("peak"))
                prot_txt = (
                    f"{'已激活' if pos.get('protected') else '未激活'} / 阶段{pos.get('half_stage', 0)}"
                )
            else:
                pos_txt = "空仓"
                theory_txt = "--"
                sl_tp_txt = "--"
                peak_txt = "--"
                prot_txt = "--"
            loss_txt = f"{st.get('net_loss', '0')} / 连损{st.get('stop_streak', 0)}"
            stop_txt = (
                f"停开 ({st.get('day_stop_reason') or '触发日停'})"
                if st.get("day_stop")
                else "正常"
            )
            vals = [cid, pos_txt, theory_txt, sl_tp_txt, peak_txt, prot_txt, loss_txt, stop_txt]
            for col, text in enumerate(vals):
                self.strategy_state_table.setItem(row, col, QTableWidgetItem(text))

    def _refresh_session_table(self) -> None:
        symbols = self.config.get("symbols", [])
        self.session_table.setRowCount(len(symbols))
        now_bj = datetime.now(_BEIJING)
        for row, s in enumerate(symbols):
            cid = resolve_contract_id(s)
            try:
                sess = resolve_session_window(cid, now_bj, calendar=self._calendar)
                open_str = datetime.fromisoformat(sess.session_open).strftime("%m-%d %H:%M")
                close_str = datetime.fromisoformat(sess.session_close).strftime("%m-%d %H:%M")
                vals = [
                    str(s.get("name", "")),
                    cid,
                    sess.trading_day,
                    open_str,
                    close_str,
                    "是 (日盘)" if sess.force_close_at_end else "否 (夜盘)",
                ]
            except Exception as exc:
                vals = [str(s.get("name", "")), cid, "--", "--", "--", f"错误: {exc}"]
            for col, text in enumerate(vals):
                self.session_table.setItem(row, col, QTableWidgetItem(text))

    def _refresh_diagnostics(self) -> None:
        status = self._bridge.get_status()
        report = self._latest_account_report
        wh6_cfg = (self.config.get("bridges") or {}).get("wh6") or {}

        if report is not None:
            acct_state_text = _ACCOUNT_STATE_LABELS.get(report.state, report.state.value)
            acct_detail_text = report.message or "--"
            proc_text = "运行中" if report.process_running else "未运行"
            if not report.account_window_open:
                win_text = "未打开"
            elif report.account_window_minimized:
                win_text = "已最小化 (请还原)"
            else:
                win_text = "已打开且可读"
            read_text = (
                f"资金:{'✓' if report.funds_readable else '✕'} | "
                f"持仓:{'✓' if report.positions_readable else '✕'} | "
                f"委托:{'✓' if report.orders_readable else '✕'}"
            )
            if report.expected_account:
                match_text = (
                    "匹配"
                    if report.state != AccountConnectionState.ACCOUNT_MISMATCH and report.account_connected
                    else ("不匹配" if report.state == AccountConnectionState.ACCOUNT_MISMATCH else "待登录后校验")
                )
            else:
                match_text = "未配置预期账号"
            acct_id_text = report.account_id or status.account_id or "--"
        else:
            acct_state_text = "待检测"
            acct_detail_text = "--"
            proc_text = "--"
            win_text = "--"
            read_text = "--"
            match_text = "--"
            acct_id_text = status.account_id or "--"

        rows = [
            ("用户账户连接状态", acct_state_text),
            ("账户检测说明", acct_detail_text),
            ("当前登录账号", acct_id_text),
            ("预期账号校验", match_text),
            ("终端进程状态", proc_text),
            ("账户大窗口状态", win_text),
            ("账户数据可读性", read_text),
            ("Bridge 类型", status.bridge_name),
            ("Bridge 连接状态", f"{'已连接' if status.connected else '未连接'} (ready={status.ready})"),
            ("执行模式", "实单执行 (LIVE)"),
            ("行情前置 (ctp_front)", str(self.config.get("ctp_front", "--"))),
            ("Broker ID", str(self.config.get("broker_id", "--"))),
            ("状态文件 (state_file)", str(self.config.get("state_file", ".local/wh6-bridge/state.json"))),
            ("交易日历状态", self._calendar_diagnostic),
            ("行情引擎状态", str(self._last_feed_status)),
            ("WH6 自动恢复配置", json.dumps(wh6_cfg.get("recovery", {}), ensure_ascii=False)),
        ]
        self.diag_table.setRowCount(len(rows))
        for r, (k, v) in enumerate(rows):
            self.diag_table.setItem(r, 0, QTableWidgetItem(k))
            self.diag_table.setItem(r, 1, QTableWidgetItem(v))

    def _on_symbol_row_selected(self, *_args: Any) -> None:
        self._update_selected_explanation()

    def _on_cfg_symbol_selected(self, *_args: Any) -> None:
        row = self.cfg_sym_table.currentRow()
        symbols = self.config.get("symbols", [])
        if 0 <= row < len(symbols):
            _, summary = compute_symbol_metrics(symbols[row])
            self.symbol_preview_label.setText(f"策略风险预览: {summary}")

    def _update_selected_explanation(self) -> None:
        cid = self._selected_contract_id()
        if not cid:
            return
        spec = next((s for s in self.config.get("symbols", []) if resolve_contract_id(s) == cid), None)
        if spec is None:
            return

        self.candle_title_label.setText(f"{cid}  {spec.get('name', '')}")
        self.candles_widget.select(cid)

        ev = self._latest_events.get(cid)
        st = (ev.get("strategy_state") if ev else None) or self._saved_states.get(cid) or {}
        pos = st.get("position")
        pending = st.get("pending_order")
        enabled = bool(spec.get("enabled", True))
        running = self._is_engine_running()
        reason = ev["outcome"]["decision"].get("reason") if ev else None

        badge_text, tone = status_badge_for_decision(
            enabled=enabled,
            engine_running=running,
            reason=reason,
            has_position=pos is not None,
            has_pending=pending is not None,
            day_stop=bool(st.get("day_stop")),
            protected=bool(pos and pos.get("protected")),
        )
        self.decision_status.setText(f"{cid} · {badge_text}")
        self.decision_status.setProperty("tone", tone)
        self._repolish(self.decision_status)

        triggers = ev.get("trigger_prices", {}) if ev else {}
        long_line = triggers.get("LONG")
        short_line = triggers.get("SHORT")
        last_val = ev.get("last") if ev else None

        self.decision_fields["多头触发"].setText(_fmt_price(long_line))
        self.decision_fields["空头触发"].setText(_fmt_price(short_line))

        dist_text = "--"
        if last_val is not None and long_line and short_line:
            try:
                last_d = Decimal(str(last_val))
                dl = Decimal(long_line) - last_d
                ds = last_d - Decimal(short_line)
                dist_text = (
                    f"距多 {dl:+g}" if abs(dl) <= abs(ds) else f"距空 {ds:+g}"
                )
            except (InvalidOperation, ValueError):
                pass
        self.decision_fields["距离最近触发"].setText(dist_text)

        amp = ev.get("amplitude") if ev else None
        geom = ev.get("geometry_limit") if ev else compute_symbol_metrics(spec)[0]
        self.decision_fields["日内振幅 / 几何上限"].setText(
            f"{_fmt_price(amp)} / {_fmt_price(geom)}"
        )

        if pos:
            side_cn = "多" if pos.get("direction") == "LONG" else "空"
            self.decision_fields["持仓 / 止损 / 止盈"].setText(
                f"{side_cn}{pos.get('owned')}手 @ {_fmt_price(pos.get('theory'))} | "
                f"止{pos.get('stop')} / 盈{pos.get('profit')}"
            )
        else:
            self.decision_fields["持仓 / 止损 / 止盈"].setText("无持仓")

        bid1 = _fmt_price(ev.get("bid1")) if ev else "--"
        ask1 = _fmt_price(ev.get("ask1")) if ev else "--"
        self.decision_fields["最后报价 (买一/卖一)"].setText(
            f"{_fmt_price(last_val)} ({bid1} / {ask1})"
        )

        lines: list[str] = [format_reason_text(reason)]
        if pos:
            lines.append(
                f"峰值浮盈: {_fmt_price(pos.get('peak'))} 点 | "
                f"80%保护: {'已激活' if pos.get('protected') else '未激活'} | "
                f"半仓阶段: {pos.get('half_stage', 0)}"
            )
        if st.get("day_stop"):
            lines.append(f"当日停开原因: {st.get('day_stop_reason') or '已触发当日风控停开'}")
        lines.append(
            f"当日报单: {st.get('daily_orders_count', 0)} 笔 | "
            f"净亏: {st.get('net_loss', '0')} 点 | 连损: {st.get('stop_streak', 0)}"
        )
        self.decision_reason.setText("\n".join(lines))

    # --- Symbol CRUD ---
    def add_symbol(self, spec: dict[str, Any]) -> bool:
        """Add a contract spec to the workbench symbol list, persist config, and refresh bridge map."""
        if self._is_engine_running():
            self.append_log("[WARN] 策略运行期间已锁定合约增删，请先停止策略")
            return False
        cid = resolve_contract_id(spec)
        if cid in self._row_by_contract:
            return False
        normalized = dict(spec)
        normalized.setdefault("wh6_code", cid.split(".", 1)[-1])
        normalized.setdefault("enabled", True)
        for k, v in default_symbol_spec().items():
            normalized.setdefault(k, v)
        self.config.setdefault("symbols", []).append(normalized)
        self._save_config()
        self._populate_symbols_table()
        self._refresh_strategy_state_table()
        self._refresh_session_table()
        self.append_log(f"已添加并保存策略合约: {normalized.get('name', '')} ({cid} -> {normalized['wh6_code']})")
        return True

    def edit_symbol(self, contract_id: str, updated_spec: dict[str, Any]) -> bool:
        """Update an existing contract's offsets/volume/settings and persist."""
        if self._is_engine_running():
            self.append_log("[WARN] 策略运行期间已锁定合约修改，请先停止策略")
            return False
        symbols = self.config.get("symbols", [])
        idx = next((i for i, s in enumerate(symbols) if resolve_contract_id(s) == contract_id), None)
        if idx is None:
            return False
        symbols[idx] = dict(updated_spec)
        self._save_config()
        self._populate_symbols_table()
        self._refresh_strategy_state_table()
        self._refresh_session_table()
        self.append_log(f"已更新合约参数: {contract_id}")
        return True

    def toggle_symbol_enabled(self, contract_id: str) -> bool | None:
        """Toggle a configured symbol's `enabled` state and persist."""
        if self._is_engine_running():
            self.append_log("[WARN] 策略运行期间已锁定合约修改，请先停止策略")
            return None
        for s in self.config.get("symbols", []):
            if resolve_contract_id(s) == contract_id:
                new_val = not bool(s.get("enabled", True))
                s["enabled"] = new_val
                self._save_config()
                self._populate_symbols_table()
                self.append_log(f"合约 {contract_id} 状态切换为 enabled={new_val}")
                return new_val
        return None

    def remove_symbol(self, contract_id: str) -> bool:
        """Remove symbol if flat; otherwise soft-disable (`enabled=False`) to preserve exit protection."""
        if self._is_engine_running():
            self.append_log("[WARN] 策略运行期间已锁定合约删除，请先停止策略")
            return False
        symbols = self.config.get("symbols", [])
        idx = next((i for i, s in enumerate(symbols) if resolve_contract_id(s) == contract_id), None)
        if idx is None:
            return False
        if self._has_open_position_or_order(contract_id):
            symbols[idx]["enabled"] = False
            self._save_config()
            self._populate_symbols_table()
            self.append_log(
                f"[WARN] 合约 {contract_id} 仍有持仓或未终结委托，禁止物理删除，已自动设为停用 (enabled=false)"
            )
            return False
        symbols.pop(idx)
        self._save_config()
        self._populate_symbols_table()
        self._refresh_strategy_state_table()
        self._refresh_session_table()
        self.append_log(f"已删除策略合约并更新配置: {contract_id}")
        return True

    def _selected_contract_id(self, table: QTableWidget | None = None) -> str | None:
        target_table = table or self.sym_table
        row = target_table.currentRow()
        if row < 0:
            return None
        item0 = target_table.item(row, 0)
        if item0 is not None:
            cid = item0.data(Qt.ItemDataRole.UserRole)
            if cid:
                return str(cid)
        item1 = target_table.item(row, 1)
        return item1.text().strip() if item1 is not None else None

    def _toggle_selected_symbol(self) -> None:
        if self._is_engine_running():
            QMessageBox.warning(self, "已锁定", "策略运行期间锁定合约变更，请先停止策略")
            return
        cid = self._selected_contract_id(self.sym_table)
        if not cid:
            QMessageBox.information(self, "提示", "请先在品种表中选中一行合约")
            return
        self.toggle_symbol_enabled(cid)

    def _toggle_selected_cfg_symbol(self) -> None:
        if self._is_engine_running():
            QMessageBox.warning(self, "已锁定", "策略运行期间锁定合约变更，请先停止策略")
            return
        cid = self._selected_contract_id(self.cfg_sym_table)
        if not cid:
            QMessageBox.information(self, "提示", "请先在合约参数表中选中一行合约")
            return
        self.toggle_symbol_enabled(cid)

    def _remove_selected_symbol(self) -> None:
        if self._is_engine_running():
            QMessageBox.warning(self, "已锁定", "策略运行期间锁定合约删除，请先停止策略")
            return
        cid = self._selected_contract_id(self.cfg_sym_table) or self._selected_contract_id(self.sym_table)
        if not cid:
            QMessageBox.information(self, "提示", "请先选中一行合约")
            return
        removed = self.remove_symbol(cid)
        if not removed and self._has_open_position_or_order(cid):
            QMessageBox.information(
                self,
                "转为软禁用",
                f"合约 {cid} 仍有持仓或挂单，已保留平仓保护并设为停用 (enabled=false)。",
            )

    def _prompt_add_symbol(self) -> None:
        if self._is_engine_running():
            QMessageBox.warning(self, "已锁定", "策略运行期间锁定合约增删，请先停止策略")
            return
        spec = open_symbol_dialog(self)
        if spec is None:
            return
        cid = spec["contract_id"]
        if not self.add_symbol(spec):
            QMessageBox.information(self, "提示", f"合约 {cid} 已在监控列表中")

    def _prompt_edit_symbol(self) -> None:
        if self._is_engine_running():
            QMessageBox.warning(self, "已锁定", "策略运行期间锁定合约修改，请先停止策略")
            return
        cid = self._selected_contract_id(self.cfg_sym_table)
        if not cid:
            QMessageBox.information(self, "提示", "请先在合约参数表中选中一行合约")
            return
        existing = next(
            (s for s in self.config.get("symbols", []) if resolve_contract_id(s) == cid),
            None,
        )
        if existing is None:
            return
        updated = open_symbol_dialog(self, initial=existing, contract_id=cid)
        if updated is not None:
            self.edit_symbol(cid, updated)

    # --- Bridge & engine lifecycle ---
    def sync_watchlist_to_bridge(self) -> WatchlistSyncResult | None:
        """Sync enabled/protected workbench contracts to the active bridge's watchlist."""
        if not isinstance(self._bridge, WatchlistBridge):
            QMessageBox.information(self, "不支持", "当前 Bridge 未实现自选同步接口")
            return None
        contracts = [
            resolve_contract_id(s)
            for s in self.config.get("symbols", [])
            if s.get("enabled", True) or self._has_open_position_or_order(resolve_contract_id(s))
        ]
        try:
            if not self._bridge.get_status().connected:
                self._bridge.connect()
            res = self._bridge.sync_watchlist(contracts)
        except BridgeError as exc:
            self.append_log(f"[ERROR] 同步自选失败: {exc}")
            QMessageBox.warning(self, "同步自选失败", str(exc))
            return None
        self.append_log(
            f"自选同步完成: ok={res.ok} added={res.added} skipped={res.skipped} failed={res.failed}"
        )
        return res

    def launch_terminal(self) -> BridgeStatus | None:
        """Launch and log into the selected bridge's trading terminal in one click."""
        if not isinstance(self._bridge, LaunchableBridge):
            QMessageBox.information(self, "不支持", "当前 Bridge 未实现一键启动接口")
            return None
        try:
            status = self._bridge.launch_and_login()
        except BridgeError as exc:
            self.append_log(f"[ERROR] 一键启动终端失败: {exc}")
            QMessageBox.warning(self, "启动终端失败", str(exc))
            return None
        self.append_log(f"终端启动并登录成功: {status.bridge_name} | {status.message}")
        self.refresh_account_snapshot()
        return status

    def _reset_disconnected_account_view(self) -> None:
        self._latest_snapshot = None
        self.funds_label.setText("权益: -- | 可用: -- | 风险度: --")
        self.margin_label.setText("保证金: -- | 冻结: --")

    def _apply_account_connection_report(
        self,
        report: AccountConnectionReport,
        status: BridgeStatus | None = None,
    ) -> None:
        self._latest_account_report = report
        prev_state = self._last_account_state
        self._last_account_state = report.state

        bridge_tag = (status.bridge_name if status is not None else self._bridge.get_status().bridge_name).upper()
        acct_id = report.account_id or (status.account_id if status is not None else None) or "--"

        if report.state == AccountConnectionState.CONNECTED:
            conn_state = "ok"
            dot_state = "ok"
            pill_text = f"{bridge_tag} · {acct_id}"
            status_text = f"账户已连接: {acct_id} (资金/账户窗就绪)"
        elif report.state == AccountConnectionState.PARTIAL:
            conn_state = "warn"
            dot_state = "warn"
            pill_text = f"未就绪 · {acct_id}"
            status_text = f"账户未就绪: {report.message}"
        elif report.state == AccountConnectionState.NOT_LOGGED_IN:
            conn_state = "error"
            dot_state = "error"
            pill_text = f"{bridge_tag} · 未登录账户"
            status_text = f"未登录账户: {report.message}"
        elif report.state == AccountConnectionState.ACCOUNT_MISMATCH:
            conn_state = "error"
            dot_state = "error"
            pill_text = f"账号不匹配 · {acct_id}"
            status_text = f"账号不匹配: {report.message}"
        elif report.state == AccountConnectionState.UNHEALTHY:
            conn_state = "error"
            dot_state = "error"
            pill_text = f"{bridge_tag} · 账户异常"
            status_text = f"账户异常: {report.message}"
        else:
            conn_state = "error"
            dot_state = "error"
            pill_text = f"{bridge_tag} · 未连接账户"
            status_text = f"账户未连接: {report.message}"

        self.bridge_account_btn.setText(pill_text)
        self.bridge_account_btn.setProperty("connState", conn_state)
        self.bridge_account_btn.setToolTip(report.message or pill_text)
        self._repolish(self.bridge_account_btn)

        self.account_label.setText(status_text)
        self.account_label.setToolTip(report.message or status_text)
        self.account_dot.setProperty("state", dot_state)
        self._repolish(self.account_dot)

        if not report.account_connected:
            self._reset_disconnected_account_view()

        if prev_state != report.state:
            level = "INFO" if report.account_connected and report.trading_ready else "WARN"
            self.append_log(f"[账户检测/{level}] {report.state.value}: {report.message}")
            if (
                prev_state in {AccountConnectionState.CONNECTED, AccountConnectionState.PARTIAL}
                and not report.account_connected
            ):
                self._record_important_event("账户", f"用户账户连接断开: {report.message}")
            elif (
                prev_state is not None
                and prev_state not in {AccountConnectionState.CONNECTED, AccountConnectionState.PARTIAL}
                and report.account_connected
            ):
                self._record_important_event("账户", f"已连接用户账户: {acct_id}")

    def check_account_connection(
        self,
        *,
        attempt_connect: bool = True,
        blocking: bool = True,
    ) -> AccountConnectionReport:
        """Actively verify whether the bridge is connected to a user trading account."""
        err_msg: str | None = None
        snap: AccountSnapshot | None = None
        if attempt_connect:
            try:
                if not self._bridge.get_status().connected:
                    self._bridge.connect()
            except BridgeError as exc:
                err_msg = str(exc)
            except Exception as exc:
                err_msg = str(exc)

        status = self._bridge.get_status()
        if blocking and err_msg is None and status.connected:
            try:
                try_fn = getattr(self._bridge, "try_get_account", None)
                if callable(try_fn):
                    snap = try_fn(timeout=0.05)
                else:
                    snap = self._bridge.get_account()
                status = self._bridge.get_status()
            except BridgeError as exc:
                err_msg = str(exc)
                status = self._bridge.get_status()
            except Exception as exc:
                err_msg = str(exc)
                status = self._bridge.get_status()

        report = evaluate_account_connection(
            self._bridge,
            status=status,
            snapshot=snap,
            error=err_msg,
        )
        if snap is not None and err_msg is None:
            self._apply_account_snapshot(snap, status, report)
        elif err_msg is not None or not status.connected:
            self._on_account_refresh_failed(err_msg or report.message, status, report)
        else:
            self._apply_account_connection_report(report, status)
            self._refresh_diagnostics()
        return report

    def _schedule_account_refresh(self) -> None:
        """Non-blocking background account refresh triggered by the periodic UI timer."""
        if self._account_worker is not None and self._account_worker.isRunning():
            return
        worker = _AccountRefreshWorker(self._bridge)
        worker.snapshot_ready.connect(self._apply_account_snapshot)
        worker.refresh_failed.connect(self._on_account_refresh_failed)
        self._account_worker = worker
        worker.start()

    def _on_account_refresh_failed(
        self,
        message: str,
        status: BridgeStatus | None = None,
        report: AccountConnectionReport | None = None,
    ) -> None:
        st = status or self._bridge.get_status()
        rep = report or evaluate_account_connection(self._bridge, status=st, error=message)
        bridge_text = f"Bridge: {st.bridge_name.upper()} 未连接"
        self.bridge_label.setText(bridge_text)
        self.bridge_label.setToolTip(f"{bridge_text} ({message})")
        self.bridge_dot.setProperty("state", "error")
        self._repolish(self.bridge_dot)
        self._reset_disconnected_account_view()
        self._apply_account_connection_report(rep, st)
        self._refresh_diagnostics()

    def refresh_account_snapshot(self, *, blocking: bool | None = None) -> None:
        use_blocking = (self._auto_refresh_ms <= 0) if blocking is None else blocking
        if not use_blocking:
            self._schedule_account_refresh()
            return
        try:
            if not self._bridge.get_status().connected:
                self._bridge.connect()
            try_fn = getattr(self._bridge, "try_get_account", None)
            if callable(try_fn):
                snap = try_fn(timeout=0.05)
                if snap is None:
                    return
            else:
                snap = self._bridge.get_account()
        except BridgeError as exc:
            self._on_account_refresh_failed(str(exc))
            return
        except Exception as exc:
            self._on_account_refresh_failed(str(exc))
            return
        status = self._bridge.get_status()
        report = evaluate_account_connection(self._bridge, status=status, snapshot=snap)
        self._apply_account_snapshot(snap, status, report)

    def _apply_account_snapshot(
        self,
        snap: AccountSnapshot,
        status: BridgeStatus,
        report: AccountConnectionReport | None = None,
    ) -> None:
        self._latest_snapshot = snap
        rep = report or evaluate_account_connection(self._bridge, status=status, snapshot=snap)
        bridge_text = f"Bridge: 已连接 | 焦点合约={snap.current_contract or '--'}"
        self.bridge_label.setText(bridge_text)
        self.bridge_label.setToolTip(status.message or bridge_text)
        self.bridge_dot.setProperty("state", "ok" if status.ready else "warn")
        self._repolish(self.bridge_dot)

        self.funds_label.setText(
            f"权益: {snap.equity if snap.equity is not None else '--'}   "
            f"可用: {snap.available if snap.available is not None else '--'}   "
            f"风险度: {snap.risk_ratio if snap.risk_ratio is not None else '--'}"
        )
        self.margin_label.setText(
            f"保证金: {snap.margin if snap.margin is not None else '--'}   "
            f"冻结: {snap.frozen_margin if snap.frozen_margin is not None else '--'}"
        )

        if snap.positions is not None:
            self.pos_table.setRowCount(len(snap.positions))
            for r, pos in enumerate(snap.positions):
                vals = [
                    pos.contract,
                    pos.direction,
                    str(pos.total_qty),
                    str(pos.today_qty),
                    str(pos.yesterday_qty),
                    str(pos.avg_price or "--"),
                ]
                for c, text in enumerate(vals):
                    self.pos_table.setItem(r, c, QTableWidgetItem(text))

        if snap.orders is not None:
            self.ord_table.setRowCount(len(snap.orders))
            for r, order in enumerate(snap.orders):
                vals = [
                    order.submitted_at or "--",
                    order.contract,
                    order.status.value,
                    order.side,
                    order.offset,
                    str(order.price or "--"),
                    f"{order.quantity}/{order.filled_quantity}",
                    order.order_id,
                ]
                for c, text in enumerate(vals):
                    self.ord_table.setItem(r, c, QTableWidgetItem(text))

        if snap.trades is not None:
            self.trades_table.setRowCount(len(snap.trades))
            for r, tr in enumerate(snap.trades):
                vals = [
                    tr.traded_at or "--",
                    tr.contract,
                    tr.side,
                    tr.offset,
                    str(tr.price),
                    str(tr.quantity),
                    tr.trade_id,
                ]
                for c, text in enumerate(vals):
                    self.trades_table.setItem(r, c, QTableWidgetItem(text))

        self._apply_account_connection_report(rep, status)
        self._refresh_diagnostics()

    def _is_interactive_ui(self, interactive: bool | None) -> bool:
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return False
        return bool(self.isVisible()) if interactive is None else bool(interactive)

    def start_engine(self, *, interactive: bool | None = None) -> bool:
        if self._worker is not None and self._worker.isRunning():
            return False

        report = self.check_account_connection(attempt_connect=True, blocking=True)
        show_dialogs = self._is_interactive_ui(interactive)
        if not report.account_connected or report.state == AccountConnectionState.UNHEALTHY:
            self.append_log(
                f"[ERROR] 用户账户连接检测未通过 ({report.state.value})，已阻止启动策略: {report.message}"
            )
            self._record_important_event("系统", f"启动被拦截: {report.message}")
            if show_dialogs:
                hint = (
                    "\n\n请先点击右上角「一键启动终端」或手动登录交易账户，再点击「检测账户」确认连接。"
                    if report.state in {AccountConnectionState.DISCONNECTED, AccountConnectionState.NOT_LOGGED_IN}
                    else "\n\n请前往「日志与诊断 -> 连接诊断」排查账户连接状态后再启动。"
                )
                QMessageBox.warning(
                    self,
                    "未连接到用户账户",
                    f"检测到当前未连接到可用用户交易账户，无法启动实单策略。\n\n状态: {report.state.value}\n原因: {report.message}{hint}",
                )
            return False

        if report.state == AccountConnectionState.PARTIAL:
            self.append_log(f"[WARN] 用户账户已连接但尚未完全就绪: {report.message}")
            self._record_important_event("系统", f"账户部分就绪: {report.message}")
            if show_dialogs:
                reply = QMessageBox.question(
                    self,
                    "用户账户尚未完全就绪",
                    f"已检测到用户账户 ({report.account_id or '--'})，但存在以下提醒：\n"
                    f"{report.message}\n\n"
                    "建议先在终端打开/还原“账户大窗口”以确保资金与持仓可读。\n"
                    "是否仍继续启动策略？",
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return False

        self.bridge_combo.setEnabled(False)
        self.add_symbol_btn.setEnabled(False)
        self.edit_symbol_btn.setEnabled(False)
        self.toggle_symbol_btn.setEnabled(False)
        self.remove_symbol_btn.setEnabled(False)
        self.quick_toggle_btn.setEnabled(False)
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self._set_running_theme(True)

        self._worker = _EngineWorker(
            self.config,
            bridge=self._bridge,
            market_feed=self._market_feed,
            calendar=self._calendar,
        )
        self._worker.tick_events.connect(self._on_tick_events)
        self._worker.feed_status.connect(self._on_feed_status)
        self._worker.log_line.connect(self.append_log)
        self._worker.stopped_cleanly.connect(self._on_worker_stopped)
        self._worker.start()
        self._record_important_event("系统", f"策略引擎已启动 (实单 · 账户 {report.account_id or '--'})")
        self._populate_symbols_table()
        return True

    def stop_engine(self) -> None:
        if self._worker is not None:
            self._worker.request_stop()
            self.stop_btn.setEnabled(False)

    def _on_worker_stopped(self) -> None:
        if not self._custom_bridge:
            self.bridge_combo.setEnabled(True)
        self.add_symbol_btn.setEnabled(True)
        self.edit_symbol_btn.setEnabled(True)
        self.toggle_symbol_btn.setEnabled(True)
        self.remove_symbol_btn.setEnabled(True)
        self.quick_toggle_btn.setEnabled(True)
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self._set_running_theme(False)
        self._record_important_event("系统", "策略引擎已停止")
        self._populate_symbols_table()

    def _on_feed_status(self, status: dict[str, Any]) -> None:
        self._last_feed_status = dict(status)
        state = str(status.get("state", "UNKNOWN"))
        recv = (status.get("mailbox") or {}).get("received_count", 0)
        self.feed_label.setText(f"行情: {state} (ticks={recv})")
        dot_state = "ok" if state in {"CONNECTED", "SUBSCRIBED", "RUNNING"} else ("idle" if state == "STOPPED" else "warn")
        self.feed_dot.setProperty("state", dot_state)
        self._repolish(self.feed_dot)

    def _on_tick_events(self, events: list[dict[str, Any]]) -> None:
        selected_cid = self._selected_contract_id()
        for ev in events:
            cid = ev["contract_id"]
            self._latest_events[cid] = ev
            row = self._row_by_contract.get(cid)
            if row is None:
                continue
            spec = next((s for s in self.config.get("symbols", []) if resolve_contract_id(s) == cid), {})
            reason = ev["outcome"]["decision"].get("reason", "")
            st = ev.get("strategy_state") or {}
            pos = st.get("position")
            pending = st.get("pending_order")
            triggers = ev.get("trigger_prices") or {}
            last_val = ev.get("last")

            badge_text, _ = status_badge_for_decision(
                enabled=bool(spec.get("enabled", True)),
                engine_running=self._is_engine_running(),
                reason=reason,
                has_position=pos is not None,
                has_pending=pending is not None,
                day_stop=bool(st.get("day_stop")),
                protected=bool(pos and pos.get("protected")),
            )
            pos_text = f"{'多' if pos.get('direction') == 'LONG' else '空'} {pos.get('owned', 0)}" if pos else "0"

            self.sym_table.item(row, 1).setText(_fmt_price(last_val))
            self.sym_table.item(row, 2).setText(_fmt_focus(last_val, triggers, spec))
            self.sym_table.item(row, 3).setText(pos_text)
            self.sym_table.item(row, 4).setText(badge_text)

            bars = ev.get("bars") or []
            chart_lines = dict(triggers)
            if pos:
                try:
                    theory_d = Decimal(str(pos["theory"]))
                    stop_d = Decimal(str(pos["stop"]))
                    profit_d = Decimal(str(pos["profit"]))
                    if pos.get("direction") == "LONG":
                        chart_lines["STOP"] = format((theory_d - stop_d).normalize(), "f")
                        chart_lines["PROFIT"] = format((theory_d + profit_d).normalize(), "f")
                    else:
                        chart_lines["STOP"] = format((theory_d + stop_d).normalize(), "f")
                        chart_lines["PROFIT"] = format((theory_d - profit_d).normalize(), "f")
                except (InvalidOperation, ValueError, KeyError):
                    pass
            if bars:
                self.candles_widget.update_contract_bars(cid, bars, chart_lines)

            exec_res = ev.get("exec_result")
            if exec_res is not None:
                msg = f"触发执行: {format_reason_text(reason)} -> {exec_res.status.value} ({exec_res.reason})"
                self._record_important_event(cid, msg)
                self.append_log(f"[{cid}] {msg}")
            elif reason in {"PROTECTION_ACTIVATED", "DAY_STOP", "FIRST_MINUTE_JUMP_DAY_STOP"}:
                if self._last_logged_reason.get(cid) != reason:
                    self._last_logged_reason[cid] = reason
                    self._record_important_event(cid, format_reason_text(reason))

            if cid == selected_cid:
                self._update_selected_explanation()

        self._refresh_strategy_state_table()

    def _close_selected_position(self) -> None:
        report = self.check_account_connection(attempt_connect=True, blocking=True)
        if not report.account_connected:
            self.append_log(f"[WARN] 手动平仓被拦截，未连接到用户账户: {report.message}")
            if self._is_interactive_ui(None):
                QMessageBox.warning(self, "未连接到用户账户", f"无法执行平仓：{report.message}")
            return
        row = self.pos_table.currentRow()
        if row < 0:
            QMessageBox.information(self, "提示", "请先在持仓表中选中一行")
            return
        contract = self.pos_table.item(row, 0).text()
        direction = self.pos_table.item(row, 1).text()
        side = "SELL" if direction == "LONG" else "BUY"
        try:
            res = self._bridge.submit_order(
                OrderIntent(
                    contract=contract,
                    side=side,
                    offset="CLOSE",
                    quantity=1,
                    price_type="OPPONENT",
                    client_order_id="manual-close",
                )
            )
            self.append_log(f"手动平仓 [{contract} {direction}]: {res}")
            self._record_important_event(contract, f"手动平仓 1 手 ({direction}): {res.status.value}")
            self.refresh_account_snapshot()
        except BridgeError as exc:
            QMessageBox.warning(self, "Bridge 拦截", str(exc))

    def _cancel_selected_order(self) -> None:
        report = self.check_account_connection(attempt_connect=True, blocking=True)
        if not report.account_connected:
            self.append_log(f"[WARN] 手动撤单被拦截，未连接到用户账户: {report.message}")
            if self._is_interactive_ui(None):
                QMessageBox.warning(self, "未连接到用户账户", f"无法执行撤单：{report.message}")
            return
        row = self.ord_table.currentRow()
        if row < 0:
            QMessageBox.information(self, "提示", "请先在委托表中选中一行")
            return
        order_id = self.ord_table.item(row, 7).text()
        try:
            res = self._bridge.cancel_order(order_id)
            self.append_log(f"手动撤单 [{order_id}]: {res}")
            self._record_important_event("委托", f"手动撤单 {order_id}: {res.status.value}")
            self.refresh_account_snapshot()
        except BridgeError as exc:
            QMessageBox.warning(self, "Bridge 拦截", str(exc))

    def _on_pending_close_thread_finished(self) -> None:
        if not self._closing_pending:
            return
        acct_running = self._account_worker is not None and self._account_worker.isRunning()
        worker_running = self._worker is not None and self._worker.isRunning()
        if not acct_running and not worker_running:
            self.close()

    def _connect_deferred_close(self, thread_obj: Any) -> None:
        if thread_obj is None or not hasattr(thread_obj, "finished"):
            return
        tid = id(thread_obj)
        if tid in self._deferred_close_connected:
            return
        try:
            thread_obj.finished.connect(self._on_pending_close_thread_finished)
            self._deferred_close_connected.add(tid)
        except Exception:
            pass

    def closeEvent(self, event) -> None:
        self._refresh_timer.stop()
        self._clock_timer.stop()

        account_stopped = True
        if self._account_worker is not None and self._account_worker.isRunning():
            account_stopped = (
                bool(self._account_worker.wait(self._close_account_wait_ms))
                and not self._account_worker.isRunning()
            )

        worker_stopped = True
        if self._worker is not None and self._worker.isRunning():
            self._worker.request_stop()
            worker_stopped = (
                bool(self._worker.wait(self._close_worker_wait_ms))
                and not self._worker.isRunning()
            )

        bridge_stopped = True
        if account_stopped and worker_stopped:
            disc_res = self._bridge.disconnect()
            bridge_stopped = disc_res is not False
        else:
            bridge_stopped = False
            stop_wd = getattr(self._bridge, "stop_watchdog", None)
            if callable(stop_wd):
                stop_wd()

        if account_stopped and worker_stopped and bridge_stopped:
            self._closing_pending = False
            super().closeEvent(event)
            return

        self._closing_pending = True
        pending_parts: list[str] = []
        if not account_stopped:
            pending_parts.append("账户刷新线程")
            self._connect_deferred_close(self._account_worker)
        if not worker_stopped:
            pending_parts.append("策略引擎线程")
            self._connect_deferred_close(self._worker)
        if account_stopped and worker_stopped and not bridge_stopped:
            pending_parts.append("Bridge/Watchdog")
        self.append_log(
            f"[WARN] 停止超时，以下后台任务尚未退出 ({', '.join(pending_parts)})；"
            "已延迟关闭窗口并保留引用，待阻塞解除后将自动完成退出"
        )
        event.ignore()


def launch_workbench(
    config_path: str | Path = "config/symbols_sim.json",
    *,
    bridge_name: str | None = None,
    pid: int | None = None,
    auto_start: bool = False,
) -> int:
    if QApplication.instance() is None:
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )
    app = QApplication.instance() or QApplication(sys.argv)
    win = StrategyWorkbench(config_path=config_path, bridge_name=bridge_name, pid=pid)
    win.show()
    if auto_start:
        def _auto_prepare_and_start() -> None:
            report = win.check_account_connection(attempt_connect=True, blocking=True)
            if not report.account_connected and isinstance(win._bridge, LaunchableBridge):
                win.append_log("自动启动模式：检测到未连接用户账户，正在一键启动并登录终端...")
                win.launch_terminal()
            if win._bridge.get_status().bridge_name == "wh6" and getattr(win._bridge, "pid", None):
                try:
                    from bridges.wh6.window import ensure_account_window

                    ensure_account_window(win._bridge.pid, open_if_missing=True, timeout=6.0)
                except Exception as exc:
                    win.append_log(f"[WARN] 自动打开账户大窗口失败: {exc}")
            win.start_engine(interactive=False)

        QTimer.singleShot(800, _auto_prepare_and_start)
    return app.exec()
