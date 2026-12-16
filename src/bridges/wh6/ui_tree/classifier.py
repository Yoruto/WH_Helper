"""Screen state classifier for WH6 UI Space Tree."""

from __future__ import annotations

from dataclasses import dataclass, field

from bridges.wh6.ui_tree.schema import WH6UIMap


@dataclass(frozen=True)
class VisibleWindowSnapshot:
    """Observed top-level window and active child control signatures."""

    hwnd: int
    title: str
    class_name: str
    is_foreground: bool = False
    is_enabled: bool = True
    visible_control_ids: frozenset[str] = field(default_factory=frozenset)


class ScreenClassifier:
    """Determine the current WH6 ScreenNode ID from visible window observations."""

    def __init__(self, ui_map: WH6UIMap) -> None:
        self.ui_map = ui_map

    def classify(self, windows: list[VisibleWindowSnapshot]) -> str:
        """Return the most specific matching ScreenNode ID, or 'UNKNOWN'."""
        # Prefer foreground or non-main modal child windows first
        ordered = sorted(windows, key=lambda w: (not w.is_foreground, w.hwnd))

        for win in ordered:
            for node_id in ("ORDER_SMALL_WINDOW", "ORDER_LARGE_WINDOW", "REVIEW_WINDOW"):
                node = self.ui_map.nodes.get(node_id)
                if node and self._matches_window(win, node.title_contains, node.class_name):
                    return node_id

            acct_node = self.ui_map.nodes.get("ACCOUNT_WINDOW")
            if acct_node and self._matches_window(
                win, acct_node.title_contains, acct_node.class_name
            ):
                for sub_id in ("ACCOUNT_WINDOW:TAB_POSITIONS", "ACCOUNT_WINDOW:TAB_TRADES"):
                    sub = self.ui_map.nodes.get(sub_id)
                    if sub and sub.required_control and sub.required_control in win.visible_control_ids:
                        return sub_id
                return "ACCOUNT_WINDOW"

        for win in ordered:
            main_node = self.ui_map.nodes.get("MAIN_WINDOW")
            if main_node and self._matches_window(
                win, main_node.title_contains, main_node.class_name
            ):
                return "MAIN_WINDOW"

        return "UNKNOWN"

    @staticmethod
    def _matches_window(
        win: VisibleWindowSnapshot,
        title_contains: tuple[str, ...],
        class_name: str | None,
    ) -> bool:
        if class_name and win.class_name != class_name:
            return False
        title_lower = win.title.lower()
        if title_contains and not all(tok.lower() in title_lower for tok in title_contains):
            return False
        return True
