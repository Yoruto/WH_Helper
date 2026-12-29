"""Controlled, single-writer strategy state repair operations backed by fresh account snapshots.

All state mutations go through ``strategy_core`` so ``StateStore`` retains single-writer
integrity, never skips bound real orders, and never wipes protected risk states without
verified snapshot evidence.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import time
from typing import Any, Collection, Mapping
from uuid import uuid4

from contracts import AccountSnapshot, is_terminal_order_status
from strategy_core.domain.values import decimal_text
from strategy_core.state.close_plan import get_active_close_plan, plan_has_anomaly, plan_matches_position
from strategy_core.state.reconcile import (
    _normalize_contract,
    is_orders_complete,
    is_positions_complete,
    normalize_position_quantities,
    position_actual_qty,
)
from strategy_core.state.store import (
    StateStore,
    default_symbol_state,
    migrate_state_payload,
)

_BEIJING = timezone(timedelta(hours=8))

VALID_STATE_REPAIR_ACTIONS = frozenset(
    {
        "restore_corrupted_state",
        "archive_stuck_pending_order",
        "resync_symbol_from_snapshot",
        "prune_orphan_or_stale_state",
    }
)


def _to_decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return default


def _append_repair_history(symbol_state: dict[str, Any], entry: dict[str, Any]) -> None:
    history = symbol_state.get("ai_repair_history")
    if not isinstance(history, list):
        history = []
    history.append(
        {
            "at": datetime.now(_BEIJING).isoformat(timespec="seconds"),
            **entry,
        }
    )
    symbol_state["ai_repair_history"] = history[-10:]


def _pending_bound_order_id(pending: Mapping[str, Any]) -> str:
    for key in ("order_id", "native_id"):
        val = str(pending.get(key) or "").strip()
        if val:
            return val
    return ""


def _pending_age_seconds(pending: Mapping[str, Any], now_ts: float) -> float | None:
    for key in ("submitted_at", "sent_at", "created_at", "ts", "updated_at"):
        raw = pending.get(key)
        if raw is None:
            continue
        if isinstance(raw, (int, float)):
            ts = float(raw)
            if ts > 1e12:
                ts /= 1000.0
            if ts > 0:
                return max(0.0, now_ts - ts)
        elif isinstance(raw, str) and raw.strip():
            try:
                dt = datetime.fromisoformat(raw.strip())
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=_BEIJING)
                return max(0.0, now_ts - dt.timestamp())
            except ValueError:
                continue
    return None


def _snapshot_is_fresh_and_complete(snapshot: AccountSnapshot | None) -> tuple[bool, str]:
    if snapshot is None:
        return False, "缺少最新账户快照，禁止修改策略状态"
    if not is_positions_complete(snapshot):
        return False, "账户持仓快照不完整或已过期，禁止修改策略状态"
    if not is_orders_complete(snapshot):
        return False, "账户委托快照不完整或已过期，禁止修改策略状态"
    extra = snapshot.extra if isinstance(snapshot.extra, dict) else {}
    if extra.get("positions_suspect_reason"):
        return False, f"账户持仓表存在可疑异常 ({extra.get('positions_suspect_reason')})，禁止修改策略状态"
    return True, "OK"


def _matching_active_orders(snapshot: AccountSnapshot, target_norm: str) -> list[Any]:
    out: list[Any] = []
    for order in snapshot.orders or ():
        if _normalize_contract(str(getattr(order, "contract", "") or "")) != target_norm:
            continue
        if not is_terminal_order_status(order.status):
            out.append(order)
    return out


def _matching_positions(snapshot: AccountSnapshot, target_norm: str) -> list[Any]:
    out: list[Any] = []
    for pos in snapshot.positions or ():
        if _normalize_contract(str(getattr(pos, "contract", "") or "")) != target_norm:
            continue
        if int(getattr(pos, "total_qty", 0) or 0) > 0:
            out.append(pos)
    return out


def _build_repaired_position(
    pos_row: Any,
    *,
    symbol_spec: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    direction = str(getattr(pos_row, "direction", "") or "").strip().upper()
    qty = max(1, int(getattr(pos_row, "total_qty", 0) or 0))
    avg_price = _to_decimal(getattr(pos_row, "avg_price", "0"))
    stop_off = _to_decimal((symbol_spec or {}).get("stop_offset"), Decimal("0"))
    profit_off = _to_decimal((symbol_spec or {}).get("profit_offset"), Decimal("0"))
    return {
        "direction": direction,
        "target_max_qty": qty,
        "actual_qty": qty,
        "theory": decimal_text(avg_price),
        "stop": decimal_text(stop_off),
        "profit": decimal_text(profit_off),
        "peak": "0",
        "protected": False,
        "half_stage": 0,
        "exit_target": None,
        "entry_kind": "AI_STATE_RESYNC",
        "open_aligned_in_2410": True,
    }


def _find_contract_key(states: Mapping[str, Any], contract_id: str) -> str | None:
    clean = str(contract_id or "").strip()
    if not clean:
        return None
    if clean in states:
        return clean
    target_norm = _normalize_contract(clean)
    for k in states:
        if _normalize_contract(str(k)) == target_norm:
            return str(k)
    return None


def repair_in_memory_states(
    states: dict[str, dict[str, Any]],
    *,
    action: str,
    contract_id: str = "",
    snapshot: AccountSnapshot | None = None,
    configured_contracts: Collection[str] = (),
    symbols_by_contract: Mapping[str, Mapping[str, Any]] | None = None,
    current_trading_day: str = "",
    min_stuck_seconds: float = 60.0,
    now_ts: float | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """Apply one controlled, snapshot-verified state repair action in memory."""
    clean_action = str(action or "").strip().lower()
    if clean_action not in VALID_STATE_REPAIR_ACTIONS:
        return {
            "ok": False,
            "mutated": False,
            "code": "E_STATE_REPAIR_INVALID_ACTION",
            "message": f"不支持的状态修复动作: {action!r}",
        }

    if clean_action == "restore_corrupted_state":
        return {
            "ok": True,
            "mutated": False,
            "action": clean_action,
            "code": "OK",
            "changes": [],
            "message": "策略状态已在内存中正常运行，无需恢复损坏文件",
        }

    snap_ok, snap_msg = _snapshot_is_fresh_and_complete(snapshot)
    if not snap_ok or snapshot is None:
        return {
            "ok": False,
            "mutated": False,
            "action": clean_action,
            "code": "E_STATE_SNAPSHOT_REQUIRED",
            "message": snap_msg,
        }

    now = float(time.time() if now_ts is None else now_ts)
    clean_reason = str(reason or "AI 受控状态修复").strip()[:160]

    if clean_action == "archive_stuck_pending_order":
        key = _find_contract_key(states, contract_id)
        if key is None or not isinstance(states.get(key), dict):
            return {
                "ok": False,
                "mutated": False,
                "action": clean_action,
                "code": "E_STATE_CONTRACT_NOT_FOUND",
                "message": f"状态中不存在合约 {contract_id!r}",
            }
        st = states[key]
        pending = st.get("pending_order")
        if not isinstance(pending, dict):
            return {
                "ok": True,
                "mutated": False,
                "action": clean_action,
                "code": "OK",
                "changes": [],
                "message": f"合约 {key} 当前没有 pending_order，无需清理",
            }
        bound_id = _pending_bound_order_id(pending)
        if bound_id:
            return {
                "ok": False,
                "mutated": False,
                "action": clean_action,
                "code": "E_STATE_REAL_ORDER_BOUND",
                "message": f"合约 {key} 的 pending_order 已绑定真实委托号 ({bound_id})，严禁跳过，请走正常撤单/对账流程",
            }
        target_norm = _normalize_contract(key)
        active_orders = _matching_active_orders(snapshot, target_norm)
        if active_orders:
            return {
                "ok": False,
                "mutated": False,
                "action": clean_action,
                "code": "E_STATE_ACTIVE_ORDER_EXISTS",
                "message": f"WH6 账户快照中合约 {key} 仍有 {len(active_orders)} 笔活动委托，严禁清理 pending_order",
            }
        age_s = _pending_age_seconds(pending, now)
        threshold = max(15.0, float(min_stuck_seconds))
        if age_s is not None and age_s < threshold:
            return {
                "ok": False,
                "mutated": False,
                "action": clean_action,
                "code": "E_STATE_PENDING_TOO_FRESH",
                "message": f"合约 {key} 的 pending_order 仅持续 {age_s:.1f}s（未满安全等待阈值 {threshold:.0f}s），暂不允许清理",
            }

        effect = str(pending.get("effect") or pending.get("action") or "").strip().upper()
        prev_status = str(pending.get("status") or "UNKNOWN")
        _append_repair_history(
            st,
            {
                "action": clean_action,
                "reason": clean_reason,
                "previous_pending_status": prev_status,
                "previous_pending_effect": effect or "UNKNOWN",
                "age_seconds": round(age_s, 1) if age_s is not None else None,
            },
        )
        st["pending_order"] = None
        changes = [f"{key}: archived stuck pending_order (status={prev_status}, effect={effect or 'UNKNOWN'})"]
        if effect in {"OPEN", "BUY_OPEN", "SELL_OPEN", ""}:
            if not bool(st.get("day_stop")):
                st["day_stop"] = True
                st["day_stop_reason"] = "AI_REPAIR_ARCHIVED_STUCK_OPEN"
                changes.append(f"{key}: set day_stop=True to prevent duplicate re-entry")
        return {
            "ok": True,
            "mutated": True,
            "action": clean_action,
            "code": "OK",
            "contract_id": key,
            "changes": changes,
            "message": f"已通过单写者通道安全归档 {key} 的卡死 pending_order",
        }

    if clean_action == "resync_symbol_from_snapshot":
        key = _find_contract_key(states, contract_id)
        if key is None:
            clean_cid = str(contract_id or "").strip()
            if not clean_cid:
                return {
                    "ok": False,
                    "mutated": False,
                    "action": clean_action,
                    "code": "E_STATE_CONTRACT_NOT_FOUND",
                    "message": "请指定需要同步对齐的 contract_id",
                }
            states[clean_cid] = default_symbol_state()
            key = clean_cid
        st = states[key]
        if isinstance(st.get("pending_order"), dict):
            return {
                "ok": False,
                "mutated": False,
                "action": clean_action,
                "code": "E_STATE_PENDING_PRESENT",
                "message": f"合约 {key} 仍有在途 pending_order，请先完成对账或归档后再同步持仓状态",
            }
        target_norm = _normalize_contract(key)
        active_orders = _matching_active_orders(snapshot, target_norm)
        if active_orders:
            return {
                "ok": False,
                "mutated": False,
                "action": clean_action,
                "code": "E_STATE_ACTIVE_ORDER_EXISTS",
                "message": f"WH6 账户快照中合约 {key} 仍有 {len(active_orders)} 笔活动委托，暂不允许覆盖持仓状态",
            }
        live_positions = _matching_positions(snapshot, target_norm)
        directions = {str(getattr(p, "direction", "") or "").strip().upper() for p in live_positions}
        if len(directions) > 1:
            return {
                "ok": False,
                "mutated": False,
                "action": clean_action,
                "code": "E_STATE_AMBIGUOUS_POSITION",
                "message": f"合约 {key} 在账户快照中同时存在多空双向持仓，拒绝自动覆写",
            }

        changes: list[str] = []
        if not live_positions:
            had_pos = st.get("position") is not None
            had_cp = st.get("close_plan") is not None
            if not had_pos and not had_cp:
                return {
                    "ok": True,
                    "mutated": False,
                    "action": clean_action,
                    "code": "OK",
                    "contract_id": key,
                    "changes": [],
                    "message": f"合约 {key} 本地状态与账户快照一致（均为空仓）",
                }
            st["position"] = None
            st["close_plan"] = None
            st["position_cycle_id"] = None
            _append_repair_history(st, {"action": clean_action, "reason": clean_reason, "result": "cleared_flat"})
            changes.append(f"{key}: cleared stale local position/close_plan (snapshot flat)")
            return {
                "ok": True,
                "mutated": True,
                "action": clean_action,
                "code": "OK",
                "contract_id": key,
                "changes": changes,
                "message": f"已按账户空仓快照清理 {key} 残留持仓与平仓计划",
            }

        pos_row = live_positions[0]
        live_dir = str(getattr(pos_row, "direction", "") or "").strip().upper()
        live_qty = max(1, int(getattr(pos_row, "total_qty", 0) or 0))
        local_pos = st.get("position")
        spec = (symbols_by_contract or {}).get(key)
        if isinstance(local_pos, dict) and str(local_pos.get("direction") or "").upper() == live_dir:
            normalize_position_quantities(local_pos)
            prev_actual = position_actual_qty(local_pos)
            prev_target = int(local_pos.get("target_max_qty") or prev_actual)
            mutated = False
            if prev_actual != live_qty:
                local_pos["actual_qty"] = live_qty
                if prev_target > live_qty:
                    local_pos["target_max_qty"] = live_qty
                local_pos["open_aligned_in_2410"] = True
                changes.append(f"{key}: synced actual_qty {prev_actual} -> {live_qty}")
                mutated = True
            plan = get_active_close_plan(st)
            if plan is not None and (plan_has_anomaly(plan) or not plan_matches_position(plan, direction=live_dir)):
                st["close_plan"] = None
                changes.append(f"{key}: cleared anomalous close_plan")
                mutated = True
            if mutated:
                _append_repair_history(
                    st,
                    {"action": clean_action, "reason": clean_reason, "result": f"aligned_{live_dir}_{live_qty}"},
                )
            return {
                "ok": True,
                "mutated": mutated,
                "action": clean_action,
                "code": "OK",
                "contract_id": key,
                "changes": changes,
                "message": (
                    f"已按账户快照对齐 {key} 持仓状态（{live_dir} x {live_qty}）"
                    if mutated
                    else f"合约 {key} 本地持仓已与账户快照一致"
                ),
            }

        st["position"] = _build_repaired_position(pos_row, symbol_spec=spec)
        st["close_plan"] = None
        st["position_cycle_id"] = uuid4().hex[:12]
        changes.append(f"{key}: adopted snapshot position {live_dir} x {live_qty}")
        if not bool(st.get("day_stop")):
            st["day_stop"] = True
            st["day_stop_reason"] = "AI_REPAIR_ADOPTED_POSITION"
            changes.append(f"{key}: set day_stop=True after adopting snapshot position")
        _append_repair_history(
            st,
            {"action": clean_action, "reason": clean_reason, "result": f"adopted_{live_dir}_{live_qty}"},
        )
        return {
            "ok": True,
            "mutated": True,
            "action": clean_action,
            "code": "OK",
            "contract_id": key,
            "changes": changes,
            "message": f"已按账户快照重建 {key} 持仓跟踪（{live_dir} x {live_qty}）",
        }

    # prune_orphan_or_stale_state
    configured_norm = {_normalize_contract(str(c)) for c in configured_contracts if str(c).strip()}
    target_keys = [k] if (k := _find_contract_key(states, contract_id)) is not None else list(states.keys())
    if contract_id.strip() and not target_keys:
        return {
            "ok": True,
            "mutated": False,
            "action": clean_action,
            "code": "OK",
            "changes": [],
            "message": f"状态中未发现合约 {contract_id!r}",
        }

    changes = []
    removed_keys: list[str] = []
    for key in list(target_keys):
        st = states.get(key)
        if not isinstance(st, dict):
            continue
        norm = _normalize_contract(key)
        if _matching_positions(snapshot, norm) or _matching_active_orders(snapshot, norm):
            continue
        pending = st.get("pending_order")
        if isinstance(pending, dict) and _pending_bound_order_id(pending):
            continue

        # Case 1: Orphan unconfigured symbol with zero live positions/orders
        if configured_norm and norm not in configured_norm:
            if st.get("position") is None and st.get("pending_order") is None:
                removed_keys.append(key)
                changes.append(f"{key}: pruned orphan unconfigured symbol state")
            continue

        # Case 2: Configured symbol carrying stale prior trading_day flags while flat
        tday = str(st.get("trading_day") or "").strip()
        cur_tday = str(current_trading_day or "").strip()
        if cur_tday and tday and tday < cur_tday and st.get("position") is None and st.get("pending_order") is None:
            st["trading_day"] = cur_tday
            st["day_stop"] = False
            st["day_stop_reason"] = None
            st["last_signal_bar"] = None
            st["opening_observation_start"] = None
            st["open_half_reached"] = False
            st["need_hyst"] = False
            st["hyst_armed"] = False
            st["continuation_attempted"] = False
            st["continuation_stopped"] = False
            st["close_plan"] = None
            st["daily_orders_count"] = 0
            st["daily_orders_date"] = cur_tday
            _append_repair_history(
                st,
                {"action": clean_action, "reason": clean_reason, "result": f"rolled_stale_day_{tday}_to_{cur_tday}"},
            )
            changes.append(f"{key}: cleared stale cross-day flags ({tday} -> {cur_tday})")

    for key in removed_keys:
        states.pop(key, None)

    return {
        "ok": True,
        "mutated": bool(changes),
        "action": clean_action,
        "code": "OK",
        "changes": changes,
        "message": (
            f"已完成状态清理（共 {len(changes)} 项变更）" if changes else "未发现可安全清理的孤儿或跨日残留状态"
        ),
    }


def repair_persisted_state(
    state_path: str | Path,
    *,
    action: str,
    contract_id: str = "",
    snapshot: AccountSnapshot | None = None,
    configured_contracts: Collection[str] = (),
    symbols_by_contract: Mapping[str, Mapping[str, Any]] | None = None,
    current_trading_day: str = "",
    min_stuck_seconds: float = 60.0,
    now_ts: float | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """Single-writer persisted state repair when the strategy engine is stopped or state is corrupted."""
    clean_action = str(action or "").strip().lower()
    if clean_action not in VALID_STATE_REPAIR_ACTIONS:
        return {
            "ok": False,
            "mutated": False,
            "code": "E_STATE_REPAIR_INVALID_ACTION",
            "message": f"不支持的状态修复动作: {action!r}",
        }

    store = StateStore(state_path)
    if clean_action == "restore_corrupted_state":
        meta = store.read_metadata()
        if meta.get("exists") and not meta.get("corrupted"):
            try:
                store.load()
                return {
                    "ok": True,
                    "mutated": False,
                    "action": clean_action,
                    "code": "OK",
                    "changes": [],
                    "message": "state.json 当前结构完整可读，无需重建",
                }
            except Exception:
                pass

        for bak in store.available_backups():
            try:
                raw = json.loads(bak.read_text(encoding="utf-8-sig"))
                if not isinstance(raw, dict):
                    continue
                _ver, normalized = migrate_state_payload(raw, path=bak)
                store.save(normalized, force=True, force_backup=False)
                return {
                    "ok": True,
                    "mutated": True,
                    "action": clean_action,
                    "code": "OK",
                    "restored_from": bak.name,
                    "changes": [f"restored state.json from {bak.name}"],
                    "message": f"已从有效备份 {bak.name} 恢复损坏的 state.json",
                }
            except Exception:
                continue

        snap_ok, snap_msg = _snapshot_is_fresh_and_complete(snapshot)
        if not snap_ok or snapshot is None:
            return {
                "ok": False,
                "mutated": False,
                "action": clean_action,
                "code": "E_STATE_NO_BACKUP_OR_SNAPSHOT",
                "message": f"未找到可用的 .bak 状态备份，且{snap_msg}，拒绝空初始化 state.json",
            }

        rebuilt: dict[str, dict[str, Any]] = {}
        for cid in configured_contracts:
            clean_cid = str(cid or "").strip()
            if clean_cid:
                rebuilt[clean_cid] = default_symbol_state()
        changes = ["initialized clean state.json from fresh account snapshot"]
        for pos_row in snapshot.positions or ():
            qty = int(getattr(pos_row, "total_qty", 0) or 0)
            if qty <= 0:
                continue
            cid = str(getattr(pos_row, "contract", "") or "").strip()
            if not cid:
                continue
            key = _find_contract_key(rebuilt, cid) or cid
            st = rebuilt.setdefault(key, default_symbol_state())
            st["position"] = _build_repaired_position(pos_row, symbol_spec=(symbols_by_contract or {}).get(key))
            st["position_cycle_id"] = uuid4().hex[:12]
            st["day_stop"] = True
            st["day_stop_reason"] = "AI_REPAIR_REBUILT_FROM_SNAPSHOT"
            changes.append(f"{key}: preserved live position {st['position']['direction']} x {qty}")
        store.save(rebuilt, force=True, force_backup=False)
        return {
            "ok": True,
            "mutated": True,
            "action": clean_action,
            "code": "OK",
            "changes": changes,
            "message": "已基于最新完整账户快照重建损坏的 state.json（保留真实持仓并开启防追开保护）",
        }

    try:
        states = store.load()
    except Exception as exc:
        return {
            "ok": False,
            "mutated": False,
            "action": clean_action,
            "code": "E_STATE_CORRUPTED",
            "message": f"状态文件损坏无法加载，请先执行 restore_corrupted_state: {exc}",
        }

    res = repair_in_memory_states(
        states,
        action=clean_action,
        contract_id=contract_id,
        snapshot=snapshot,
        configured_contracts=configured_contracts,
        symbols_by_contract=symbols_by_contract,
        current_trading_day=current_trading_day,
        min_stuck_seconds=min_stuck_seconds,
        now_ts=now_ts,
        reason=reason,
    )
    if res.get("ok") and res.get("mutated"):
        store.save(states, force=True, force_backup=True)
    return res
