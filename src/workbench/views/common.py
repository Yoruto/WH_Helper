"""Shared Qt helpers for pure-rendering Workbench views."""

from __future__ import annotations

from typing import Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from workbench.widgets import ElidedLabel


def configure_table(grid: QTableWidget) -> None:
    grid.setAlternatingRowColors(True)
    grid.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    grid.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    grid.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    grid.verticalHeader().setVisible(False)
    grid.verticalHeader().setDefaultSectionSize(28)
    grid.setShowGrid(False)


def repolish(widget: QWidget) -> None:
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def make_divider() -> QFrame:
    line = QFrame()
    line.setObjectName("fundDivider")
    line.setFrameShape(QFrame.Shape.VLine)
    line.setFixedHeight(16)
    return line


def make_status_pill(text: str, *, elided: bool = False) -> tuple[QLabel, QLabel]:
    dot = QLabel()
    dot.setObjectName("statusDot")
    dot.setFixedSize(8, 8)
    dot.setProperty("state", "idle")
    lbl: QLabel = ElidedLabel(text, min_width=60) if elided else QLabel(text)
    lbl.setObjectName("topStatus")
    lbl.setToolTip(text)
    return dot, lbl


def fill_table_rows(
    table: QTableWidget,
    rows: Sequence[Sequence[str]],
    *,
    user_roles: Sequence[str] | None = None,
) -> None:
    table.setRowCount(len(rows))
    for r, vals in enumerate(rows):
        for c, text in enumerate(vals):
            item = QTableWidgetItem(text)
            if c == 0 and user_roles is not None and r < len(user_roles):
                item.setData(Qt.ItemDataRole.UserRole, user_roles[r])
            table.setItem(r, c, item)


def selected_table_contract_id(table: QTableWidget) -> str | None:
    row = table.currentRow()
    if row < 0:
        return None
    item0 = table.item(row, 0)
    if item0 is not None:
        cid = item0.data(Qt.ItemDataRole.UserRole)
        if cid:
            return str(cid)
    item1 = table.item(row, 1)
    return item1.text().strip() if item1 is not None else None
