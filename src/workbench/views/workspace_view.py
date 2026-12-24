"""Section 1 View: Market/Strategy Monitoring & Strategy/Real Positions (pure View)."""

from __future__ import annotations

from typing import Any, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from workbench.view_state import SelectedExplanationView, SymbolRowView
from workbench.views.common import (
    configure_table,
    fill_table_rows,
    repolish,
    selected_table_contract_id,
)
from workbench.widgets import ElidedLabel, MinuteCandles, StatusBadge, make_card


class WorkspaceSectionView(QTabWidget):
    """Pure-rendering Section 1 (交易工作台) with market monitoring and positions sub-tabs."""

    symbol_selection_changed = Signal()
    toggle_symbol_requested = Signal(str)
    open_params_requested = Signal()
    sync_watchlist_requested = Signal()
    refresh_states_requested = Signal()
    close_position_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("workspaceSection")
        self._build_home_tab()
        self._build_positions_tab()

    def _build_home_tab(self) -> None:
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
        configure_table(self.sym_table)
        header = self.sym_table.horizontalHeader()
        header.setMinimumSectionSize(58)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.sym_table.setItemDelegateForColumn(4, StatusBadge(self.sym_table))
        self.sym_table.currentCellChanged.connect(lambda *_a: self.symbol_selection_changed.emit())
        market_card.addWidget(self.sym_table, 1)

        quick_row = QHBoxLayout()
        self.quick_toggle_btn = QPushButton("启用/停用选中合约")
        self.quick_toggle_btn.clicked.connect(
            lambda _c=False: self.toggle_symbol_requested.emit(self.selected_contract_id() or "")
        )
        self.quick_params_btn = QPushButton("调整策略参数 →")
        self.quick_params_btn.clicked.connect(lambda _c=False: self.open_params_requested.emit())
        self.sync_watchlist_btn = QPushButton("同步自选到终端")
        self.sync_watchlist_btn.clicked.connect(lambda _c=False: self.sync_watchlist_requested.emit())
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
        configure_table(self.events_table)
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

        self.addTab(home, "行情与策略监控")

    def _build_positions_tab(self) -> None:
        pos_page = QWidget()
        pos_layout = QVBoxLayout(pos_page)
        pos_layout.setContentsMargins(0, 8, 0, 0)
        pos_layout.setSpacing(10)

        st_card = make_card("策略引擎持仓与日内风控状态 (StateStore)", pos_layout, stretch=1)
        self.strategy_state_table = QTableWidget(0, 8)
        self.strategy_state_table.setHorizontalHeaderLabels(
            [
                "合约",
                "策略持仓",
                "理论入场价",
                "止损 / 止盈偏移",
                "最高浮盈 (peak)",
                "80%保护 / 半仓",
                "当日净亏 / 连损",
                "日停状态",
            ]
        )
        configure_table(self.strategy_state_table)
        self.strategy_state_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        st_card.addWidget(self.strategy_state_table, 1)

        st_btn_row = QHBoxLayout()
        refresh_state_btn = QPushButton("刷新策略状态")
        refresh_state_btn.clicked.connect(lambda _c=False: self.refresh_states_requested.emit())
        st_btn_row.addStretch(1)
        st_btn_row.addWidget(refresh_state_btn)
        st_card.addLayout(st_btn_row)

        real_pos_card = make_card("实际持仓 (Bridge 柜台)", pos_layout, stretch=1)
        self.pos_table = QTableWidget(0, 6)
        self.pos_table.setHorizontalHeaderLabels(["合约", "方向", "总仓", "今仓", "昨仓", "均价"])
        configure_table(self.pos_table)
        self.pos_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        real_pos_card.addWidget(self.pos_table, 1)
        pos_btn_row = QHBoxLayout()
        self.close_selected_btn = QPushButton("平选中持仓 (1手)")
        self.close_selected_btn.clicked.connect(lambda _c=False: self.close_position_requested.emit())
        pos_btn_row.addStretch(1)
        pos_btn_row.addWidget(self.close_selected_btn)
        real_pos_card.addLayout(pos_btn_row)

        self.addTab(pos_page, "策略持仓与实盘")

    def apply_splitter_width(self, target_w: int) -> None:
        left_w = max(460, int(target_w * 0.62))
        right_w = max(280, target_w - left_w - 180)
        self._home_hsplit.setSizes([left_w, right_w])

    def set_editing_locked(self, locked: bool) -> None:
        self.quick_toggle_btn.setEnabled(not locked)
        self.close_selected_btn.setEnabled(not locked)
        self.close_selected_btn.setToolTip(
            "策略运行期间已锁定手工平仓，请先停止策略" if locked else "手动以对手价平掉选中持仓 1 手"
        )

    def selected_contract_id(self) -> str | None:
        return selected_table_contract_id(self.sym_table)

    def selected_position(self) -> tuple[str, str] | None:
        row = self.pos_table.currentRow()
        if row < 0:
            return None
        contract_item = self.pos_table.item(row, 0)
        direction_item = self.pos_table.item(row, 1)
        if contract_item is None or direction_item is None:
            return None
        return (contract_item.text(), direction_item.text())

    def render_symbols(self, rows: Sequence[SymbolRowView]) -> None:
        fill_table_rows(
            self.sym_table,
            [r.cells for r in rows],
            user_roles=[r.contract_id for r in rows],
        )
        if self.sym_table.rowCount() > 0 and self.sym_table.currentRow() < 0:
            self.sym_table.selectRow(0)

    def update_symbol_row(self, row: int, last_txt: str, focus_txt: str, pos_txt: str, badge_txt: str) -> None:
        for col, text in ((1, last_txt), (2, focus_txt), (3, pos_txt), (4, badge_txt)):
            item = self.sym_table.item(row, col)
            if item is not None:
                item.setText(text)

    def render_explanation(self, exp: SelectedExplanationView) -> None:
        self.candle_title_label.setText(exp.candle_title)
        self.candles_widget.select(exp.contract_id)
        self.decision_status.setText(exp.status_text)
        self.decision_status.setProperty("tone", exp.status_tone)
        repolish(self.decision_status)
        for field_name, value_text in exp.fields.items():
            self.decision_fields[field_name].setText(value_text)
        self.decision_reason.setText(exp.reason_text)

    def update_candles(self, contract_id: str, bars: Sequence[Any], chart_lines: dict[str, str]) -> None:
        self.candles_widget.update_contract_bars(contract_id, list(bars), chart_lines)

    def render_strategy_states(self, rows: Sequence[Sequence[str]]) -> None:
        fill_table_rows(self.strategy_state_table, rows)

    def render_positions(self, rows: Sequence[Sequence[str]]) -> None:
        fill_table_rows(self.pos_table, rows)

    def append_event(self, ts: str, contract_id: str, text: str) -> None:
        self.events_table.insertRow(0)
        self.events_table.setItem(0, 0, QTableWidgetItem(ts))
        self.events_table.setItem(0, 1, QTableWidgetItem(contract_id))
        self.events_table.setItem(0, 2, QTableWidgetItem(text))
        while self.events_table.rowCount() > 100:
            self.events_table.removeRow(self.events_table.rowCount() - 1)
