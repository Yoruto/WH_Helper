"""Read-only UIA state reader for WH6 simulation main & account windows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Any

import comtypes.client
import win32gui

from bridges.wh6.guard import WH6ProcessInfo, parse_main_caption_funds, read_window_text, verify_simulation_process
from bridges.wh6.ui_tree.schema import WH6UIMap, load_ui_map
from bridges.wh6.window import find_account_window

_BEIJING = timezone(timedelta(hours=8))

_UIA = None
_UIA_CLIENT = None
_UI_MAP: WH6UIMap | None = None


def _get_ui_map() -> WH6UIMap:
    global _UI_MAP
    if _UI_MAP is None:
        _UI_MAP = load_ui_map()
    return _UI_MAP


def _ctrl_id(ui_map: WH6UIMap, name: str, default: str) -> str:
    spec = ui_map.get_control("ACCOUNT_WINDOW", name)
    return spec.automation_id if spec and spec.automation_id else default


def _get_uia():
    global _UIA, _UIA_CLIENT
    if _UIA is None:
        _UIA = comtypes.client.GetModule('UIAutomationCore.dll')
    if _UIA_CLIENT is None:
        _UIA_CLIENT = comtypes.client.CreateObject(_UIA.CUIAutomation, interface=_UIA.IUIAutomation)
    return _UIA, _UIA_CLIENT


@dataclass
class AccountSnapshot:
    captured_at: str
    process: WH6ProcessInfo
    funds: dict[str, Any]
    account_hwnd: int | None
    account_window_minimized: bool
    current_contract: str | None
    positions: list[dict[str, str]] | None
    orders: list[dict[str, str]] | None
    trades: list[dict[str, str]] | None


def _build_cache_request(uia, client):
    cache = client.CreateCacheRequest()
    cache.TreeScope = uia.TreeScope_Subtree
    cache.TreeFilter = client.RawViewCondition
    for prop in (
        'ProcessId',
        'ControlType',
        'AutomationId',
        'Name',
        'IsOffscreen',
        'IsValuePatternAvailable',
        'ValueValue',
    ):
        cache.AddProperty(getattr(uia, f'UIA_{prop}PropertyId'))
    return cache


def _extract_table(uia, table_el) -> list[dict[str, str]]:
    """Extract rows from a cached UIA List (SysListView32) excluding '合计' summary rows."""
    headers: list[str] = []
    rows: list[dict[str, str]] = []

    children = table_el.GetCachedChildren()
    if not children:
        return rows

    for i in range(children.Length):
        child = children.GetElement(i)
        ctype = child.CachedControlType
        if ctype == uia.UIA_HeaderControlTypeId:
            h_children = child.GetCachedChildren()
            if h_children:
                for j in range(h_children.Length):
                    h_item = h_children.GetElement(j)
                    if h_item.CachedControlType == uia.UIA_HeaderItemControlTypeId:
                        headers.append((h_item.CachedName or '').strip())
        elif ctype == uia.UIA_ListItemControlTypeId:
            cells: list[str] = []
            r_children = child.GetCachedChildren()
            if r_children:
                for j in range(r_children.Length):
                    cell = r_children.GetElement(j)
                    cells.append((cell.CachedName or '').strip())
            if not cells:
                item_name = (child.CachedName or '').strip()
                if item_name:
                    cells = [item_name]
            if not cells:
                continue
            if any(c.startswith('合计') for c in cells[:2]):
                continue
            if headers and len(cells) == len(headers):
                rows.append(dict(zip(headers, cells)))
            else:
                rows.append({f'col_{idx}': val for idx, val in enumerate(cells)})
    return rows


def _walk_account_tree(uia, root_el, target_pid: int, ui_map: WH6UIMap | None = None) -> dict[str, Any]:
    umap = ui_map or _get_ui_map()
    contract_id = _ctrl_id(umap, "contract_edit", "1974")
    pos_id = _ctrl_id(umap, "positions_table", "2410")
    ord_id = _ctrl_id(umap, "orders_table", "2411")
    trd_id = _ctrl_id(umap, "trades_table", "2412")
    result: dict[str, Any] = {
        'current_contract': None,
        'positions': None,
        'orders': None,
        'trades': None,
    }
    stack = [root_el]
    while stack:
        el = stack.pop()
        if el.CachedProcessId != target_pid:
            continue
        aid = (el.CachedAutomationId or '').strip()
        ctype = el.CachedControlType
        offscreen = bool(el.CachedIsOffscreen)

        if aid == contract_id and ctype == uia.UIA_ComboBoxControlTypeId and not offscreen:
            try:
                val = el.GetCachedPropertyValue(uia.UIA_ValueValuePropertyId)
                if isinstance(val, str):
                    result['current_contract'] = val.strip() or None
            except comtypes.COMError:
                pass
        elif aid == pos_id and ctype == uia.UIA_ListControlTypeId and not offscreen:
            result['positions'] = _extract_table(uia, el)
        elif aid == ord_id and ctype == uia.UIA_ListControlTypeId and not offscreen:
            result['orders'] = _extract_table(uia, el)
        elif aid == trd_id and ctype == uia.UIA_ListControlTypeId and not offscreen:
            result['trades'] = _extract_table(uia, el)

        children = el.GetCachedChildren()
        if children:
            for idx in range(children.Length - 1, -1, -1):
                stack.append(children.GetElement(idx))
    return result


def read_account_snapshot(
    pid: int | None = None,
    *,
    account_hwnd: int | None = None,
    expected_account: str | None = None,
) -> AccountSnapshot:
    """Read current funds, contract, positions, orders, and trades from a verified WH6 simulation terminal."""
    info = verify_simulation_process(pid, expected_account=expected_account)
    live_caption = read_window_text(info.main_hwnd) or info.caption
    funds = parse_main_caption_funds(live_caption)

    acct_hwnd = account_hwnd if account_hwnd is not None else find_account_window(info.pid)
    minimized = bool(acct_hwnd and win32gui.IsIconic(acct_hwnd))
    parsed = {
        'current_contract': None,
        'positions': None,
        'orders': None,
        'trades': None,
    }

    if acct_hwnd and not minimized:
        uia, client = _get_uia()
        cache = _build_cache_request(uia, client)
        root_el = client.ElementFromHandleBuildCache(acct_hwnd, cache)
        if root_el.CachedProcessId == info.pid:
            parsed = _walk_account_tree(uia, root_el, info.pid)

    return AccountSnapshot(
        captured_at=datetime.now(_BEIJING).isoformat(timespec='milliseconds'),
        process=info,
        funds=funds,
        account_hwnd=acct_hwnd,
        account_window_minimized=minimized,
        current_contract=parsed['current_contract'],
        positions=parsed['positions'],
        orders=parsed['orders'],
        trades=parsed['trades'],
    )
