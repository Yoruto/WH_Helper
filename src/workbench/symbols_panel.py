"""Contract parameter dialog & helper calculations for DSV symbol offsets."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QMessageBox,
    QSpinBox,
    QWidget,
)

from strategy_core.runtime import default_symbol_spec


def compute_symbol_metrics(spec: dict[str, Any]) -> tuple[str, str]:
    """Return (geometry_limit_text, risk_summary_text) for display in UI."""
    try:
        open_off = Decimal(str(spec.get("open_offset", "0")))
        stop_off = Decimal(str(spec.get("stop_offset", "0")))
        profit_off = Decimal(str(spec.get("profit_offset", "0")))
        mult = Decimal(str(spec.get("multiplier", "1")))
        vol = int(spec.get("order_volume", 1) or 1)
    except (InvalidOperation, ValueError, TypeError):
        return "--", "参数格式无效"

    geom = 2 * open_off - stop_off
    loss_yuan = stop_off * mult * vol
    profit_yuan = profit_off * mult * vol
    geom_text = f"{geom.normalize():f}" if geom > 0 else "--"
    summary = (
        f"几何上限(2O-S)={geom_text} | 单次止损={loss_yuan:,.1f}元 | "
        f"单次止盈={profit_yuan:,.1f}元 | 80%保护激活=+{(profit_off * Decimal('0.8')).normalize():f}"
    )
    return geom_text, summary


def open_symbol_dialog(
    parent: QWidget,
    *,
    initial: dict[str, Any] | None = None,
    contract_id: str | None = None,
) -> dict[str, Any] | None:
    """Open an add/edit contract parameter dialog and return normalized spec or None."""
    editing = initial is not None
    dlg = QDialog(parent)
    dlg.setWindowTitle(f"编辑合约参数 - {contract_id}" if editing else "添加策略监控合约")
    form = QFormLayout(dlg)

    name_edit = QLineEdit(str(initial.get("name", "")) if initial else "")
    contract_edit = QLineEdit(contract_id or "")
    contract_edit.setPlaceholderText("例如 SHFE.au2702 / DCE.p2701")
    if editing:
        contract_edit.setReadOnly(True)
    wh6_edit = QLineEdit(str(initial.get("wh6_code", "")) if initial else "")
    wh6_edit.setPlaceholderText("留空自动提取，如 au2702")
    tick_edit = QLineEdit(str(initial.get("tick_size", "1")) if initial else "1")
    mult_edit = QLineEdit(str(initial.get("multiplier", "10")) if initial else "10")
    defaults = default_symbol_spec()
    vol_spin = QSpinBox()
    vol_spin.setRange(0, 100)
    vol_spin.setSpecialValueText("0 (按风险比例自动算量)")
    vol_spin.setValue(int(initial.get("order_volume", defaults["order_volume"])) if initial else int(defaults["order_volume"]))
    open_edit = QLineEdit(str(initial.get("open_offset", "20")) if initial else "20")
    stop_edit = QLineEdit(str(initial.get("stop_offset", "10")) if initial else "10")
    profit_edit = QLineEdit(str(initial.get("profit_offset", "30")) if initial else "30")
    half_edit = QLineEdit(str(initial.get("half_close_ratio", defaults["half_close_ratio"])) if initial else str(defaults["half_close_ratio"]))
    hyst_edit = QLineEdit(str(initial.get("hysteresis_points", defaults["hysteresis_points"])) if initial else str(defaults["hysteresis_points"]))
    enabled_chk = QCheckBox("启用开仓")
    enabled_chk.setChecked(bool(initial.get("enabled", True)) if initial else True)

    form.addRow("品种名称:", name_edit)
    form.addRow("标准合约 (contract_id):", contract_edit)
    form.addRow("WH6 合约代码 (wh6_code):", wh6_edit)
    form.addRow("最小变动价位:", tick_edit)
    form.addRow("合约乘数:", mult_edit)
    form.addRow("固定手数 (0=自动):", vol_spin)
    form.addRow("开仓偏移 (open_offset):", open_edit)
    form.addRow("止损偏移 (stop_offset):", stop_edit)
    form.addRow("止盈偏移 (profit_offset):", profit_edit)
    form.addRow("半仓减仓比例:", half_edit)
    form.addRow("滞回点数 (0=用止损):", hyst_edit)
    form.addRow("策略开关:", enabled_chk)

    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
    )
    buttons.accepted.connect(dlg.accept)
    buttons.rejected.connect(dlg.reject)
    form.addRow(buttons)

    if dlg.exec() != QDialog.DialogCode.Accepted:
        return None
    cid = contract_edit.text().strip()
    if not cid:
        QMessageBox.warning(parent, "参数无效", "标准合约不能为空")
        return None
    wh6_code = wh6_edit.text().strip() or cid.split(".", 1)[-1]
    return {
        "name": name_edit.text().strip() or cid,
        "contract_id": cid,
        "wh6_code": wh6_code,
        "enabled": enabled_chk.isChecked(),
        "tick_size": tick_edit.text().strip() or "1",
        "multiplier": mult_edit.text().strip() or "10",
        "open_offset": open_edit.text().strip() or "20",
        "stop_offset": stop_edit.text().strip() or "10",
        "profit_offset": profit_edit.text().strip() or "30",
        "half_close_ratio": half_edit.text().strip() or str(defaults["half_close_ratio"]),
        "hysteresis_points": hyst_edit.text().strip() or str(defaults["hysteresis_points"]),
        "order_volume": vol_spin.value(),
    }
