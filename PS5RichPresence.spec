# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for PS5 Rich Presence.

Produces a single-file, windowless executable at dist/PS5RichPresence.exe with
the ps5debug-NG payload baked in, so recipients need nothing else installed.
"""
from pathlib import Path

here = Path(SPECPATH)

# Bake every payload in payloads/ into the exe under the same folder name.
payloads = [(str(p), "payloads") for p in sorted((here / "payloads").glob("*.elf"))]

a = Analysis(
    ["ps5rpc.py"],
    pathex=[str(here)],
    binaries=[],
    datas=payloads,
    hiddenimports=[
        "pystray._win32",       # pystray picks its backend at runtime
        "ps5dbg.discover",      # imported lazily, so PyInstaller can't see it
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "numpy"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="PS5RichPresence",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,                  # UPX-compressed exes trip antivirus heuristics
    runtime_tmpdir=None,
    console=False,              # tray app: never open a console window
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(here / "assets" / "icon.ico"),
)
