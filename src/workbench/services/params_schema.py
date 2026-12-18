"""Pure-Python validation, diffing, and dependency rules for DSV strategy parameters (zero Qt)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping


class ParamValidationError(ValueError):
    """Raised when a strategy parameter input fails validation."""

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key


def parse_trade_field(key: str, raw: str, *, kind: str, label: str) -> Any:
    """Parse and validate a single raw text field according to its schema kind."""
    text = raw.strip()
    if kind == "int":
        try:
            val = int(text)
        except ValueError:
            raise ParamValidationError(key, f"「{label}」必须为非负整数") from None
        if val < 0:
            raise ParamValidationError(key, f"「{label}」不能为负数")
        return val
    if kind in {"decimal", "ratio"}:
        try:
            dec = Decimal(text)
        except (InvalidOperation, ValueError):
            raise ParamValidationError(key, f"「{label}」必须为有效数字") from None
        if not dec.is_finite() or dec < 0:
            raise ParamValidationError(key, f"「{label}」必须为非负数字")
        if kind == "ratio" and dec > 1:
            raise ParamValidationError(key, f"「{label}」为比例值，必须在 0 到 1 之间")
        return format(dec.normalize(), "f") if dec != 0 else "0"
    return text


def validate_trade_settings(
    *,
    raw_fields: Mapping[str, str],
    raw_switches: Mapping[str, bool],
    field_types: Mapping[str, str],
    field_labels: Mapping[str, str],
    baseline: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate all parameter inputs and return a clean merged trade settings dictionary."""
    result = dict(baseline)
    for key, raw in raw_fields.items():
        result[key] = parse_trade_field(
            key,
            raw,
            kind=field_types[key],
            label=field_labels[key],
        )
    for key, checked in raw_switches.items():
        result[key] = bool(checked)
    return result


def diff_trade_settings(
    *,
    raw_fields: Mapping[str, str],
    raw_switches: Mapping[str, bool],
    baseline: Mapping[str, Any],
) -> list[str]:
    """Return keys whose current UI value differs from the saved baseline."""
    changed: list[str] = []
    for key, raw in raw_fields.items():
        base_val = baseline.get(key, "")
        if raw.strip() != str(base_val):
            changed.append(key)
    for key, checked in raw_switches.items():
        if bool(checked) != bool(baseline.get(key, False)):
            changed.append(key)
    return changed


def compute_dependent_enabled_map(switches: Mapping[str, bool]) -> dict[str, bool]:
    """Compute special cross-switch dependent field enablement flags."""
    overrides: dict[str, bool] = {}
    if "half_close_enabled" in switches and "half_stage2" in switches:
        overrides["half_stage2_trigger_ratio"] = bool(
            switches["half_close_enabled"] and switches["half_stage2"]
        )
    if "first_minute_jump_block_enabled" in switches and "first_minute_hysteresis_enabled" in switches:
        overrides["first_minute_observation_seconds"] = bool(
            switches["first_minute_jump_block_enabled"] or switches["first_minute_hysteresis_enabled"]
        )
    return overrides
