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


def classify_popup(
    obs: DialogObservation,
    rules: tuple[PopupRule, ...],
) -> PopupDecision:
    """Classify an observed dialog using WH6UIMap popup rules."""
    title = obs.title.strip()
    body_joined = " | ".join(obs.body_texts)

    for rule in rules:
        if rule.category == PopupCategory.CRITICAL_ALERT:
            if any(k in title for k in rule.title_keywords) or any(
                k in body_joined for k in rule.body_keywords
            ):
                return PopupDecision(
                    category=PopupCategory.CRITICAL_ALERT,
                    rule_name=rule.name,
                    action="BLOCK_AND_ALERT",
                    reason=f"Critical alert matched rule '{rule.name}': {title} | {body_joined}",
                )

    for rule in rules:
        if rule.category == PopupCategory.EXPECTED_CONFIRM:
            if any(k in title for k in rule.title_keywords):
                return PopupDecision(
                    category=PopupCategory.EXPECTED_CONFIRM,
                    rule_name=rule.name,
                    action="LEAVE_FOR_CONFIRM",
                    reason=f"Expected confirmation dialog: {title}",
                )

    for rule in rules:
        if rule.category == PopupCategory.SAFE_DISMISS:
            if any(k in title for k in rule.title_keywords) or any(
                k in body_joined for k in rule.body_keywords
            ):
                btn = next((b for b in rule.dismiss_buttons if b in obs.buttons), None)
                return PopupDecision(
                    category=PopupCategory.SAFE_DISMISS,
                    rule_name=rule.name,
                    action="DISMISS",
                    dismiss_button=btn,
                    reason=f"Safe dismissible popup matched '{rule.name}': {title}",
                )

    return PopupDecision(
        category=PopupCategory.UNKNOWN,
        rule_name=None,
        action="BLOCK_AND_ALERT",
        reason=f"Unknown popup encountered: class={obs.class_name}, title={title}",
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
                if self._dismiss_fn is not None:
                    self._dismiss_fn(dlg, dec.dismiss_button)
                decisions.append(dec)
                continue
            if dec.category == PopupCategory.EXPECTED_CONFIRM and allow_expected_confirm:
                decisions.append(dec)
                continue
            decisions.append(dec)
        return decisions

    @staticmethod
    def has_blocking_alert(decisions: list[PopupDecision]) -> PopupDecision | None:
        for dec in decisions:
            if dec.action == "BLOCK_AND_ALERT":
                return dec
        return None
