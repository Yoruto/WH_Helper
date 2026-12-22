"""Automated guard ensuring all error codes, reasons, actions, and enums have Chinese translations."""

from __future__ import annotations

from pathlib import Path
import re
import sys
import unittest
from urllib.error import URLError

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_ROOT = _REPO_ROOT / "src"
sys.path.insert(0, str(_SRC_ROOT))

from contracts import AccountConnectionState, BridgeError, OrderStatus
from workbench.error_catalog import (
    ERROR_CODES,
    ORDER_STATUS_LABELS,
    translate_exception,
    translate_exec_result,
    translate_feed_state,
    translate_offset,
    translate_order_status,
    translate_side,
)
from workbench.reasons import (
    ACCOUNT_STATE_SHORT_LABELS,
    ENTRY_MESSAGES,
    RECOVERY_ACTION_MESSAGES,
    WARNING_CODES,
)


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


class ErrorCatalogCoverageGuardTests(unittest.TestCase):
    def test_all_e_star_error_codes_in_src_are_translated_in_chinese(self) -> None:
        code_pat = re.compile(r'["\'](E_[A-Z0-9_]+)["\']')
        missing: dict[str, str] = {}
        for p in sorted(_SRC_ROOT.rglob("*.py")):
            if p.name == "error_catalog.py":
                continue
            txt = p.read_text(encoding="utf-8")
            for i, line in enumerate(txt.splitlines(), 1):
                for m in code_pat.finditer(line):
                    code = m.group(1)
                    if code not in ERROR_CODES:
                        missing.setdefault(code, f"{p.relative_to(_REPO_ROOT)}:{i}")
        self.assertEqual(missing, {}, f"Untranslated E_* error codes in src/: {missing}")
        for code, info in ERROR_CODES.items():
            self.assertTrue(_has_cjk(info.title), f"ERROR_CODES[{code}].title lacks Chinese: {info.title!r}")
            self.assertTrue(_has_cjk(info.advice), f"ERROR_CODES[{code}].advice lacks Chinese: {info.advice!r}")

    def test_all_strategy_decision_reasons_are_translated_in_chinese(self) -> None:
        pat = re.compile(r'["\']reason["\']\s*:\s*["\']([A-Z][A-Z0-9_]+)["\']|reason\s*=\s*["\']([A-Z][A-Z0-9_]+)["\']')
        missing: dict[str, str] = {}
        for p in sorted((_SRC_ROOT / "strategy_core").rglob("*.py")):
            txt = p.read_text(encoding="utf-8")
            for i, line in enumerate(txt.splitlines(), 1):
                for m in pat.finditer(line):
                    code = m.group(1) or m.group(2)
                    if code and code not in ENTRY_MESSAGES:
                        missing.setdefault(code, f"{p.relative_to(_REPO_ROOT)}:{i}")
        self.assertEqual(missing, {}, f"Untranslated decision reasons in strategy_core/: {missing}")
        for code, msg in ENTRY_MESSAGES.items():
            self.assertTrue(_has_cjk(msg), f"ENTRY_MESSAGES[{code}] lacks Chinese: {msg!r}")

    def test_all_wh6_recovery_actions_are_translated_in_chinese(self) -> None:
        pat = re.compile(r'last_action\s*=\s*["\']([A-Z][A-Z0-9_]+)["\']|action\s*=\s*["\']([A-Z][A-Z0-9_]+)["\']')
        missing: dict[str, str] = {}
        for p in sorted((_SRC_ROOT / "bridges" / "wh6").rglob("*.py")):
            txt = p.read_text(encoding="utf-8")
            for i, line in enumerate(txt.splitlines(), 1):
                for m in pat.finditer(line):
                    code = m.group(1) or m.group(2)
                    if code and code not in RECOVERY_ACTION_MESSAGES:
                        missing.setdefault(code, f"{p.relative_to(_REPO_ROOT)}:{i}")
        self.assertEqual(missing, {}, f"Untranslated recovery actions in bridges/wh6/: {missing}")
        for code, msg in RECOVERY_ACTION_MESSAGES.items():
            self.assertTrue(_has_cjk(msg), f"RECOVERY_ACTION_MESSAGES[{code}] lacks Chinese: {msg!r}")

    def test_all_enums_and_warning_codes_have_chinese_labels(self) -> None:
        for st in OrderStatus:
            self.assertIn(st.value, ORDER_STATUS_LABELS)
            self.assertTrue(_has_cjk(ORDER_STATUS_LABELS[st.value]))
        for st in AccountConnectionState:
            self.assertIn(st.value, ACCOUNT_STATE_SHORT_LABELS)
            self.assertTrue(_has_cjk(ACCOUNT_STATE_SHORT_LABELS[st.value]))
        for key, (code, label, hint) in WARNING_CODES.items():
            self.assertTrue(code.startswith(("W", "E", "I")), f"Invalid warning code prefix for {key}: {code}")
            self.assertTrue(_has_cjk(label), f"WARNING_CODES[{key}].label lacks Chinese: {label!r}")
            self.assertTrue(_has_cjk(hint), f"WARNING_CODES[{key}].hint lacks Chinese: {hint!r}")

    def test_translators_convert_raw_english_and_python_exceptions(self) -> None:
        # Known BridgeError code
        msg_code = translate_exception(BridgeError("Timed out", code="E_WH6_LOGIN_TIMEOUT"))
        self.assertIn("[E108]", msg_code)
        self.assertIn("登录超时", msg_code)

        # Common Python exceptions
        self.assertIn("[E512]", translate_exception(PermissionError("denied")))
        self.assertIn("[E513]", translate_exception(FileNotFoundError("missing")))
        self.assertIn("[E321]", translate_exception(URLError("offline")))

        # Unknown English exception falls back cleanly with [E599]
        fallback = translate_exception(RuntimeError("totally unknown english boom"))
        self.assertIn("[E599]", fallback)
        self.assertIn("操作异常", fallback)

        # Exec results, order status, side, offset, feed state
        self.assertEqual(
            translate_exec_result(OrderStatus.FILLED, "CONFIRMED_NO_DIALOG"), "已成交（已确认，无二次弹窗）"
        )
        self.assertIn("未识别状态「报送」", translate_exec_result(OrderStatus.UNKNOWN, "UNKNOWN_STATUS:报送"))
        self.assertIn(
            "《文华财经》",
            translate_exec_result(OrderStatus.REJECTED, "UNKNOWN_POPUP:class=#32770, title=《文华财经》"),
        )
        self.assertEqual(translate_order_status(OrderStatus.PARTIAL), "部分成交")
        self.assertEqual(translate_side("BUY"), "买")
        self.assertEqual(translate_offset("CLOSE_TODAY"), "平今")
        self.assertEqual(translate_feed_state("READY"), "就绪")


if __name__ == "__main__":
    unittest.main()
