"""Startup auto-update check & download progress dialog (OnlineTrader-style UX).

Invoked as an isolated subprocess by ``runtime/bootstrap_updater.py`` before launching
the active version so ``bootstrap_updater.py`` itself keeps zero imports from ``src/``.
Any failure, timeout, or user cancellation silently falls back to the current version.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from queue import Empty, SimpleQueue
import sys
from threading import Event, Thread
from typing import Any

from workbench.services.update_service import (
    UpdateError,
    UpdateService,
    is_managed_installation,
    load_active_version,
    load_pending_candidate,
)


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{max(0, int(num_bytes))} B"


def should_prompt_startup_update(root: Path, current_version: str) -> bool:
    """Return True only for a managed root with update-source.json and no pending update yet."""
    root_path = Path(root)
    if not is_managed_installation(root_path):
        return False
    if not (root_path / "update-source.json").is_file():
        return False
    try:
        active = load_active_version(root_path)
        if not active or active != current_version:
            return False
        return load_pending_candidate(root_path, active) is None
    except Exception:
        return False


def run_startup_update_dialog(root: Path, current_version: str) -> dict[str, Any] | None:
    """Check and download updates with a skippable QProgressDialog before launching the workbench."""
    root_path = Path(root).resolve()
    if not should_prompt_startup_update(root_path, current_version):
        return None

    import os

    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return None

    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication, QProgressDialog

    app = QApplication.instance() or QApplication([])
    dialog = QProgressDialog("正在检查软件更新…", "跳过本次", 0, 0)
    dialog.setWindowTitle("WH_Helper 自动更新")
    dialog.setMinimumDuration(0)
    dialog.setAutoClose(False)
    dialog.setAutoReset(False)
    dialog.setMinimumWidth(420)
    dialog.show()

    updates: SimpleQueue[tuple[str, str | None, int, int]] = SimpleQueue()
    finished: SimpleQueue[dict[str, Any] | None] = SimpleQueue()
    cancelled = Event()
    loop = QEventLoop(dialog)
    result_holder: list[dict[str, Any] | None] = [None]

    def on_progress(stage: str, version: str | None, downloaded: int, total: int) -> None:
        if cancelled.is_set():
            raise UpdateError("已跳过本次启动更新")
        updates.put((stage, version, downloaded, total))

    def worker() -> None:
        try:
            svc = UpdateService(root=root_path, current_version=current_version)
            res = svc.check_and_download(on_progress=on_progress)
        except Exception:
            res = None
        finished.put(res)

    def poll() -> None:
        while True:
            try:
                stage, version, downloaded, total = updates.get_nowait()
            except Empty:
                break
            if stage == "CHECKING":
                dialog.setRange(0, 0)
                dialog.setLabelText("正在检查软件更新…")
            elif stage == "DOWNLOADING":
                if total > 0:
                    dialog.setRange(0, 1000)
                    dialog.setValue(min(1000, int(downloaded * 1000 / total)))
                    dialog.setLabelText(
                        f"正在下载新版本 {version}（{_format_size(downloaded)} / {_format_size(total)}）…"
                    )
                else:
                    dialog.setRange(0, 0)
                    dialog.setLabelText(f"正在下载新版本 {version}…")
            elif stage == "VERIFYING":
                dialog.setRange(0, 0)
                dialog.setLabelText(f"正在校验并准备自动安装 {version}…")
        if cancelled.is_set():
            loop.quit()
            return
        try:
            result_holder[0] = finished.get_nowait()
        except Empty:
            return
        loop.quit()

    def on_cancel() -> None:
        cancelled.set()
        loop.quit()

    timer = QTimer(dialog)
    timer.setInterval(50)
    timer.timeout.connect(poll)
    dialog.canceled.connect(on_cancel)
    dialog.rejected.connect(on_cancel)
    Thread(target=worker, name="WHHelperStartupUpdate", daemon=True).start()
    timer.start()
    loop.exec()
    timer.stop()
    dialog.close()
    app.processEvents()
    return result_holder[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="受控绿色包根目录")
    parser.add_argument("--version", required=True, help="当前激活版本号")
    args = parser.parse_args(argv)
    try:
        run_startup_update_dialog(args.root, args.version)
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
