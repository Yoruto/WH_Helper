# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir spec for WH_Helper portable Windows x64 distribution."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from PyInstaller.utils.hooks import collect_all

release_dir = Path(SPECPATH).resolve()
repo_root = release_dir.parent
src_dir = repo_root / "src"

ui_map_path = src_dir / "bridges" / "wh6" / "ui_tree" / "wh6_ui_map.json"
if not ui_map_path.is_file():
    raise FileNotFoundError(f"Required WH6 UI map resource missing: {ui_map_path}")

build_info_path = repo_root / "build" / "build_info.json"

if importlib.util.find_spec("openctp_ctp") is None:
    raise RuntimeError(
        "openctp_ctp is required to build the WH_Helper portable package "
        "(must not silently omit CTP market-data binaries)."
    )

ctp_datas, ctp_binaries, ctp_hiddenimports = collect_all("openctp_ctp")

datas = [
    (str(ui_map_path), "bridges/wh6/ui_tree"),
    *ctp_datas,
]
if build_info_path.is_file():
    datas.append((str(build_info_path), "."))

hiddenimports = [
    *ctp_hiddenimports,
    "openctp_ctp.thostmduserapi",
    "strategy_core.market.ctp_worker",
    "win32api",
    "win32clipboard",
    "win32con",
    "win32gui",
    "win32process",
    "win32com.client",
    "pywintypes",
    "comtypes",
    "comtypes.client",
    "comtypes.gen",
    "psutil",
]

excludes = [
    "pytest",
    "_pytest",
    "online_trader",
    "tkinter",
]

analysis = Analysis(
    [str(release_dir / "entry.py")],
    pathex=[str(src_dir)],
    binaries=ctp_binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(analysis.pure)

exe = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="WH_Helper",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    contents_directory="_internal",
)

coll = COLLECT(
    exe,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=False,
    name="WH_Helper",
)
