"""Section 3 View: Symbols Configuration, DSV Strategy Parameters, and Trading Sessions (pure View)."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QTableWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from workbench.strategy_params_panel import StrategyParametersPanel
from workbench.view_state import ConfigSymbolRowView
from workbench.views.common import configure_table, fill_table_rows, selected_table_contract_id
from workbench.widgets import make_card


class StrategySectionView(QTabWidget):
    """Pure-rendering Section 3 (策略参数)."""

    add_symbol_requested = Signal()
    edit_symbol_requested = Signal()
    toggle_symbol_requested = Signal(str)
    remove_symbol_requested = Signal()
    import_symbols_requested = Signal(str)  # "replace" | "merge"
    export_symbols_requested = Signal(str)  # "xlsx" | "csv"
    clear_symbols_requested = Signal()
    rollover_symbol_requested = Signal()
    cfg_symbol_selected = Signal(int)
    trade_params_saved = Signal(dict)
    refresh_sessions_requested = Signal()

    def __init__(self, initial_trade_settings: Mapping[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("workspaceSection")

        # Sub-tab 1: 监控合约与偏移
        sym_page = QWidget()
        sym_layout = QVBoxLayout(sym_page)
        sym_layout.setContentsMargins(0, 8, 0, 0)

        cfg_card = make_card("监控合约与偏移参数（双击行可直接编辑）", sym_layout, stretch=1)
        self.cfg_sym_table = QTableWidget(0, 11)
        self.cfg_sym_table.setHorizontalHeaderLabels(
            [
                "品种",
                "标准合约",
                "WH6代码",
                "候选换月",
                "开关",
                "手数",
                "开仓偏移",
                "止损偏移",
                "止盈偏移",
                "几何上限",
                "半仓比例",
            ]
        )
        configure_table(self.cfg_sym_table)
        self.cfg_sym_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.cfg_sym_table.currentCellChanged.connect(lambda row, *_a: self.cfg_symbol_selected.emit(row))
        self.cfg_sym_table.itemDoubleClicked.connect(lambda _item: self.edit_symbol_requested.emit())
        cfg_card.addWidget(self.cfg_sym_table, 1)

        self.symbol_preview_label = QLabel("选中合约后显示几何过滤上限与单手止损/止盈风险估算；双击任意行可直接编辑。")
        self.symbol_preview_label.setObjectName("workspaceNote")
        cfg_card.addWidget(self.symbol_preview_label)

        sym_btn_row = QHBoxLayout()
        sym_btn_row.setSpacing(6)
        self.add_symbol_btn = QPushButton("添加合约")
        self.edit_symbol_btn = QPushButton("编辑合约参数")
        self.toggle_symbol_btn = QPushButton("启用/停用")
        self.remove_symbol_btn = QPushButton("删除选中")

        self.import_symbols_btn = QPushButton("导入合约清单")
        import_menu = QMenu(self.import_symbols_btn)
        import_menu.addAction("替换清单 (CSV/Excel)…", lambda: self.import_symbols_requested.emit("replace"))
        import_menu.addAction("合并到清单 (CSV/Excel)…", lambda: self.import_symbols_requested.emit("merge"))
        self.import_symbols_btn.setMenu(import_menu)

        self.export_symbols_btn = QPushButton("导出清单")
        export_menu = QMenu(self.export_symbols_btn)
        export_menu.addAction("导出为 Excel (.xlsx)…", lambda: self.export_symbols_requested.emit("xlsx"))
        export_menu.addAction("导出为 CSV (.csv)…", lambda: self.export_symbols_requested.emit("csv"))
        self.export_symbols_btn.setMenu(export_menu)

        self.clear_symbols_btn = QPushButton("清空列表")
        self.rollover_symbol_btn = QPushButton("换月预览")

        self.add_symbol_btn.clicked.connect(lambda _c=False: self.add_symbol_requested.emit())
        self.edit_symbol_btn.clicked.connect(lambda _c=False: self.edit_symbol_requested.emit())
        self.toggle_symbol_btn.clicked.connect(
            lambda _c=False: self.toggle_symbol_requested.emit(self.selected_contract_id() or "")
        )
        self.remove_symbol_btn.clicked.connect(lambda _c=False: self.remove_symbol_requested.emit())
        self.clear_symbols_btn.clicked.connect(lambda _c=False: self.clear_symbols_requested.emit())
        self.rollover_symbol_btn.clicked.connect(lambda _c=False: self.rollover_symbol_requested.emit())

        sym_btn_row.addWidget(self.add_symbol_btn)
        sym_btn_row.addWidget(self.edit_symbol_btn)
        sym_btn_row.addWidget(self.toggle_symbol_btn)
        sym_btn_row.addWidget(self.remove_symbol_btn)
        sym_btn_row.addStretch(1)
        sym_btn_row.addWidget(self.import_symbols_btn)
        sym_btn_row.addWidget(self.export_symbols_btn)
        sym_btn_row.addWidget(self.clear_symbols_btn)
        sym_btn_row.addWidget(self.rollover_symbol_btn)
        cfg_card.addLayout(sym_btn_row)
        self.addTab(sym_page, "监控合约")

        # Sub-tab 2: 交易策略参数
        params_page = QWidget()
        params_layout = QVBoxLayout(params_page)
        params_layout.setContentsMargins(0, 8, 0, 0)
        self.strategy_params_panel = StrategyParametersPanel()
        self.strategy_params_panel.load_settings(dict(initial_trade_settings))
        self.strategy_params_panel.save_requested.connect(self.trade_params_saved)
        params_layout.addWidget(self.strategy_params_panel, 1)
        self.addTab(params_page, "交易策略参数")

        # Sub-tab 3: 交易时段
        sess_page = QWidget()
        sess_layout = QVBoxLayout(sess_page)
        sess_layout.setContentsMargins(0, 8, 0, 0)
        sess_card = make_card("合约交易时段解析 (Scheduling)", sess_layout, stretch=1)
        self.session_table = QTableWidget(0, 6)
        self.session_table.setHorizontalHeaderLabels(
            ["品种", "标准合约", "当前交易日", "开盘时间", "收盘时间", "收盘自动强平"]
        )
        configure_table(self.session_table)
        self.session_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        sess_card.addWidget(self.session_table, 1)
        sess_btn_row = QHBoxLayout()
        refresh_sess_btn = QPushButton("刷新时段解析")
        refresh_sess_btn.clicked.connect(lambda _c=False: self.refresh_sessions_requested.emit())
        sess_btn_row.addStretch(1)
        sess_btn_row.addWidget(refresh_sess_btn)
        sess_card.addLayout(sess_btn_row)
        self.addTab(sess_page, "交易时段")

    def selected_contract_id(self) -> str | None:
        return selected_table_contract_id(self.cfg_sym_table)

    def set_editing_locked(self, locked: bool) -> None:
        enabled = not locked
        self.add_symbol_btn.setEnabled(enabled)
        self.edit_symbol_btn.setEnabled(enabled)
        self.toggle_symbol_btn.setEnabled(enabled)
        self.remove_symbol_btn.setEnabled(enabled)
        self.import_symbols_btn.setEnabled(enabled)
        self.clear_symbols_btn.setEnabled(enabled)
        self.rollover_symbol_btn.setEnabled(enabled)

    def render_config_symbols(self, rows: Sequence[ConfigSymbolRowView]) -> None:
        fill_table_rows(
            self.cfg_sym_table,
            [r.cells for r in rows],
            user_roles=[r.contract_id for r in rows],
        )

    def render_symbol_preview(self, text: str) -> None:
        self.symbol_preview_label.setText(text)

    def render_sessions(self, rows: Sequence[Sequence[str]]) -> None:
        fill_table_rows(self.session_table, rows)
