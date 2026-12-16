"""Lightweight PySide6 trading workbench assembling Strategy Core and a TradingBridge."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from typing import Any

from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from contracts import (
    AccountSnapshot,
    BridgeError,
    BridgeStatus,
    LaunchableBridge,
    MarketFeed,
    OrderIntent,
    TradingBridge,
    WatchlistBridge,
    WatchlistSyncResult,
)
from strategy_core.runtime import MultiSymbolRunner, resolve_contract_id
from workbench.factory import create_bridge

_BEIJING = timezone(timedelta(hours=8))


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
    ) -> None:
        super().__init__()
        self.config = config
        self.bridge = bridge
        self.market_feed = market_feed
        self._stop_flag = False

    def request_stop(self) -> None:
        self._stop_flag = True

    def run(self) -> None:
        runner = MultiSymbolRunner(
            ctp_front=self.config.get("ctp_front", "tcp://182.254.243.31:30011"),
            symbols=self.config["symbols"],
            settings=self.config["trade"],
            bridge=self.bridge,
            market_feed=self.market_feed,
            state_path=self.config.get("state_file", ".local/wh6-bridge/state.json"),
            broker_id=self.config.get("broker_id", "9999"),
        )
        status = self.bridge.get_status()
        self.log_line.emit(
            f"启动策略引擎: bridge={status.bridge_name} | dry_run={status.dry_run} | feed={runner.ctp_front}"
        )
        runner.start()
        last_status = 0.0
        try:
            while not self._stop_flag:
                events = runner.step()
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
            runner.stop()
            self.feed_status.emit({"state": "STOPPED"})
            self.log_line.emit("行情与策略引擎已停止")
            self.stopped_cleanly.emit()


class StrategyWorkbench(QMainWindow):
    """Bridge-agnostic PySide6 trading workbench for WH_Helper."""

    def __init__(
        self,
        config_path: str | Path = "config/symbols_sim.json",
        *,
        bridge_name: str | None = None,
        pid: int | None = None,
        bridge: TradingBridge | None = None,
        market_feed: MarketFeed | None = None,
        auto_refresh_ms: int = 3000,
    ) -> None:
        super().__init__()
        self.config_path = Path(config_path)
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.pid = pid
        self._market_feed = market_feed
        self._worker: _EngineWorker | None = None
        self._latest_snapshot: AccountSnapshot | None = None
        self._custom_bridge = bridge is not None
        self._bridge: TradingBridge = bridge or create_bridge(
            bridge_name or self.config.get("bridge", "wh6"),
            self.config,
            pid=pid,
            dry_run=True,
        )

        self.setWindowTitle("WH_Helper 通用策略工作台")
        self.resize(1280, 820)
        self._build_ui(default_bridge=(bridge_name or self.config.get("bridge", "wh6")))
        self._populate_symbols_table()
        self.refresh_account_snapshot()

        self._refresh_timer = QTimer(self)
        self._refresh_timer.timeout.connect(self.refresh_account_snapshot)
        if auto_refresh_ms > 0:
            self._refresh_timer.start(auto_refresh_ms)

    def _build_ui(self, *, default_bridge: str) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        main_layout = QVBoxLayout(root)

        top_box = QGroupBox("运行状态与控制")
        top_layout = QHBoxLayout(top_box)

        self.bridge_label = QLabel("Bridge: 检测中...")
        self.funds_label = QLabel("权益: -- | 可用: -- | 风险度: --")
        self.feed_label = QLabel("行情: STOPPED")

        self.bridge_combo = QComboBox()
        self.bridge_combo.addItem("文华6 (wh6)", "wh6")
        self.bridge_combo.addItem("离线模拟 (mock)", "mock")
        idx = self.bridge_combo.findData(default_bridge.lower())
        if idx >= 0:
            self.bridge_combo.setCurrentIndex(idx)
        if self._custom_bridge:
            self.bridge_combo.setEnabled(False)
        else:
            self.bridge_combo.currentIndexChanged.connect(self._on_bridge_or_mode_changed)

        self.mode_combo = QComboBox()
        self.mode_combo.addItem("仅演练 (DRY_RUN)", True)
        self.mode_combo.addItem("实单执行 (LIVE)", False)
        self.mode_combo.currentIndexChanged.connect(self._on_bridge_or_mode_changed)

        self.launch_btn = QPushButton("一键启动终端")
        self.start_btn = QPushButton("启动策略")
        self.stop_btn = QPushButton("停止策略")
        self.stop_btn.setEnabled(False)
        self.refresh_btn = QPushButton("刷新账户")

        self.launch_btn.clicked.connect(self.launch_terminal)
        self.start_btn.clicked.connect(self.start_engine)
        self.stop_btn.clicked.connect(self.stop_engine)
        self.refresh_btn.clicked.connect(self.refresh_account_snapshot)

        for w in (self.bridge_label, self.funds_label, self.feed_label):
            w.setStyleSheet("padding: 4px 8px; background: #f3f4f6; border-radius: 4px;")
            top_layout.addWidget(w)
        top_layout.addStretch(1)
        top_layout.addWidget(QLabel("Bridge:"))
        top_layout.addWidget(self.bridge_combo)
        top_layout.addWidget(QLabel("模式:"))
        top_layout.addWidget(self.mode_combo)
        top_layout.addWidget(self.launch_btn)
        top_layout.addWidget(self.start_btn)
        top_layout.addWidget(self.stop_btn)
        top_layout.addWidget(self.refresh_btn)
        main_layout.addWidget(top_box)

        splitter = QSplitter(Qt.Orientation.Vertical)

        sym_box = QGroupBox("策略监控品种 (Strategy Core)")
        sym_layout = QVBoxLayout(sym_box)
        self.sym_table = QTableWidget(0, 8)
        self.sym_table.setHorizontalHeaderLabels(
            ["品种", "标准合约", "最新价", "买一 / 卖一", "手数", "开/止/盈偏移", "策略状态", "最近执行"]
        )
        self.sym_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.sym_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        sym_btn_row = QHBoxLayout()
        self.add_symbol_btn = QPushButton("添加合约")
        self.sync_watchlist_btn = QPushButton("同步自选到终端")
        self.add_symbol_btn.clicked.connect(self._prompt_add_symbol)
        self.sync_watchlist_btn.clicked.connect(self.sync_watchlist_to_bridge)
        sym_btn_row.addStretch(1)
        sym_btn_row.addWidget(self.add_symbol_btn)
        sym_btn_row.addWidget(self.sync_watchlist_btn)
        sym_layout.addWidget(self.sym_table)
        sym_layout.addLayout(sym_btn_row)
        splitter.addWidget(sym_box)

        tabs = QTabWidget()

        pos_tab = QWidget()
        pos_layout = QVBoxLayout(pos_tab)
        self.pos_table = QTableWidget(0, 6)
        self.pos_table.setHorizontalHeaderLabels(["合约", "方向", "总仓", "今仓", "昨仓", "均价"])
        self.pos_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.pos_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        pos_btn_row = QHBoxLayout()
        self.close_selected_btn = QPushButton("平选中持仓 (1手)")
        self.close_selected_btn.clicked.connect(self._close_selected_position)
        pos_btn_row.addStretch(1)
        pos_btn_row.addWidget(self.close_selected_btn)
        pos_layout.addWidget(self.pos_table)
        pos_layout.addLayout(pos_btn_row)
        tabs.addTab(pos_tab, "实际持仓")

        ord_tab = QWidget()
        ord_layout = QVBoxLayout(ord_tab)
        self.ord_table = QTableWidget(0, 8)
        self.ord_table.setHorizontalHeaderLabels(
            ["时间", "合约", "状态", "买卖", "开平", "委托价", "数量/已成", "委托号"]
        )
        self.ord_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.ord_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        ord_btn_row = QHBoxLayout()
        self.cancel_selected_btn = QPushButton("撤选中委托")
        self.cancel_selected_btn.clicked.connect(self._cancel_selected_order)
        ord_btn_row.addStretch(1)
        ord_btn_row.addWidget(self.cancel_selected_btn)
        ord_layout.addWidget(self.ord_table)
        ord_layout.addLayout(ord_btn_row)
        tabs.addTab(ord_tab, "实际委托")

        splitter.addWidget(tabs)

        log_box = QGroupBox("运行日志")
        log_layout = QVBoxLayout(log_box)
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setFont(QFont("Consolas", 9))
        log_layout.addWidget(self.log_view)
        splitter.addWidget(log_box)

        splitter.setSizes([240, 260, 200])
        main_layout.addWidget(splitter)

    def _on_bridge_or_mode_changed(self) -> None:
        if self._custom_bridge:
            return
        bridge_name = str(self.bridge_combo.currentData())
        dry_run = bool(self.mode_combo.currentData())
        self._bridge.disconnect()
        self._bridge = create_bridge(bridge_name, self.config, pid=self.pid, dry_run=dry_run)
        self.append_log(f"切换 Bridge -> {bridge_name} (dry_run={dry_run})")
        self.refresh_account_snapshot()

    def append_log(self, msg: str) -> None:
        ts = datetime.now(_BEIJING).strftime("%H:%M:%S")
        self.log_view.append(f"[{ts}] {msg}")

    def _populate_symbols_table(self) -> None:
        symbols = self.config.get("symbols", [])
        self.sym_table.setRowCount(len(symbols))
        self._row_by_contract: dict[str, int] = {}
        for row, s in enumerate(symbols):
            cid = resolve_contract_id(s)
            self._row_by_contract[cid] = row
            offsets = f"{s['open_offset']} / {s['stop_offset']} / {s['profit_offset']}"
            vals = [
                s.get("name", ""),
                cid,
                "--",
                "-- / --",
                str(s.get("order_volume", 1)),
                offsets,
                "WAITING",
                "--",
            ]
            for col, text in enumerate(vals):
                self.sym_table.setItem(row, col, QTableWidgetItem(text))

    def add_symbol(self, spec: dict[str, Any]) -> bool:
        """Add a contract spec to the workbench symbol list if not already present."""
        cid = resolve_contract_id(spec)
        if cid in self._row_by_contract:
            return False
        self.config.setdefault("symbols", []).append(spec)
        self._populate_symbols_table()
        self.append_log(f"已添加策略合约: {spec.get('name', '')} ({cid})")
        return True

    def _prompt_add_symbol(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("添加策略监控合约")
        form = QFormLayout(dlg)
        name_edit = QLineEdit()
        contract_edit = QLineEdit()
        contract_edit.setPlaceholderText("例如 SHFE.au2702 / DCE.p2701")
        tick_edit = QLineEdit("1")
        mult_edit = QLineEdit("10")
        vol_spin = QSpinBox()
        vol_spin.setRange(1, 100)
        vol_spin.setValue(1)
        open_edit = QLineEdit("20")
        stop_edit = QLineEdit("10")
        profit_edit = QLineEdit("30")

        form.addRow("品种名称:", name_edit)
        form.addRow("标准合约 (contract_id):", contract_edit)
        form.addRow("最小变动价位:", tick_edit)
        form.addRow("合约乘数:", mult_edit)
        form.addRow("手数:", vol_spin)
        form.addRow("开仓偏移:", open_edit)
        form.addRow("止损偏移:", stop_edit)
        form.addRow("止盈偏移:", profit_edit)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        cid = contract_edit.text().strip()
        if not cid:
            QMessageBox.warning(self, "参数无效", "标准合约不能为空")
            return
        spec = {
            "name": name_edit.text().strip() or cid,
            "contract_id": cid,
            "tick_size": tick_edit.text().strip() or "1",
            "multiplier": mult_edit.text().strip() or "10",
            "open_offset": open_edit.text().strip() or "20",
            "stop_offset": stop_edit.text().strip() or "10",
            "profit_offset": profit_edit.text().strip() or "30",
            "half_close_ratio": "0.4",
            "order_volume": vol_spin.value(),
        }
        if not self.add_symbol(spec):
            QMessageBox.information(self, "提示", f"合约 {cid} 已在监控列表中")

    def sync_watchlist_to_bridge(self) -> WatchlistSyncResult | None:
        """Sync all configured workbench contracts to the active bridge's watchlist."""
        if not isinstance(self._bridge, WatchlistBridge):
            QMessageBox.information(self, "不支持", "当前 Bridge 未实现自选同步接口")
            return None
        contracts = [resolve_contract_id(s) for s in self.config.get("symbols", [])]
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

    def refresh_account_snapshot(self) -> None:
        try:
            if not self._bridge.get_status().connected:
                self._bridge.connect()
            snap = self._bridge.get_account()
        except BridgeError as exc:
            self.bridge_label.setText(f"Bridge: 未连接 ({exc})")
            return

        status = self._bridge.get_status()
        self._latest_snapshot = snap
        self.bridge_label.setText(
            f"{status.bridge_name.upper()}: {status.account_id or '--'} | 合约={snap.current_contract or '--'}"
        )
        self.funds_label.setText(
            f"权益: {snap.equity} | 可用: {snap.available} | 风险度: {snap.risk_ratio}"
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

    def start_engine(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        dry_run = bool(self.mode_combo.currentData())
        if not dry_run:
            reply = QMessageBox.question(
                self,
                "确认开启实单执行",
                "当前选择【实单执行 (LIVE)】，策略触发信号时将通过 Bridge 实际提交委托。\n确定启动吗？",
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        self.bridge_combo.setEnabled(False)
        self.mode_combo.setEnabled(False)
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)

        self._worker = _EngineWorker(
            self.config,
            bridge=self._bridge,
            market_feed=self._market_feed,
        )
        self._worker.tick_events.connect(self._on_tick_events)
        self._worker.feed_status.connect(self._on_feed_status)
        self._worker.log_line.connect(self.append_log)
        self._worker.stopped_cleanly.connect(self._on_worker_stopped)
        self._worker.start()

    def stop_engine(self) -> None:
        if self._worker is not None:
            self._worker.request_stop()
            self.stop_btn.setEnabled(False)

    def _on_worker_stopped(self) -> None:
        if not self._custom_bridge:
            self.bridge_combo.setEnabled(True)
        self.mode_combo.setEnabled(True)
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)

    def _on_feed_status(self, status: dict[str, Any]) -> None:
        state = status.get("state", "UNKNOWN")
        recv = (status.get("mailbox") or {}).get("received_count", 0)
        self.feed_label.setText(f"行情: {state} (ticks={recv})")

    def _on_tick_events(self, events: list[dict[str, Any]]) -> None:
        for ev in events:
            row = self._row_by_contract.get(ev["contract_id"])
            if row is None:
                continue
            reason = ev["outcome"]["decision"].get("reason", "")
            self.sym_table.item(row, 2).setText(str(ev.get("last") or "--"))
            self.sym_table.item(row, 6).setText(reason)
            exec_res = ev.get("exec_result")
            if exec_res is not None:
                self.sym_table.item(row, 7).setText(f"{exec_res.reason} ({exec_res.status.value})")
                self.append_log(f"[{ev['contract_id']}] 触发执行: {exec_res}")

    def _close_selected_position(self) -> None:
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
            self.refresh_account_snapshot()
        except BridgeError as exc:
            QMessageBox.warning(self, "Bridge 拦截", str(exc))

    def _cancel_selected_order(self) -> None:
        row = self.ord_table.currentRow()
        if row < 0:
            QMessageBox.information(self, "提示", "请先在委托表中选中一行")
            return
        order_id = self.ord_table.item(row, 7).text()
        try:
            res = self._bridge.cancel_order(order_id)
            self.append_log(f"手动撤单 [{order_id}]: {res}")
            self.refresh_account_snapshot()
        except BridgeError as exc:
            QMessageBox.warning(self, "Bridge 拦截", str(exc))

    def closeEvent(self, event) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.request_stop()
            self._worker.wait(3000)
        self._bridge.disconnect()
        super().closeEvent(event)


def launch_workbench(
    config_path: str | Path = "config/symbols_sim.json",
    *,
    bridge_name: str | None = None,
    pid: int | None = None,
) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    win = StrategyWorkbench(config_path=config_path, bridge_name=bridge_name, pid=pid)
    win.show()
    return app.exec()
