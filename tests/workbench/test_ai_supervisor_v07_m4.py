"""M4 unit tests for code-fix report generation, AI Ops Center view signals, and release audits."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

from workbench.services.ai_supervisor import (
    AISupervisor,
    AISupervisorConfig,
    LLMResponse,
    LLMToolCall,
    TRIAGE_NEEDS_CODE_FIX,
    generate_code_fix_report,
)


class M4CodeFixReportTests(unittest.TestCase):
    def test_generate_code_fix_report_bundles_markdown_and_excludes_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            local = base / ".local"
            local.mkdir(parents=True)
            state_file = local / "wh6-bridge" / "state.json"
            state_file.parent.mkdir(parents=True)
            state_file.write_text("{}", encoding="utf-8")

            # Place secret files that MUST NEVER enter the diagnostics bundle
            (local / "ai_supervisor.json").write_text(
                '{"mode": "active_full", "api_key": "sk-secretbundledkey1234567890"}',
                encoding="utf-8",
            )
            (local / "ai_supervisor_release.json").write_text(
                '{"mode": "active_full", "api_key": "sk-secretreleasekey1234567890"}',
                encoding="utf-8",
            )
            (local / "wh6_credentials.json").write_text(
                '{"wh6_account": "99887766", "wh6_password": "verysecretpassword"}',
                encoding="utf-8",
            )
            (local / "workbench_runtime.log").write_text(
                "[ERROR] Unhandled KeyError in executor at C:\\Users\\alice\\WH_Helper key=sk-leakedlog1234567890abcd\n",
                encoding="utf-8",
            )

            res = generate_code_fix_report(
                base_dir=base,
                local_dir=local,
                config={"bridge": "wh6", "ctp_front": "tcp://1.2.3.4:30011"},
                state_file=state_file,
                category="UI_DRIFT",
                root_cause="WH6 升级后控件 ID 变更导致定位失败 key=sk-accidental1234567890abcd",
                evidence_summary="executor S02 连续 3 次找不到输入框",
                suspected_modules=["src/bridges/wh6/executor.py", "src/bridges/wh6/ui_tree/wh6_ui_map.json"],
                reproduction_steps="打开 WH6 模拟端并触发切换合约",
                fingerprint="fp_ui_drift_01",
                actions=[
                    {
                        "tool": "run_wh6_recovery_step",
                        "result": {"ok": False, "code": "E_TOOL_ERROR", "message": "failed"},
                    }
                ],
            )
            self.assertTrue(res["ok"])
            report_path = Path(res["report_path"])
            bundle_path = Path(res["bundle_path"])
            self.assertTrue(report_path.is_file())
            self.assertTrue(bundle_path.is_file())

            md_text = report_path.read_text(encoding="utf-8")
            self.assertIn("UI_DRIFT", md_text)
            self.assertIn("src/bridges/wh6/executor.py", md_text)
            self.assertNotIn("sk-accidental1234567890abcd", md_text)
            self.assertNotIn("sk-leakedlog1234567890abcd", md_text)
            self.assertNotIn("alice", md_text)

            with zipfile.ZipFile(bundle_path, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("AI_CODE_FIX_REPORT.md", names)
                self.assertIn("manifest.json", names)
                for forbidden in ("ai_supervisor.json", "ai_supervisor_release.json", "wh6_credentials.json"):
                    self.assertFalse(any(forbidden in n for n in names), f"Bundle must not include {forbidden}")
                all_content = "\n".join(zf.read(n).decode("utf-8", errors="ignore") for n in names)
                self.assertNotIn("sk-secretbundledkey1234567890", all_content)
                self.assertNotIn("sk-secretreleasekey1234567890", all_content)
                self.assertNotIn("verysecretpassword", all_content)

    def test_supervisor_export_code_fix_report_populates_outcome_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp)

            class _Host:
                def is_update_in_progress(self):
                    return False

                def is_shutting_down(self):
                    return False

                def is_user_stopped(self):
                    return False

                def is_write_send_in_flight(self):
                    return False

                def get_sanitized_health(self):
                    return {"bridge_name": "wh6", "connected": True, "engine_crashed": True, "engine_error": "KeyError"}

                def get_sanitized_dialogs(self):
                    return []

                def export_code_fix_report(self, **kwargs):
                    self.called_kwargs = kwargs
                    return {
                        "ok": True,
                        "report_path": str(local / "ai_reports" / "AI_CODE_FIX_REPORT.md"),
                        "bundle_path": str(local / "ai_reports" / "code_fix_bundle.zip"),
                        "message": "已导出改码诊断包",
                    }

                def trigger_reconcile_now(self):
                    return {"ok": True}

                def refresh_account_snapshot(self):
                    return {"ok": True}

                def restart_ctp_worker(self):
                    return {"ok": True}

                def run_wh6_recovery_step(self):
                    return {"ok": True}

                def restart_wh6_terminal(self, reason: str):
                    return {"ok": True, "reason": reason}

                def request_workbench_restart(self, reason: str):
                    return {"ok": True, "reason": reason}

                def request_workbench_shutdown(self, reason: str):
                    return {"ok": True, "reason": reason}

                def notify_operator(self, severity: str, summary: str, advice: str):
                    return {"ok": True}

            class _Client:
                def __init__(self, responses):
                    self._responses = list(responses)

                def chat_with_tools(self, messages, tools, *, timeout=None, model=None):
                    del messages, tools, timeout, model
                    return self._responses.pop(0)

            host = _Host()
            cfg = AISupervisorConfig.parse(mode="active_full", api_key="sk-codefix1234567890abcd")
            sup = AISupervisor(
                config=cfg,
                host=host,
                local_dir=local,
                client=_Client(
                    [
                        LLMResponse(
                            content="确认为代码缺陷，正在导出改码诊断包。",
                            tool_calls=(
                                LLMToolCall(
                                    "c1",
                                    "export_code_fix_report",
                                    {
                                        "category": "CODE_BUG",
                                        "root_cause": "未捕获 KeyError",
                                        "evidence_summary": "engine_error=KeyError",
                                        "suspected_modules": ["src/strategy_core/runtime/runner.py"],
                                    },
                                ),
                            ),
                        ),
                        LLMResponse(content="[TRIAGE:NEEDS_CODE_FIX] 已自动导出脱敏诊断包与改码报告。"),
                    ]
                ),
            )
            out = sup.diagnose_once(trigger_reason="ENGINE_CRASHED")
            self.assertTrue(out.ok)
            self.assertEqual(out.triage, TRIAGE_NEEDS_CODE_FIX)
            self.assertTrue(out.bundle_path.endswith("code_fix_bundle.zip"))
            self.assertTrue(out.report_path.endswith("AI_CODE_FIX_REPORT.md"))


class M4ReleaseAuditTests(unittest.TestCase):
    def test_release_green_and_portable_ai_config_audits(self) -> None:
        release_dir = Path(__file__).resolve().parents[2] / "release"
        if str(release_dir) not in sys.path:
            sys.path.insert(0, str(release_dir))
        import build_green
        import build_portable

        # 1) Portable & desensitized builds forbid all AI runtime/release artifacts
        for bad_name in (
            "ai_supervisor.json",
            "ai_supervisor_release.json",
            "ai_remediation_state.json",
            "ai_remediation.log",
            "ai_popup_suggestions.jsonl",
            "ai_backups",
            "ai_reports",
            "recovery_resume_token.json",
        ):
            self.assertTrue(build_portable._is_forbidden_packaged_name(bad_name), f"{bad_name} must be forbidden")

        # 2) _validate_release_ai_config validates good config and rejects bad/empty/dev-path config
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good_ai = root / "ai_good.json"
            good_ai.write_text(
                json.dumps(
                    {
                        "mode": "active_full",
                        "base_url": "https://api.deepseek.com/v1",
                        "model": "deepseek-chat",
                        "reasoner_model": "deepseek-reasoner",
                        "api_key": "sk-releasevalid1234567890",
                    }
                ),
                encoding="utf-8",
            )
            build_green._validate_release_ai_config(good_ai)

            no_key_ai = root / "ai_nokey.json"
            no_key_ai.write_text(json.dumps({"mode": "active_full", "api_key": ""}), encoding="utf-8")
            with self.assertRaises(ValueError):
                build_green._validate_release_ai_config(no_key_ai)

            # 3) _audit_green_tree allows .local/ai_supervisor.json ONLY when include_credentials + include_ai_config
            pkg = root / "WH_Helper_v0.7.0"
            (pkg / "runtime").mkdir(parents=True)
            (pkg / "runtime" / "python.exe").write_bytes(b"MZ")
            (pkg / "runtime" / "pythonw.exe").write_bytes(b"MZ")
            (pkg / "runtime" / "launch_green.py").write_text("# ok\n", encoding="utf-8")
            (pkg / "runtime" / "python312._pth").write_text(".\n../src\nimport site\n", encoding="utf-8")
            (pkg / "WH_Helper.exe").write_bytes(b"MZ")
            (pkg / "src" / "bridges" / "wh6" / "ui_tree").mkdir(parents=True)
            (pkg / "src" / "bridges" / "wh6" / "ui_tree" / "wh6_ui_map.json").write_text("{}", encoding="utf-8")
            (pkg / "scripts").mkdir(parents=True)
            (pkg / "scripts" / "run_wh6_workbench.py").write_text("# ok\n", encoding="utf-8")
            (pkg / "build_info.json").write_text('{"version":"0.7.0"}', encoding="utf-8")
            (pkg / "config").mkdir(parents=True)
            for fname in build_portable.ALLOWED_CONFIG_FILES:
                (pkg / "config" / fname).write_text("{}", encoding="utf-8")
            (pkg / ".local").mkdir(parents=True)
            (pkg / ".local" / "wh6_credentials.json").write_text(
                '{"wh6_account":"sim","wh6_password":"sim"}',
                encoding="utf-8",
            )
            (pkg / ".local" / "ai_supervisor.json").write_text(good_ai.read_text(encoding="utf-8"), encoding="utf-8")

            # Passes when include_credentials=True and include_ai_config=True
            build_green._audit_green_tree(pkg, include_credentials=True, include_ai_config=True)

            # Fails when include_ai_config=False or include_credentials=False
            with self.assertRaises(RuntimeError):
                build_green._audit_green_tree(pkg, include_credentials=True, include_ai_config=False)
            with self.assertRaises(RuntimeError):
                build_green._audit_green_tree(pkg, include_credentials=False, include_ai_config=False)


class M4DiagnosticsViewAISignalsTests(unittest.TestCase):
    def test_ai_ops_center_view_signals_and_pure_rendering(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        from workbench.views.diagnostics_view import DiagnosticsSectionView

        app = QApplication.instance() or QApplication([])
        del app
        view = DiagnosticsSectionView()
        asked: list[tuple[str, bool]] = []
        rolled_back: list[bool] = []
        opened: list[bool] = []
        view.ai_ask_requested.connect(lambda q, deep: asked.append((q, deep)))
        view.ai_rollback_requested.connect(lambda: rolled_back.append(True))
        view.ai_open_reports_requested.connect(lambda: opened.append(True))

        view.ai_question_input.setText("为什么今天没开仓？")
        view.ai_deep_checkbox.setChecked(True)
        view.ai_ask_btn.click()
        self.assertEqual(asked, [("为什么今天没开仓？", True)])
        self.assertEqual(view.ai_question_input.text(), "")

        view.render_ai_metrics("今日配额：事件 1/30 · 调用 2/120 · 深度推理 1/20")
        self.assertIn("1/30", view.ai_metrics_label.text())
        view.set_ai_rollback_enabled(True, tooltip="可回滚")
        view.ai_rollback_btn.click()
        view.ai_open_reports_btn.click()
        self.assertEqual(rolled_back, [True])
        self.assertEqual(opened, [True])
        view.close()


class M4RecoveryResumeTokenTests(unittest.TestCase):
    def test_one_time_token_ttl_bridge_isolation_and_revocation(self) -> None:
        from contracts.lifecycle import (
            RECOVERY_RESUME_TOKEN_FILENAME,
            clear_recovery_resume_token,
            consume_recovery_resume_token,
            write_recovery_resume_token,
        )

        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp)
            now = [10_000.0]

            # 1. Valid one-time consume deletes token immediately
            p = write_recovery_resume_token(
                local,
                bridge_name="wh6",
                reason="AI deadlock recovery",
                ttl_seconds=120.0,
                clock=lambda: now[0],
            )
            self.assertTrue(p.is_file())
            tok = consume_recovery_resume_token(local, expected_bridge="wh6", clock=lambda: now[0] + 30.0)
            assert tok is not None
            self.assertEqual(tok["bridge_name"], "wh6")
            self.assertFalse((local / RECOVERY_RESUME_TOKEN_FILENAME).exists())
            self.assertIsNone(consume_recovery_resume_token(local, expected_bridge="wh6", clock=lambda: now[0] + 31.0))

            # 2. Expired token returns None and still deletes stale file
            write_recovery_resume_token(local, bridge_name="wh6", ttl_seconds=60.0, clock=lambda: now[0])
            self.assertIsNone(consume_recovery_resume_token(local, expected_bridge="wh6", clock=lambda: now[0] + 90.0))
            self.assertFalse((local / RECOVERY_RESUME_TOKEN_FILENAME).exists())

            # 3. Cross-bridge mismatch (mock vs wh6) is rejected and deleted
            write_recovery_resume_token(local, bridge_name="mock", ttl_seconds=120.0, clock=lambda: now[0])
            self.assertIsNone(consume_recovery_resume_token(local, expected_bridge="wh6", clock=lambda: now[0] + 5.0))
            self.assertFalse((local / RECOVERY_RESUME_TOKEN_FILENAME).exists())

            # 4. Manual stop revocation removes token
            write_recovery_resume_token(local, bridge_name="wh6", ttl_seconds=120.0, clock=lambda: now[0])
            clear_recovery_resume_token(local)
            self.assertFalse((local / RECOVERY_RESUME_TOKEN_FILENAME).exists())

    def test_workbench_only_arms_auto_resume_when_recovery_env_and_token_both_present(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from unittest.mock import patch

        from PySide6.QtWidgets import QApplication

        from contracts.lifecycle import ENV_RECOVERY_RESTARTED, write_recovery_resume_token
        from workbench.app import StrategyWorkbench

        app = QApplication.instance() or QApplication([])
        del app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            local_dir = root / ".local"
            cfg_dir.mkdir()
            local_dir.mkdir()
            rt = cfg_dir / "runtime.json"
            rt.write_text(
                json.dumps(
                    {
                        "bridge": "mock",
                        "ctp_front": "",
                        "broker_id": "9999",
                        "state_file": ".local/mock-bridge/state.json",
                        "trade_file": "config/trade.json",
                        "symbols_file": "config/symbols.json",
                    }
                ),
                encoding="utf-8",
            )
            (cfg_dir / "trade.json").write_text("{}", encoding="utf-8")
            (cfg_dir / "symbols.json").write_text("[]", encoding="utf-8")

            # Case A: Normal startup (no ENV_RECOVERY_RESTARTED) consumes and discards stray token
            write_recovery_resume_token(local_dir, bridge_name="mock", reason="stray")
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop(ENV_RECOVERY_RESTARTED, None)
                wb_normal = StrategyWorkbench(config_path=rt, bridge_name="mock", auto_refresh_ms=0)
                try:
                    self.assertIsNone(wb_normal._pending_recovery_resume_token)
                finally:
                    wb_normal.close()

            # Case B: Recovery restart WITH valid token arms _pending_recovery_resume_token
            write_recovery_resume_token(local_dir, bridge_name="mock", reason="AI_RECOVERY")
            with patch.dict(os.environ, {ENV_RECOVERY_RESTARTED: "1"}, clear=False):
                wb_rec = StrategyWorkbench(config_path=rt, bridge_name="mock", auto_refresh_ms=0)
                try:
                    self.assertIsNotNone(wb_rec._pending_recovery_resume_token)
                finally:
                    wb_rec.close()

            # Case C: Recovery restart WITHOUT token (strategy was stopped) stays standby
            with patch.dict(os.environ, {ENV_RECOVERY_RESTARTED: "1"}, clear=False):
                wb_idle = StrategyWorkbench(config_path=rt, bridge_name="mock", auto_refresh_ms=0)
                try:
                    self.assertIsNone(wb_idle._pending_recovery_resume_token)
                finally:
                    wb_idle.close()


if __name__ == "__main__":
    unittest.main()
