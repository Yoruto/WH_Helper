"""WH6 UI Space Tree, screen classifier, popup guard, and router."""

from bridges.wh6.ui_tree.classifier import ScreenClassifier, VisibleWindowSnapshot
from bridges.wh6.ui_tree.popup_guard import (
    DialogObservation,
    PopupDecision,
    PopupGuard,
    classify_popup,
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
    "PopupCategory",
    "PopupDecision",
    "PopupGuard",
    "PopupRule",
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
    "execute_ui_transition",
    "load_ui_map",
]
