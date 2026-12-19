"""OnlineTrader-inspired reusable widgets for WH_Helper StrategyWorkbench."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QPaintEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QBoxLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTabBar,
    QVBoxLayout,
    QWidget,
)

_BEIJING = timezone(timedelta(hours=8))


class ElidedLabel(QLabel):
    """Single-line QLabel that elides overflow text instead of inflating window minimum width."""

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        elide_mode: Qt.TextElideMode = Qt.TextElideMode.ElideRight,
        min_width: int = 36,
    ) -> None:
        super().__init__(text, parent)
        self._elide_mode = elide_mode
        self._min_width = min_width
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def minimumSizeHint(self) -> QSize:
        base = super().minimumSizeHint()
        return QSize(min(base.width(), self._min_width), base.height())

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        rect = self.contentsRect()
        if rect.width() <= 0 or rect.height() <= 0:
            return
        metrics = QFontMetrics(self.font())
        elided = metrics.elidedText(self.text(), self._elide_mode, rect.width())
        self.style().drawItemText(
            painter,
            rect,
            int(self.alignment()) | Qt.TextFlag.TextSingleLine,
            self.palette(),
            self.isEnabled(),
            elided,
            self.foregroundRole(),
        )


def make_card(
    title: str,
    parent_layout: QBoxLayout | QSplitter,
    *,
    stretch: int = 0,
    horizontal: bool = False,
) -> QBoxLayout:
    """Create a white OnlineTrader-style workspace card with an accented header."""
    box = QGroupBox(title)
    box.setObjectName("workspaceCard")
    layout: QBoxLayout = QHBoxLayout(box) if horizontal else QVBoxLayout(box)
    layout.setContentsMargins(10, 10, 10, 10)
    layout.setSpacing(6)
    if isinstance(parent_layout, QSplitter):
        parent_layout.addWidget(box)
        parent_layout.setStretchFactor(parent_layout.indexOf(box), stretch)
    else:
        parent_layout.addWidget(box, stretch)
    return layout


class WorkspaceNavigation(QTabBar):
    """West-positioned vertical tab bar styled after OnlineTrader."""

    icons = ("\ue7f4", "\ue8a5", "\ue9e9", "\ue9d5")

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.icon_family = next(
            (family for family in ("Segoe Fluent Icons", "Segoe MDL2 Assets") if family in QFontDatabase.families()),
            None,
        )

    def tabSizeHint(self, index: int) -> QSize:
        font = QFont(self.font())
        font.setBold(True)
        metrics = QFontMetrics(font)
        return QSize(
            max(134, metrics.horizontalAdvance(self.tabText(index)) + 44),
            max(42, metrics.height() + 16),
        )

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        hover = self.tabAt(self.mapFromGlobal(self.cursor().pos())) if self.underMouse() else -1
        for index in range(self.count()):
            rect = self.tabRect(index).adjusted(2, 3, -8, -3)
            selected = index == self.currentIndex()
            if selected or index == hover:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#dceaff" if selected else "#eaf2ff"))
                painter.drawRoundedRect(rect, 8, 8)
            painter.setPen(QColor("#075de5" if selected else "#28394e"))
            if self.icon_family and index < len(self.icons):
                icon_font = QFont(self.icon_family)
                icon_font.setPixelSize(16)
                painter.setFont(icon_font)
                painter.drawText(
                    rect.adjusted(12, 0, 0, 0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    self.icons[index],
                )
            label_font = QFont(self.font())
            label_font.setBold(selected)
            painter.setFont(label_font)
            painter.drawText(
                rect.adjusted(36 if self.icon_family else 14, 0, -6, 0),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                self.tabText(index),
            )
            if selected and self.hasFocus():
                painter.setPen(QPen(QColor("#75a9f6"), 1, Qt.PenStyle.DotLine))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 6, 6)


class StatusBadge(QStyledItemDelegate):
    """Draw rounded colored status pill badges inside QTableWidget cells."""

    colors: dict[str, tuple[str, str]] = {
        "保护中": ("#dff4e6", "#107041"),
        "价格保护中": ("#dff4e6", "#107041"),
        "触发开仓": ("#dff4e6", "#107041"),
        "持仓中": ("#dff4e6", "#107041"),
        "等待触发": ("#e1edff", "#0758c9"),
        "当日停开": ("#fff1d3", "#945215"),
        "平仓待确认": ("#fff1d3", "#945215"),
        "委托待确认": ("#fff1d3", "#945215"),
        "持仓待启动": ("#fff1d3", "#945215"),
        "窗口/过滤": ("#eef2f7", "#475569"),
        "等待启动": ("#eef2f7", "#475569"),
        "已停用": ("#f1f5f9", "#64748b"),
    }

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        size = super().sizeHint(option, index)
        if index.data(Qt.ItemDataRole.DisplayRole) in self.colors:
            size.setWidth(size.width() + 14)
        return size

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        colors = self.colors.get(text)
        if not colors or option.fontMetrics.horizontalAdvance(text) + 16 > option.rect.width():
            super().paint(painter, option, index)
            return
        background = QStyleOptionViewItem(option)
        self.initStyleOption(background, index)
        background.text = ""
        if option.widget is not None:
            option.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, background, painter, option.widget)
        width = option.fontMetrics.horizontalAdvance(text) + 16
        badge = QRectF(option.rect.center().x() - width / 2, option.rect.center().y() - 9.5, width, 19)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(colors[0]))
        painter.drawRoundedRect(badge, 9, 9)
        painter.setPen(QColor(colors[1]))
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()


class MinuteCandles(QWidget):
    """Display recent 1-minute candlesticks with strategy trigger and protection levels."""

    def __init__(self) -> None:
        super().__init__()
        self._series: dict[str, list[tuple[int, Decimal, Decimal, Decimal, Decimal]]] = {}
        self._lines: dict[str, dict[str, str]] = {}
        self._code = ""
        self.setMinimumHeight(140)

    def select(self, code: str) -> None:
        if self._code != code:
            self._code = code
            self.update()

    def update_contract_bars(
        self,
        code: str,
        bars: Sequence[Sequence[int | str]],
        lines: Mapping[str, str],
    ) -> None:
        parsed = [
            (int(r[0]), Decimal(str(r[1])), Decimal(str(r[2])), Decimal(str(r[3])), Decimal(str(r[4]))) for r in bars
        ]
        self._series[code] = parsed
        self._lines[code] = dict(lines)
        if code == self._code:
            self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        painter.setPen(QColor("#52647d"))
        candles = self._series.get(self._code)
        lines = self._lines.get(self._code, {})
        if not candles:
            painter.drawText(14, 28, "启动策略并收到行情后显示 1 分钟 K 线与多空触发线")
            return
        line_prices = [Decimal(v) for v in lines.values() if v]
        low = min([c[3] for c in candles] + line_prices)
        high = max([c[2] for c in candles] + line_prices)
        span = high - low
        plot = self.rect().adjusted(10, 14, -84, -22)
        painter.setPen(QColor("#d7e0eb"))
        painter.drawRect(plot)
        step = plot.width() / max(len(candles), 8)

        def y(price: Decimal) -> float:
            if not span:
                return float(plot.center().y())
            return plot.bottom() - 8 - (plot.height() - 16) * float((price - low) / span)

        for index in range(5):
            level = high - (high - low) * index / 4
            pos_y = y(level)
            painter.setPen(QColor("#eff3f8"))
            painter.drawLine(QPointF(plot.left(), pos_y), QPointF(plot.right(), pos_y))
            painter.setPen(QColor("#52647d"))
            painter.drawText(
                QPointF(plot.right() + 8, pos_y + 4),
                format(level.quantize(Decimal("0.01")).normalize(), "f"),
            )
            if not span:
                break

        for index in range(0, len(candles), max(1, (len(candles) + 4) // 5)):
            x = plot.left() + (index + 0.5) * step
            stamp = datetime.fromtimestamp(candles[index][0] * 60, _BEIJING).strftime("%H:%M")
            painter.drawText(QPointF(max(plot.left(), min(x - 16, plot.right() - 36)), self.height() - 5), stamp)

        palette = {
            "LONG": ("#0963f7", "多头触发"),
            "SHORT": ("#8a52b8", "空头触发"),
            "STOP": ("#dc2626", "止损线"),
            "PROFIT": ("#16a34a", "止盈线"),
        }
        for key, raw in lines.items():
            if not raw:
                continue
            pos_y = y(Decimal(raw))
            hex_color, label = palette.get(key, ("#475569", key))
            color = QColor(hex_color)
            painter.setPen(QPen(color, 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(plot.left(), pos_y), QPointF(plot.right(), pos_y))
            tag = QRectF(plot.right() + 4, pos_y - 8, 74, 16)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(tag, 3, 3)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, raw)
            painter.setPen(color)
            label_y = pos_y + 14 if pos_y < plot.top() + 18 else pos_y - 4
            painter.drawText(QPointF(plot.left() + 8, label_y), label)

        for index, (_, opening, maximum, minimum, closing) in enumerate(candles):
            x = plot.left() + (index + 0.5) * step
            color = QColor("#c8323c" if closing >= opening else "#23845b")
            painter.setPen(QPen(color, 1))
            painter.drawLine(QPointF(x, y(maximum)), QPointF(x, y(minimum)))
            painter.setPen(QPen(color, min(12, max(2, step * 0.52))))
            painter.drawLine(QPointF(x, y(opening)), QPointF(x, y(closing) + 1))
