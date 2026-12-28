"""Sanitized code-fix report and diagnostic bundle generator for NEEDS_CODE_FIX triage (zero Qt)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from contracts import load_build_info
from workbench.services.ai_supervisor.observers import read_sanitized_logs, sanitize_observer_text
from workbench.services.diagnostics_bundle import export_diagnostics_bundle

_BEIJING = timezone(timedelta(hours=8))
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _format_actions_md(actions: Sequence[Mapping[str, Any]]) -> str:
    if not actions:
        return "- （无前置自动处置动作）"
    lines: list[str] = []
    for idx, act in enumerate(actions, 1):
        tool = str(act.get("tool") or "unknown")
        res = act.get("result") if isinstance(act.get("result"), Mapping) else {}
        ok = bool(res.get("ok"))
        code = str(res.get("code") or ("OK" if ok else "ERROR"))
        msg = sanitize_observer_text(str(res.get("message") or ""))[:180]
        lines.append(f"{idx}. `{tool}` -> `ok={ok}`, `code={code}`: {msg}")
    return "\n".join(lines)


def generate_code_fix_report(
    *,
    base_dir: Path,
    local_dir: Path,
    config: Mapping[str, Any],
    state_file: Path,
    category: str,
    root_cause: str,
    evidence_summary: str,
    suspected_modules: Sequence[str] = (),
    reproduction_steps: str = "",
    fingerprint: str = "",
    actions: Sequence[Mapping[str, Any]] = (),
    dialogs: Sequence[Mapping[str, Any]] = (),
    diagnostics_rows: Sequence[tuple[str, str]] = (),
    feed_status: Mapping[str, Any] | None = None,
    log_file: Path | None = None,
) -> dict[str, Any]:
    """Generate a redacted `AI_CODE_FIX_REPORT.md` plus full sanitized diagnostics ZIP."""
    now = datetime.now(_BEIJING)
    stamp = now.strftime("%Y%m%d_%H%M%S")
    fp_token = _SAFE_TOKEN_RE.sub("", str(fingerprint or "manual"))[:16] or "manual"
    reports_dir = Path(local_dir) / "ai_reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    build_info = load_build_info()
    clean_category = sanitize_observer_text(category or "CODE_BUG")[:40]
    clean_root = sanitize_observer_text(root_cause or "未提供根因摘要")[:600]
    clean_evidence = sanitize_observer_text(evidence_summary or "")[:1200]
    clean_repro = sanitize_observer_text(reproduction_steps or "")[:800]
    modules_list = [sanitize_observer_text(str(m))[:120] for m in suspected_modules if str(m).strip()][:12]

    # Gather recent sanitized error & crash excerpts
    wb_errs = read_sanitized_logs(local_dir, source="workbench", level="ERROR", limit=20)
    crash_tail = read_sanitized_logs(local_dir, source="crash", limit=30)

    md_sections = [
        f"# WH_Helper AI 改码工单报告（{clean_category}）",
        "",
        f"- **生成时间（北京时间）**：{now.isoformat(timespec='seconds')}",
        f"- **版本 / 提交**：`v{build_info.get('version', '--')}` (`{build_info.get('commit', '--')}`)",
        f"- **故障指纹**：`{fp_token}`",
        f"- **分流结论**：`NEEDS_CODE_FIX`",
        "",
        "## 1. 根因判断",
        clean_root,
        "",
        "## 2. 疑似代码模块",
        "\n".join(f"- `{m}`" for m in modules_list) if modules_list else "- （待开发者结合日志进一步定位）",
        "",
        "## 3. 关键证据摘要",
        clean_evidence or "（见随附脱敏诊断包日志）",
        "",
        "## 4. 复现与现场背景",
        clean_repro or "（运行时自动捕获）",
        "",
        "## 5. AI 已尝试的自动处置与回执",
        _format_actions_md(actions),
        "",
    ]

    if dialogs:
        md_sections.append("## 6. 脱敏阻断弹窗快照")
        for dlg in dialogs[:5]:
            title = sanitize_observer_text(str(dlg.get("title") or ""))
            btns = dlg.get("button_labels") or []
            body = " | ".join(sanitize_observer_text(str(b)) for b in (dlg.get("body_texts") or []))
            md_sections.append(f"- 标题：`{title}` · 按钮：`{btns}` · 正文：{body[:240]}")
        md_sections.append("")

    if wb_errs.get("lines"):
        md_sections.extend(
            [
                "## 7. 最近工作台 ERROR 日志节选（已脱敏）",
                "```text",
                *wb_errs["lines"][-15:],
                "```",
                "",
            ]
        )

    if crash_tail.get("lines"):
        md_sections.extend(
            [
                "## 8. 最近 Crash 日志节选（已脱敏）",
                "```text",
                *crash_tail["lines"][-20:],
                "```",
                "",
            ]
        )

    report_md = "\n".join(md_sections)
    report_path = reports_dir / f"AI_CODE_FIX_REPORT_{stamp}_{fp_token}.md"
    report_path.write_text(report_md, encoding="utf-8")

    bundle_path = reports_dir / f"code_fix_bundle_{stamp}_{fp_token}.zip"
    bundle = export_diagnostics_bundle(
        bundle_path,
        base_dir=Path(base_dir),
        config=config,
        state_file=Path(state_file),
        diagnostics_rows=diagnostics_rows,
        feed_status=feed_status,
        log_file=log_file,
        extra_meta={
            "triage": "NEEDS_CODE_FIX",
            "category": clean_category,
            "fingerprint": fp_token,
            "suspected_modules": modules_list,
        },
        extra_text_files={"AI_CODE_FIX_REPORT.md": report_md},
    )

    return {
        "ok": True,
        "action": "export_code_fix_report",
        "report_path": str(report_path),
        "bundle_path": str(bundle.output_path),
        "bundle_bytes": bundle.total_bytes,
        "included_files": list(bundle.included_files),
        "message": f"已生成脱敏改码工单与诊断包: {bundle.output_path.name}",
    }
