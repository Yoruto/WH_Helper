"""OnlineTrader-style grouped, directly-editable DSV strategy parameters panel."""

from __future__ import annotations

from dataclasses import dataclass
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


@dataclass(frozen=True)
class _InputSpec:
    key: str
    label: str
    kind: str
    unit: str = ""
    tooltip: str = ""
    width: int = 96


@dataclass(frozen=True)
class _SwitchSpec:
    key: str
    label: str
    tooltip: str = ""


@dataclass(frozen=True)
class _SwitchRowSpec:
    key: str
    label: str
    tooltip: str = ""
    inline_items: tuple[_InputSpec | _SwitchSpec, ...] = ()


_FieldSpec = _InputSpec | _SwitchSpec | _SwitchRowSpec


@dataclass(frozen=True)
class _GridBlock:
    items: tuple[_FieldSpec, ...]


@dataclass(frozen=True)
class _CardSpec:
    title: str
    subtitle: str
    blocks: tuple[_GridBlock | _FieldSpec, ...]
    collapsible: bool = False
    collapsed: bool = False


_PARAMETER_CARDS: tuple[_CardSpec, ...] = (
    _CardSpec(
        title="1. 资金与风控",
        subtitle="按单品种或全账户分别控制；净亏日停与连损日停按单品种独立计算，满足其一即停",
        blocks=(
            _GridBlock(
                items=(
                    _InputSpec(
                        "risk_per_trade_ratio",
                        "自动算量单笔风险占比",
                        "ratio",
                        tooltip="仅在合约「下单手数」设为 0（自动算量）时生效；占账户动态权益比例（如 0.002 = 0.2%）",
                    ),
                    _InputSpec(
                        "max_volume",
                        "单次开仓最大手数",
                        "int",
                        unit="手",
                        tooltip="单笔开仓允许的最大手数上限（单位：手）",
                    ),
                    _InputSpec(
                        "max_risk_ratio",
                        "账户风险度上限",
                        "ratio",
                        tooltip=(
                            "仅自动算量（下单手数 = 0）时生效：全账户风险度（保证金占用 ÷ 动态权益）达到该比例时禁止新开仓"
                            "（如 0.85 = 85%）。固定手数不套用该上限，仅受可用资金、每手保证金与单次开仓最大手数约束"
                        ),
                    ),
                    _InputSpec(
                        "total_margin_cap",
                        "全账户保证金上限",
                        "ratio",
                        tooltip="自动算量时，全账户持仓及挂单保证金占动态权益的上限（如 0.7 = 70%）",
                    ),
                    _InputSpec(
                        "max_daily_orders",
                        "单品种每日报单上限",
                        "int",
                        unit="笔",
                        tooltip="每个交易日、单个合约最多允许发出的策略报单次数",
                    ),
                    _InputSpec(
                        "max_net_loss_stops",
                        "单品种净亏日停",
                        "int",
                        unit="倍止损",
                        tooltip="按单品种当日累计名义净亏点数计算（盈亏相抵，不含滑点/手续费；止损按 stop_offset 计）。达到 stop_offset × 该倍数即当日停开（0 = 关闭）。与「单品种连损日停」满足其一即停",
                    ),
                    _SwitchRowSpec(
                        "consecutive_loss_stop_enabled",
                        "单品种连损日停",
                        tooltip="按单品种连续亏损笔数计算（任意一笔盈利/不亏即清零）。达到设定笔数即当日停开。与「单品种净亏日停」满足其一即停",
                        inline_items=(
                            _InputSpec(
                                "max_consecutive_loss_stops",
                                "连续",
                                "int",
                                unit="笔",
                                tooltip="触发当日停开的连续亏损笔数（默认 2，0 = 不限）",
                                width=60,
                            ),
                        ),
                    ),
                    _InputSpec(
                        "month_stop_days",
                        "连续日停触发月停",
                        "int",
                        unit="个交易日",
                        tooltip="按单品种独立计算：连续该数量个交易日都触发日停（净亏日停或连损日停）后，本月剩余交易日全部停开（0 = 关闭）。仅亏 1 笔但未触发日停不计入",
                    ),
                    _InputSpec(
                        "min_days_to_expiry",
                        "到期前禁开天数",
                        "int",
                        unit="天",
                        tooltip="距合约交割到期日 ≤ 该天数时禁止新开仓（不影响已有持仓平仓保护）",
                    ),
                    _SwitchRowSpec(
                        "max_symbols_enabled",
                        "限制同时持仓合约数",
                        tooltip="启用后，账户当前已有持仓的合约数量达到上限时不再开新合约",
                        inline_items=(
                            _InputSpec(
                                "max_symbols_on",
                                "最多",
                                "int",
                                unit="个",
                                tooltip="允许同时持仓的合约上限",
                                width=60,
                            ),
                        ),
                    ),
                    _SwitchSpec(
                        "min_one_lot_fallback",
                        "算量不足 1 手保底 1 手",
                        tooltip="仅在自动算量结果为 0 手、且可用资金与全账户预算足够开 1 手时生效",
                    ),
                ),
            ),
        ),
    ),
    _CardSpec(
        title="2. 开仓与时间窗口",
        subtitle="控制交易时段、日盘收盘强平、开盘保护、振幅过滤与止损后重入限制",
        blocks=(
            _GridBlock(
                items=(
                    _SwitchRowSpec(
                        "no_open_after_open",
                        "开盘初期禁开",
                        tooltip="启用后，每个交易时段开盘前 N 分钟内禁止普通开仓（不影响平仓保护）",
                        inline_items=(
                            _InputSpec(
                                "no_open_after_open_minutes",
                                "等待",
                                "decimal",
                                unit="分钟",
                                width=60,
                            ),
                        ),
                    ),
                    _SwitchSpec(
                        "participate_auction",
                        "允许集合竞价开仓",
                        tooltip="仅作用于 08:55–08:59 与 20:55–20:59 集合竞价窗口；不影响连续交易首分钟",
                    ),
                    _InputSpec(
                        "no_open_before_close_minutes",
                        "收盘前禁开新仓",
                        "decimal",
                        unit="分钟",
                        tooltip="距本时段收盘剩余 ≤ 该分钟数时禁止新开仓（不影响平仓保护）",
                    ),
                    _InputSpec(
                        "close_before_seconds",
                        "收盘强平提前量",
                        "int",
                        unit="秒",
                        tooltip="在每个交易时段（日盘/夜盘）收盘前剩该秒数时自动强制平仓（OnlineTrader 默认 20 秒，本工程放宽至 90 秒）",
                    ),
                    _SwitchRowSpec(
                        "stop_cooldown_enabled",
                        "止损后同向冷却",
                        tooltip="触发 STOP_LOSS 平仓后，在冷却分钟数内禁止同方向再次开仓；反向开仓不受限",
                        inline_items=(
                            _InputSpec(
                                "stop_cooldown_minutes",
                                "冷却",
                                "decimal",
                                unit="分钟",
                                width=60,
                            ),
                        ),
                    ),
                    _SwitchSpec(
                        "require_trigger_update",
                        "止损后要求触发价更新",
                        tooltip="触发 STOP_LOSS 后，若同方向理论触发价未变化（当日高/低点未刷新）则禁止同向重开",
                    ),
                    _SwitchSpec(
                        "geometry_filter_enabled",
                        "振幅过滤（振幅 ≥ 2×开仓−止损）",
                        tooltip="当 (当日最高 − 当日最低) ≥ 2×open_offset − stop_offset 时暂停该合约新开仓",
                    ),
                    _SwitchSpec(
                        "take_profit_limit_block_enabled",
                        "止盈价超涨跌停禁开",
                        tooltip="理论触发价 ± profit_offset 超出当前涨跌停板时禁止新开仓",
                    ),
                ),
            ),
            _SwitchRowSpec(
                "continuation_entry",
                "启用早盘延续开（仅 09:00 窗口）",
                tooltip="仅在 09:00 开盘追价窗口内，利用完整夜盘区间与跳空方向做延续开仓；连损 ≥ 2 笔自动禁用",
                inline_items=(
                    _SwitchSpec(
                        "continuation_ignore_no_open",
                        "跳过开盘初期禁开",
                        tooltip="延续开仓不受「开盘初期禁开」分钟数限制",
                    ),
                    _SwitchSpec(
                        "cont_stop_day_stop",
                        "延续开止损当日停开",
                        tooltip="延续开仓触发止损后当日不再开新仓",
                    ),
                ),
            ),
            _SwitchRowSpec(
                "morning_open_gap_block_enabled",
                "日盘早盘跳空禁开",
                tooltip="仅在日盘开盘追价窗口且夜盘无开仓成交时生效；开盘价相对理论触发价同向跳空超过 open_offset × 跳空比例则拦截",
                inline_items=(
                    _InputSpec(
                        "morning_open_gap_ratio",
                        "跳空比例",
                        "ratio",
                        tooltip="占 open_offset 的比例（如 0.03 = 3%）",
                        width=68,
                    ),
                ),
            ),
            _SwitchRowSpec(
                "first_minute_jump_block_enabled",
                "开盘观察期跳空日停",
                tooltip="开盘观察时长内，最新价同向突破超过触发线 ≥ profit_offset × 偏离阈值时，直接阻断当帧开仓并触发该合约当日停开",
                inline_items=(
                    _InputSpec(
                        "first_minute_observation_seconds",
                        "观察时长",
                        "decimal",
                        unit="秒",
                        width=60,
                    ),
                    _InputSpec(
                        "open_jump_block_ratio",
                        "偏离阈值",
                        "ratio",
                        tooltip="占 profit_offset 的比例（如 0.8 = 80%）",
                        width=68,
                    ),
                ),
            ),
            _SwitchRowSpec(
                "first_minute_hysteresis_enabled",
                "开盘观察期贴线滞回",
                tooltip="开盘观察窗口内，若最新价贴近触发线（≤ 最小变动价位 × 贴线距离），需先反向回撤达滞回距离后才允许开仓",
                inline_items=(
                    _InputSpec(
                        "first_minute_hysteresis_ticks",
                        "贴线距离",
                        "decimal",
                        unit="个最小变动价位",
                        width=60,
                    ),
                ),
            ),
            _SwitchRowSpec(
                "near_limit_block_enabled",
                "接近涨跌停板禁开",
                tooltip="最新价距离涨跌停板的比例小于安全距离比例时禁止新开仓",
                inline_items=(
                    _InputSpec(
                        "near_limit_ratio",
                        "安全距离比例",
                        "ratio",
                        tooltip="距涨跌停板的最小安全比例（如 0.01 = 1%）",
                        width=68,
                    ),
                ),
            ),
        ),
    ),
    _CardSpec(
        title="3. 止盈、止损与利润保护",
        subtitle="所有止盈/止损/保护线均按理论触发价 theory 计算（非实际成交均价）",
        blocks=(
            _SwitchRowSpec(
                "protect_80_enabled",
                "启用利润保护（按止盈目标比例）",
                tooltip="浮盈（相对理论触发价 theory）达到 profit_offset × 激活比例后，锁定留利比例作为平仓保护线",
                inline_items=(
                    _InputSpec(
                        "protect_80_ratio",
                        "激活比例",
                        "ratio",
                        tooltip="浮盈 ≥ profit_offset × 该比例时激活保护（默认 0.8 = 80%）",
                        width=68,
                    ),
                    _InputSpec(
                        "protect_keep_ratio",
                        "留利比例",
                        "ratio",
                        tooltip="激活后回落至 profit_offset × 该比例时平仓锁利（默认 0.5 = 50%）",
                        width=68,
                    ),
                    _SwitchSpec(
                        "protect_stop_day",
                        "保护激活后当日停开",
                        tooltip="一旦浮盈达到保护激活线，无论后续是固定止盈还是留利线平仓，当日均不再开新仓",
                    ),
                ),
            ),
            _GridBlock(
                items=(
                    _InputSpec(
                        "trailing_activate_ratio",
                        "移动止盈激活比例",
                        "ratio",
                        tooltip="仅在未激活利润保护时生效；浮盈 ≥ profit_offset × 该比例后启动移动回撤止盈（0 = 关闭）",
                    ),
                    _InputSpec(
                        "trailing_pullback_ratio",
                        "移动止盈回撤比例",
                        "ratio",
                        tooltip="从最高浮盈回撤达到 profit_offset × 该比例时触发移动止盈平仓",
                    ),
                    _SwitchSpec(
                        "stop_day_on_trailing",
                        "移动止盈后当日停开",
                        tooltip="触发移动止盈（TRAILING_STOP）平仓后当日不再开新仓",
                    ),
                    _SwitchSpec(
                        "stop_day_on_profit",
                        "固定止盈后当日停开",
                        tooltip="仅对触及 100% 固定止盈线（TAKE_PROFIT）生效；留利保护平仓（PROTECTED_FLOOR）请勾选上方「保护激活后当日停开」",
                    ),
                ),
            ),
            _SwitchRowSpec(
                "half_close_enabled",
                "启用分批半仓减仓（需 ≥ 2 手）",
                tooltip="仅在未激活利润保护且当前持仓 ≥ 2 手时生效；达到合约 half_close_ratio × profit_offset 时先平一半",
                inline_items=(
                    _SwitchSpec(
                        "half_stage2",
                        "启用二档减仓",
                        tooltip="在首次半仓后允许再执行一次减仓",
                    ),
                    _InputSpec(
                        "half_stage2_trigger_ratio",
                        "二档触发比例",
                        "ratio",
                        tooltip="二档减仓触发位占 profit_offset 的比例（默认 0.6 = 60%）",
                        width=68,
                    ),
                    _SwitchSpec(
                        "half_pullback_close",
                        "回落至一档位也触发二档",
                        tooltip="完成一档减仓后，若价格回落到一档触发位同样触发二档减仓",
                    ),
                ),
            ),
        ),
    ),
    _CardSpec(
        title="4. 滑点、报价与执行参数",
        subtitle="控制追价容忍度、报价模式与挂单超时（标「预留」项当前引擎未参与计算）",
        collapsible=True,
        collapsed=False,
        blocks=(
            _GridBlock(
                items=(
                    _InputSpec(
                        "entry_slip_ratio",
                        "普通时段追价容忍比例",
                        "ratio",
                        tooltip="允许偏离理论触发价的最大比例，上限 = max(1, round(open_offset × 该比例))；与 OnlineTrader 一致默认 0.03",
                    ),
                    _InputSpec(
                        "chase_window_minutes",
                        "开盘追价窗口时长",
                        "decimal",
                        unit="分钟",
                        tooltip="开盘后该分钟数内使用「开盘追价容忍比例」并按主动模式报单",
                    ),
                    _InputSpec(
                        "chase_slip_ratio",
                        "开盘追价容忍比例",
                        "ratio",
                        tooltip="仅在开盘追价窗口内生效，上限 = max(1, round(open_offset × 该比例))；OnlineTrader 默认 0.05",
                    ),
                    _InputSpec(
                        "limit_fallback_ratio",
                        "限价保护偏移比例",
                        "ratio",
                        tooltip="仅用于手动限价辅助计算，策略自动下单不直接使用",
                    ),
                    _InputSpec(
                        "pending_cancel_seconds",
                        "挂单超时撤单时长",
                        "int",
                        unit="秒",
                        tooltip="活动开仓挂单超过该秒数未成交时尝试自动撤单",
                    ),
                    _InputSpec(
                        "max_quote_age_seconds",
                        "行情最大延迟",
                        "decimal",
                        unit="秒",
                        tooltip="行情时间戳距当前超过该秒数时禁止新开仓（0 = 不限制）",
                    ),
                    _SwitchSpec(
                        "no_chase_after_act",
                        "越过保护激活线后禁开",
                        tooltip="当日本时段高/低价已触及理论触发价 ± profit_offset × 激活比例时，不再追单开仓",
                    ),
                    _SwitchSpec(
                        "passive_entry_first",
                        "普通时段优先挂追价上限",
                        tooltip="非开盘追价窗口时，按追价上限价（cap）被动挂单；否则按对手价/最新价且不超过上限报单",
                    ),
                    _SwitchSpec(
                        "aggressive_mode",
                        "激进自动算量模式",
                        tooltip="仅在自动算量（下单手数 = 0）时生效：忽略全账户总预算限制，仅受单品种预算与风控阈值约束",
                    ),
                ),
            ),
        ),
    ),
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
        self.parameter_state = QLabel("当前 DSV 策略全局参数（保存至 config/trade.json）")
        self.parameter_state.setStyleSheet("color: #1e3a5f; font-weight: 600;")
        self.parameter_state.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top_layout.addWidget(self.parameter_state, 1)

        self.reset_defaults_button = QPushButton("恢复策略默认值")
        self.reset_defaults_button.setObjectName("paramSecondaryBtn")
        self.reset_defaults_button.setToolTip("按默认基线填充表单，点击「保存并生效」后写入 config/trade.json")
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

        for card_spec in _PARAMETER_CARDS:
            cards_layout.addWidget(self._build_card(card_spec))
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

    def _create_line_edit(
        self,
        spec: _InputSpec,
        card: _SectionCard,
        *,
        fallback_label: str = "",
    ) -> QLineEdit:
        edit = QLineEdit()
        edit.setObjectName("paramInput")
        edit.setFixedWidth(spec.width)
        if spec.tooltip:
            edit.setToolTip(spec.tooltip)
        edit.textChanged.connect(lambda _t, k=spec.key: self._on_value_changed(k))
        self.parameter_fields[spec.key] = edit
        self._field_types[spec.key] = spec.kind
        self._field_labels[spec.key] = spec.label or fallback_label
        self._field_cards[spec.key] = card
        return edit

    def _make_input(self, spec: _InputSpec, card: _SectionCard) -> QWidget:
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)

        lbl = QLabel(spec.label)
        lbl.setObjectName("paramFieldLabel")
        lbl.setMinimumWidth(156)
        if spec.tooltip:
            lbl.setToolTip(spec.tooltip)
        row.addWidget(lbl)

        row.addWidget(self._create_line_edit(spec, card))
        if spec.unit:
            unit_lbl = QLabel(spec.unit)
            unit_lbl.setObjectName("paramUnitLabel")
            row.addWidget(unit_lbl)
        row.addStretch(1)
        return holder

    def _make_switch(self, spec: _SwitchSpec, card: _SectionCard) -> QCheckBox:
        check = QCheckBox(spec.label)
        check.setObjectName("paramSwitch")
        if spec.tooltip:
            check.setToolTip(spec.tooltip)
        check.toggled.connect(lambda _checked: self._on_switch_toggled())
        self.parameter_switches[spec.key] = check
        self._field_types[spec.key] = "bool"
        self._field_labels[spec.key] = spec.label
        self._field_cards[spec.key] = card
        return check

    def _link_dependent(self, switch_key: str, *widgets: QWidget) -> None:
        self._switch_dependents.setdefault(switch_key, []).extend(widgets)

    def _make_switch_row(self, spec: _SwitchRowSpec, card: _SectionCard) -> QWidget:
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        check = self._make_switch(_SwitchSpec(spec.key, spec.label, spec.tooltip), card)
        row.addWidget(check)

        for item in spec.inline_items:
            if isinstance(item, _SwitchSpec):
                sub_chk = self._make_switch(item, card)
                row.addWidget(sub_chk)
                self._link_dependent(spec.key, sub_chk)
            else:
                if item.label:
                    lbl = QLabel(item.label)
                    lbl.setObjectName("paramUnitLabel")
                    row.addWidget(lbl)
                edit = self._create_line_edit(item, card, fallback_label=spec.label)
                row.addWidget(edit)
                self._link_dependent(spec.key, edit)
                if item.unit:
                    u = QLabel(item.unit)
                    u.setObjectName("paramUnitLabel")
                    row.addWidget(u)
        row.addStretch(1)
        return holder

    def _build_field(self, spec: _FieldSpec, card: _SectionCard) -> QWidget:
        if isinstance(spec, _InputSpec):
            return self._make_input(spec, card)
        if isinstance(spec, _SwitchSpec):
            return self._make_switch(spec, card)
        return self._make_switch_row(spec, card)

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

    def _build_card(self, card_spec: _CardSpec) -> _SectionCard:
        card = _SectionCard(
            card_spec.title,
            card_spec.subtitle,
            collapsible=card_spec.collapsible,
            collapsed=card_spec.collapsed,
        )
        for block in card_spec.blocks:
            if isinstance(block, _GridBlock):
                self._add_two_col_grid(card, [self._build_field(item, card) for item in block.items])
            else:
                card.body_layout.addWidget(self._build_field(block, card))
        return card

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
        # Keep baseline and dirty state intact until the caller confirms persistence succeeded (R25).
        self.set_feedback("")
        self.save_requested.emit(parsed)

    def mark_save_succeeded(
        self,
        saved_settings: dict[str, Any],
        *,
        message: str = "策略参数已保存并生效。",
    ) -> None:
        """Update baseline and clear dirty state only after persistence is confirmed."""
        self.load_settings(saved_settings)
        self.set_feedback(message, error=False)

    def mark_save_failed(self, error_message: str) -> None:
        """Keep existing baseline and user edits so the operator can retry after a save error."""
        self._refresh_dirty_state()
        self.set_feedback(error_message, error=True)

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
