"""OnlineTrader-style grouped, directly-editable DSV strategy parameters panel."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from strategy_core.runtime import default_trade_settings
from workbench.services.params_schema import (
    ParamValidationError as _ValidationError,
    compute_dependent_enabled_map,
    diff_trade_settings,
    validate_trade_settings,
)


class _SectionCard(QFrame):
    """Clean white card with optional collapse toggle matching OnlineTrader."""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        *,
        collapsible: bool = False,
        collapsed: bool = False,
    ) -> None:
        super().__init__()
        self.setObjectName("paramSectionCard")
        self._collapsible = collapsible
        self._collapsed = collapsed

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(10)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        if collapsible:
            self._toggle: QToolButton | None = QToolButton()
            self._toggle.setObjectName("paramSectionToggle")
            self._toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            self._toggle.setArrowType(Qt.ArrowType.RightArrow if collapsed else Qt.ArrowType.DownArrow)
            self._toggle.setText(title)
            self._toggle.setCheckable(True)
            self._toggle.setChecked(not collapsed)
            self._toggle.toggled.connect(self._on_toggled)
            header.addWidget(self._toggle)
        else:
            self._toggle = None
            title_label = QLabel(title)
            title_label.setObjectName("paramSectionTitle")
            header.addWidget(title_label)

        if subtitle:
            sub = QLabel(subtitle)
            sub.setObjectName("paramSectionSubtitle")
            header.addWidget(sub)
        header.addStretch(1)
        outer.addLayout(header)

        self.body = QWidget()
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 2, 0, 0)
        self.body_layout.setSpacing(10)
        self.body.setVisible(not collapsed)
        outer.addWidget(self.body)

    def _on_toggled(self, expanded: bool) -> None:
        self._collapsed = not expanded
        if self._toggle is not None:
            self._toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self.body.setVisible(expanded)

    def ensure_expanded(self) -> None:
        if self._collapsible and self._collapsed and self._toggle is not None:
            self._toggle.setChecked(True)


class StrategyParametersPanel(QWidget):
    """Directly-editable, grouped DSV trade parameters panel with dirty tracking."""

    save_requested = Signal(dict)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._loading = False
        self._baseline: dict[str, Any] = default_trade_settings()

        self.parameter_fields: dict[str, QLineEdit] = {}
        self.parameter_switches: dict[str, QCheckBox] = {}
        self._field_types: dict[str, str] = {}
        self._field_labels: dict[str, str] = {}
        self._field_cards: dict[str, _SectionCard] = {}
        self._switch_dependents: dict[str, list[QWidget]] = {}

        self._build_ui()
        self.load_settings(self._baseline)

    def _build_ui(self) -> None:
        self.setObjectName("tradeParametersRoot")
        self.setStyleSheet("""
            QFrame#paramTopBar, QFrame#paramBottomBar {
                background: #ffffff;
                border: 1px solid #d8e2ef;
                border-radius: 8px;
            }
            QFrame#paramSectionCard {
                background: #ffffff;
                border: 1px solid #d8e2ef;
                border-radius: 8px;
            }
            QLabel#paramSectionTitle {
                color: #111c2e;
                font-size: 14px;
                font-weight: 700;
                padding-left: 6px;
                border-left: 3px solid #2b7bf4;
            }
            QToolButton#paramSectionToggle {
                color: #111c2e;
                font-size: 14px;
                font-weight: 700;
                border: 0;
                background: transparent;
                padding: 2px 4px;
            }
            QToolButton#paramSectionToggle:hover { color: #2b7bf4; }
            QLabel#paramSectionSubtitle { color: #66778d; font-size: 12px; }
            QLabel#paramFieldLabel { color: #26364d; font-size: 13px; }
            QLabel#paramUnitLabel { color: #66778d; font-size: 12px; }
            QLineEdit#paramInput {
                background: #ffffff;
                border: 1px solid #c9d5e6;
                border-radius: 5px;
                padding: 3px 8px;
                min-height: 22px;
                color: #162236;
            }
            QLineEdit#paramInput:focus { border: 1px solid #2b7bf4; }
            QLineEdit#paramInput:disabled {
                background: #f3f6fa;
                color: #94a3b8;
                border-color: #e2e8f0;
            }
            QLineEdit#paramInput[invalid="true"] {
                border: 1.5px solid #d92d20;
                background: #fff5f5;
            }
            QCheckBox#paramSwitch { color: #162236; font-size: 13px; spacing: 6px; }
            QCheckBox#paramSwitch:disabled { color: #94a3b8; }
            QPushButton#paramPrimaryBtn {
                background: #2b7bf4;
                color: #ffffff;
                border: 1px solid #1f6ae0;
                border-radius: 6px;
                padding: 6px 16px;
                font-weight: 600;
            }
            QPushButton#paramPrimaryBtn:hover { background: #1f6ae0; }
            QPushButton#paramSecondaryBtn {
                background: #ffffff;
                color: #26364d;
                border: 1px solid #cbd5e1;
                border-radius: 6px;
                padding: 5px 12px;
            }
            QPushButton#paramSecondaryBtn:hover { background: #f1f5f9; }
            QPushButton#paramSecondaryBtn:disabled { color: #94a3b8; background: #f8fafc; }
        """)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        top_bar = QFrame()
        top_bar.setObjectName("paramTopBar")
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(14, 10, 14, 10)
        top_layout.setSpacing(8)
        self.parameter_state = QLabel("当前 DSV 策略全局参数（来自配置文件 trade 节）")
        self.parameter_state.setStyleSheet("color: #1e3a5f; font-weight: 600;")
        self.parameter_state.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top_layout.addWidget(self.parameter_state, 1)

        self.reset_defaults_button = QPushButton("恢复策略默认值")
        self.reset_defaults_button.setObjectName("paramSecondaryBtn")
        self.reset_defaults_button.clicked.connect(self._restore_defaults)
        top_layout.addWidget(self.reset_defaults_button)
        root.addWidget(top_bar)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setObjectName("workbenchScroll")

        content = QWidget()
        content.setObjectName("workspacePage")
        cards_layout = QVBoxLayout(content)
        cards_layout.setContentsMargins(0, 0, 6, 4)
        cards_layout.setSpacing(12)

        self._build_risk_card(cards_layout)
        self._build_entry_window_card(cards_layout)
        self._build_protection_card(cards_layout)
        self._build_execution_card(cards_layout)
        cards_layout.addStretch(1)

        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        bottom_bar = QFrame()
        bottom_bar.setObjectName("paramBottomBar")
        bottom_layout = QHBoxLayout(bottom_bar)
        bottom_layout.setContentsMargins(14, 10, 14, 10)
        bottom_layout.setSpacing(10)

        status_col = QVBoxLayout()
        status_col.setContentsMargins(0, 0, 0, 0)
        status_col.setSpacing(2)
        self.dirty_label = QLabel("当前无未保存修改")
        self.dirty_label.setStyleSheet("color: #66778d; font-size: 12px;")
        self.feedback_label = QLabel("")
        self.feedback_label.setWordWrap(True)
        self.feedback_label.hide()
        status_col.addWidget(self.dirty_label)
        status_col.addWidget(self.feedback_label)
        bottom_layout.addLayout(status_col, 1)

        self.revert_button = QPushButton("撤销修改")
        self.revert_button.setObjectName("paramSecondaryBtn")
        self.revert_button.clicked.connect(self.revert_changes)
        bottom_layout.addWidget(self.revert_button)

        self.save_button = QPushButton("保存并生效")
        self.save_button.setObjectName("paramPrimaryBtn")
        self.save_button.clicked.connect(self._on_save_clicked)
        bottom_layout.addWidget(self.save_button)
        root.addWidget(bottom_bar)

    def _make_input(
        self,
        key: str,
        label: str,
        kind: str,
        card: _SectionCard,
        *,
        unit: str = "",
        tooltip: str = "",
        width: int = 96,
    ) -> QWidget:
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)

        lbl = QLabel(label)
        lbl.setObjectName("paramFieldLabel")
        lbl.setMinimumWidth(130)
        if tooltip:
            lbl.setToolTip(tooltip)
        row.addWidget(lbl)

        edit = QLineEdit()
        edit.setObjectName("paramInput")
        edit.setFixedWidth(width)
        if tooltip:
            edit.setToolTip(tooltip)
        edit.textChanged.connect(lambda _t, k=key: self._on_value_changed(k))
        row.addWidget(edit)

        if unit:
            unit_lbl = QLabel(unit)
            unit_lbl.setObjectName("paramUnitLabel")
            row.addWidget(unit_lbl)
        row.addStretch(1)

        self.parameter_fields[key] = edit
        self._field_types[key] = kind
        self._field_labels[key] = label
        self._field_cards[key] = card
        return holder

    def _make_switch(
        self,
        key: str,
        label: str,
        card: _SectionCard,
        *,
        tooltip: str = "",
    ) -> QCheckBox:
        check = QCheckBox(label)
        check.setObjectName("paramSwitch")
        if tooltip:
            check.setToolTip(tooltip)
        check.toggled.connect(lambda _checked: self._on_switch_toggled())
        self.parameter_switches[key] = check
        self._field_types[key] = "bool"
        self._field_labels[key] = label
        self._field_cards[key] = card
        return check

    def _link_dependent(self, switch_key: str, *widgets: QWidget) -> None:
        self._switch_dependents.setdefault(switch_key, []).extend(widgets)

    def _make_switch_with_inline(
        self,
        switch_key: str,
        switch_label: str,
        card: _SectionCard,
        *,
        switch_tip: str = "",
        inline_specs: tuple[tuple[Any, ...], ...] = (),
    ) -> QWidget:
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        check = self._make_switch(switch_key, switch_label, card, tooltip=switch_tip)
        row.addWidget(check)

        for spec in inline_specs:
            if spec[0] == "switch":
                _, sub_key, sub_label, sub_tip = spec
                sub_chk = self._make_switch(sub_key, sub_label, card, tooltip=sub_tip)
                row.addWidget(sub_chk)
                self._link_dependent(switch_key, sub_chk)
            else:
                _, sub_key, sub_label, sub_kind, sub_unit, sub_tip, sub_width = spec
                if sub_label:
                    lbl = QLabel(sub_label)
                    lbl.setObjectName("paramUnitLabel")
                    row.addWidget(lbl)
                edit = QLineEdit()
                edit.setObjectName("paramInput")
                edit.setFixedWidth(sub_width)
                if sub_tip:
                    edit.setToolTip(sub_tip)
                edit.textChanged.connect(lambda _t, k=sub_key: self._on_value_changed(k))
                self.parameter_fields[sub_key] = edit
                self._field_types[sub_key] = sub_kind
                self._field_labels[sub_key] = sub_label or switch_label
                self._field_cards[sub_key] = card
                row.addWidget(edit)
                self._link_dependent(switch_key, edit)
                if sub_unit:
                    u = QLabel(sub_unit)
                    u.setObjectName("paramUnitLabel")
                    row.addWidget(u)
        row.addStretch(1)
        return holder

    def _add_two_col_grid(self, card: _SectionCard, widgets: list[QWidget]) -> None:
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(22)
        grid.setVerticalSpacing(8)
        for idx, widget in enumerate(widgets):
            grid.addWidget(widget, idx // 2, idx % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        card.body_layout.addLayout(grid)

    def _build_risk_card(self, parent_layout: QVBoxLayout) -> None:
        card = _SectionCard("1. 资金与风控", "控制手数上限、账户风险度、单笔风险及日/月度停开")
        self._add_two_col_grid(
            card,
            [
                self._make_input(
                    "risk_per_trade_ratio",
                    "单笔风险比例",
                    "ratio",
                    card,
                    tooltip="按权益自动计算手数时的单笔风险占比（如 0.002 = 0.2%）",
                ),
                self._make_input(
                    "max_volume",
                    "单品种最大手数",
                    "int",
                    card,
                    unit="手",
                    tooltip="单次开仓允许的最大手数上限",
                ),
                self._make_input(
                    "max_risk_ratio",
                    "柜台风险度上限",
                    "ratio",
                    card,
                    tooltip="账户风险度达到该比例时禁止继续开新仓（如 0.85）",
                ),
                self._make_input(
                    "total_margin_cap",
                    "总保证金占用上限",
                    "ratio",
                    card,
                    tooltip="所有持仓保证金占账户权益上限（如 0.7）",
                ),
                self._make_input(
                    "max_daily_orders",
                    "每日最大报单数",
                    "int",
                    card,
                    unit="笔",
                    tooltip="每品种每日最多允许的策略报单次数",
                ),
                self._make_input(
                    "max_net_loss_stops",
                    "日停净亏倍数",
                    "int",
                    card,
                    unit="倍止损",
                    tooltip="当日净亏达到该倍数的单笔止损额时触发日停（0 表示不限）",
                ),
                self._make_input(
                    "month_stop_days",
                    "月度连续亏损日停",
                    "int",
                    card,
                    unit="天",
                    tooltip="连续亏损达到该交易日数后触发月停（0 表示关闭）",
                ),
                self._make_input(
                    "min_days_to_expiry",
                    "到期前停开天数",
                    "int",
                    card,
                    unit="天",
                    tooltip="距合约到期少于等于该天数时停开",
                ),
                self._make_switch_with_inline(
                    "max_symbols_enabled",
                    "限制同时持仓品种数",
                    card,
                    switch_tip="启用后，同时持仓品种达到上限时不再开新品种",
                    inline_specs=(("input", "max_symbols_on", "最多", "int", "个", "允许同时持仓的品种上限", 60),),
                ),
                self._make_switch(
                    "min_one_lot_fallback",
                    "额度不足时保底开 1 手",
                    card,
                    tooltip="自动算量不足 1 手但资金足够时，保底按 1 手开仓",
                ),
            ],
        )
        parent_layout.addWidget(card)

    def _build_entry_window_card(self, parent_layout: QVBoxLayout) -> None:
        card = _SectionCard("2. 开仓与时间窗口", "控制集合竞价、开盘等待、收盘强平、几何过滤与冷却规则")
        self._add_two_col_grid(
            card,
            [
                self._make_switch_with_inline(
                    "no_open_after_open",
                    "开盘后禁开",
                    card,
                    switch_tip="开启后，开盘前 N 分钟内不进行普通开仓",
                    inline_specs=(("input", "no_open_after_open_minutes", "等待", "decimal", "分钟", "", 60),),
                ),
                self._make_switch(
                    "participate_auction",
                    "参与集合竞价",
                    card,
                    tooltip="作用于 08:55–08:59 / 20:55–20:59 集合竞价窗口",
                ),
                self._make_input(
                    "no_open_before_close_minutes",
                    "收盘前禁开",
                    "decimal",
                    card,
                    unit="分钟",
                    tooltip="临近收盘前该分钟数内禁止新开仓",
                ),
                self._make_input(
                    "close_before_seconds",
                    "收盘强平提前量",
                    "int",
                    card,
                    unit="秒",
                    tooltip="距日盘收盘剩余该秒数时启动自动收盘平仓",
                ),
                self._make_switch_with_inline(
                    "stop_cooldown_enabled",
                    "止损后同向冷却",
                    card,
                    switch_tip="止损平仓后，在冷却期内禁止同方向再次开仓",
                    inline_specs=(("input", "stop_cooldown_minutes", "冷却", "decimal", "分钟", "", 60),),
                ),
                self._make_switch(
                    "require_trigger_update",
                    "止损后要求触发价更新",
                    card,
                    tooltip="同向止损后，若触发价未变化则跳过本次开仓",
                ),
                self._make_switch(
                    "geometry_filter_enabled",
                    "启用几何振幅过滤 (振幅 ≥ 2O−S)",
                    card,
                    tooltip="当日累计振幅大于等于 2×开仓偏移−止损偏移 时暂停新开仓",
                ),
                self._make_switch(
                    "take_profit_limit_block_enabled",
                    "止盈价超涨跌停禁开",
                    card,
                    tooltip="理论触发价加减止盈偏移超出涨跌停板时禁止新开仓",
                ),
            ],
        )
        card.body_layout.addWidget(
            self._make_switch_with_inline(
                "continuation_entry",
                "启用早盘延续开",
                card,
                switch_tip="利用夜盘区间与早盘跳空进行延续方向入场",
                inline_specs=(
                    ("switch", "continuation_ignore_no_open", "豁免开盘等待", "延续开不受开盘后禁开分钟数限制"),
                    ("switch", "cont_stop_day_stop", "延续开止损后日停", "延续开触发止损后当日不再开新仓"),
                ),
            )
        )
        card.body_layout.addWidget(
            self._make_switch_with_inline(
                "morning_open_gap_block_enabled",
                "早盘开盘跳空保护",
                card,
                switch_tip="日盘早盘追价窗口内，开盘价同向跳空超阈值则拦截",
                inline_specs=(("input", "morning_open_gap_ratio", "跳空比例", "ratio", "", "", 68),),
            )
        )
        card.body_layout.addWidget(
            self._make_switch_with_inline(
                "first_minute_jump_block_enabled",
                "开盘首分钟跳空日停",
                card,
                switch_tip="开盘观察窗口内最新价偏离触发线达到止盈距离的设定比例时触发日停",
                inline_specs=(
                    ("input", "first_minute_observation_seconds", "观察窗口", "decimal", "秒", "", 60),
                    ("input", "open_jump_block_ratio", "跳空日停比例", "ratio", "", "", 68),
                ),
            )
        )
        card.body_layout.addWidget(
            self._make_switch_with_inline(
                "first_minute_hysteresis_enabled",
                "开盘首分钟贴线滞回",
                card,
                switch_tip="开盘观察窗口内最新价贴近触发线时锁定滞回，需反向回撤后重新触发",
                inline_specs=(("input", "first_minute_hysteresis_ticks", "贴线阈值", "decimal", "跳", "", 60),),
            )
        )
        card.body_layout.addWidget(
            self._make_switch_with_inline(
                "near_limit_block_enabled",
                "涨跌停边界拦截",
                card,
                switch_tip="最新价距离涨跌停板小于设定比例时禁止新开仓",
                inline_specs=(("input", "near_limit_ratio", "距涨跌停比例", "ratio", "", "", 68),),
            )
        )
        parent_layout.addWidget(card)

    def _build_protection_card(self, parent_layout: QVBoxLayout) -> None:
        card = _SectionCard("3. 止盈、止损与利润保护", "80% 利润保护、移动回撤止盈与半仓减仓规则")
        card.body_layout.addWidget(
            self._make_switch_with_inline(
                "protect_80_enabled",
                "启用 80% 利润保护",
                card,
                switch_tip="浮盈达到激活比例后锁定最低留利比例",
                inline_specs=(
                    ("input", "protect_80_ratio", "激活比例", "ratio", "", "", 68),
                    ("input", "protect_keep_ratio", "留利比例", "ratio", "", "", 68),
                    ("switch", "protect_stop_day", "激活后日停", "保护激活后当日停止开新仓"),
                ),
            )
        )
        self._add_two_col_grid(
            card,
            [
                self._make_input(
                    "trailing_activate_ratio",
                    "移动止盈激活比例",
                    "ratio",
                    card,
                    tooltip="浮盈达到止盈目标的该比例时激活移动回撤止盈",
                ),
                self._make_input(
                    "trailing_pullback_ratio",
                    "移动止盈回撤比例",
                    "ratio",
                    card,
                    tooltip="从最高浮盈回撤达到该比例时触发移动止盈",
                ),
                self._make_switch(
                    "stop_day_on_trailing",
                    "移动止盈后日停",
                    card,
                    tooltip="触发移动止盈平仓后当日不再开新仓",
                ),
                self._make_switch(
                    "stop_day_on_profit",
                    "止盈平仓后日停",
                    card,
                    tooltip="触发固定止盈平仓后当日不再自动开新仓",
                ),
            ],
        )
        card.body_layout.addWidget(
            self._make_switch_with_inline(
                "half_close_enabled",
                "启用半仓减仓",
                card,
                switch_tip="盈利到达指定比例时先平掉一半仓位",
                inline_specs=(
                    ("switch", "half_stage2", "二次半仓", "启用第二档半仓减仓"),
                    ("input", "half_stage2_trigger_ratio", "二档触发比例", "ratio", "", "", 68),
                    ("switch", "half_pullback_close", "回撤触发二档", "二阶段允许回落至一档位触发"),
                ),
            )
        )
        self._link_dependent("half_stage2", self.parameter_fields["half_stage2_trigger_ratio"])
        parent_layout.addWidget(card)

    def _build_execution_card(self, parent_layout: QVBoxLayout) -> None:
        card = _SectionCard(
            "4. 滑点、报价与执行参数",
            "追价上限、被动限价与挂单超时撤单配置",
            collapsible=True,
            collapsed=False,
        )
        self._add_two_col_grid(
            card,
            [
                self._make_input("entry_slip_ratio", "普通入场滑点比例", "ratio", card),
                self._make_input("chase_window_minutes", "开盘追单窗口", "decimal", card, unit="分钟"),
                self._make_input("chase_slip_ratio", "开盘追单滑点比例", "ratio", card),
                self._make_input("no_chase_tolerance", "不追价容差", "decimal", card),
                self._make_input("open_gap_max_ratio", "开盘价差比例", "ratio", card),
                self._make_input("limit_fallback_ratio", "限价后备比例", "ratio", card),
                self._make_input("pending_cancel_seconds", "挂单超时撤单", "int", card, unit="秒"),
                self._make_input("max_quote_age_seconds", "最大行情年龄", "decimal", card, unit="秒"),
                self._make_switch("no_chase_after_act", "越过激活位后不追价", card),
                self._make_switch("passive_entry_first", "被动限价优先", card),
                self._make_switch("aggressive_mode", "激进模式", card),
                self._make_switch("chase_base_now", "追价以现价为基准", card),
            ],
        )
        parent_layout.addWidget(card)

    def load_settings(self, trade_settings: dict[str, Any]) -> None:
        """Populate controls from config['trade'] merged with defaults."""
        merged = default_trade_settings() | dict(trade_settings or {})
        self._baseline = dict(merged)
        self._loading = True
        try:
            for key, edit in self.parameter_fields.items():
                edit.setText(str(merged.get(key, "")))
                self._set_invalid(edit, False)
            for key, chk in self.parameter_switches.items():
                chk.setChecked(bool(merged.get(key, False)))
            self._apply_dependents()
        finally:
            self._loading = False
        self.set_feedback("")
        self._refresh_dirty_state()

    def _apply_dependents(self) -> None:
        for sw_key, widgets in self._switch_dependents.items():
            chk = self.parameter_switches.get(sw_key)
            if chk is None:
                continue
            enabled = chk.isChecked()
            for w in widgets:
                w.setEnabled(enabled)
        switches = {k: bool(chk.isChecked()) for k, chk in self.parameter_switches.items()}
        for field_key, enabled in compute_dependent_enabled_map(switches).items():
            widget = self.parameter_fields.get(field_key)
            if widget is not None:
                widget.setEnabled(enabled)

    def _on_switch_toggled(self) -> None:
        if self._loading:
            return
        self._apply_dependents()
        self._refresh_dirty_state()

    def _on_value_changed(self, key: str) -> None:
        if self._loading:
            return
        edit = self.parameter_fields.get(key)
        if edit is not None:
            self._set_invalid(edit, False)
        self._refresh_dirty_state()

    @staticmethod
    def _set_invalid(widget: QLineEdit, invalid: bool) -> None:
        if bool(widget.property("invalid")) != invalid:
            widget.setProperty("invalid", invalid)
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    def collect_settings(self) -> dict[str, Any]:
        """Validate and return a clean trade dict."""
        return validate_trade_settings(
            raw_fields={k: edit.text() for k, edit in self.parameter_fields.items()},
            raw_switches={k: bool(chk.isChecked()) for k, chk in self.parameter_switches.items()},
            field_types=self._field_types,
            field_labels=self._field_labels,
            baseline=self._baseline,
        )

    def _changed_keys(self) -> list[str]:
        return diff_trade_settings(
            raw_fields={k: edit.text() for k, edit in self.parameter_fields.items()},
            raw_switches={k: bool(chk.isChecked()) for k, chk in self.parameter_switches.items()},
            baseline=self._baseline,
        )

    def _refresh_dirty_state(self) -> None:
        changed = self._changed_keys()
        if not changed:
            self.dirty_label.setText("当前无未保存修改")
            self.dirty_label.setStyleSheet("color: #66778d; font-size: 12px;")
            self.revert_button.setEnabled(False)
            self.save_button.setText("保存并生效")
        else:
            self.dirty_label.setText(f"● 已修改 {len(changed)} 项（保存后写入配置并即时生效）")
            self.dirty_label.setStyleSheet("color: #075de5; font-weight: 600; font-size: 12px;")
            self.revert_button.setEnabled(True)
            self.save_button.setText(f"保存并生效 ({len(changed)})")

    def revert_changes(self) -> None:
        self.load_settings(self._baseline)

    def _restore_defaults(self) -> None:
        defaults = default_trade_settings()
        self._loading = True
        try:
            for key, edit in self.parameter_fields.items():
                edit.setText(str(defaults.get(key, "")))
                self._set_invalid(edit, False)
            for key, chk in self.parameter_switches.items():
                chk.setChecked(bool(defaults.get(key, False)))
            self._apply_dependents()
        finally:
            self._loading = False
        self._refresh_dirty_state()
        self.set_feedback("已填入默认策略参数，请点击“保存并生效”写入配置。")

    def _on_save_clicked(self) -> None:
        try:
            parsed = self.collect_settings()
        except _ValidationError as err:
            self.set_feedback(str(err), error=True)
            card = self._field_cards.get(err.key)
            if card is not None:
                card.ensure_expanded()
            edit = self.parameter_fields.get(err.key)
            if edit is not None:
                self._set_invalid(edit, True)
                edit.setFocus()
                edit.selectAll()
            return
        self._baseline = dict(parsed)
        self._refresh_dirty_state()
        self.set_feedback("策略参数已保存并生效。")
        self.save_requested.emit(parsed)

    def set_feedback(self, message: str, *, error: bool = False) -> None:
        self.feedback_label.setText(message)
        self.feedback_label.setStyleSheet(
            "color: #b42318; font-weight: 600; font-size: 12px;"
            if error
            else "color: #08764d; font-weight: 600; font-size: 12px;"
            if message
            else ""
        )
        self.feedback_label.setVisible(bool(message))
