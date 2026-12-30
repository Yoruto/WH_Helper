"""Data models and JSON loader for WH6 UI Space Tree."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
from pathlib import Path
from typing import Any


class PopupCategory(str, Enum):
    """Classification for WH6 popup/dialog windows."""

    SAFE_DISMISS = "SAFE_DISMISS"
    EXPECTED_CONFIRM = "EXPECTED_CONFIRM"
    CRITICAL_ALERT = "CRITICAL_ALERT"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ControlSpec:
    automation_id: str | None = None
    fallback_id: str | None = None
    control_type: str | None = None
    columns: int | None = None
    description: str = ""


@dataclass(frozen=True)
class ScreenNode:
    node_id: str
    title_contains: tuple[str, ...] = ()
    class_name: str | None = None
    parent: str | None = None
    required_control: str | None = None
    tab_name: str | None = None
    controls: dict[str, ControlSpec] = field(default_factory=dict)


@dataclass(frozen=True)
class TransitionAction:
    """One concrete UI action (menu/mouse/hotkey/close) used to traverse a transition."""

    action_type: str
    action: str


@dataclass(frozen=True)
class UITransition:
    source: str
    target: str
    action_type: str
    action: str
    cost: int = 1
    fallbacks: tuple[TransitionAction, ...] = ()
    auto_routable: bool = True

    @property
    def actions(self) -> tuple[TransitionAction, ...]:
        """Ordered action chain: primary action followed by fallback actions."""
        return (TransitionAction(self.action_type, self.action), *self.fallbacks)


@dataclass(frozen=True)
class PopupRule:
    name: str
    category: PopupCategory
    title_keywords: tuple[str, ...] = ()
    body_keywords: tuple[str, ...] = ()
    dismiss_buttons: tuple[str, ...] = ()
    allow_wm_close: bool = False


@dataclass(frozen=True)
class WH6UIMap:
    version: str
    nodes: dict[str, ScreenNode]
    transitions: tuple[UITransition, ...]
    popup_rules: tuple[PopupRule, ...]

    def get_control(self, node_id: str, control_name: str) -> ControlSpec | None:
        node = self.nodes.get(node_id)
        if node is None:
            return None
        return node.controls.get(control_name)


def load_ui_map(path: str | Path | None = None) -> WH6UIMap:
    """Load WH6 UI map JSON from explicit path, package resource, or frozen bundle root."""
    checked: list[Path] = []
    target: Path | None = None
    if path is not None:
        cand = Path(path)
        checked.append(cand)
        if cand.is_file():
            target = cand
    else:
        from contracts.paths import bundle_root

        for cand in (
            Path(__file__).with_name("wh6_ui_map.json"),
            bundle_root() / "bridges" / "wh6" / "ui_tree" / "wh6_ui_map.json",
        ):
            checked.append(cand)
            if cand.is_file():
                target = cand
                break
    if target is None:
        raise FileNotFoundError(
            "缺少 WH6 UI 控件映射资源文件 wh6_ui_map.json，已检查路径: " + ", ".join(str(p) for p in checked)
        )
    raw: dict[str, Any] = json.loads(target.read_text(encoding="utf-8-sig"))

    nodes: dict[str, ScreenNode] = {}
    for nid, n_raw in (raw.get("nodes") or {}).items():
        controls: dict[str, ControlSpec] = {}
        for cname, c_raw in (n_raw.get("controls") or {}).items():
            controls[cname] = ControlSpec(
                automation_id=c_raw.get("automation_id"),
                fallback_id=c_raw.get("fallback_id"),
                control_type=c_raw.get("control_type"),
                columns=c_raw.get("columns"),
                description=c_raw.get("description", ""),
            )
        nodes[nid] = ScreenNode(
            node_id=nid,
            title_contains=tuple(n_raw.get("title_contains") or ()),
            class_name=n_raw.get("class_name"),
            parent=n_raw.get("parent"),
            required_control=n_raw.get("required_control"),
            tab_name=n_raw.get("tab_name"),
            controls=controls,
        )

    transitions = tuple(
        UITransition(
            source=t["source"],
            target=t["target"],
            action_type=t["action_type"],
            action=t["action"],
            cost=int(t.get("cost", 1)),
            fallbacks=tuple(
                TransitionAction(action_type=fb["action_type"], action=fb["action"])
                for fb in (t.get("fallbacks") or ())
            ),
            auto_routable=bool(t.get("auto_routable", True)),
        )
        for t in (raw.get("transitions") or ())
    )

    popup_rules = tuple(
        PopupRule(
            name=r["name"],
            category=PopupCategory(r["category"]),
            title_keywords=tuple(r.get("title_keywords") or ()),
            body_keywords=tuple(r.get("body_keywords") or ()),
            dismiss_buttons=tuple(r.get("dismiss_buttons") or ()),
            allow_wm_close=bool(r.get("allow_wm_close", False)),
        )
        for r in (raw.get("popup_rules") or ())
    )

    return WH6UIMap(
        version=str(raw.get("version", "unknown")),
        nodes=nodes,
        transitions=transitions,
        popup_rules=popup_rules,
    )
