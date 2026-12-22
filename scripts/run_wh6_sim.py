"""CLI runner for CTP market feed + pluggable TradingBridge (read-only dry_run by default)."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from contracts import (
    InstanceAlreadyRunningError,
    InstanceLock,
    build_wh6_terminal_lock_identity,
    load_app_config,
    resolve_bridge_state_path,
)
from strategy_core.market.ctp_adapter import create_ctp_market_client
from strategy_core.runtime import BarAggregator, MultiSymbolRunner
from strategy_core.runtime.config_diagnostics import diagnose_config_combinations
from strategy_core.scheduling import load_trading_calendar
from strategy_core.state import StateStore
from workbench.factory import create_bridge
from workbench.services import WorkbenchConfigService

_BEIJING = timezone(timedelta(hours=8))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bridge", default=None, help="交易桥接器 (wh6 | mock，默认读取配置文件)")
    parser.add_argument("--pid", type=int, default=None, help="WH6 模拟版进程 PID（默认自动识别唯一模拟进程）")
    parser.add_argument("--config", default=None, help="运行配置路径（默认 config/runtime.json，兼容旧单文件配置）")
    parser.add_argument("--symbols", default=None, help="覆盖合约清单配置路径（如 config/symbols_night.json）")
    parser.add_argument("--ctp-front", default=None, help="覆盖 CTP 行情前置地址")
    parser.add_argument("--broker-id", default=None, help="覆盖 CTP BrokerID")
    parser.add_argument("--contract", default=None, help="单合约观察模式，如 CFFEX.IF2612")
    parser.add_argument("--seconds", type=float, default=30.0, help="运行时长（秒），0 表示持续运行直至 Ctrl+C")
    parser.add_argument(
        "--live-sim",
        action="store_true",
        help="显式授权向模拟终端执行报撤单（默认只读 dry_run=True，不发单）",
    )
    args = parser.parse_args(argv)

    loaded = load_app_config(args.config, symbols_override=args.symbols)
    cfg = loaded.config
    bridge_name = str(args.bridge or cfg.get("bridge", "wh6")).strip().lower()
    dry_run = not bool(args.live_sim)
    mode_label = "DRY_RUN" if dry_run else "LIVE"
    state_path = resolve_bridge_state_path(cfg, bridge_name, base=loaded.base_dir)
    calendar, cal_diag, cal_failed = load_trading_calendar(cfg, loaded.config_path, base_dir=loaded.base_dir)
    print(f"[CALENDAR] {cal_diag}", flush=True)
    for diag in diagnose_config_combinations(
        cfg.get("trade") or {},
        cfg.get("symbols") or [],
        calendar=calendar,
        calendar_load_failed=cal_failed,
    ):
        print(f"[DIAG:{diag['level'].upper()}:{diag['code']}] {diag['message']}", flush=True)
    if not args.contract:
        if dry_run:
            print(
                "[INFO] CLI 默认只读模式 (dry_run=True)：仅查询账户与评估信号，不向终端报撤单；"
                "如需模拟发单请显式传入 --live-sim。",
                flush=True,
            )
        else:
            print(
                "[WARN] 已显式启用 --live-sim (dry_run=False)：可向模拟终端执行报撤单，请确认已获授权。",
                flush=True,
            )

    instance_lock = InstanceLock(state_path, app_root_dir=loaded.base_dir)
    wh6_terminal_lock: InstanceLock | None = (
        InstanceLock(state_path, identity=build_wh6_terminal_lock_identity()) if bridge_name == "wh6" else None
    )
    try:
        instance_lock.acquire()
    except InstanceAlreadyRunningError as exc:
        print(f"[ERROR] {exc}", flush=True)
        return 3
    if wh6_terminal_lock is not None:
        try:
            wh6_terminal_lock.acquire()
        except InstanceAlreadyRunningError as exc:
            instance_lock.release()
            print(f"[ERROR] {exc}", flush=True)
            return 3

    bridge = None
    try:
        bridge = create_bridge(bridge_name, cfg, pid=args.pid, dry_run=dry_run, base_dir=loaded.base_dir)
        status = bridge.connect()
        acct = bridge.get_account()
        check_fn = getattr(bridge, "check_account_connection", None)
        acct_report = check_fn(snapshot=acct) if callable(check_fn) else None
        snapshot_complete = (
            acct.equity is not None
            and acct.available is not None
            and acct.risk_ratio is not None
            and acct.positions is not None
            and acct.orders is not None
        )
        if acct_report is not None and not acct_report.trading_ready:
            print(
                f"[ERROR] 账户未达到交易就绪状态 ({acct_report.state.value}): {acct_report.message}",
                flush=True,
            )
            return 2
        if not snapshot_complete:
            print(
                "[ERROR] 账户资金/风险度/持仓/委托快照不完整，拒绝启动实单策略",
                flush=True,
            )
            return 2
        print(
            f"[BRIDGE] name={status.bridge_name} account={status.account_id} "
            f"account_state={acct_report.state.value if acct_report else 'CONNECTED'} "
            f"Equity={acct.equity} Available={acct.available} Mode={mode_label}",
            flush=True,
        )

        ctp_front = args.ctp_front or cfg.get("ctp_front", "tcp://182.254.243.31:30011")
        broker_id = args.broker_id or cfg.get("broker_id", "9999")

        if args.contract:
            client = create_ctp_market_client(ctp_front, broker_id=broker_id)
            aggregator = BarAggregator()
            client.start([args.contract])
            deadline = (time.monotonic() + args.seconds) if args.seconds > 0 else float("inf")
            try:
                while time.monotonic() < deadline:
                    client.poll_supervision()
                    for snap in client.drain_snapshots():
                        if snap.last and snap.source_time_utc:
                            dt = datetime.fromisoformat(snap.source_time_utc.replace("Z", "+00:00")).astimezone(
                                _BEIJING
                            )
                            finished = aggregator.update(float(snap.last), dt)
                            if finished is not None:
                                print(
                                    f"[BAR 1m] {finished.minute_key} O={finished.open} H={finished.high} "
                                    f"L={finished.low} C={finished.close}",
                                    flush=True,
                                )
                    time.sleep(0.1)
            except KeyboardInterrupt:
                print("\n[STOP] 收到中断信号，正在安全退出...", flush=True)
            finally:
                client.close()
            return 0

        cfg_svc = WorkbenchConfigService(args.config, symbols_path=args.symbols, bridge_name=bridge_name)
        unmanaged = cfg_svc.find_unmanaged_active_symbols(acct, bridge_name=bridge_name)
        if unmanaged:
            print(
                f"[ERROR] 检测到当前合约清单之外存在活动持仓/挂单/未确认状态 ({', '.join(unmanaged)})，拒绝启动策略",
                flush=True,
            )
            return 2

        dry_tmp_dir: tempfile.TemporaryDirectory[str] | None = None
        runner_state_path = state_path
        if dry_run:
            if state_path.exists():
                try:
                    StateStore(state_path).load()
                except Exception as exc:
                    print(f"[ERROR] 状态文件损坏或不可读 ({state_path}): {exc}", flush=True)
                    return 2
            dry_tmp_dir = tempfile.TemporaryDirectory(prefix="wh_helper_cli_dry_")
            runner_state_path = Path(dry_tmp_dir.name) / state_path.name
            if state_path.exists():
                shutil.copy2(state_path, runner_state_path)

        try:
            runner = MultiSymbolRunner(
                ctp_front=ctp_front,
                symbols=cfg["symbols"],
                settings=cfg["trade"],
                bridge=bridge,
                calendar=calendar,
                state_path=runner_state_path,
                broker_id=broker_id,
            )
            runner.start()
            deadline = (time.monotonic() + args.seconds) if args.seconds > 0 else float("inf")
            try:
                while time.monotonic() < deadline:
                    events = runner.step()
                    for ev in events:
                        reason = ev["outcome"]["decision"].get("reason")
                        exec_reason = ev["exec_result"].reason if ev["exec_result"] else None
                        print(
                            f"[MULTI] {ev['contract_id']} last={ev['last']} decision={reason} exec={exec_reason}",
                            flush=True,
                        )
                    time.sleep(0.1)
            except KeyboardInterrupt:
                print("\n[STOP] 收到中断信号，正在安全退出...", flush=True)
            finally:
                runner.stop()
        finally:
            if dry_tmp_dir is not None:
                dry_tmp_dir.cleanup()
        return 0
    finally:
        if bridge is not None:
            try:
                bridge.disconnect()
            except Exception:
                pass
        if wh6_terminal_lock is not None:
            wh6_terminal_lock.release()
        instance_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
