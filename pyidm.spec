# -*- mode: python ; coding: utf-8 -*-
import os
import sys
from PyInstaller.utils.hooks import collect_data_files, collect_submodules
from kivymd import hooks_path as kivymd_hooks_path

is_win = sys.platform == "win32"
is_mac = sys.platform == "darwin"
is_linux = sys.platform.startswith("linux")

# Windows Kivy SDL2/GLEW DLLs
dep_trees = []
if is_win:
    from kivy_deps import glew, sdl2
    dep_trees = [Tree(p) for p in (sdl2.dep_bins + glew.dep_bins)]

# Platform-specific plyer backends
if is_win:
    plyer_imports = [
        "plyer.platforms.win.filechooser",
        "plyer.platforms.win.notification",
    ]
    app_icon = "assets/icon.ico"
elif is_mac:
    plyer_imports = [
        "plyer.platforms.macosx.filechooser",
        "plyer.platforms.macosx.notification",
    ]
    app_icon = "assets/icon.icns"
else:
    plyer_imports = [
        "plyer.platforms.linux.filechooser",
        "plyer.platforms.linux.notification",
    ]
    app_icon = "assets/icon_512.png"

def _safe_collect_data_files(pkg: str):
    try:
        return collect_data_files(pkg)
    except Exception:
        return []

ejs_imports = []
try:
    ejs_imports = collect_submodules("yt_dlp_ejs")
except Exception:
    ejs_imports = []

hidden_imports = [
    *plyer_imports,
    *ejs_imports,
    "kivymd.icon_definitions",
] + collect_submodules("core")

# Bundle OS-specific FFmpeg + Deno binaries if present in ./bin
bundled_binaries = []
if os.path.isdir("bin"):
    exe_names = (
        ("ffmpeg.exe", "ffprobe.exe", "deno.exe")
        if is_win
        else ("ffmpeg", "ffprobe", "deno")
    )
    for exe_name in exe_names:
        bin_path = os.path.join("bin", exe_name)
        if os.path.isfile(bin_path):
            bundled_binaries.append((bin_path, "bin"))

a = Analysis(
    ["main.py"],
    pathex=["."],
    binaries=bundled_binaries,
    datas=[
        ("ui/main.kv", "ui"),
        ("ui/pages", "ui/pages"),
        ("assets", "assets"),
        *collect_data_files("playwright"),
        *_safe_collect_data_files("yt_dlp_ejs"),
    ],
    hiddenimports=hidden_imports,
    hookspath=[kivymd_hooks_path],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "ruff"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PyIDM",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=not is_mac,  # UPX can break code-signing on macOS
    console=False,
    icon=app_icon if os.path.exists(app_icon) else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    *dep_trees,
    strip=False,
    upx=not is_mac,
    upx_exclude=[],
    name="PyIDM",
)

# macOS .app bundle
if is_mac:
    app = BUNDLE(
        coll,
        name="PyIDM.app",
        icon=app_icon if os.path.exists(app_icon) else None,
        bundle_identifier="org.pyidm.pyidm",
    )