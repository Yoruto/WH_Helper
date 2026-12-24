"""Thin PySide6 Workbench shell assembling Views, Services, and ViewState projections."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from contracts import (
    AccountConnectionReport,
    AccountConnectionState,
    AccountSnapshot,
    BridgeStatus,
    InstanceAlreadyRunningError,
    InstanceLock,
    LaunchableBridge,
    MarketFeed,
    TradingBridge,
    WatchlistSyncResult,
    activate_holder_window,
    arm_process_exit_watchdog,
    build_wh6_terminal_lock_identity,
    configure_runtime_logging,
    infer_log_level_from_message,
    inspect_holder_process,
    load_build_info,
    resolve_app_path,
    terminate_stale_holder_process,
)
from strategy_core.runtime import resolve_contract_id
from strategy_core.scheduling import TradingCalendar, resolve_session_window
from workbench.factory import create_bridge
from workbench.error_catalog import translate_exception, translate_exec_result
from workbench.reasons import format_account_state_label, format_reason_text, format_warning_text
from workbench.services import (
    AccountService,
    ActionLevel,
    ActionResult,
    StartGateAction,
    WorkbenchConfigService,
    detect_account_state_transition,
    evaluate_account_connection,
    evaluate_start_gate,
)
from workbench.services.diagnostics_bundle import export_diagnostics_bundle
from workbench.services.dingtalk import DingTalkNotifier, DingTalkSettings, DingTalkSettingsError
from workbench.services.engine_controller import WorkbenchEngineController
from workbench.services.symbol_io import SymbolIoError, load_symbols_file, save_symbols_file
from workbench.styles import STYLE
from workbench.view_state import (
    DISCONNECTED_FUNDS_STRIP,
    compute_chart_lines,
    compute_symbol_metrics,
    derive_account_banner,
    derive_alert_banner,
    derive_bridge_banner,
    derive_diagnostics_rows,
    derive_feed_banner,
    derive_funds_strip,
    derive_order_rows,
    derive_position_rows,
    derive_selected_explanation,
    derive_session_rows,
    derive_strategy_state_rows,
    derive_symbol_row_update,
    derive_symbols_tables,
    derive_trade_rows,
)
from workbench.views import (
    DiagnosticsSectionView,
    OrdersSectionView,
    StrategySectionView,
    WorkbenchHeaderBar,
    WorkspaceSectionView,
    repolish,
)
from workbench.services.main_contract_service import resolve_main_contract
from workbench.views.symbol_dialog import open_symbol_dialog
from workbench.widgets import WorkspaceNavigation

_BEIJING = timezone(timedelta(hours=8))

__all__ = ["StrategyWorkbench", "evaluate_account_connection", "launch_workbench"]


class StrategyWorkbench(QMainWindow):
    """Thin shell window wiring Workbench Views to Services, EngineController, and ViewState."""

    _dingtalk_result_signal = Signal(bool, str, bool)

    def __init__(
        self,
        config_path: str | Path | None = None,
        *,
        symbols_path: str | Path | None = None,
        bridge_name: str | None = None,
        pid: int | None = None,
        bridge: TradingBridge | None = None,
        market_feed: MarketFeed | None = None,
        calendar: TradingCalendar | None = None,
        auto_refresh_ms: int = 3000,
    ) -> None:
        super().__init__()
        self._config_service = WorkbenchConfigService(config_path, symbols_path=symbols_path)
        self.config_path = self._config_service.config_path
        self.config = self._config_service.config
        self.pid = pid
        self._auto_refresh_ms = auto_refresh_ms
        self._custom_bridge = bridge is not None
        self._instance_lock: InstanceLock | None = None
        self._wh6_terminal_lock: InstanceLock | None = None

        active_bridge: TradingBridge = bridge or create_bridge(
            bridge_name or self.config.get("bridge", "wh6"),
            self.config,
            pid=pid,
            dry_run=False,
            base_dir=self._config_service.base_dir,
            auto_relaunch_enabled=False,
        )
        self._account_service = AccountService(active_bridge, custom_bridge=self._custom_bridge)

        self._engine_ctrl = WorkbenchEngineController(
            self.config,
            self.config_path,
            base_dir=self._config_service.base_dir,
            market_feed=market_feed,
            calendar=calendar,
            parent=self,
        )
        self._engine_ctrl.tick_events.connect(self._on_tick_events)
        self._engine_ctrl.feed_status.connect(self._on_feed_status)
        self._engine_ctrl.log_line.connect(self.append_log)
        self._engine_ctrl.bridge_error.connect(self._on_engine_bridge_error)
        self._engine_ctrl.engine_crashed.connect(self._on_engine_crashed)
        self._engine_ctrl.engine_restarting.connect(self._on_engine_restarting)
        self._engine_ctrl.engine_stopped.connect(self._on_worker_stopped)
        self._engine_ctrl.account_snapshot_ready.connect(self._apply_account_snapshot)
        self._engine_ctrl.account_refresh_failed.connect(self._on_account_refresh_failed)
        self._engine_ctrl.deferred_close_ready.connect(self.close)
        self._engine_ctrl.deferred_close_failed.connect(self._on_deferred_close_failed)
        self._dingtalk_result_signal.connect(self._on_dingtalk_result)
        self._dingtalk = DingTalkNotifier(
            fallback_path=resolve_app_path(".local/dingtalk.json", base=self._config_service.base_dir),
            on_result=lambda ok, info, test: self._dingtalk_result_signal.emit(ok, info, test),
        )

        self._latest_snapshot: AccountSnapshot | None = None
        self._latest_account_report: AccountConnectionReport | None = None
        self._last_account_state: AccountConnectionState | None = None
        self._row_by_contract: dict[str, int] = {}
        self._latest_events: dict[str, dict[str, Any]] = {}
        self._latest_warnings: dict[str, list[str]] = {}
        self._last_logged_warnings: dict[str, tuple[str, ...]] = {}
        self._saved_states: dict[str, dict[str, Any]] = {}
        self._last_feed_status: dict[str, Any] = {"state": "STOPPED"}
        self._last_logged_reason: dict[str, str] = {}
        self._last_day_stop_state: dict[str, tuple[bool, str | None]] = {}
        log_cfg = self.config.get("log_file")
        self._log_file: Path | None = (
            resolve_app_path(log_cfg, base=self._config_service.base_dir)
            if log_cfg
            else (
                None
                if os.environ.get("QT_QPA_PLATFORM") == "offscreen"
                else resolve_app_path(".local/workbench_runtime.log", base=self._config_service.base_dir)
            )
        )
        self._runtime_logger: logging.Logger | None = None
        if self._log_file is not None:
            crash_path = (
                self._log_file.parent / "crash.log" if os.environ.get("QT_QPA_PLATFORM") != "offscreen" else None
            )
            self._runtime_logger = configure_runtime_logging(
                self._log_file,
                level=str(self.config.get("log_level") or "INFO"),
                max_bytes=int(self.config.get("log_max_bytes") or (10 * 1024 * 1024)),
                backup_count=int(self.config.get("log_backup_count") or 5),
                crash_file=crash_path,
                logger_name="wh_helper.workbench",
                install_hooks=(os.environ.get("QT_QPA_PLATFORM") != "offscreen"),
            )

        build_info = load_build_info()
        ver_tag = f"v{build_info['version']}"
        self._force_closing: bool = False
        self._closed_cleanly: bool = False
        self._keep_locks_until_exit: bool = False
        self._deferred_close_dialog_open: bool = False
        self._checking_account: bool = False
        self._resuming_pause: bool = False
        self._base_window_title = f"WH_Helper 策略工作台 (DSV {ver_tag})"
        self.setWindowTitle(self._base_window_title)
        resolved_bridge_name = (
            self._bridge.get_status().bridge_name
            if self._custom_bridge
            else (bridge_name or self.config.get("bridge", "wh6"))
        )
        self._config_service.active_bridge_name = str(resolved_bridge_name).strip().lower()
        auto_wh6_path: Path | None = None
        if not self._custom_bridge and self._config_service.active_bridge_name == "wh6":
            try:
                prev_exe = (
                    str(((self.config.get("bridges") or {}).get("wh6") or {}).get("exe_path") or "").strip()
                    or self._config_service.cached_wh6_exe_path()
                )
                found_exe = self._config_service.auto_configure_wh6_exe_path(bridge=self._bridge)
                if found_exe is not None and str(found_exe) != prev_exe:
                    auto_wh6_path = found_exe
            except Exception:
                pass
        self._build_ui(default_bridge=resolved_bridge_name)
        self._apply_initial_geometry()
        if auto_wh6_path is not None:
            self.append_log(f"[初始化] 已自动发现文华6模拟版路径并写入 .local/wh6_local.json: {auto_wh6_path}")
        self._load_saved_states()
        self._populate_symbols_table()
        self._refresh_session_table()
        self._refresh_diagnostics()
        if self._engine_ctrl.calendar_load_failed:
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

    # --- Compatibility proxies to Services & Controller ---
    @property
    def _bridge(self) -> TradingBridge:
        return self._account_service.bridge

    @_bridge.setter
    def _bridge(self, value: TradingBridge) -> None:
        self._account_service.bridge = value

    @property
    def _worker(self) -> Any:
        return self._engine_ctrl.engine_worker

    @_worker.setter
    def _worker(self, value: Any) -> None:
        self._engine_ctrl.engine_worker = value

    @property
    def _account_worker(self) -> Any:
        return self._engine_ctrl.account_worker

    @_account_worker.setter
    def _account_worker(self, value: Any) -> None:
        self._engine_ctrl.account_worker = value

    @property
    def _closing_pending(self) -> bool:
        return self._engine_ctrl.closing_pending

    @_closing_pending.setter
    def _closing_pending(self, value: bool) -> None:
        self._engine_ctrl.closing_pending = value

    @property
    def _close_account_wait_ms(self) -> int:
        return self._engine_ctrl.close_account_wait_ms

    @_close_account_wait_ms.setter
    def _close_account_wait_ms(self, value: int) -> None:
        self._engine_ctrl.close_account_wait_ms = value

    @property
    def _close_worker_wait_ms(self) -> int:
        return self._engine_ctrl.close_worker_wait_ms

    @_close_worker_wait_ms.setter
    def _close_worker_wait_ms(self, value: int) -> None:
        self._engine_ctrl.close_worker_wait_ms = value

    @property
    def _calendar(self) -> TradingCalendar | None:
        return self._engine_ctrl.calendar

    @property
    def _calendar_diagnostic(self) -> str:
        return self._engine_ctrl.calendar_diagnostic

    # --- Compatibility proxies to child View widgets ---
    @property
    def bridge_combo(self):
        return self._header_bar.bridge_combo

    @property
    def start_btn(self):
        return self._header_bar.start_btn

    @property
    def stop_btn(self):
        return self._header_bar.stop_btn

    @property
    def bridge_account_btn(self):
        return self._header_bar.bridge_account_btn

    @property
    def alert_bar(self):
        return self._header_bar.alert_bar

    @property
    def resume_pause_btn(self):
        return self._header_bar.resume_pause_btn

    @property
    def funds_label(self):
        return self._header_bar.funds_label

    @property
    def sym_table(self):
        return self._workspace_view.sym_table

    @property
    def pos_table(self):
        return self._workspace_view.pos_table

    @property
    def close_selected_btn(self):
        return self._workspace_view.close_selected_btn

    @property
    def strategy_state_table(self):
        return self._workspace_view.strategy_state_table

    @property
    def events_table(self):
        return self._workspace_view.events_table

    @property
    def decision_fields(self):
        return self._workspace_view.decision_fields

    @property
    def decision_reason(self):
        return self._workspace_view.decision_reason

    @property
    def candles_widget(self):
        return self._workspace_view.candles_widget

    @property
    def ord_table(self):
        return self._orders_view.ord_table

    @property
    def cancel_selected_btn(self):
        return self._orders_view.cancel_selected_btn

    @property
    def trades_table(self):
        return self._orders_view.trades_table

    @property
    def cfg_sym_table(self):
        return self._strategy_view.cfg_sym_table

    @property
    def strategy_params_panel(self):
        return self._strategy_view.strategy_params_panel

    @property
    def session_table(self):
        return self._strategy_view.session_table

    @property
    def log_view(self):
        return self._diagnostics_view.log_view

    @property
    def diag_table(self):
        return self._diagnostics_view.diag_table

    # --- UI assembly ---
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

        self._header_bar = WorkbenchHeaderBar(
            default_bridge=default_bridge,
            custom_bridge=self._custom_bridge,
            parent=panel,
        )
        self._header_bar.bridge_changed.connect(self._on_bridge_changed)
        self._header_bar.launch_requested.connect(self.launch_terminal)
        self._header_bar.start_requested.connect(lambda: self.start_engine(interactive=True))
        self._header_bar.stop_requested.connect(self.stop_engine)
        self._header_bar.refresh_account_requested.connect(lambda: self.refresh_account_snapshot(attempt_connect=False))
        self._header_bar.diagnostics_requested.connect(lambda: self._show_section(3, 1))
        self._header_bar.resume_pause_requested.connect(lambda: self.reconcile_and_resume_pause())
        self._header_bar.reconcile_now_requested.connect(lambda: self.trigger_immediate_reconcile())
        shell.addWidget(self._header_bar)

        QShortcut(QKeySequence("F5"), panel, self.start_btn.click)
        QShortcut(QKeySequence("F6"), panel, self.stop_btn.click)

        self.nav_tabs = QTabWidget()
        self.nav_tabs.setObjectName("workspaceNavigation")
        self.nav_tabs.setTabBar(WorkspaceNavigation(self.nav_tabs))
        self.nav_tabs.setTabPosition(QTabWidget.TabPosition.West)
        self.nav_tabs.setElideMode(Qt.TextElideMode.ElideNone)
        shell.addWidget(self.nav_tabs, 1)

        self._workspace_view = WorkspaceSectionView()
        self._workspace_view.symbol_selection_changed.connect(self._update_selected_explanation)
        self._workspace_view.toggle_symbol_requested.connect(
            lambda cid: self._on_toggle_symbol_requested(cid, table_name="品种表")
        )
        self._workspace_view.open_params_requested.connect(lambda: self._show_section(2, 1))
        self._workspace_view.sync_watchlist_requested.connect(self.sync_watchlist_to_bridge)
        self._workspace_view.refresh_states_requested.connect(self._load_saved_states)
        self._workspace_view.close_position_requested.connect(self._close_selected_position)

        self._orders_view = OrdersSectionView()
        self._orders_view.cancel_order_requested.connect(self._cancel_selected_order)

        self._strategy_view = StrategySectionView(self.config.get("trade", {}))
        self._strategy_view.add_symbol_requested.connect(self._prompt_add_symbol)
        self._strategy_view.edit_symbol_requested.connect(self._prompt_edit_symbol)
        self._strategy_view.toggle_symbol_requested.connect(
            lambda cid: self._on_toggle_symbol_requested(cid, table_name="合约参数表")
        )
        self._strategy_view.remove_symbol_requested.connect(self._remove_selected_symbol)
        self._strategy_view.import_symbols_requested.connect(self._prompt_import_symbols)
        self._strategy_view.export_symbols_requested.connect(self._prompt_export_symbols)
        self._strategy_view.clear_symbols_requested.connect(self._prompt_clear_symbols)
        self._strategy_view.rollover_symbol_requested.connect(self._prompt_rollover_symbol)
        self._strategy_view.cfg_symbol_selected.connect(self._on_cfg_symbol_selected)
        self._strategy_view.trade_params_saved.connect(self._on_trade_params_saved)
        self._strategy_view.refresh_sessions_requested.connect(self._refresh_session_table)

        self._diagnostics_view = DiagnosticsSectionView()
        self._diagnostics_view.check_account_requested.connect(self._on_check_account_requested)
        self._diagnostics_view.refresh_diagnostics_requested.connect(self._refresh_diagnostics)
        self._diagnostics_view.resume_pause_requested.connect(lambda: self.reconcile_and_resume_pause())
        self._diagnostics_view.export_bundle_requested.connect(self.export_diagnostics_bundle_dialog)
        self._diagnostics_view.dingtalk_save_requested.connect(self._on_dingtalk_save)
        self._diagnostics_view.dingtalk_test_requested.connect(self._on_dingtalk_test)
        if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            dt_cur = self._dingtalk.current()
            self._diagnostics_view.set_dingtalk_form_values(dt_cur.to_view_dict())
            if dt_cur.enabled and dt_cur.webhook:
                self._diagnostics_view.set_dingtalk_status("已启用钉钉推送")

        self._section_tabs: list[QTabWidget] = []
        for title, section_widget in (
            ("交易工作台", self._workspace_view),
            ("委托与成交", self._orders_view),
            ("策略参数", self._strategy_view),
            ("日志与诊断", self._diagnostics_view),
        ):
            self._mount_section(title, section_widget)

        self.clock_label = QLabel()
        self.statusBar().addWidget(self.clock_label)

    def _mount_section(self, title: str, sub_tabs: QTabWidget) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 8, 12, 10)
        layout.setSpacing(6)
        layout.addWidget(sub_tabs, 1)
        self.nav_tabs.addTab(page, title)
        self._section_tabs.append(sub_tabs)

    def _show_section(self, section_idx: int, sub_idx: int = 0) -> None:
        if 0 <= section_idx < self.nav_tabs.count():
            self.nav_tabs.setCurrentIndex(section_idx)
            sub = self._section_tabs[section_idx]
            if 0 <= sub_idx < sub.count():
                sub.setCurrentIndex(sub_idx)

    def _apply_initial_geometry(self) -> None:
        """Size and place the workbench comfortably inside the active screen's available area."""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            max_w = max(860, avail.width() - 28)
            max_h = max(560, avail.height() - 48)
            target_w = min(1360, max_w)
            target_h = min(780, max_h)
            self.setMinimumSize(min(900, max_w), min(580, max_h))
            self.resize(target_w, target_h)
            self.move(
                avail.x() + max(0, (avail.width() - target_w) // 2),
                avail.y() + max(0, (avail.height() - target_h - 30) // 2),
            )
        else:
            target_w = 1280
            self.setMinimumSize(900, 580)
            self.resize(1280, 740)
        self._workspace_view.apply_splitter_width(target_w)

    def _set_running_theme(self, running: bool) -> None:
        if self._workspace_panel.property("strategyRunning") == running:
            return
        self._workspace_panel.setProperty("strategyRunning", running)
        themed_names = {"tradingWorkspace", "workspaceTop", "workspaceFunds", "workspacePage", "workbenchScroll"}
        for widget in (self._workspace_panel, *self._workspace_panel.findChildren(QWidget)):
            if not isinstance(widget, QTabWidget) and widget.objectName() not in themed_names:
                continue
            repolish(widget)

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

    # --- Centralized UI feedback, logging & events ---
    def _is_interactive_ui(self, interactive: bool | None) -> bool:
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return False
        return bool(self.isVisible()) if interactive is None else bool(interactive)

    def _present_action_result(self, res: ActionResult, *, interactive: bool | None = None) -> None:
        if res.log_line:
            self.append_log(res.log_line)
        if res.event_contract and res.event_text:
            self._record_important_event(res.event_contract, res.event_text)
        if not res.ok and res.message and self._is_interactive_ui(interactive):
            title = res.title or ("错误" if res.level == ActionLevel.ERROR else "提示")
            if res.level in {ActionLevel.WARN, ActionLevel.ERROR}:
                QMessageBox.warning(self, title, res.message)
            else:
                QMessageBox.information(self, title, res.message)

    def append_log(self, msg: str) -> None:
        now_bj = datetime.now(_BEIJING)
        self._diagnostics_view.append_log_line(f"[{now_bj:%H:%M:%S}] {msg}")
        if self._runtime_logger is not None:
            try:
                self._runtime_logger.log(infer_log_level_from_message(msg), "%s", msg)
            except Exception:
                pass

    def _record_important_event(
        self,
        contract_id: str,
        text: str,
        *,
        event_type: str | None = None,
    ) -> None:
        self._workspace_view.append_event(datetime.now(_BEIJING).strftime("%H:%M:%S"), contract_id, text)
        event_key = (event_type or text.split(":", 1)[0]).strip()[:64] or "event"
        try:
            self._dingtalk.notify(event_key, contract_id, f"[{contract_id}] {text}")
        except Exception:
            pass

    def _on_dingtalk_result(self, ok: bool, info: str, test: bool) -> None:
        message = f"{'测试推送' if test else '钉钉推送'}：{info}"
        self._diagnostics_view.set_dingtalk_status(message)
        if test or not ok:
            self.append_log(f"[{'INFO' if ok else 'WARN'}] {message}")

    def _parse_dingtalk_values(self, values: dict[str, Any]) -> DingTalkSettings | None:
        try:
            return DingTalkSettings.parse(
                bool(values.get("enabled", False)),
                str(values.get("webhook", "")),
                str(values.get("secret", "")),
                str(values.get("mobiles", "")),
                int(values.get("throttle_seconds", 10)),
            )
        except (DingTalkSettingsError, ValueError, TypeError) as exc:
            self._diagnostics_view.set_dingtalk_status(str(exc))
            return None

    def _on_dingtalk_save(self, values: dict[str, Any]) -> None:
        cfg = self._parse_dingtalk_values(values)
        if cfg is None:
            return
        ok, msg = self._dingtalk.save(cfg)
        self._diagnostics_view.set_dingtalk_status(msg)
        if ok:
            self.append_log(msg)

    def _on_dingtalk_test(self, values: dict[str, Any]) -> None:
        cfg = self._parse_dingtalk_values(values)
        if cfg is None:
            return
        _ok, msg = self._dingtalk.send_test(cfg)
        self._diagnostics_view.set_dingtalk_status(msg)

    def export_diagnostics_bundle_dialog(self, output_path: str | Path | None = None) -> Path | None:
        if output_path is None:
            default_name = f"WH_Helper_diag_{datetime.now(_BEIJING):%Y%m%d_%H%M%S}.zip"
            selected, _ = QFileDialog.getSaveFileName(
                self,
                "导出脱敏诊断包",
                str(self._config_service.base_dir / default_name),
                "ZIP 归档 (*.zip)",
            )
            if not selected:
                return None
            target = Path(selected)
        else:
            target = Path(output_path)

        status = self._bridge.get_status()
        rows = derive_diagnostics_rows(
            status=status,
            report=self._latest_account_report,
            config=self.config,
            calendar_diagnostic=self._calendar_diagnostic,
            last_feed_status=self._last_feed_status,
        )
        try:
            report = export_diagnostics_bundle(
                target,
                base_dir=self._config_service.base_dir,
                config=self.config,
                state_file=self._config_service.state_file_path(),
                diagnostics_rows=rows,
                feed_status=self._last_feed_status,
                log_file=self._log_file,
                extra_meta={"bridge_name": self._config_service.active_bridge_name},
            )
        except Exception as exc:
            msg = translate_exception(exc)
            self.append_log(f"[ERROR] 导出诊断包失败: {msg} | 原始: {type(exc).__name__}: {exc}")
            if self._is_interactive_ui(None):
                QMessageBox.critical(self, "导出失败", f"无法导出诊断包：{msg}")
            return None
        self.append_log(
            f"已导出脱敏诊断包: {report.output_path} ({len(report.included_files)} 个文件, {report.total_bytes} 字节)"
        )
        if self._is_interactive_ui(None):
            QMessageBox.information(
                self,
                "导出成功",
                f"已导出脱敏诊断包：\n{report.output_path}\n包含 {len(report.included_files)} 个文件（已自动排除凭证与密钥）。",
            )
        return report.output_path

    # --- Rendering helpers (ViewState -> Views) ---
    def _populate_symbols_table(self) -> None:
        proj = derive_symbols_tables(
            self.config.get("symbols", []),
            self._latest_events,
            self._saved_states,
            engine_running=self._engine_ctrl.is_running(),
        )
        self._row_by_contract = dict(proj.row_by_contract)
        self._workspace_view.render_symbols(proj.main_rows)
        self._strategy_view.render_config_symbols(proj.config_rows)
        self._header_bar.set_strategy_summary(proj.summary_text)
        self._update_selected_explanation()

    def _refresh_strategy_state_table(self) -> None:
        rows = derive_strategy_state_rows(
            self.config.get("symbols", []),
            self._latest_events,
            self._saved_states,
        )
        self._workspace_view.render_strategy_states(rows)

    def _refresh_session_table(self) -> None:
        rows = derive_session_rows(
            self.config.get("symbols", []),
            datetime.now(_BEIJING),
            calendar=self._calendar,
        )
        self._strategy_view.render_sessions(rows)

    def _refresh_alert_banner(self, status: BridgeStatus | None = None) -> None:
        st = status if status is not None else self._bridge.get_status()
        alert = derive_alert_banner(
            status=st,
            report=self._latest_account_report,
            snapshot=self._latest_snapshot,
            warnings_by_contract=self._latest_warnings,
            saved_states=self._saved_states,
            latest_events=self._latest_events,
            engine_running=self._engine_ctrl.is_running(),
        )
        self._header_bar.render_alert_banner(alert)
        self._diagnostics_view.set_resume_pause_enabled(alert.can_resume_pause)

    def _refresh_diagnostics(self) -> None:
        status = self._bridge.get_status()
        rows = derive_diagnostics_rows(
            status=status,
            report=self._latest_account_report,
            config=self.config,
            calendar_diagnostic=self._calendar_diagnostic,
            last_feed_status=self._last_feed_status,
        )
        self._diagnostics_view.render_diagnostics(rows)
        self._refresh_alert_banner(status)

    def _on_cfg_symbol_selected(self, row: int) -> None:
        symbols = self.config.get("symbols", [])
        if 0 <= row < len(symbols):
            _, summary = compute_symbol_metrics(symbols[row])
            self._strategy_view.render_symbol_preview(f"策略风险预览: {summary}")

    def _update_selected_explanation(self) -> None:
        cid = self._workspace_view.selected_contract_id()
        if not cid:
            return
        spec = self._config_service.find_symbol(cid)
        if spec is None:
            return
        exp = derive_selected_explanation(
            spec,
            self._latest_events.get(cid),
            self._saved_states.get(cid),
            engine_running=self._engine_ctrl.is_running(),
        )
        self._workspace_view.render_explanation(exp)

    # --- Config & Symbol CRUD ---
    def _load_saved_states(self) -> None:
        self._saved_states = self._config_service.load_saved_states()
        self._last_day_stop_state = {
            cid: (bool(st.get("day_stop")), st.get("day_stop_reason"))
            for cid, st in self._saved_states.items()
            if isinstance(st, dict)
        }
        self._refresh_strategy_state_table()
        self._refresh_alert_banner()

    def _on_trade_params_saved(self, new_trade: dict[str, Any]) -> None:
        try:
            snapshot = self._config_service.save_trade_settings(new_trade, bridge=self._bridge)
        except Exception as exc:
            err_msg = f"未保存，仍使用原参数：{translate_exception(exc)}"
            self.strategy_params_panel.mark_save_failed(err_msg)
            self.append_log(f"[ERROR] 保存 DSV 全局策略参数失败: {exc}")
            return
        self._engine_ctrl.update_trade_settings(snapshot)
        feedback = (
            "策略参数已保存，等待下一轮应用。" if self._engine_ctrl.is_running() else "策略参数已保存，下次启动使用。"
        )
        self.strategy_params_panel.mark_save_succeeded(snapshot, message=feedback)
        self._refresh_diagnostics()
        self.append_log("已保存 DSV 全局策略参数 (trade)")
        self._record_important_event("全局配置", feedback)

    def add_symbol(self, spec: dict[str, Any]) -> bool:
        res = self._config_service.add_symbol(
            spec,
            engine_running=self._engine_ctrl.is_running(),
            bridge=self._bridge,
        )
        if res.log_line:
            self.append_log(res.log_line)
        if not res.ok:
            return False
        self._populate_symbols_table()
        self._refresh_strategy_state_table()
        self._refresh_session_table()
        return True

    def edit_symbol(self, contract_id: str, updated_spec: dict[str, Any]) -> bool:
        res = self._config_service.edit_symbol(
            contract_id,
            updated_spec,
            engine_running=self._engine_ctrl.is_running(),
            latest_snapshot=self._latest_snapshot,
            bridge=self._bridge,
        )
        if res.log_line:
            self.append_log(res.log_line)
        if not res.ok:
            return False
        self._populate_symbols_table()
        self._refresh_strategy_state_table()
        self._refresh_session_table()
        return True

    def toggle_symbol_enabled(self, contract_id: str) -> bool | None:
        res = self._config_service.toggle_symbol_enabled(
            contract_id,
            engine_running=self._engine_ctrl.is_running(),
            bridge=self._bridge,
        )
        self._present_action_result(res)
        if not res.ok:
            return None
        self._populate_symbols_table()
        return bool(res.data)

    def remove_symbol(self, contract_id: str) -> bool:
        res = self._config_service.remove_symbol(
            contract_id,
            engine_running=self._engine_ctrl.is_running(),
            latest_snapshot=self._latest_snapshot,
            bridge=self._bridge,
        )
        if res.log_line:
            self.append_log(res.log_line)
        if isinstance(res.data, dict) and res.data.get("soft_disabled"):
            self._populate_symbols_table()
            return False
        if not res.ok:
            return False
        self._populate_symbols_table()
        self._refresh_strategy_state_table()
        self._refresh_session_table()
        return True

    def _on_toggle_symbol_requested(self, contract_id: str | None, *, table_name: str = "合约表") -> bool | None:
        if self._engine_ctrl.is_running():
            self._present_action_result(
                ActionResult(
                    ok=False,
                    level=ActionLevel.WARN,
                    title="已锁定",
                    message="策略运行期间锁定合约变更，请先停止策略",
                    log_line="[WARN] 策略运行期间已锁定合约修改，请先停止策略",
                )
            )
            return None
        cid = (contract_id or "").strip()
        if not cid:
            self._present_action_result(
                ActionResult(
                    ok=False,
                    level=ActionLevel.INFO,
                    title="提示",
                    message=f"请先在{table_name}中选中一行合约",
                )
            )
            return None
        return self.toggle_symbol_enabled(cid)

    def _remove_selected_symbol(self) -> None:
        if self._engine_ctrl.is_running():
            QMessageBox.warning(self, "已锁定", "策略运行期间锁定合约删除，请先停止策略")
            return
        cid = self._strategy_view.selected_contract_id() or self._workspace_view.selected_contract_id()
        if not cid:
            QMessageBox.information(self, "提示", "请先选中一行合约")
            return
        removed = self.remove_symbol(cid)
        if not removed and self._config_service.has_open_position_or_order(cid, self._latest_snapshot):
            QMessageBox.information(
                self,
                "转为软禁用",
                f"合约 {cid} 仍有持仓或挂单，已保留平仓保护并设为停用 (enabled=false)。",
            )

    def _prompt_add_symbol(self) -> None:
        if self._engine_ctrl.is_running():
            QMessageBox.warning(self, "已锁定", "策略运行期间锁定合约增删，请先停止策略")
            return
        existing_cids = [resolve_contract_id(s) for s in self.config.get("symbols", [])]
        spec = open_symbol_dialog(
            self,
            existing_contracts=existing_cids,
            main_contract_resolver=resolve_main_contract,
        )
        if spec is None:
            return
        if not self.add_symbol(spec):
            QMessageBox.information(self, "提示", f"合约 {spec['contract_id']} 已在监控列表中")

    def _prompt_edit_symbol(self) -> None:
        if self._engine_ctrl.is_running():
            QMessageBox.warning(self, "已锁定", "策略运行期间锁定合约修改，请先停止策略")
            return
        cid = self._strategy_view.selected_contract_id()
        if not cid:
            QMessageBox.information(self, "提示", "请先在合约参数表中选中一行合约")
            return
        existing = self._config_service.find_symbol(cid)
        if existing is None:
            return
        existing_cids = [resolve_contract_id(s) for s in self.config.get("symbols", [])]
        updated = open_symbol_dialog(
            self,
            initial=existing,
            contract_id=cid,
            existing_contracts=existing_cids,
            main_contract_resolver=resolve_main_contract,
        )
        if updated is not None:
            res = self._config_service.edit_symbol(
                cid,
                updated,
                engine_running=self._engine_ctrl.is_running(),
                latest_snapshot=self._latest_snapshot,
                bridge=self._bridge,
            )
            if res.log_line:
                self.append_log(res.log_line)
            if not res.ok:
                QMessageBox.warning(self, res.title or "编辑失败", res.message or "无法保存合约修改")
                return
            self._populate_symbols_table()
            self._refresh_strategy_state_table()
            self._refresh_session_table()

    def _prompt_import_symbols(self, mode: str) -> None:
        if self._engine_ctrl.is_running():
            QMessageBox.warning(self, "已锁定", "策略运行期间锁定合约导入，请先停止策略")
            return
        title = "导入合约清单（替换）" if mode == "replace" else "导入合约清单（合并）"
        path, _ = QFileDialog.getOpenFileName(
            self,
            title,
            "",
            "合约清单 (*.xlsx *.csv);;Excel (*.xlsx);;CSV (*.csv)",
        )
        if not path:
            return
        try:
            imported = load_symbols_file(path, self.config.get("symbols", []), mode=mode)
        except SymbolIoError as exc:
            QMessageBox.warning(self, "导入失败", exc.message)
            return
        if mode == "replace":
            answer = QMessageBox.question(
                self,
                "确认替换合约清单",
                f"将用文件中的 {len(imported)} 个合约替换当前监控列表（有持仓或挂单的旧合约会自动保留并设为停用）。是否继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        res = self._config_service.import_symbols(
            imported,
            mode=mode,
            engine_running=self._engine_ctrl.is_running(),
            latest_snapshot=self._latest_snapshot,
            bridge=self._bridge,
        )
        if res.log_line:
            self.append_log(res.log_line)
        if not res.ok:
            QMessageBox.warning(self, res.title or "导入失败", res.message)
            return
        self._populate_symbols_table()
        self._refresh_strategy_state_table()
        self._refresh_session_table()
        QMessageBox.information(self, res.title or "导入成功", res.message)

    def _prompt_export_symbols(self, fmt: str) -> None:
        default_name = "WH_Helper_symbols.xlsx" if fmt == "xlsx" else "WH_Helper_symbols.csv"
        filt = "Excel (*.xlsx)" if fmt == "xlsx" else "CSV (*.csv)"
        path, _ = QFileDialog.getSaveFileName(self, "导出合约清单", default_name, filt)
        if not path:
            return
        try:
            saved = save_symbols_file(self.config.get("symbols", []), path)
        except Exception as exc:
            QMessageBox.warning(self, "导出失败", f"导出合约清单失败：{translate_exception(exc)}")
            return
        self.append_log(f"已导出合约清单至: {saved}")
        QMessageBox.information(self, "导出成功", f"已导出 {len(self.config.get('symbols', []))} 个合约至：\n{saved}")

    def _prompt_clear_symbols(self) -> None:
        if self._engine_ctrl.is_running():
            QMessageBox.warning(self, "已锁定", "策略运行期间锁定清空列表，请先停止策略")
            return
        if not self.config.get("symbols"):
            QMessageBox.information(self, "提示", "当前监控列表已为空。")
            return
        answer = QMessageBox.question(
            self,
            "确认清空列表",
            "确定要清空全部监控合约吗？\n（存在未平持仓或未终结委托的合约会自动保留并设为停用，不会丢失风控保护。）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        res = self._config_service.clear_symbols(
            engine_running=self._engine_ctrl.is_running(),
            latest_snapshot=self._latest_snapshot,
            bridge=self._bridge,
        )
        if res.log_line:
            self.append_log(res.log_line)
        self._populate_symbols_table()
        self._refresh_strategy_state_table()
        self._refresh_session_table()
        QMessageBox.information(self, res.title or "清空列表", res.message)

    def _prompt_rollover_symbol(self) -> None:
        if self._engine_ctrl.is_running():
            QMessageBox.warning(self, "已锁定", "策略运行期间锁定换月操作，请先停止策略")
            return
        cid = self._strategy_view.selected_contract_id()
        if not cid:
            QMessageBox.information(self, "换月预览", "请先在合约参数表中选中一个品种。")
            return
        existing = self._config_service.find_symbol(cid)
        if existing is None:
            return
        target = str(existing.get("code_new") or "").strip()
        if not target or target == cid:
            QMessageBox.information(
                self,
                "换月预览",
                "当前合约尚未填写「候选换月合约」。\n请先双击该行打开编辑弹窗，在「进阶参数与规格」中填写候选换月合约后再试。",
            )
            return
        answer = QMessageBox.question(
            self,
            "换月预览",
            f"确认将 {existing.get('name', cid)} 从 {cid} 换月为 {target}？\n"
            f"换月后将保留原偏移参数并同步更新 WH6 合约代码为 {target.split('.', 1)[-1]}。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        res = self._config_service.rollover_symbol(
            cid,
            target,
            engine_running=self._engine_ctrl.is_running(),
            latest_snapshot=self._latest_snapshot,
            bridge=self._bridge,
        )
        if res.log_line:
            self.append_log(res.log_line)
        if not res.ok:
            QMessageBox.warning(self, res.title or "换月失败", res.message)
            return
        self._populate_symbols_table()
        self._refresh_strategy_state_table()
        self._refresh_session_table()
        QMessageBox.information(self, res.title or "换月完成", res.message)

    # --- Bridge, account & engine orchestration ---
    def _restore_bridge_combo(self, bridge_name: str) -> None:
        self.bridge_combo.blockSignals(True)
        try:
            idx = self.bridge_combo.findData(bridge_name.strip().lower())
            if idx < 0:
                idx = self.bridge_combo.findText(bridge_name)
            if idx >= 0:
                self.bridge_combo.setCurrentIndex(idx)
        finally:
            self.bridge_combo.blockSignals(False)

    def _on_bridge_changed(self, bridge_name: str) -> None:
        if self._custom_bridge:
            return
        prev_bridge_name = self._config_service.active_bridge_name
        if (
            self._engine_ctrl.has_active_threads()
            or self._engine_ctrl.desired_running
            or self._engine_ctrl.closing_pending
        ):
            self._restore_bridge_combo(prev_bridge_name)
            self.append_log("[WARN] 策略引擎或后台刷新线程尚未退出，禁止切换 Bridge")
            if self._is_interactive_ui(None):
                QMessageBox.warning(self, "禁止切换", "请先等待策略与后台线程完全退出后再切换 Bridge。")
            return
        target_bridge_name = bridge_name.strip().lower()
        target_state_file = self._config_service.state_file_path(bridge_name=target_bridge_name)
        acquired_state_lock: InstanceLock | None = None
        if self._instance_lock is not None and self._instance_lock.is_acquired:
            candidate_state_lock = InstanceLock(target_state_file, app_root_dir=self._config_service.base_dir)
            if candidate_state_lock.identity.key != self._instance_lock.identity.key:
                try:
                    candidate_state_lock.acquire()
                    acquired_state_lock = candidate_state_lock
                except InstanceAlreadyRunningError as exc:
                    self._restore_bridge_combo(prev_bridge_name)
                    self.append_log(f"[ERROR] 切换至 {bridge_name} 失败（状态文件已被占用）: {exc}")
                    if self._is_interactive_ui(None):
                        QMessageBox.warning(self, "状态文件已被占用", str(exc))
                    return

        acquired_temp_lock: InstanceLock | None = None
        if target_bridge_name == "wh6" and (self._wh6_terminal_lock is None or not self._wh6_terminal_lock.is_acquired):
            temp_lock = InstanceLock(
                target_state_file,
                identity=build_wh6_terminal_lock_identity(),
            )
            try:
                temp_lock.acquire()
                acquired_temp_lock = temp_lock
            except InstanceAlreadyRunningError as exc:
                if acquired_state_lock is not None:
                    acquired_state_lock.release()
                self._restore_bridge_combo(prev_bridge_name)
                self.append_log(f"[ERROR] 切换至 WH6 失败: {exc}")
                if self._is_interactive_ui(None):
                    QMessageBox.warning(self, "WH6 终端已被占用", str(exc))
                return
        try:
            self._account_service.switch_bridge(
                bridge_name,
                self.config,
                pid=self.pid,
                base_dir=self._config_service.base_dir,
            )
        except Exception as exc:
            if acquired_temp_lock is not None:
                acquired_temp_lock.release()
            if acquired_state_lock is not None:
                acquired_state_lock.release()
            self._restore_bridge_combo(prev_bridge_name)
            self.append_log(f"[ERROR] 切换交易通道失败: {translate_exception(exc)}")
            return
        if acquired_state_lock is not None:
            old_state_lock = self._instance_lock
            self._instance_lock = acquired_state_lock
            if old_state_lock is not None:
                old_state_lock.release()
        if acquired_temp_lock is not None:
            self._wh6_terminal_lock = acquired_temp_lock
        elif target_bridge_name != "wh6" and self._wh6_terminal_lock is not None:
            self._wh6_terminal_lock.release()
            self._wh6_terminal_lock = None
        self._config_service.active_bridge_name = target_bridge_name
        self._latest_snapshot = None
        self._latest_account_report = None
        self._last_account_state = None
        self._latest_events.clear()
        self._latest_warnings.clear()
        self._last_logged_warnings.clear()
        self._last_logged_reason.clear()
        self._last_day_stop_state.clear()
        self.append_log(f"切换 Bridge -> {bridge_name} (实单执行 | 状态文件: {self._config_service.state_file_path()})")
        self._load_saved_states()
        self._populate_symbols_table()
        self.refresh_account_snapshot()
        self._refresh_diagnostics()

    def sync_watchlist_to_bridge(self) -> WatchlistSyncResult | None:
        contracts = self._config_service.active_watchlist_contracts(self._latest_snapshot)
        res = self._account_service.sync_watchlist(contracts)
        self._present_action_result(res)
        return res.data if res.ok else None

    def _prompt_wh6_credentials_dialog(self, cred_path: Path) -> bool:
        """Prompt first-time user to enter WH6 simulation credentials and save locally."""
        import json
        from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QVBoxLayout

        dlg = QDialog(self)
        dlg.setWindowTitle("配置文华6模拟账号")
        dlg.setMinimumWidth(420)
        layout = QVBoxLayout(dlg)

        tip = QLabel(
            "首次使用「一键启动终端」需要配置您的文华6模拟账号与密码。\n"
            f"凭证仅保存在本机：{cred_path}\n"
            "（若您已手动打开并登录文华6模拟版，可直接点击「取消」后点右上角「刷新账户」）"
        )
        tip.setWordWrap(True)
        layout.addWidget(tip)

        form = QFormLayout()
        acct_edit = QLineEdit(dlg)
        acct_edit.setPlaceholderText("请输入文华6模拟账号")
        pwd_edit = QLineEdit(dlg)
        pwd_edit.setPlaceholderText("请输入登录密码")
        pwd_edit.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("模拟账号：", acct_edit)
        form.addRow("登录密码：", pwd_edit)
        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=dlg,
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("保存并启动终端")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False

        acct = acct_edit.text().strip()
        pwd = pwd_edit.text()
        if not acct or not pwd:
            QMessageBox.warning(self, "输入不完整", "模拟账号和登录密码均不能为空。")
            return False

        cred_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"wh6_account": acct, "wh6_password": pwd}
        cred_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.append_log(f"已保存本机 WH6 模拟凭证配置: {cred_path}")
        return True

    def launch_terminal(self, *, refresh: bool = True) -> BridgeStatus | None:
        cred_file_attr = getattr(self._bridge, "credentials_file", None)
        if cred_file_attr and self._is_interactive_ui(None):
            cred_path = Path(str(cred_file_attr))
            if not cred_path.exists():
                if not self._prompt_wh6_credentials_dialog(cred_path):
                    return None
        res = self._account_service.launch_terminal()
        self._present_action_result(res)
        if not res.ok:
            return None
        if refresh:
            self.refresh_account_snapshot()
        return res.data

    def _apply_account_connection_report(
        self,
        report: AccountConnectionReport,
        status: BridgeStatus | None = None,
    ) -> None:
        self._latest_account_report = report
        prev_state = self._last_account_state
        self._last_account_state = report.state

        st = status if status is not None else self._bridge.get_status()
        banner = derive_account_banner(report, st.bridge_name, st.account_id)
        self._header_bar.render_account_banner(banner, detail_tooltip=report.message)
        if banner.should_reset_funds:
            self._latest_snapshot = None
            self._header_bar.render_funds(DISCONNECTED_FUNDS_STRIP)

        log_line, event_tuple = detect_account_state_transition(prev_state, report, banner.account_id_display)
        if log_line:
            self.append_log(log_line)
        if event_tuple is not None:
            self._record_important_event(*event_tuple)

    def _is_closing(self) -> bool:
        return bool(self._engine_ctrl.closing_pending or self._force_closing or self._closed_cleanly)

    def _on_check_account_requested(self) -> None:
        if self._is_closing() or self._checking_account:
            return
        report = self.check_account_connection(attempt_connect=True, blocking=True)
        state_cn = format_account_state_label(report.state.value)
        if not report.account_connected or not report.trading_ready:
            self.append_log(f"[WARN] 手动账户检测未就绪（{state_cn}）: {report.message}")
            if not report.account_connected and self._is_interactive_ui(None):
                QMessageBox.warning(
                    self,
                    "账户连接未就绪",
                    f"当前状态：{state_cn}\n原因：{report.message}",
                )

    def check_account_connection(
        self,
        *,
        attempt_connect: bool = True,
        blocking: bool = True,
    ) -> AccountConnectionReport:
        if self._is_closing():
            return self._latest_account_report or AccountConnectionReport(
                state=AccountConnectionState.DISCONNECTED,
                account_connected=False,
                trading_ready=False,
                message="工作台正在关闭，已取消账户检测",
            )
        if self._checking_account:
            return self._latest_account_report or evaluate_account_connection(self._bridge)
        self._checking_account = True
        self._diagnostics_view.set_check_account_busy(True)
        try:
            outcome = self._account_service.check_account_connection(
                attempt_connect=attempt_connect,
                blocking=blocking,
            )
            if self._is_closing():
                return outcome.report
            if outcome.snapshot is not None and outcome.error is None:
                self._apply_account_snapshot(outcome.snapshot, outcome.status, outcome.report)
            elif outcome.error is not None or not outcome.status.connected:
                self._on_account_refresh_failed(
                    outcome.error or outcome.report.message,
                    outcome.status,
                    outcome.report,
                )
            else:
                self._apply_account_connection_report(outcome.report, outcome.status)
                self._refresh_diagnostics()
            return outcome.report
        finally:
            self._checking_account = False
            self._diagnostics_view.set_check_account_busy(False)

    def _schedule_account_refresh(self, *, attempt_connect: bool = True) -> None:
        if self._is_closing():
            return
        self._engine_ctrl.schedule_account_refresh(self._bridge, attempt_connect=attempt_connect)

    def _on_account_refresh_failed(
        self,
        message: str,
        status: BridgeStatus | None = None,
        report: AccountConnectionReport | None = None,
    ) -> None:
        if self._is_closing():
            return
        st = status or self._bridge.get_status()
        rep = report or evaluate_account_connection(self._bridge, status=st, error=message)
        self._header_bar.render_bridge_banner(derive_bridge_banner(st, error=message))
        self._latest_snapshot = None
        self._header_bar.render_funds(DISCONNECTED_FUNDS_STRIP)
        self._apply_account_connection_report(rep, st)
        self._refresh_diagnostics()

    def refresh_account_snapshot(
        self,
        *,
        blocking: bool | None = None,
        attempt_connect: bool = True,
    ) -> None:
        if self._is_closing():
            return
        use_blocking = (self._auto_refresh_ms <= 0) if blocking is None else blocking
        if not use_blocking:
            self._schedule_account_refresh(attempt_connect=attempt_connect)
            return
        if self._checking_account:
            return
        outcome = self._account_service.fetch_snapshot(attempt_connect=attempt_connect)
        if self._is_closing() or outcome.skipped:
            return
        if not outcome.ok or outcome.snapshot is None:
            self._on_account_refresh_failed(
                outcome.error or outcome.report.message,
                outcome.status,
                outcome.report,
            )
            return
        self._apply_account_snapshot(outcome.snapshot, outcome.status, outcome.report)

    def _apply_account_snapshot(
        self,
        snap: AccountSnapshot,
        status: BridgeStatus,
        report: AccountConnectionReport | None = None,
    ) -> None:
        if self._is_closing():
            return
        self._latest_snapshot = snap
        rep = report or evaluate_account_connection(self._bridge, status=status, snapshot=snap)
        self._header_bar.render_bridge_banner(derive_bridge_banner(status, snapshot=snap))
        self._header_bar.render_funds(derive_funds_strip(snap))

        pos_rows = derive_position_rows(snap)
        if pos_rows is not None:
            self._workspace_view.render_positions(pos_rows)
        ord_rows = derive_order_rows(snap)
        if ord_rows is not None:
            self._orders_view.render_orders(ord_rows)
        trade_rows = derive_trade_rows(snap)
        if trade_rows is not None:
            self._orders_view.render_trades(trade_rows)

        self._apply_account_connection_report(rep, status)
        self._refresh_diagnostics()

    def reconcile_and_resume_pause(self, *, interactive: bool | None = None) -> bool:
        """Operator-confirmed reconciliation & resume after Bridge timeout/pause isolation."""
        if self._is_closing() or self._resuming_pause:
            return False
        self._resuming_pause = True
        try:
            status = self._bridge.get_status()
            wd = (status.details or {}).get("watchdog") or {}
            reason = wd.get("paused_reason") or "存在未确认隔离状态"
            if self._is_interactive_ui(interactive):
                reply = QMessageBox.question(
                    self,
                    "确认解除 Bridge 异常暂停",
                    (
                        f"当前隔离/暂停原因：\n{reason}\n\n"
                        "请先在文华6终端确认实际持仓与委托状态（尤其是是否存在未回报的未知单）。\n"
                        "点击「Yes」将立即重新读取实际账户快照，并在可读后解除暂停隔离。"
                    ),
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return False
            res = self._account_service.reconcile_and_resume_pause(note="工作台人工核对确认")
            self._present_action_result(res, interactive=interactive)
            if res.ok:
                self.refresh_account_snapshot(blocking=True)
                self._refresh_diagnostics()
            return res.ok
        finally:
            self._resuming_pause = False

    def trigger_immediate_reconcile(self) -> bool:
        """Trigger immediate automatic Core reconciliation without directly mutating state.json from UI."""
        if self._is_closing():
            return False
        if self._engine_ctrl.is_running():
            ok = self._engine_ctrl.request_reconcile()
            if ok:
                self.append_log("已请求策略内核立即执行一次账户与未确认委托自动核对")
                self._record_important_event("核对", "已触发策略内核立即自动核对")
            return ok

        # Engine stopped: fetch fresh account snapshot and delegate to Core single-writer reconciliation
        self.refresh_account_snapshot(blocking=True)
        res = self._engine_ctrl.reconcile_stopped(
            state_path=self._config_service.state_file_path(),
            snapshot=self._latest_snapshot,
            bridge=self._bridge,
        )
        if not res.ok:
            if res.error_stage == "snapshot":
                self.append_log(
                    f"[WARN] {res.error_message or '当前账户快照不可读或不完整，无法完成核对；稍后将自动重试'}"
                )
            elif res.error_stage == "load":
                self.append_log(f"[ERROR] 状态文件读取失败，已中止核对且未覆盖原文件: {res.error_message}")
            elif res.error_stage == "save":
                for cid, warns in res.warnings_by_contract.items():
                    if warns:
                        self._latest_warnings[cid] = list(warns)
                self.append_log(f"[ERROR] 自动核对结果保存失败，责任未解除: {res.error_message}")
            else:
                self.append_log(f"[WARN] {res.error_message or '无法执行停止态自动核对'}")
            return False
        for cid, warns in res.warnings_by_contract.items():
            if warns:
                self._latest_warnings[cid] = list(warns)
        if res.dirty:
            self._saved_states = res.states
        resolved = list(res.resolved_contracts)
        self._populate_symbols_table()
        self._refresh_strategy_state_table()
        self._refresh_alert_banner()
        self.append_log(f"自动核对完成：已解决 {len(resolved)} 个合约 ({', '.join(resolved) if resolved else '无'})")
        return True

    def clear_unknown_pending_orders(self, *, interactive: bool | None = None) -> bool:
        """Deprecated direct UI clear entry; delegates to evidence-based automatic Core reconciliation."""
        del interactive
        return self.trigger_immediate_reconcile()

    def _on_deferred_close_failed(self, message: str) -> None:
        self._record_important_event("系统", message)
        if not self._is_interactive_ui(None):
            return
        if self._deferred_close_dialog_open or self._closed_cleanly or self._force_closing:
            return
        self._deferred_close_dialog_open = True
        try:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("延迟退出仍受阻")
            extra = (
                "\n\n若确认当前没有在途报单风险，可点击“强制退出”立即结束工作台进程（锁将在进程退出时由系统回收）。"
                if self._engine_ctrl.is_running()
                else "\n\n当前策略引擎已停止，可点击“强制退出”立即结束工作台进程（锁将在进程退出时由系统回收）。"
            )
            box.setText(f"{message}{extra}")
            btn_force = box.addButton("强制退出", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("继续等待", QMessageBox.ButtonRole.RejectRole)
            box.exec()
        finally:
            self._deferred_close_dialog_open = False
        if self._closed_cleanly or self._force_closing or not self._engine_ctrl.closing_pending:
            return
        if box.clickedButton() is btn_force:
            self.force_close()
        else:
            self.setWindowTitle(f"{self._base_window_title} [退出受阻，请重试或强退]")

    def _on_engine_bridge_error(self, message: str) -> None:
        self._record_important_event("系统", f"Bridge 异常暂停/不可用: {message}", event_type="bridge_error")
        self._refresh_diagnostics()

    def _on_engine_crashed(self, message: str) -> None:
        self._record_important_event("系统", f"策略引擎异常退出，准备自动恢复: {message}", event_type="engine_crash")
        self._refresh_diagnostics()

    def _on_engine_restarting(self, attempt: int, _delay_s: float, reason: str) -> None:
        self._record_important_event(
            "系统",
            f"正在自动恢复策略引擎 (第 {attempt} 次): {reason}",
            event_type="engine_restart",
        )
        self._refresh_diagnostics()

    def start_engine(self, *, interactive: bool | None = None) -> bool:
        if self._engine_ctrl.is_running() or self._engine_ctrl.closing_pending:
            return False
        report = self.check_account_connection(attempt_connect=True, blocking=True)
        gate = evaluate_start_gate(report)
        show_dialogs = self._is_interactive_ui(interactive)
        if gate.action != StartGateAction.ALLOW:
            self.append_log(gate.log_line)
            self._record_important_event("系统", gate.event_text)
            if show_dialogs:
                QMessageBox.warning(self, gate.title, gate.message)
            self._refresh_alert_banner()
            return False

        # Refuse starting ONLY if StateStore has an unresolved out-of-list pending order;
        # out-of-list broker positions are allowed to start and will be auto-flattened by the engine.
        unmanaged_pending = self._config_service.find_unmanaged_state_pending_orders()
        if unmanaged_pending:
            summary = "、".join(unmanaged_pending)
            msg = (
                f"检测到当前合约清单之外存在未终结/未确认的本地委托记录：{summary}。\n\n"
                "为防止切换合约清单后丢失在途委托对账，已拒绝启动策略；请切回原清单完成核对后再启动。"
            )
            self.append_log(f"[ERROR] 拒绝启动（清单外存在未终结本地委托）: {summary}")
            self._record_important_event("系统", f"启动被拦截 (清单外未终结委托): {summary}")
            if show_dialogs:
                QMessageBox.warning(self, "清单外存在未终结委托", msg)
            self._refresh_alert_banner()
            return False

        out_of_list_pos = self._config_service.find_unmanaged_account_positions(self._latest_snapshot)
        if out_of_list_pos:
            summary_pos = "、".join(out_of_list_pos)
            self.append_log(f"[INFO] 检测到监控清单外账户持仓，策略启动后将自动平仓: {summary_pos}")
            self._record_important_event("系统", f"清单外持仓将自动平仓: {summary_pos}", event_type="out_of_list_close")

        self._header_bar.set_running_state(True)
        self._workspace_view.set_editing_locked(True)
        self._orders_view.set_editing_locked(True)
        self._strategy_view.set_editing_locked(True)
        self._set_running_theme(True)

        self._engine_ctrl.start_engine(self.config, bridge=self._bridge)
        self._record_important_event(
            "系统",
            f"策略引擎已启动 (实单 · 账户 {report.account_id or '--'})",
            event_type="engine_start",
        )
        self._populate_symbols_table()
        self._refresh_alert_banner()
        return True

    def stop_engine(self) -> None:
        was_running = self._engine_ctrl.is_running()
        if self._engine_ctrl.stop_engine():
            if not was_running:
                self._on_worker_stopped()
            else:
                self.stop_btn.setEnabled(False)

    def _on_worker_stopped(self) -> None:
        if self._engine_ctrl.desired_running and not self._engine_ctrl.closing_pending:
            self.stop_btn.setEnabled(True)
            self._load_saved_states()
            self._populate_symbols_table()
            self._refresh_diagnostics()
            return
        self._header_bar.set_running_state(False)
        self._workspace_view.set_editing_locked(False)
        self._orders_view.set_editing_locked(False)
        self._strategy_view.set_editing_locked(False)
        self._set_running_theme(False)
        self._record_important_event("系统", "策略引擎已停止", event_type="engine_stop")
        self._load_saved_states()
        self._populate_symbols_table()
        self._refresh_diagnostics()

    def _on_feed_status(self, status: dict[str, Any]) -> None:
        self._last_feed_status = dict(status)
        self._header_bar.render_feed_banner(derive_feed_banner(status))

    def _on_tick_events(self, events: list[dict[str, Any]]) -> None:
        selected_cid = self._workspace_view.selected_contract_id()
        running = self._engine_ctrl.is_running()
        for ev in events:
            cid = ev["contract_id"]
            self._latest_events[cid] = ev
            row = self._row_by_contract.get(cid)
            spec = self._config_service.find_symbol(cid) or {}
            reason = ev["outcome"]["decision"].get("reason", "")
            st = ev.get("strategy_state") or {}
            pos = st.get("position")
            triggers = ev.get("trigger_prices") or {}

            if row is not None:
                self._workspace_view.update_symbol_row(row, *derive_symbol_row_update(spec, ev, engine_running=running))
                bars = ev.get("bars") or []
                if bars:
                    self._workspace_view.update_candles(cid, bars, compute_chart_lines(triggers, pos))

            exec_res = ev.get("exec_result")
            if exec_res is not None:
                msg = f"触发执行: {format_reason_text(reason)} -> {translate_exec_result(exec_res.status, exec_res.reason)}"
                self._record_important_event(cid, msg, event_type=f"exec:{reason}:{exec_res.status.value}")
                self.append_log(f"[{cid}] {msg} | 原始: {exec_res.status.value} ({exec_res.reason})")
            elif reason == "PROTECTION_ACTIVATED":
                if self._last_logged_reason.get(cid) != reason:
                    self._last_logged_reason[cid] = reason
                    reason_cn = format_reason_text(reason)
                    self._record_important_event(cid, reason_cn, event_type=f"reason:{reason}")
                    self.append_log(f"[INFO] [{cid}] {reason_cn} | 原始: {reason}")

            cur_day_stop = bool(st.get("day_stop"))
            cur_day_stop_reason = str(st.get("day_stop_reason") or "").strip() or None
            prev_day_stop_state = self._last_day_stop_state.get(cid, (False, None))
            cur_day_stop_state = (cur_day_stop, cur_day_stop_reason)
            if cur_day_stop_state != prev_day_stop_state:
                self._last_day_stop_state[cid] = cur_day_stop_state
                if cur_day_stop:
                    reason_code = cur_day_stop_reason or "DAY_STOP"
                    reason_cn = format_reason_text(reason_code)
                    self._record_important_event(
                        cid,
                        f"当日停开: {reason_cn}",
                        event_type=f"day_stop:{reason_code}",
                    )
                    self.append_log(
                        f"[WARN] [{cid}] 触发当日停开: {reason_cn} | 原始: {reason_code} "
                        f"(net_loss={st.get('net_loss', '0')}, stop_streak={st.get('stop_streak', 0)}, "
                        f"target_count={st.get('target_count', 0)}, trading_day={st.get('trading_day')})"
                    )
                elif prev_day_stop_state[0]:
                    self.append_log(f"[INFO] [{cid}] 当日停开状态已重置 (trading_day={st.get('trading_day')})")

            outcome = ev.get("outcome") or {}
            warns = list(outcome.get("warnings") or (outcome.get("decision") or {}).get("warnings") or [])
            if warns:
                self._latest_warnings[cid] = warns
                warn_key = tuple(warns)
                if self._last_logged_warnings.get(cid) != warn_key:
                    self._last_logged_warnings[cid] = warn_key
                    warn_text = ", ".join(warns)
                    translated = [format_warning_text(cid, w)[0] for w in warns]
                    self.append_log(f"[WARN] [{cid}] 状态协调告警: {'；'.join(translated)} | 原始: {warn_text}")
                    if any(
                        w.startswith(
                            (
                                "UNTRACKED_POS:",
                                "PENDING_AMBIGUOUS:",
                                "PENDING_UNCONFIRMED:",
                                "PENDING_UNKNOWN:",
                                "STATE_PERSIST_FAILED:",
                            )
                        )
                        for w in warns
                    ):
                        primary_warn = warns[0].split(":", 1)[0]
                        self._record_important_event(cid, f"协调告警: {warn_text}", event_type=f"warn:{primary_warn}")
            else:
                self._latest_warnings.pop(cid, None)
                self._last_logged_warnings.pop(cid, None)

            if cid == selected_cid:
                self._update_selected_explanation()

        self._refresh_strategy_state_table()
        self._refresh_alert_banner()

    def _close_selected_position(self) -> None:
        if self._engine_ctrl.is_running():
            res = self._account_service.close_position("", "LONG", engine_running=True)
            self._present_action_result(res)
            return
        report = self.check_account_connection(attempt_connect=True, blocking=True)
        if not report.trading_ready:
            state_cn = format_account_state_label(report.state.value)
            self.append_log(f"[WARN] 手动平仓被拦截，账户未就绪（{state_cn}）: {report.message}")
            if self._is_interactive_ui(None):
                QMessageBox.warning(self, "账户未就绪", f"无法执行平仓：{report.message}")
            return
        sel = self._workspace_view.selected_position()
        if sel is None:
            if self._is_interactive_ui(None):
                QMessageBox.information(self, "提示", "请先在持仓表中选中一行")
            return
        res = self._account_service.close_position(sel[0], sel[1], quantity=1, engine_running=False)
        self._present_action_result(res)
        if res.ok:
            self.refresh_account_snapshot()

    def _cancel_selected_order(self) -> None:
        if self._engine_ctrl.is_running():
            res = self._account_service.cancel_order("", engine_running=True)
            self._present_action_result(res)
            return
        report = self.check_account_connection(attempt_connect=True, blocking=True)
        if not report.trading_ready:
            state_cn = format_account_state_label(report.state.value)
            self.append_log(f"[WARN] 手动撤单被拦截，账户未就绪（{state_cn}）: {report.message}")
            if self._is_interactive_ui(None):
                QMessageBox.warning(self, "账户未就绪", f"无法执行撤单：{report.message}")
            return
        order_id = self._orders_view.selected_order_id()
        if not order_id:
            if self._is_interactive_ui(None):
                QMessageBox.information(self, "提示", "请先在委托表中选中一行")
            return
        res = self._account_service.cancel_order(order_id, engine_running=False)
        self._present_action_result(res)
        if res.ok:
            self.refresh_account_snapshot()

    def _release_instance_locks(self) -> None:
        """Idempotently release OS single-instance locks owned by this window."""
        if self._wh6_terminal_lock is not None:
            try:
                self._wh6_terminal_lock.release()
            except Exception:
                pass
        if self._instance_lock is not None:
            try:
                self._instance_lock.release()
            except Exception:
                pass

    def force_close(self) -> None:
        """Force-close the workbench when background threads/COM remain blocked past shutdown timeout.

        OS single-instance locks are intentionally retained until the process actually terminates
        so a new instance cannot race against still-blocked worker/COM threads during teardown.
        """
        self._force_closing = True
        self._keep_locks_until_exit = True
        self._engine_ctrl.closing_pending = True
        self._refresh_timer.stop()
        self._clock_timer.stop()
        self._engine_ctrl.cancel_deferred_close_timers()
        stop_wd = getattr(self._bridge, "stop_watchdog", None)
        if callable(stop_wd):
            try:
                stop_wd()
            except Exception:
                pass
        if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            arm_process_exit_watchdog(0, timeout_seconds=1.5)
        self.close()

    def closeEvent(self, event) -> None:
        self._refresh_timer.stop()
        self._clock_timer.stop()
        if self._force_closing:
            super().closeEvent(event)
            app_inst = QApplication.instance()
            if app_inst is not None:
                app_inst.quit()
            return
        res = self._engine_ctrl.request_shutdown(self._bridge)
        if res.completed:
            self._closed_cleanly = True
            self._release_instance_locks()
            super().closeEvent(event)
            app_inst = QApplication.instance()
            if app_inst is not None:
                app_inst.quit()
            return
        self.setWindowTitle(f"{self._base_window_title} [正在安全退出…]")
        self.append_log(res.message)
        event.ignore()


def _acquire_workbench_locks(
    instance_lock: InstanceLock,
    wh6_terminal_lock: InstanceLock | None,
) -> None:
    try:
        instance_lock.acquire()
        if wh6_terminal_lock is not None:
            wh6_terminal_lock.acquire()
    except InstanceAlreadyRunningError:
        if wh6_terminal_lock is not None:
            wh6_terminal_lock.release()
        instance_lock.release()
        raise


def _handle_instance_lock_conflict(
    exc: InstanceAlreadyRunningError,
    instance_lock: InstanceLock,
    wh6_terminal_lock: InstanceLock | None,
) -> bool:
    """Handle single-instance lock contention. Returns True if stale zombie was cleaned and lock re-acquired."""
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        if sys.stderr is not None:
            print(f"[WH_Helper] {exc}", file=sys.stderr, flush=True)
        return False

    holder = inspect_holder_process(exc.holder_info)
    if holder.alive and holder.is_wh_helper and holder.visible_hwnd:
        activate_holder_window(holder.visible_hwnd)
        QMessageBox.information(
            None,
            "WH_Helper 已在运行",
            f"{exc}\n\n已为您切换至当前正在运行的工作台窗口。",
        )
        return False

    if holder.alive and holder.is_wh_helper and holder.visible_hwnd is None and holder.pid is not None:
        box = QMessageBox()
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("检测到上次关闭残留的后台进程")
        box.setText(
            f"{exc}\n\n"
            f"系统检测到残留的 WH_Helper 后台进程 (PID={holder.pid}) 当前无可见窗口，"
            "通常是上次关闭时后台资源阻塞未完全退出导致。\n\n"
            "是否结束该残留进程并立即重新启动工作台？"
        )
        btn_kill = box.addButton("结束残留进程并启动", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_kill)
        box.exec()
        if box.clickedButton() is btn_kill:
            terminated = terminate_stale_holder_process(
                holder.pid,
                timeout=3.0,
                holder_info=exc.holder_info,
                expected_create_time=holder.create_time,
            )
            if terminated:
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline:
                    try:
                        _acquire_workbench_locks(instance_lock, wh6_terminal_lock)
                        return True
                    except InstanceAlreadyRunningError:
                        time.sleep(0.1)
            QMessageBox.warning(
                None,
                "清理残留进程失败",
                f"未能自动结束残留进程 (PID={holder.pid}) 或释放进程锁。\n"
                "请在任务管理器中结束残留的 WH_Helper / pythonw.exe 进程后重试。",
            )
        return False

    QMessageBox.warning(
        None,
        "WH_Helper 已在运行",
        f"{exc}\n\n为防止双开争抢同一 WH6 终端或状态文件，本次启动已取消。",
    )
    return False


def launch_workbench(
    config_path: str | Path | None = None,
    *,
    symbols_path: str | Path | None = None,
    bridge_name: str | None = None,
    pid: int | None = None,
    auto_start: bool = False,
) -> int:
    if QApplication.instance() is None:
        QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication.instance() or QApplication(sys.argv)

    cfg_svc = WorkbenchConfigService(
        config_path,
        symbols_path=symbols_path,
        bridge_name=bridge_name,
    )
    active_bridge = (bridge_name or cfg_svc.active_bridge_name).strip().lower()
    target_state_file = cfg_svc.state_file_path(bridge_name=active_bridge)
    instance_lock = InstanceLock(
        target_state_file,
        app_root_dir=cfg_svc.base_dir,
    )
    wh6_terminal_lock: InstanceLock | None = (
        InstanceLock(
            target_state_file,
            identity=build_wh6_terminal_lock_identity(),
        )
        if active_bridge == "wh6"
        else None
    )
    try:
        _acquire_workbench_locks(instance_lock, wh6_terminal_lock)
    except InstanceAlreadyRunningError as exc:
        if not _handle_instance_lock_conflict(exc, instance_lock, wh6_terminal_lock):
            return 3

    try:
        win = StrategyWorkbench(
            config_path=config_path,
            symbols_path=symbols_path,
            bridge_name=bridge_name,
            pid=pid,
        )
        win._instance_lock = instance_lock
        win._wh6_terminal_lock = wh6_terminal_lock
        win.show()
        if auto_start:

            def _auto_prepare_and_start() -> None:
                report = win.check_account_connection(attempt_connect=True, blocking=True)
                if not report.account_connected and isinstance(win._bridge, LaunchableBridge):
                    win.append_log("自动启动模式：检测到未连接用户账户，正在一键启动并登录终端...")
                    win.launch_terminal(refresh=False)
                ensure_res = win._account_service.ensure_wh6_account_window_if_applicable(timeout=6.0)
                if ensure_res is not None and ensure_res.log_line:
                    win.append_log(ensure_res.log_line)
                win.start_engine(interactive=False)

            QTimer.singleShot(800, _auto_prepare_and_start)
        return app.exec()
    finally:
        win_obj = locals().get("win")
        keep_locks = bool(
            win_obj is not None
            and (
                getattr(win_obj, "_keep_locks_until_exit", False)
                or getattr(win_obj, "_force_closing", False)
                or win_obj._engine_ctrl.has_active_threads()
            )
        )
        if not keep_locks:
            if win_term_lock := getattr(win_obj, "_wh6_terminal_lock", None):
                win_term_lock.release()
            if wh6_terminal_lock is not None:
                wh6_terminal_lock.release()
            if win_state_lock := getattr(win_obj, "_instance_lock", None):
                win_state_lock.release()
            instance_lock.release()
