"""CLI runner for CTP market feed + pluggable TradingBridge (live execution by default)."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from contracts import load_app_config, resolve_bridge_state_path
from strategy_core.market.ctp_adapter import create_ctp_market_client
from strategy_core.runtime import BarAggregator, MultiSymbolRunner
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
    parser.add_argument("--live-sim", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    loaded = load_app_config(args.config, symbols_override=args.symbols)
    cfg = loaded.config
    bridge_name = args.bridge or cfg.get("bridge", "wh6")
    bridge = create_bridge(bridge_name, cfg, pid=args.pid, dry_run=False, base_dir=loaded.base_dir)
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
        bridge.disconnect()
        return 2
    if not snapshot_complete:
        print(
            "[ERROR] 账户资金/风险度/持仓/委托快照不完整，拒绝启动实单策略",
            flush=True,
        )
        bridge.disconnect()
        return 2
    print(
        f"[BRIDGE] name={status.bridge_name} account={status.account_id} "
        f"account_state={acct_report.state.value if acct_report else 'CONNECTED'} "
        f"Equity={acct.equity} Available={acct.available} Mode=LIVE",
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
                        dt = datetime.fromisoformat(
                            snap.source_time_utc.replace("Z", "+00:00")
                        ).astimezone(_BEIJING)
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
            bridge.disconnect()
        return 0

    cfg_svc = WorkbenchConfigService(args.config, symbols_path=args.symbols, bridge_name=bridge_name)
    unmanaged = cfg_svc.find_unmanaged_active_symbols(acct, bridge_name=bridge_name)
    if unmanaged:
        print(
            f"[ERROR] 检测到当前合约清单之外存在活动持仓/挂单/未确认状态 ({', '.join(unmanaged)})，拒绝启动策略",
            flush=True,
        )
        bridge.disconnect()
        return 2

    runner = MultiSymbolRunner(
        ctp_front=ctp_front,
        symbols=cfg["symbols"],
        settings=cfg["trade"],
        bridge=bridge,
        state_path=resolve_bridge_state_path(cfg, bridge_name, base=loaded.base_dir),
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
                    f"[MULTI] {ev['contract_id']} last={ev['last']} "
                    f"decision={reason} exec={exec_reason}",
                    flush=True,
                )
            time.sleep(0.1)
    except KeyboardInterrupt:
        print("\n[STOP] 收到中断信号，正在安全退出...", flush=True)
    finally:
        runner.stop()
        bridge.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
