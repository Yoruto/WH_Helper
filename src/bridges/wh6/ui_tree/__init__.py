"""WH6 UI Space Tree, screen classifier, popup guard, and router."""

from bridges.wh6.ui_tree.classifier import ScreenClassifier, VisibleWindowSnapshot
from bridges.wh6.ui_tree.popup_guard import (
    FORBIDDEN_DIALOG_BUTTON_KEYWORDS,
    NON_TRADING_DIALOG_BLOCKLIST_KEYWORDS,
    SAFE_NON_TRADING_DISMISS_BUTTONS,
    DialogObservation,
    PopupDecision,
    PopupGuard,
    classify_popup,
    evaluate_safe_non_trading_dismiss,
)
from bridges.wh6.ui_tree.router import UIRouter
from bridges.wh6.ui_tree.schema import (
    ControlSpec,
    PopupCategory,
    PopupRule,
    ScreenNode,
    UITransition,
    WH6UIMap,
    load_ui_map,
)
from bridges.wh6.ui_tree.win32_adapter import (
    collect_dialogs,
    collect_visible_windows,
    dismiss_dialog,
    execute_ui_transition,
)

__all__ = [
    "ControlSpec",
    "DialogObservation",
    "FORBIDDEN_DIALOG_BUTTON_KEYWORDS",
    "NON_TRADING_DIALOG_BLOCKLIST_KEYWORDS",
    "PopupCategory",
    "PopupDecision",
    "PopupGuard",
    "PopupRule",
    "SAFE_NON_TRADING_DISMISS_BUTTONS",
    "ScreenClassifier",
    "ScreenNode",
    "UIRouter",
    "UITransition",
    "VisibleWindowSnapshot",
    "WH6UIMap",
    "classify_popup",
    "collect_dialogs",
    "collect_visible_windows",
    "dismiss_dialog",
    "evaluate_safe_non_trading_dismiss",
    "execute_ui_transition",
    "load_ui_map",
]
