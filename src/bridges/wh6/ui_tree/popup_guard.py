"""Three-way popup classification, modal blocking detection, and safe dismissal for WH6."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from bridges.wh6.ui_tree.schema import PopupCategory, PopupRule, WH6UIMap


@dataclass(frozen=True)
class DialogObservation:
    """Captured metadata for a visible popup/dialog window."""

    hwnd: int
    title: str
    class_name: str
    body_texts: tuple[str, ...] = ()
    buttons: dict[str, int] = field(default_factory=dict)
    is_modal_blocking: bool = False


@dataclass(frozen=True)
class PopupDecision:
    """Action decision for a classified popup window."""

    category: PopupCategory
    rule_name: str | None
    action: str  # DISMISS | LEAVE_FOR_CONFIRM | BLOCK_AND_ALERT
    dismiss_button: str | None = None
    reason: str = ""
    dismissed: bool | None = None


_HIGH_SPECIFICITY_SAFE_RULES = frozenset({"safe_cancel_already_terminal"})
_FATAL_CRITICAL_KEYWORDS = (
    "资金不足",
    "可用资金不足",
    "保证金不足",
    "连接断开",
    "网络断开",
    "强平",
    "异地登录",
    "登录失效",
    "会话超时",
)


def classify_popup(
    obs: DialogObservation,
    rules: tuple[PopupRule, ...],
) -> PopupDecision:
    """Classify an observed dialog using WH6UIMap popup rules."""
    title = obs.title.strip()
    body_joined = " | ".join(obs.body_texts)
    combined = f"{title} | {body_joined}"

    # High-specificity benign terminal notices (e.g. "撤单失败: 该委托已全部成交，不能进行撤单操作")
    # must not be shadowed by broad "失败" keywords in critical_trading_alert, unless a fatal risk keyword is present.
    if not any(k in combined for k in _FATAL_CRITICAL_KEYWORDS):
        for rule in rules:
            if rule.category == PopupCategory.SAFE_DISMISS and rule.name in _HIGH_SPECIFICITY_SAFE_RULES:
                if any(k in title for k in rule.title_keywords) or any(k in body_joined for k in rule.body_keywords):
                    btn = next((b for b in rule.dismiss_buttons if b in obs.buttons), None)
                    if obs.buttons and btn is None and not rule.allow_wm_close:
                        continue
                    return PopupDecision(
                        category=PopupCategory.SAFE_DISMISS,
                        rule_name=rule.name,
                        action="DISMISS",
                        dismiss_button=btn,
                        reason=f"命中可自动关闭提示弹窗规则 '{rule.name}': {title}",
                    )

    for rule in rules:
        if rule.category == PopupCategory.CRITICAL_ALERT:
            if any(k in title for k in rule.title_keywords) or any(k in body_joined for k in rule.body_keywords):
                return PopupDecision(
                    category=PopupCategory.CRITICAL_ALERT,
                    rule_name=rule.name,
                    action="BLOCK_AND_ALERT",
                    reason=f"命中重要告警弹窗规则 '{rule.name}': {title} | {body_joined}",
                )

    for rule in rules:
        if rule.category == PopupCategory.EXPECTED_CONFIRM:
            if any(k in title for k in rule.title_keywords):
                return PopupDecision(
                    category=PopupCategory.EXPECTED_CONFIRM,
                    rule_name=rule.name,
                    action="LEAVE_FOR_CONFIRM",
                    reason=f"检测到预期的交易确认弹窗: {title}",
                )

    for rule in rules:
        if rule.category == PopupCategory.SAFE_DISMISS:
            if any(k in title for k in rule.title_keywords) or any(k in body_joined for k in rule.body_keywords):
                btn = next((b for b in rule.dismiss_buttons if b in obs.buttons), None)
                if obs.buttons and btn is None and not rule.allow_wm_close:
                    # Only non-confirming buttons are allowed; never auto-click an unapproved button (e.g. '确定').
                    continue
                return PopupDecision(
                    category=PopupCategory.SAFE_DISMISS,
                    rule_name=rule.name,
                    action="DISMISS",
                    dismiss_button=btn,
                    reason=f"命中可自动关闭提示弹窗规则 '{rule.name}': {title}",
                )

    return PopupDecision(
        category=PopupCategory.UNKNOWN,
        rule_name=None,
        action="BLOCK_AND_ALERT",
        reason=f"检测到未识别弹窗: 窗口类={obs.class_name}, 标题={title}",
    )


class PopupGuard:
    """Scan and handle unexpected popups before UI navigation or execution."""

    def __init__(
        self,
        ui_map: WH6UIMap,
        *,
        dismiss_fn: Callable[[DialogObservation, str | None], bool] | None = None,
    ) -> None:
        self.ui_map = ui_map
        self._dismiss_fn = dismiss_fn

    def sweep(
        self,
        dialogs: list[DialogObservation],
        *,
        allow_expected_confirm: bool = False,
    ) -> list[PopupDecision]:
        """Evaluate visible dialogs; dismiss safe tips and return any blocking/alert decisions."""
        decisions: list[PopupDecision] = []
        for dlg in dialogs:
            dec = classify_popup(dlg, self.ui_map.popup_rules)
            if dec.category == PopupCategory.SAFE_DISMISS:
                dismissed_ok: bool | None = None
                if self._dismiss_fn is not None:
                    res = self._dismiss_fn(dlg, dec.dismiss_button)
                    dismissed_ok = True if res is None else bool(res)
                if dismissed_ok is False:
                    decisions.append(
                        PopupDecision(
                            category=PopupCategory.SAFE_DISMISS,
                            rule_name=dec.rule_name,
                            action="BLOCK_AND_ALERT",
                            dismiss_button=dec.dismiss_button,
                            reason=f"安全弹窗关闭失败 '{dec.rule_name}': {dlg.title}",
                            dismissed=False,
                        )
                    )
                else:
                    decisions.append(
                        PopupDecision(
                            category=dec.category,
                            rule_name=dec.rule_name,
                            action=dec.action,
                            dismiss_button=dec.dismiss_button,
                            reason=dec.reason,
                            dismissed=dismissed_ok,
                        )
                    )
                continue
            if dec.category == PopupCategory.EXPECTED_CONFIRM:
                if allow_expected_confirm:
                    decisions.append(dec)
                else:
                    decisions.append(
                        PopupDecision(
                            category=PopupCategory.EXPECTED_CONFIRM,
                            rule_name=dec.rule_name,
                            action="BLOCK_AND_ALERT",
                            reason=f"非预期状态下出现残留交易确认弹窗: {dlg.title}",
                        )
                    )
                continue
            decisions.append(dec)
        return decisions

    @staticmethod
    def has_blocking_alert(decisions: list[PopupDecision]) -> PopupDecision | None:
        for dec in decisions:
            if dec.action == "BLOCK_AND_ALERT":
                return dec
        return None
