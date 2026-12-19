"""Section 2 View: Active Orders & Executed Trades (pure View)."""

from __future__ import annotations

from typing import Sequence

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QPushButton,
    QTableWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from workbench.views.common import configure_table, fill_table_rows
from workbench.widgets import make_card


class OrdersSectionView(QTabWidget):
    """Pure-rendering Section 2 (委托与成交)."""

    cancel_order_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("workspaceSection")

        ord_page = QWidget()
        ord_layout = QVBoxLayout(ord_page)
        ord_layout.setContentsMargins(0, 8, 0, 0)
        ord_card = make_card("实际委托 (Bridge)", ord_layout, stretch=1)
        self.ord_table = QTableWidget(0, 8)
        self.ord_table.setHorizontalHeaderLabels(
            ["时间", "合约", "状态", "买卖", "开平", "委托价", "数量/已成", "委托号"]
        )
        configure_table(self.ord_table)
        self.ord_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        ord_card.addWidget(self.ord_table, 1)
        ord_btn_row = QHBoxLayout()
        self.cancel_selected_btn = QPushButton("撤选中委托")
        self.cancel_selected_btn.clicked.connect(lambda _c=False: self.cancel_order_requested.emit())
        ord_btn_row.addStretch(1)
        ord_btn_row.addWidget(self.cancel_selected_btn)
        ord_card.addLayout(ord_btn_row)
        self.addTab(ord_page, "当前委托")

        trd_page = QWidget()
        trd_layout = QVBoxLayout(trd_page)
        trd_layout.setContentsMargins(0, 8, 0, 0)
        trd_card = make_card("实际成交记录 (Bridge)", trd_layout, stretch=1)
        self.trades_table = QTableWidget(0, 7)
        self.trades_table.setHorizontalHeaderLabels(["成交时间", "合约", "买卖", "开平", "成交价", "手数", "成交号"])
        configure_table(self.trades_table)
        self.trades_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        trd_card.addWidget(self.trades_table, 1)
        self.addTab(trd_page, "成交记录")

    def set_editing_locked(self, locked: bool) -> None:
        self.cancel_selected_btn.setEnabled(not locked)
        self.cancel_selected_btn.setToolTip(
            "策略运行期间已锁定手工撤单，请先停止策略" if locked else "撤销当前选中的委托记录"
        )

    def selected_order_id(self) -> str | None:
        row = self.ord_table.currentRow()
        if row < 0:
            return None
        item = self.ord_table.item(row, 7)
        return item.text() if item is not None else None

    def render_orders(self, rows: Sequence[Sequence[str]]) -> None:
        fill_table_rows(self.ord_table, rows)

    def render_trades(self, rows: Sequence[Sequence[str]]) -> None:
        fill_table_rows(self.trades_table, rows)
