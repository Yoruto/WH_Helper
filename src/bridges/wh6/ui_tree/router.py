"""Directed-graph UI router for navigating between WH6 screens."""

from __future__ import annotations

from collections import deque
from typing import Callable

from bridges.wh6.ui_tree.classifier import ScreenClassifier, VisibleWindowSnapshot
from bridges.wh6.ui_tree.popup_guard import DialogObservation, PopupGuard
from bridges.wh6.ui_tree.schema import UITransition, WH6UIMap
from contracts import BridgeError


class UIRouter:
    """Plan and execute shortest-path navigation across the WH6 UI Space Tree."""

    def __init__(
        self,
        ui_map: WH6UIMap,
        *,
        classifier: ScreenClassifier | None = None,
        popup_guard: PopupGuard | None = None,
    ) -> None:
        self.ui_map = ui_map
        self.classifier = classifier or ScreenClassifier(ui_map)
        self.popup_guard = popup_guard or PopupGuard(ui_map)
        self._adj: dict[str, list[UITransition]] = {}
        for tr in ui_map.transitions:
            if not tr.auto_routable:
                continue
            self._adj.setdefault(tr.source, []).append(tr)

    def plan_path(self, source: str, target: str) -> list[UITransition]:
        """Compute the shortest transition sequence from `source` to `target` via BFS."""
        if source == target:
            return []
        if source not in self.ui_map.nodes or target not in self.ui_map.nodes:
            raise BridgeError(
                f"导航路径中包含未知界面节点: {source} -> {target}",
                code="E_UI_UNKNOWN_NODE",
            )
        queue: deque[tuple[str, list[UITransition]]] = deque([(source, [])])
        visited: set[str] = {source}
        while queue:
            cur, path = queue.popleft()
            for tr in self._adj.get(cur, []):
                if tr.target == target:
                    return [*path, tr]
                if tr.target not in visited:
                    visited.add(tr.target)
                    queue.append((tr.target, [*path, tr]))
        raise BridgeError(
            f"未找到从 {source} 到 {target} 的界面导航路径",
            code="E_UI_NO_PATH",
        )

    def navigate_to(
        self,
        target: str,
        *,
        observe_windows: Callable[[], list[VisibleWindowSnapshot]],
        observe_dialogs: Callable[[], list[DialogObservation]],
        execute_transition: Callable[[UITransition], None],
    ) -> str:
        """Sweep safe popups, classify current screen, and execute shortest path to `target`."""
        dialogs = observe_dialogs()
        decisions = self.popup_guard.sweep(dialogs)
        alert = self.popup_guard.has_execution_blocker(dialogs, decisions)
        if alert is not None:
            raise BridgeError(alert.reason, code="E_UI_BLOCKING_POPUP")

        current = self.classifier.classify(observe_windows())
        if current == "UNKNOWN":
            raise BridgeError("无法识别当前 WH6 界面", code="E_UI_UNKNOWN_SCREEN")
        if current == target:
            return current

        path = self.plan_path(current, target)
        for step in path:
            execute_transition(step)
            dialogs = observe_dialogs()
            decisions = self.popup_guard.sweep(dialogs)
            alert = self.popup_guard.has_execution_blocker(dialogs, decisions)
            if alert is not None:
                raise BridgeError(alert.reason, code="E_UI_BLOCKING_POPUP")

        final_state = self.classifier.classify(observe_windows())
        if final_state != target:
            raise BridgeError(
                f"界面导航预期到达 {target}，实际停留在 {final_state}",
                code="E_UI_NAV_FAILED",
            )
        return final_state
