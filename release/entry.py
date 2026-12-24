"""Unified Windows bootloader for the WH_Helper portable distribution.

Submodes:
- ``--ctp-worker``: Read-only CTP MdApi subprocess (no Qt / no TraderApi / no Bridge imports).
- ``--verify-runtime``: Verify bundled resources, dependencies, and app-root resolution; prints JSON.
- Default: Launch the PySide6 Strategy Workbench (never auto-starts strategy unless ``--auto-start``).
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
from pathlib import Path
import sys
from typing import Any


def _ensure_src_on_path() -> None:
    if getattr(sys, "frozen", False):
        return
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)


def _emit_cli_json(payload: dict[str, Any], *, output_path: str | None = None, default_filename: str) -> None:
    """Emit diagnostic JSON to stdout when attached/piped, and to file when requested or stdout is unavailable."""
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    target_path: Path | None = None
    if output_path:
        target_path = Path(output_path)
    elif sys.stdout is None:
        from contracts import resolve_app_path

        target_path = resolve_app_path(f".local/{default_filename}")
    if target_path is not None:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(text + "\n", encoding="utf-8")
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
        print(text, flush=True)


def _run_verify_runtime(output_path: str | None = None) -> int:
    _ensure_src_on_path()
    from bridges.wh6.ui_tree import load_ui_map
    from contracts import app_root, bundle_root, default_config_path, is_frozen, load_app_config, load_build_info

    checks: dict[str, Any] = {}
    errors: list[str] = []

    def _check(name: str, fn) -> None:
        try:
            checks[name] = fn()
        except Exception as exc:
            checks[name] = f"ERROR: {type(exc).__name__}: {exc}"
            errors.append(f"{name}: {exc}")

    _check("ui_map", lambda: f"ok (nodes={len(load_ui_map().nodes)})")
    _check(
        "config",
        lambda: (
            lambda loaded: f"ok (split={loaded.is_split}, symbols={len(loaded.config.get('symbols', []))})"
        )(load_app_config(default_config_path())),
    )
    for mod in (
        "PySide6.QtWidgets",
        "win32gui",
        "comtypes.client",
        "psutil",
        "openctp_ctp.thostmduserapi",
    ):
        _check(f"import:{mod}", lambda m=mod: (importlib.import_module(m), "ok")[1])

    from strategy_core.market.ctp_worker import _create_ascii_flow_dir
    import shutil

    def _check_ascii_flow() -> str:
        actual, ascii_path = _create_ascii_flow_dir()
        try:
            if not ascii_path.isascii():
                raise RuntimeError(f"Non-ASCII flow path: {ascii_path}")
            return f"ok ({ascii_path})"
        finally:
            shutil.rmtree(actual, ignore_errors=True)

    _check("ctp_ascii_flow", _check_ascii_flow)

    report = {
        "ok": len(errors) == 0,
        "frozen": is_frozen(),
        "app_root": str(app_root()),
        "bundle_root": str(bundle_root()),
        "cwd": os.getcwd(),
        "build": load_build_info(),
        "checks": checks,
        "errors": errors,
    }
    _emit_cli_json(report, output_path=output_path, default_filename="verify_runtime_report.json")
    return 0 if not errors else 2


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    args = list(sys.argv[1:] if argv is None else argv)

    # 1) Read-only CTP MdApi worker submode (zero Qt / zero Bridge imports)
    if args[:1] == ["--ctp-worker"]:
        _ensure_src_on_path()
        from strategy_core.market.ctp_worker import main as ctp_worker_main

        return ctp_worker_main()

    # 2) Self-check submode for portable package verification
    if args[:1] == ["--verify-runtime"]:
        v_parser = argparse.ArgumentParser(prog="WH_Helper --verify-runtime")
        v_parser.add_argument("--output", default=None, help="将自检 JSON 报告写入指定文件")
        v_parsed = v_parser.parse_args(args[1:])
        return _run_verify_runtime(output_path=v_parsed.output)

    # 2b) First-run / post-install client initialization: auto-discover WH6 path and cache in .local/wh6_local.json
    if args[:1] == ["--init-config"]:
        _ensure_src_on_path()
        i_parser = argparse.ArgumentParser(prog="WH_Helper --init-config")
        i_parser.add_argument("--config", default=None, help="运行配置路径（默认 config/runtime.json）")
        i_parser.add_argument("--output", default=None, help="将初始化结果 JSON 写入指定文件")
        i_parsed = i_parser.parse_args(args[1:])
        from workbench.services.config_service import WorkbenchConfigService

        svc = WorkbenchConfigService(i_parsed.config)
        found = svc.auto_configure_wh6_exe_path()
        _emit_cli_json(
            {
                "ok": True,
                "config_path": str(svc.config_path),
                "wh6_exe_path": str(found) if found is not None else "",
                "discovered": found is not None,
            },
            output_path=i_parsed.output,
            default_filename="init_config_report.json",
        )
        return 0

    # 3) Desktop Workbench GUI (default)
    _ensure_src_on_path()
    parser = argparse.ArgumentParser(prog="WH_Helper", description="WH_Helper 策略工作台")
    parser.add_argument("--config", default=None, help="运行配置路径（默认 config/runtime.json）")
    parser.add_argument("--symbols", default=None, help="覆盖合约清单配置路径（如 config/symbols_night.json）")
    parser.add_argument("--bridge", default=None, help="覆盖 Bridge 类型 (wh6 | mock)")
    parser.add_argument("--pid", type=int, default=None, help="WH6 模拟版进程 PID")
    parser.add_argument("--auto-start", action="store_true", help="启动工作台后自动检测账户并启动策略引擎")
    parser.add_argument("--smoke-test", action="store_true", help="离线加载并立即退出（仅用于打包验收）")
    parser.add_argument("--output", default=None, help="将 --smoke-test 诊断 JSON 写入指定文件")
    parsed = parser.parse_args(args)

    try:
        from workbench import launch_workbench

        if parsed.smoke_test:
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench

            app = QApplication.instance() or QApplication(sys.argv[:1])
            win = StrategyWorkbench(
                config_path=parsed.config,
                symbols_path=parsed.symbols,
                bridge_name=parsed.bridge or "mock",
                pid=parsed.pid,
                auto_refresh_ms=0,
            )
            try:
                app.processEvents()
                sym_count = len(win.config.get("symbols") or [])
                if sym_count <= 0:
                    raise RuntimeError("配置中未加载到任何合约")
                _emit_cli_json(
                    {
                        "ok": True,
                        "title": win.windowTitle(),
                        "config_path": str(win.config_path),
                        "symbols": sym_count,
                        "state_file": str(win._config_service.state_file_path()),
                    },
                    output_path=parsed.output,
                    default_filename="smoke_test_report.json",
                )
            finally:
                win.close()
                app.processEvents()
            return 0

        code = launch_workbench(
            config_path=parsed.config,
            symbols_path=parsed.symbols,
            bridge_name=parsed.bridge,
            pid=parsed.pid,
            auto_start=parsed.auto_start,
        )
        if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            from contracts import arm_process_exit_watchdog

            arm_process_exit_watchdog(code, timeout_seconds=3.0)
        return code
    except Exception as exc:
        err_msg = f"[WH_Helper ERROR] {type(exc).__name__}: {exc}"
        try:
            import logging

            logging.getLogger("wh_helper.workbench").critical("Fatal startup error", exc_info=True)
        except Exception:
            pass
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen" or parsed.smoke_test:
            if parsed.smoke_test:
                _emit_cli_json(
                    {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                    output_path=parsed.output,
                    default_filename="smoke_test_report.json",
                )
            if sys.stderr is not None:
                print(err_msg, file=sys.stderr, flush=True)
        else:
            try:
                from PySide6.QtWidgets import QApplication, QMessageBox

                app = QApplication.instance() or QApplication([])
                QMessageBox.critical(None, "WH_Helper 启动失败", f"{type(exc).__name__}: {exc}")
            except Exception:
                if sys.stderr is not None:
                    print(err_msg, file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
