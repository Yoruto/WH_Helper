"""CLI runner for CTP market feed + WH6 simulation account bridge (dry-run by default)."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from wh6_bridge import (
    BarAggregator,
    MultiSymbolRunner,
    WH6Executor,
    create_ctp_market_client,
    read_account_snapshot,
)

_BEIJING = timezone(timedelta(hours=8))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pid', type=int, default=None, help='WH6 模拟版进程 PID（默认自动识别唯一模拟进程）')
    parser.add_argument('--config', default=None, help='多品种配置文件路径（如 config/symbols_sim.json）')
    parser.add_argument('--ctp-front', default='tcp://182.254.243.31:30011', help='CTP 行情前置地址')
    parser.add_argument('--broker-id', default='9999', help='CTP BrokerID')
    parser.add_argument('--ctp-contract', default='CFFEX.IF2612', help='CTP 订阅合约，如 CFFEX.IF2612')
    parser.add_argument('--wh6-contract', default='IF2612', help='WH6 合约代码，如 IF2612')
    parser.add_argument('--seconds', type=float, default=30.0, help='运行时长（秒），0 表示持续运行直至 Ctrl+C')
    parser.add_argument('--live-sim', action='store_true', help='允许在模拟盘实际点击确认下单（默认仅 dry-run）')
    args = parser.parse_args()

    dry_run = not args.live_sim
    acct = read_account_snapshot(args.pid)
    print(
        f'[WH6] PID={acct.process.pid} Ver={acct.process.wh6_version} '
        f'Acct={acct.process.masked_account} Equity={acct.funds.get("equity")} '
        f'Available={acct.funds.get("available")} Mode={"DRY_RUN" if dry_run else "LIVE_SIM"}',
        flush=True,
    )

    if args.config:
        cfg = json.loads(Path(args.config).read_text(encoding='utf-8'))
        runner = MultiSymbolRunner(
            ctp_front=cfg.get('ctp_front', args.ctp_front),
            symbols=cfg['symbols'],
            settings=cfg['trade'],
            state_path=cfg.get('state_file', '.local/wh6-bridge/state.json'),
            broker_id=cfg.get('broker_id', args.broker_id),
            pid=acct.process.pid,
            dry_run=dry_run,
        )
        runner.start()
        deadline = (time.monotonic() + args.seconds) if args.seconds > 0 else float('inf')
        today = datetime.now(_BEIJING).strftime('%Y-%m-%d')
        try:
            while time.monotonic() < deadline:
                events = runner.step(
                    session_open=f'{today}T09:00:00+08:00',
                    session_close=f'{today}T15:00:00+08:00',
                )
                for ev in events:
                    reason = ev['outcome']['decision'].get('reason')
                    print(
                        f'[MULTI] {ev["ctp_code"]} ({ev["wh6_code"]}) last={ev["last"]} '
                        f'decision={reason} exec={ev["exec_result"].reason if ev["exec_result"] else None}',
                        flush=True,
                    )
                time.sleep(0.1)
        except KeyboardInterrupt:
            print('\n[STOP] 收到中断信号，正在安全退出...', flush=True)
        finally:
            runner.stop()
        return 0

    client = create_ctp_market_client(args.ctp_front, broker_id=args.broker_id)
    _executor = WH6Executor(acct.process.pid)
    aggregator = BarAggregator()
    client.start([args.ctp_contract])
    deadline = (time.monotonic() + args.seconds) if args.seconds > 0 else float('inf')
    last_acct_poll = 0.0

    try:
        while time.monotonic() < deadline:
            client.poll_supervision()
            snaps = client.drain_snapshots()
            for snap in snaps:
                if snap.last and snap.source_time_utc:
                    dt = datetime.fromisoformat(snap.source_time_utc.replace('Z', '+00:00')).astimezone(_BEIJING)
                    finished = aggregator.update(float(snap.last), dt)
                    if finished is not None:
                        print(
                            f'[BAR 1m] {finished.minute_key} O={finished.open} H={finished.high} '
                            f'L={finished.low} C={finished.close}',
                            flush=True,
                        )
                print(
                    f'[TICK] {snap.contract_id} last={snap.last} bid1={snap.bid1} '
                    f'ask1={snap.ask1} time={snap.source_time_utc}',
                    flush=True,
                )
            now = time.monotonic()
            if now - last_acct_poll >= 5.0:
                last_acct_poll = now
                acct = read_account_snapshot(acct.process.pid)
                print(
                    f'[ACCT] contract={acct.current_contract} positions={len(acct.positions or [])} '
                    f'orders={len(acct.orders or [])} available={acct.funds.get("available")}',
                    flush=True,
                )
            time.sleep(0.1)
    except KeyboardInterrupt:
        print('\n[STOP] 收到中断信号，正在安全退出...', flush=True)
    finally:
        client.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
