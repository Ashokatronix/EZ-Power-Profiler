# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec file for Windows and Linux builds of Coin Cell Battery Simulator."""

from pathlib import Path

project_root = Path(SPECPATH)

a = Analysis(
    ["main.py"],
    pathex=[str(project_root)],
    binaries=[],
    datas=[
        (str(project_root / "profiles"), "profiles"),
        (str(project_root / "gui" / "assets"), "gui/assets"),
    ],
    hiddenimports=[
        "ppk2_api",
        "ppk2_api.ppk2_api",
        "serial.tools.list_ports",
        "pyqtgraph",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="CoinCellBatterySimulator",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
)
