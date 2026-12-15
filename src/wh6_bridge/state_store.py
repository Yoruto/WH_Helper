"""Atomic JSON state persistence and WH6 position/order reconciliation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from wh6_bridge.reader import AccountSnapshot


def default_symbol_state() -> dict[str, Any]:
    return {
        'position': None,
        'last_signal_bar': None,
        'last_order_ms': None,
        'last_order_direction': None,
        'target_count': 0,
        'net_loss': '0',
        'day_stop': False,
        'last_stop': None,
        'opening_observation_start': None,
        'open_half_reached': False,
        'need_hyst': False,
        'hyst_armed': False,
        'pending_order': None,
    }


class StateStore:
    """Persist per-contract DSV strategy & pending-order state safely on disk."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        raw = json.loads(self.path.read_text(encoding='utf-8'))
        if not isinstance(raw, dict):
            return {}
        return {str(k): (default_symbol_state() | v) for k, v in raw.items() if isinstance(v, dict)}

    def save(self, state_by_symbol: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f'.tmp.{os.getpid()}')
        tmp.write_text(json.dumps(state_by_symbol, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(self.path)


def reconcile_symbol_state(
    symbol_state: dict[str, Any],
    wh6_contract: str,
    account: AccountSnapshot,
) -> list[str]:
    """Reconcile persisted DSV position & pending order against live WH6 2410/2411 tables."""
    warnings: list[str] = []
    if account.positions is None:
        return ['POSITIONS_TABLE_HIDDEN']

    matching_pos = [
        r for r in account.positions
        if (r.get('合约') or '').upper() == wh6_contract.upper()
    ]
    pos = symbol_state.get('position')
    if pos is not None:
        exp_dir = '多' if pos.get('direction') == 'LONG' else '空'
        matched = [r for r in matching_pos if r.get('方向') == exp_dir]
        if not matched:
            warnings.append(f'STATE_DRIFT_NO_WH6_POS:{wh6_contract}:{exp_dir}')
        else:
            wh6_qty = int(str(matched[0].get('总仓', '0')).replace(',', '') or '0')
            if wh6_qty != int(pos.get('owned', 0)):
                warnings.append(f'QTY_SYNC:{pos.get("owned")}->{wh6_qty}')
                pos['owned'] = wh6_qty
    elif matching_pos:
        warnings.append(f'UNTRACKED_WH6_POS:{wh6_contract}:{len(matching_pos)}')

    pending = symbol_state.get('pending_order')
    if pending is not None and account.orders is not None:
        cno = (pending.get('contract_no') or '').strip()
        if cno:
            row = next((r for r in account.orders if (r.get('合同号') or '').strip() == cno), None)
            if row is not None:
                status = (row.get('状态') or '').strip()
                pending['status'] = status
                if status in {'全成', '全撤', '已撤', '废单'}:
                    symbol_state['pending_order'] = None
                    warnings.append(f'PENDING_TERMINAL:{cno}:{status}')
    return warnings
