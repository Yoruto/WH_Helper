"""OnlineTrader-style Add/Edit contract parameter dialog (pure input View)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
import threading
from typing import Any, Callable, Sequence

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from strategy_core.runtime import default_symbol_spec
from workbench.instrument_identity import (
    ContractIdentityError,
    PRODUCT_NAMES,
    default_active_catalog,
    default_expiry_date,
    default_tick_and_multiplier,
    filter_active_contracts,
    match_product_candidates,
    product_display_name,
    resolve_contract,
    resolve_product,
    validate_configured_contract,
    validate_iso_expiry_date,
)
from workbench.view_state import compute_symbol_metrics

MAX_CONTRACT_SUGGESTIONS = 6
_LOOKUP_DEBOUNCE_MS = 200
_NONNEG_NUM_RE = re.compile(r"(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,12})?\Z")


def _decimal_text(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _fit_dialog(dialog: QDialog, width: int, height: int) -> None:
    screen = dialog.screen()
    if screen is None:
        dialog.resize(width, height)
        return
    available = screen.availableGeometry()
    w = min(width, max(420, available.width() - 40))
    h = min(height, max(360, available.height() - 64))
    dialog.resize(w, h)
    parent = dialog.parentWidget()
    center = parent.frameGeometry().center() if parent is not None else available.center()
    dialog.move(
        max(available.left() + 10, min(center.x() - w // 2, available.right() - w - 10)),
        max(available.top() + 30, min(center.y() - h // 2, available.bottom() - h - 30)),
    )


class SymbolEditorDialog(QDialog):
    """Rich single-contract editor ported from OnlineTrader with live main-contract lookup & validation."""

    _main_lookup_done = Signal(int, str, str, str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        initial: dict[str, Any] | None = None,
        contract_id: str | None = None,
        existing_contracts: Sequence[str] | None = None,
        contract_catalog: Sequence[str] | None = None,
        main_contract_resolver: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.adding = initial is None
        self.original_contract_id = (contract_id or (str(initial.get("contract_id", "")) if initial else "")).strip()
        self._existing_contracts = {c.strip() for c in (existing_contracts or ()) if c and c.strip()}
        self._contract_catalog: tuple[str, ...] = (
            tuple(filter_active_contracts(contract_catalog))
            if contract_catalog is not None
            else default_active_catalog()
        )
        self._main_contract_resolver = main_contract_resolver
        self.result_spec: dict[str, Any] | None = None

        defaults = default_symbol_spec()
        src = dict(initial) if initial is not None else {}
        init_code = self.original_contract_id
        init_name = str(src.get("name", ""))
        init_wh6 = str(src.get("wh6_code", ""))
        init_tick = str(src.get("tick_size", "1"))
        init_mult = str(src.get("multiplier", "10"))
        init_open = str(src.get("open_offset", "20"))
        init_stop = str(src.get("stop_offset", "10"))
        init_profit = str(src.get("profit_offset", "30"))
        init_half_raw = str(src.get("half_close_ratio", defaults["half_close_ratio"]))
        try:
            init_half_pct = _decimal_text(Decimal(init_half_raw) * Decimal("100"))
        except InvalidOperation:
            init_half_pct = "40"
        init_hyst = str(src.get("hysteresis_points", defaults["hysteresis_points"]))
        init_code_new = str(src.get("code_new", ""))
        init_expiry = str(src.get("expiry_date", ""))
        init_vol = int(src.get("order_volume", defaults["order_volume"]) or 0)
        init_enabled = bool(src.get("enabled", True))

        title = "添加监控合约" if self.adding else f"编辑合约参数 - {init_code}"
        self.setWindowTitle(f"WH_Helper · {title}")
        self.setMinimumSize(460, 380)
        self.setSizeGripEnabled(True)
        self.setStyleSheet(
            "QLineEdit { min-height: 27px; padding: 2px 7px; }"
            'QLineEdit[invalid="true"] { border: 1.5px solid #c83a36; background: #fff6f6; }'
            "QPushButton { min-height: 30px; padding: 2px 14px; }"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)

        heading = QLabel("添加监控合约" if self.adding else "编辑合约参数")
        heading.setStyleSheet("font-size: 17px; font-weight: bold;")
        root.addWidget(heading)

        self._scroll_area = QScrollArea()
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setFrameShape(QScrollArea.Shape.NoFrame)
        self._scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll_area.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        body = QWidget()
        content = QVBoxLayout(body)
        content.setContentsMargins(0, 0, 8, 0)
        content.setSpacing(12)

        self.fields: dict[str, QLineEdit] = {}

        def _add_field(key: str, label: str, value: str, form: QFormLayout, placeholder: str = "") -> QLineEdit:
            edit = QLineEdit(str(value))
            edit.setObjectName("symbol_" + key)
            edit.setAccessibleName(label)
            edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            edit.setPlaceholderText(placeholder)
            self.fields[key] = edit
            form.addRow(label, edit)
            return edit

        # --- Identity Section ---
        identity = QFormLayout()
        identity.setVerticalSpacing(9)
        identity.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        _add_field(
            "code",
            "合约代码 *",
            init_code,
            identity,
            "输入品种代码/中文（如 ag、白银、y、豆油）自动匹配主连；也可直填 y2705、SHFE.ag2702",
        )

        self.contract_hint = QLabel(
            "输入品种简称或中文（如 ag、白银、豆油、y、IC）仅显示当前主连合约，点选后自动补全名称与规格。"
        )
        self.contract_hint.setWordWrap(True)
        self.contract_hint.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.contract_hint.setStyleSheet("color: #63738a;")
        identity.addRow("", self.contract_hint)

        self.suggestion_list = QListWidget()
        self.suggestion_list.setObjectName("symbol_contract_suggestions")
        self.suggestion_list.setAccessibleName("匹配合约列表")
        self.suggestion_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.suggestion_list.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.suggestion_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.suggestion_list.setStyleSheet(
            "QListWidget { border: 1px solid #d0d7e2; border-radius: 4px; background: #ffffff; }"
            "QListWidget::item { padding: 4px 8px; }"
            "QListWidget::item:hover { background: #eef4ff; }"
            "QListWidget::item:selected { background: #dbeafe; color: #172438; }"
        )
        self.suggestion_list.hide()
        identity.addRow("", self.suggestion_list)

        _add_field("name", "品种名称 *", init_name, identity, "自动补全后也可以自行修改")
        self.enabled_chk = QCheckBox("启用该合约自动开仓")
        self.enabled_chk.setChecked(init_enabled)
        identity.addRow("策略开关", self.enabled_chk)
        content.addLayout(identity)

        # --- Parameter Tabs ---
        self.parameter_tabs = QTabWidget()
        self.parameter_tabs.setAccessibleName("合约参数分类")
        offsets_page = QWidget()
        advanced_page = QWidget()
        self.parameter_tabs.addTab(offsets_page, "常用偏移")
        self.parameter_tabs.addTab(advanced_page, "进阶参数与规格")
        content.addWidget(self.parameter_tabs)
        content.addStretch(1)

        # Tab 1: 常用偏移
        offsets_form = QFormLayout(offsets_page)
        offsets_form.setVerticalSpacing(9)
        offsets_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        _add_field("open_offset", "开仓偏移（点）", init_open, offsets_form, "例如 56")
        _add_field("stop_offset", "止损偏移（点）", init_stop, offsets_form, "例如 11")
        _add_field("profit_offset", "止盈偏移（点）", init_profit, offsets_form, "例如 50")

        self.risk_preview_label = QLabel()
        self.risk_preview_label.setWordWrap(True)
        self.risk_preview_label.setStyleSheet(
            "color: #334155; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 4px; padding: 6px 8px;"
        )
        offsets_form.addRow("风险预览", self.risk_preview_label)

        # Tab 2: 进阶参数与规格
        advanced_form = QFormLayout(advanced_page)
        advanced_form.setVerticalSpacing(9)
        advanced_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        vol_widget = QWidget()
        vol_row = QHBoxLayout(vol_widget)
        vol_row.setContentsMargins(0, 0, 0, 0)
        self.volume_mode = QComboBox()
        self.volume_mode.setAccessibleName("下单方式")
        self.volume_mode.addItems(["自动计算手数", "固定手数"])
        self.volume_input = QLineEdit("1" if init_vol == 0 else str(init_vol))
        self.volume_input.setObjectName("symbol_order_volume")
        self.volume_input.setAccessibleName("固定手数")
        self.volume_input.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.fields["order_volume"] = self.volume_input
        vol_row.addWidget(self.volume_mode)
        vol_row.addWidget(self.volume_input)
        vol_row.addWidget(QLabel("手"))
        advanced_form.addRow("下单手数", vol_widget)

        self.volume_mode.currentIndexChanged.connect(lambda idx: self.volume_input.setEnabled(idx == 1))
        self.volume_mode.setCurrentIndex(0 if init_vol == 0 else 1)
        self.volume_input.setEnabled(self.volume_mode.currentIndex() == 1)

        _add_field("half_close_ratio", "半仓比例（%）", init_half_pct, advanced_form, "0~100，例如 40 表示 0.4")
        _add_field("hysteresis_points", "滞回点（0=用止损）", init_hyst, advanced_form, "0")
        _add_field("code_new", "候选换月合约", init_code_new, advanced_form, "选填，例如 y2709 或 DCE.y2709")
        _add_field("wh6_code", "WH6 合约代码", init_wh6, advanced_form, "留空自动提取，如 y2705")
        _add_field("tick_size", "最小变动价位", init_tick, advanced_form, "识别合约后自动补全，可修改")
        _add_field("multiplier", "合约乘数", init_mult, advanced_form, "识别合约后自动补全，可修改")
        _add_field(
            "expiry_date",
            "到期日期",
            init_expiry,
            advanced_form,
            "YYYY-MM-DD，识别合约后自动填充，可按交易所公告修改",
        )

        self._scroll_area.setWidget(body)
        root.addWidget(self._scroll_area, 1)

        # --- Error label & fixed footer ---
        self.error_label = QLabel()
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #b42318; font-weight: 600;")
        self.error_label.hide()
        root.addWidget(self.error_label)

        footer = QWidget()
        footer.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        actions = QHBoxLayout(footer)
        actions.setContentsMargins(0, 4, 0, 0)
        self.save_note = QLabel("确认后立即写入 config/symbols.json。")
        self.save_note.setWordWrap(True)
        self.save_note.setStyleSheet("color: #63738a;")
        actions.addWidget(self.save_note, 1)

        self.cancel_button = QPushButton("取消")
        self.cancel_button.setAutoDefault(False)
        self.confirm_button = QPushButton("添加合约" if self.adding else "保存修改")
        self.confirm_button.setDefault(True)
        self.confirm_button.setStyleSheet("background: #245bcb; color: white; font-weight: 600;")
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.confirm_button)
        root.addWidget(footer)

        # --- State & Signals ---
        self._auto_name = ""
        self._auto_wh6 = ""
        self._auto_tick = ""
        self._auto_mult = ""
        self._auto_expiry = ""
        self._suggestion_codes: list[str] = []
        self._lookup_seq = 0
        self._pending_lookup_product = ""
        self._closed = False
        self._lookup_timer = QTimer(self)
        self._lookup_timer.setSingleShot(True)
        self._lookup_timer.setInterval(_LOOKUP_DEBOUNCE_MS)
        self._lookup_timer.timeout.connect(self._start_main_contract_lookup)
        self._main_lookup_done.connect(self._on_main_lookup_done)

        self.cancel_button.clicked.connect(self.reject)
        self.confirm_button.clicked.connect(self.validate_and_accept)
        self.suggestion_list.itemClicked.connect(self._on_suggestion_selected)
        self.suggestion_list.itemActivated.connect(self._on_suggestion_selected)
        self.fields["code"].textChanged.connect(self._on_code_changed)
        self.fields["code"].textEdited.connect(self._refresh_contract_suggestions)
        self.fields["code"].editingFinished.connect(self._normalize_contract)
        for key in ("open_offset", "stop_offset", "profit_offset", "tick_size", "multiplier"):
            self.fields[key].textChanged.connect(self._update_risk_preview)

        self._sync_contract(initial_load=True)
        self._update_risk_preview()
        _fit_dialog(self, 620, 620)
        self.fields["code" if self.adding else "open_offset"].setFocus()

    def done(self, result: int) -> None:
        self._closed = True
        self._lookup_seq += 1
        self._pending_lookup_product = ""
        self._lookup_timer.stop()
        super().done(result)

    def _set_suggestions(self, matches: Sequence[str], *, is_main: bool = False) -> None:
        codes = list(matches[:MAX_CONTRACT_SUGGESTIONS])
        self._suggestion_codes = codes
        self.suggestion_list.clear()
        for code in codes:
            base_key = re.sub(r"\d+$", "", code)
            product = PRODUCT_NAMES.get(base_key, "")
            suffix = "（主连）" if is_main else ""
            label = f"{code}  ·  {product}{suffix}" if product else f"{code}{suffix}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, code)
            self.suggestion_list.addItem(item)
        if codes:
            row_h = self.suggestion_list.sizeHintForRow(0)
            if row_h <= 0:
                row_h = 28
            self.suggestion_list.setFixedHeight(row_h * min(len(codes), MAX_CONTRACT_SUGGESTIONS) + 6)
            self.suggestion_list.show()
        else:
            self.suggestion_list.hide()

    def _on_code_changed(self, _text: str) -> None:
        self._sync_contract(initial_load=False)

    def _on_suggestion_selected(self, item: QListWidgetItem | None) -> None:
        if item is None:
            return
        self._lookup_seq += 1
        self._pending_lookup_product = ""
        self._lookup_timer.stop()
        code = str(item.data(Qt.ItemDataRole.UserRole) or item.text())
        self._set_suggestions(())
        self.fields["code"].setText(code)
        self._sync_contract(initial_load=False)

    def _resolve_target_product(self, cleaned: str) -> tuple[tuple[str, str] | None, str]:
        """Classify partial input into a unique product or a user-facing guidance message."""
        product = resolve_product(cleaned)
        if product is not None:
            return product, ""
        _, dot, tail = cleaned.partition(".")
        body = tail if dot else cleaned
        raw_prefix = body.rstrip("0123456789")
        num_part = body[len(raw_prefix) :]
        if num_part and raw_prefix and resolve_product(cleaned[: len(cleaned) - len(num_part)]) is not None:
            return None, f"继续输入完整月份（如 {raw_prefix}2705），或删除数字以查询主连合约。"
        candidates = match_product_candidates(cleaned, limit=MAX_CONTRACT_SUGGESTIONS)
        if len(candidates) == 1:
            return candidates[0], ""
        if len(candidates) > 1:
            return None, "匹配到多个品种，请输入更完整的简称或中文名称（如 ag、白银、豆油、y）。"
        return None, "未匹配到内置品种，请直接输入带月份的完整合约代码（例如 SHFE.ag2702 或 ag2702）。"

    def _refresh_contract_suggestions(self, text: str) -> None:
        self._lookup_seq += 1
        self._pending_lookup_product = ""
        self._lookup_timer.stop()

        cleaned = text.strip()
        if not cleaned:
            self._set_suggestions(())
            self.contract_hint.setText(
                "输入品种简称或中文（如 ag、白银、豆油、y、IC）仅显示当前主连合约，点选后自动补全名称与规格。"
            )
            return
        try:
            resolve_contract(cleaned)
        except ContractIdentityError:
            pass
        else:
            self._set_suggestions(())
            return

        product, hint_msg = self._resolve_target_product(cleaned)
        if product is None:
            self._set_suggestions(())
            self.contract_hint.setText(hint_msg)
            return

        exchange, prod_code = product
        product_key = f"{exchange}.{prod_code}"
        disp = PRODUCT_NAMES.get(product_key, prod_code)
        if self._main_contract_resolver is None:
            self._set_suggestions(())
            self.contract_hint.setText(
                f"当前未启用主连查询，请直接输入 {disp}({product_key}) 带月份的完整合约代码（如 {prod_code}2705）。"
            )
            return

        self._set_suggestions(())
        self._pending_lookup_product = product_key
        self.contract_hint.setText(f"正在查询 {disp}({product_key}) 当前主连合约…")
        self._lookup_timer.start()

    def _start_main_contract_lookup(self) -> None:
        if self._closed or self._main_contract_resolver is None:
            return
        product_key = self._pending_lookup_product
        seq = self._lookup_seq
        resolver = self._main_contract_resolver
        if not product_key:
            return

        def _worker() -> None:
            resolved_cid = ""
            error_msg = ""
            try:
                raw_cid = resolver(product_key)
                resolved_cid = resolve_contract(raw_cid) if raw_cid else ""
                if not resolved_cid:
                    error_msg = "未返回有效主力合约"
            except Exception as exc:
                error_msg = str(exc)
            if self._closed:
                return
            try:
                self._main_lookup_done.emit(seq, product_key, resolved_cid, error_msg)
            except RuntimeError:
                pass

        threading.Thread(target=_worker, daemon=True, name=f"main-contract-{product_key}").start()

    def _on_main_lookup_done(self, seq: int, product_key: str, contract_id: str, error_msg: str) -> None:
        del error_msg
        if self._closed or seq != self._lookup_seq or product_key != self._pending_lookup_product:
            return
        prod_code = product_key.split(".", 1)[-1]
        disp = PRODUCT_NAMES.get(product_key, prod_code)
        if contract_id:
            self._set_suggestions((contract_id,), is_main=True)
            self.contract_hint.setText(
                f"已匹配主连合约：{contract_id}" + (f"（{disp}）" if disp else "") + "，点击下方选项即可选中。"
            )
        else:
            self._set_suggestions(())
            self.contract_hint.setText(
                f"未能获取 {disp}({product_key}) 当前主连合约，请稍后重试或直接输入完整合约代码（如 {prod_code}2705）。"
            )

    def _sync_contract(self, *, initial_load: bool = False) -> str | None:
        raw = self.fields["code"].text().strip()
        if not raw:
            return None
        try:
            code = resolve_contract(raw)
        except ContractIdentityError:
            return None

        disp_name = product_display_name(code)
        self.contract_hint.setText(f"已识别：{code}" + (f"  ·  {disp_name}" if disp_name else ""))

        if disp_name:
            cur_name = self.fields["name"].text().strip()
            if cur_name in ("", self._auto_name):
                self.fields["name"].setText(disp_name)
            self._auto_name = disp_name

        wh6 = code.split(".", 1)[-1]
        cur_wh6 = self.fields["wh6_code"].text().strip()
        if cur_wh6 in ("", self._auto_wh6):
            self.fields["wh6_code"].setText(wh6)
        self._auto_wh6 = wh6

        spec = default_tick_and_multiplier(code)
        if spec is not None:
            tick_def, mult_def = spec
            if not initial_load or self.adding:
                cur_tick = self.fields["tick_size"].text().strip()
                if cur_tick in ("", "1", self._auto_tick):
                    self.fields["tick_size"].setText(tick_def)
                cur_mult = self.fields["multiplier"].text().strip()
                if cur_mult in ("", "10", self._auto_mult):
                    self.fields["multiplier"].setText(mult_def)
            self._auto_tick, self._auto_mult = tick_def, mult_def

        exp_def = default_expiry_date(code)
        if exp_def is not None:
            cur_exp = self.fields["expiry_date"].text().strip()
            if (not initial_load or self.adding or not cur_exp) and cur_exp in ("", self._auto_expiry):
                self.fields["expiry_date"].setText(exp_def)
            self._auto_expiry = exp_def

        self._update_risk_preview()
        return code

    def _normalize_contract(self) -> None:
        raw = self.fields["code"].text().strip()
        if not raw:
            return
        try:
            resolved = resolve_contract(raw)
        except ContractIdentityError:
            return
        if resolved != raw:
            self.fields["code"].setText(resolved)

    def _update_risk_preview(self) -> None:
        probe = {
            "open_offset": self.fields["open_offset"].text().strip() or "0",
            "stop_offset": self.fields["stop_offset"].text().strip() or "0",
            "profit_offset": self.fields["profit_offset"].text().strip() or "0",
            "tick_size": self.fields["tick_size"].text().strip() or "1",
            "multiplier": self.fields["multiplier"].text().strip() or "10",
        }
        try:
            _, summary = compute_symbol_metrics(probe)
            self.risk_preview_label.setText(summary)
        except Exception:
            self.risk_preview_label.setText("填写有效偏移、最小变动价位和合约乘数后显示风险预览")

    @staticmethod
    def _set_invalid(widget: QLineEdit, invalid: bool) -> None:
        if bool(widget.property("invalid")) == invalid:
            return
        widget.setProperty("invalid", invalid)
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _fail(self, key: str, message: str) -> bool:
        self.error_label.setText(message)
        self.error_label.show()
        widget = self.fields.get(key, self.fields["code"])
        for idx in range(self.parameter_tabs.count()):
            tab_widget = self.parameter_tabs.widget(idx)
            if tab_widget is not None and tab_widget.isAncestorOf(widget):
                self.parameter_tabs.setCurrentIndex(idx)
                break
        self._set_invalid(widget, True)
        widget.setFocus()
        widget.selectAll()
        self._scroll_area.ensureWidgetVisible(widget)
        return False

    def _validate_decimal(self, key: str, label: str, *, positive: bool = False) -> str | None:
        raw = self.fields[key].text().strip()
        if not _NONNEG_NUM_RE.fullmatch(raw):
            self._fail(key, f"{label}请填写有效的非负数字。")
            return None
        try:
            val = Decimal(raw)
        except InvalidOperation:
            self._fail(key, f"{label}数字格式无效。")
            return None
        if positive and val <= 0:
            self._fail(key, f"{label}必须大于 0。")
            return None
        return _decimal_text(val)

    def validate_and_accept(self) -> bool:
        for widget in self.fields.values():
            self._set_invalid(widget, False)
        self.error_label.hide()

        self._sync_contract(initial_load=False)
        raw_code = self.fields["code"].text().strip()
        try:
            cid = validate_configured_contract(raw_code)
        except ContractIdentityError as exc:
            return self._fail("code", exc.message)

        if cid != self.original_contract_id and cid in self._existing_contracts:
            return self._fail("code", f"合约 {cid} 已在监控列表中，请选中原品种后编辑。")

        name = self.fields["name"].text().strip()
        if not name:
            return self._fail("name", "请填写品种名称。")

        open_off = self._validate_decimal("open_offset", "开仓偏移")
        if open_off is None:
            return False
        stop_off = self._validate_decimal("stop_offset", "止损偏移")
        if stop_off is None:
            return False
        profit_off = self._validate_decimal("profit_offset", "止盈偏移")
        if profit_off is None:
            return False
        hyst = self._validate_decimal("hysteresis_points", "滞回点")
        if hyst is None:
            return False
        tick_size = self._validate_decimal("tick_size", "最小变动价位", positive=True)
        if tick_size is None:
            return False
        multiplier = self._validate_decimal("multiplier", "合约乘数", positive=True)
        if multiplier is None:
            return False

        if self.volume_mode.currentIndex() == 0:
            order_volume = 0
        else:
            vol_text = self.volume_input.text().strip()
            if not re.fullmatch(r"[1-9][0-9]{0,5}", vol_text):
                return self._fail("order_volume", "固定手数请填写大于等于 1 的整数；自动算量请选“自动计算手数”。")
            order_volume = int(vol_text)

        half_pct_text = self._validate_decimal("half_close_ratio", "半仓比例")
        if half_pct_text is None:
            return False
        half_pct = Decimal(half_pct_text)
        if half_pct > 100:
            return self._fail("half_close_ratio", "半仓比例请填写 0～100 之间的百分数。")
        half_ratio = _decimal_text(half_pct / Decimal("100"))

        raw_code_new = self.fields["code_new"].text().strip()
        code_new = ""
        if raw_code_new:
            try:
                code_new = validate_configured_contract(raw_code_new)
            except ContractIdentityError as exc:
                return self._fail("code_new", f"候选换月合约无效：{exc.message}")

        raw_expiry = self.fields["expiry_date"].text().strip()
        expiry_date = ""
        if raw_expiry:
            validated_expiry = validate_iso_expiry_date(raw_expiry)
            if validated_expiry is None:
                return self._fail("expiry_date", "到期日期请填写有效的 YYYY-MM-DD 格式（例如 2027-05-19）。")
            expiry_date = validated_expiry

        wh6_code = self.fields["wh6_code"].text().strip() or cid.split(".", 1)[-1]
        spec: dict[str, Any] = {
            "name": name,
            "contract_id": cid,
            "wh6_code": wh6_code,
            "enabled": self.enabled_chk.isChecked(),
            "tick_size": tick_size,
            "multiplier": multiplier,
            "open_offset": open_off,
            "stop_offset": stop_off,
            "profit_offset": profit_off,
            "half_close_ratio": half_ratio,
            "hysteresis_points": hyst,
            "order_volume": order_volume,
        }
        if code_new:
            spec["code_new"] = code_new
        if expiry_date:
            spec["expiry_date"] = expiry_date
        self.result_spec = spec
        self.accept()
        return True


def open_symbol_dialog(
    parent: QWidget,
    *,
    initial: dict[str, Any] | None = None,
    contract_id: str | None = None,
    existing_contracts: Sequence[str] | None = None,
    contract_catalog: Sequence[str] | None = None,
    main_contract_resolver: Callable[[str], str] | None = None,
) -> dict[str, Any] | None:
    """Open the OnlineTrader-style add/edit contract dialog and return normalized spec or None."""
    dlg = SymbolEditorDialog(
        parent,
        initial=initial,
        contract_id=contract_id,
        existing_contracts=existing_contracts,
        contract_catalog=contract_catalog,
        main_contract_resolver=main_contract_resolver,
    )
    if dlg.exec() != QDialog.DialogCode.Accepted:
        return None
    return dlg.result_spec
