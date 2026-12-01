# -*- mode: python ; coding: utf-8 -*-
"""Single-file tray robot: room + host name -> quiet collector + browser sender."""

from pathlib import Path

ROOT = Path(SPECPATH).resolve()

a = Analysis(
    [str(ROOT / "robot_app" / "app.py")],
    pathex=[str(ROOT), str(ROOT / "robot_app")],
    binaries=[],
    datas=[
        (str(ROOT / "robot_app" / "robot.ico"), "robot_app"),
        (str(ROOT / "robot_app" / "tray.png"), "robot_app"),
    ],
    hiddenimports=[
        "pystray._win32",
        "pystray._util",
        "win32api",
        "win32con",
        "win32gui",
        "PIL._tkinter_finder",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["PyQt5", "PySide2", "PySide6", "matplotlib", "numpy", "scipy", "pandas"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="DouyinDanmaku-robot",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / "robot_app" / "robot.ico"),
)
