"""PySide6 desktop trading workbench for WH_Helper (modeled after OnlineTrader)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from typing import Any

from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QGroupBox,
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

from wh6_bridge.executor import OrderIntent, WH6Executor
from wh6_bridge.guard import WH6SafetyError
from wh6_bridge.reader import AccountSnapshot, read_account_snapshot
from wh6_bridge.runner import MultiSymbolRunner

_BEIJING = timezone(timedelta(hours=8))


class _EngineWorker(QThread):
    tick_events = Signal(list)
    ctp_status = Signal(dict)
    log_line = Signal(str)
    stopped_cleanly = Signal()

    def __init__(self, config: dict[str, Any], *, pid: int | None, dry_run: bool) -> None:
        super().__init__()
        self.config = config
        self.pid = pid
        self.dry_run = dry_run
        self._stop_flag = False

    def request_stop(self) -> None:
        self._stop_flag = True

    def run(self) -> None:
        runner = MultiSymbolRunner(
            ctp_front=self.config.get('ctp_front', 'tcp://182.254.243.31:30011'),
            symbols=self.config['symbols'],
            settings=self.config['trade'],
            state_path=self.config.get('state_file', '.local/wh6-bridge/state.json'),
            broker_id=self.config.get('broker_id', '9999'),
            pid=self.pid,
            dry_run=self.dry_run,
        )
        self.log_line.emit(f"启动 CTP 行情订阅: {runner.ctp_front} | 模式={'DRY_RUN' if self.dry_run else 'LIVE_SIM'}")
        runner.start()
        today = datetime.now(_BEIJING).strftime('%Y-%m-%d')
        last_status = 0.0
        try:
            while not self._stop_flag:
                events = runner.step(
                    session_open=f'{today}T09:00:00+08:00',
                    session_close=f'{today}T15:00:00+08:00',
                )
                if events:
                    self.tick_events.emit(events)
                now = datetime.now().timestamp()
                if now - last_status >= 1.0:
                    last_status = now
                    self.ctp_status.emit(runner.client.status())
                self.msleep(100)
        except Exception as exc:
            self.log_line.emit(f'[ERROR] 引擎异常退出: {exc}')
        finally:
            runner.stop()
            self.ctp_status.emit({'state': 'STOPPED'})
            self.log_line.emit('CTP 行情与策略引擎已停止')
            self.stopped_cleanly.emit()


class WH6Workbench(QMainWindow):
    """OnlineTrader-style PySide6 trading workbench for WH6 simulation & CTP feed."""

    def __init__(self, config_path: str | Path = 'config/symbols_sim.json', *, pid: int | None = None) -> None:
        super().__init__()
        self.config_path = Path(config_path)
        self.config = json.loads(self.config_path.read_text(encoding='utf-8'))
        self.pid = pid
        self._worker: _EngineWorker | None = None
        self._latest_snapshot: AccountSnapshot | None = None

        self.setWindowTitle('WH_Helper 交易工作台 (WH6 模拟桥接 + CTP 直连)')
        self.resize(1280, 820)
        self._build_ui()
        self._populate_symbols_table()
        self.refresh_wh6_snapshot()

        self._wh6_timer = QTimer(self)
        self._wh6_timer.timeout.connect(self.refresh_wh6_snapshot)
        self._wh6_timer.start(3000)

    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        main_layout = QVBoxLayout(root)

        # Top Status & Controls Bar
        top_box = QGroupBox('运行状态与控制')
        top_layout = QHBoxLayout(top_box)

        self.wh6_label = QLabel('WH6: 检测中...')
        self.funds_label = QLabel('权益: -- | 可用: -- | 使用率: --')
        self.ctp_label = QLabel('CTP: STOPPED')
        self.mode_combo = QComboBox()
        self.mode_combo.addItem('仅演练 (DRY_RUN)', True)
        self.mode_combo.addItem('模拟实单 (LIVE_SIM)', False)

        self.start_btn = QPushButton('启动策略')
        self.stop_btn = QPushButton('停止策略')
        self.stop_btn.setEnabled(False)
        self.refresh_btn = QPushButton('刷新 WH6')

        self.start_btn.clicked.connect(self.start_engine)
        self.stop_btn.clicked.connect(self.stop_engine)
        self.refresh_btn.clicked.connect(self.refresh_wh6_snapshot)

        for w in (self.wh6_label, self.funds_label, self.ctp_label):
            w.setStyleSheet('padding: 4px 8px; background: #f3f4f6; border-radius: 4px;')
            top_layout.addWidget(w)
        top_layout.addStretch(1)
        top_layout.addWidget(QLabel('执行模式:'))
        top_layout.addWidget(self.mode_combo)
        top_layout.addWidget(self.start_btn)
        top_layout.addWidget(self.stop_btn)
        top_layout.addWidget(self.refresh_btn)
        main_layout.addWidget(top_box)

        # Main Splitter: Top (Symbols + Tabs) / Bottom (Logs)
        splitter = QSplitter(Qt.Orientation.Vertical)

        # Strategy Symbols Table
        sym_box = QGroupBox('策略监控品种 (CTP 行情 + DSV 决策)')
        sym_layout = QVBoxLayout(sym_box)
        self.sym_table = QTableWidget(0, 9)
        self.sym_table.setHorizontalHeaderLabels([
            '品种', 'CTP 合约', 'WH6 合约', '最新价', '买一 / 卖一', '手数', '开/止/盈偏移', '策略状态', '最近执行',
        ])
        self.sym_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.sym_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        sym_layout.addWidget(self.sym_table)
        splitter.addWidget(sym_box)

        # WH6 Account Tables (Positions & Orders)
        tabs = QTabWidget()

        pos_tab = QWidget()
        pos_layout = QVBoxLayout(pos_tab)
        self.pos_table = QTableWidget(0, 8)
        self.pos_table.setHorizontalHeaderLabels(['品种', '合约', '方向', '总仓', '可用', '今仓', '开仓均价', '逐笔浮盈'])
        self.pos_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.pos_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        pos_btn_row = QHBoxLayout()
        self.close_selected_btn = QPushButton('平选中持仓 (1手)')
        self.close_selected_btn.clicked.connect(self._close_selected_position)
        pos_btn_row.addStretch(1)
        pos_btn_row.addWidget(self.close_selected_btn)
        pos_layout.addWidget(self.pos_table)
        pos_layout.addLayout(pos_btn_row)
        tabs.addTab(pos_tab, 'WH6 持仓 (2410)')

        ord_tab = QWidget()
        ord_layout = QVBoxLayout(ord_tab)
        self.ord_table = QTableWidget(0, 8)
        self.ord_table.setHorizontalHeaderLabels(['时间', '合约', '状态', '买卖', '开平', '委托价', '委托量', '合同号'])
        self.ord_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.ord_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        ord_btn_row = QHBoxLayout()
        self.cancel_selected_btn = QPushButton('撤选中委托')
        self.cancel_selected_btn.clicked.connect(self._cancel_selected_order)
        ord_btn_row.addStretch(1)
        ord_btn_row.addWidget(self.cancel_selected_btn)
        ord_layout.addWidget(self.ord_table)
        ord_layout.addLayout(ord_btn_row)
        tabs.addTab(ord_tab, 'WH6 委托 (2411)')

        splitter.addWidget(tabs)

        # Log Console
        log_box = QGroupBox('运行日志')
        log_layout = QVBoxLayout(log_box)
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setFont(QFont('Consolas', 9))
        log_layout.addWidget(self.log_view)
        splitter.addWidget(log_box)

        splitter.setSizes([240, 260, 200])
        main_layout.addWidget(splitter)

    def append_log(self, msg: str) -> None:
        ts = datetime.now(_BEIJING).strftime('%H:%M:%S')
        self.log_view.append(f'[{ts}] {msg}')

    def _populate_symbols_table(self) -> None:
        symbols = self.config.get('symbols', [])
        self.sym_table.setRowCount(len(symbols))
        self._row_by_ctp: dict[str, int] = {}
        for row, s in enumerate(symbols):
            self._row_by_ctp[s['ctp_code']] = row
            offsets = f"{s['open_offset']} / {s['stop_offset']} / {s['profit_offset']}"
            vals = [
                s.get('name', ''),
                s['ctp_code'],
                s['wh6_code'],
                '--',
                '-- / --',
                str(s.get('order_volume', 1)),
                offsets,
                'WAITING',
                '--',
            ]
            for col, text in enumerate(vals):
                self.sym_table.setItem(row, col, QTableWidgetItem(text))

    def refresh_wh6_snapshot(self) -> None:
        try:
            snap = read_account_snapshot(self.pid)
        except WH6SafetyError as exc:
            self.wh6_label.setText(f'WH6: 未连接 ({exc})')
            return
        self._latest_snapshot = snap
        self.wh6_label.setText(
            f'WH6 模拟: PID={snap.process.pid} | {snap.process.masked_account} | 合约={snap.current_contract or "--"}'
        )
        eq = snap.funds.get('equity')
        av = snap.funds.get('available')
        rk = snap.funds.get('risk_ratio_pct')
        self.funds_label.setText(f'权益: {eq} | 可用: {av} | 使用率: {rk}%')

        if snap.positions is not None:
            self.pos_table.setRowCount(len(snap.positions))
            keys = ['品种', '合约', '方向', '总仓', '可用', '今仓', '开仓均价', '逐笔浮盈']
            for r, row_data in enumerate(snap.positions):
                for c, k in enumerate(keys):
                    self.pos_table.setItem(r, c, QTableWidgetItem(row_data.get(k, '')))

        if snap.orders is not None:
            self.ord_table.setRowCount(len(snap.orders))
            keys = ['时间', '合约', '状态', '买卖', '开平', '委托价', '委托量', '合同号']
            for r, row_data in enumerate(snap.orders):
                for c, k in enumerate(keys):
                    self.ord_table.setItem(r, c, QTableWidgetItem(row_data.get(k, '')))

    def start_engine(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        dry_run = bool(self.mode_combo.currentData())
        if not dry_run:
            reply = QMessageBox.question(
                self,
                '确认开启模拟实单',
                '当前选择【模拟实单 (LIVE_SIM)】，策略触发信号时将自动操作 WH6 模拟盘点击确认。\n确定启动吗？',
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        self.mode_combo.setEnabled(False)
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)

        self._worker = _EngineWorker(self.config, pid=self.pid, dry_run=dry_run)
        self._worker.tick_events.connect(self._on_tick_events)
        self._worker.ctp_status.connect(self._on_ctp_status)
        self._worker.log_line.connect(self.append_log)
        self._worker.stopped_cleanly.connect(self._on_worker_stopped)
        self._worker.start()

    def stop_engine(self) -> None:
        if self._worker is not None:
            self._worker.request_stop()
            self.stop_btn.setEnabled(False)

    def _on_worker_stopped(self) -> None:
        self.mode_combo.setEnabled(True)
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)

    def _on_ctp_status(self, status: dict[str, Any]) -> None:
        state = status.get('state', 'UNKNOWN')
        recv = (status.get('mailbox') or {}).get('received_count', 0)
        self.ctp_label.setText(f'CTP: {state} (ticks={recv})')

    def _on_tick_events(self, events: list[dict[str, Any]]) -> None:
        for ev in events:
            row = self._row_by_ctp.get(ev['ctp_code'])
            if row is None:
                continue
            reason = ev['outcome']['decision'].get('reason', '')
            self.sym_table.item(row, 3).setText(str(ev.get('last') or '--'))
            self.sym_table.item(row, 7).setText(reason)
            exec_res = ev.get('exec_result')
            if exec_res is not None:
                self.sym_table.item(row, 8).setText(f'{exec_res.reason} ({exec_res.reconciled_status or ""})')
                self.append_log(f"[{ev['wh6_code']}] 触发执行: {exec_res}")

    def _close_selected_position(self) -> None:
        row = self.pos_table.currentRow()
        if row < 0:
            QMessageBox.information(self, '提示', '请先在持仓表中选中一行')
            return
        contract = self.pos_table.item(row, 1).text()
        direction = self.pos_table.item(row, 2).text()
        action = 'SELL_CLOSE' if direction == '多' else 'BUY_CLOSE'
        dry_run = bool(self.mode_combo.currentData())
        try:
            res = WH6Executor(self.pid).submit_order(
                OrderIntent(contract=contract, action=action, lots=1, price_mode='OPPONENT', dry_run=dry_run)
            )
            self.append_log(f'手动平仓 [{contract} {direction}]: {res}')
            self.refresh_wh6_snapshot()
        except WH6SafetyError as exc:
            QMessageBox.warning(self, '安全拦截', str(exc))

    def _cancel_selected_order(self) -> None:
        row = self.ord_table.currentRow()
        if row < 0:
            QMessageBox.information(self, '提示', '请先在委托表中选中一行')
            return
        contract_no = self.ord_table.item(row, 7).text()
        dry_run = bool(self.mode_combo.currentData())
        try:
            res = WH6Executor(self.pid).cancel_order(contract_no, dry_run=dry_run)
            self.append_log(f'手动撤单 [{contract_no}]: {res}')
            self.refresh_wh6_snapshot()
        except WH6SafetyError as exc:
            QMessageBox.warning(self, '安全拦截', str(exc))

    def closeEvent(self, event) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.request_stop()
            self._worker.wait(3000)
        super().closeEvent(event)


def launch_workbench(config_path: str | Path = 'config/symbols_sim.json', *, pid: int | None = None) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    win = WH6Workbench(config_path=config_path, pid=pid)
    win.show()
    return app.exec()
