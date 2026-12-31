# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：生成完全独立离线桌面应用 dist/钢结构开口审查软件/钢结构开口审查软件.exe"""

from pathlib import Path
from PyInstaller.utils.hooks import collect_dynamic_libs

SPEC_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SPEC_DIR.parent
SRC_DIR = REPO_ROOT / "src"

shapely_bins = collect_dynamic_libs("shapely")

datas = [
    (str(SRC_DIR / "steel_opening_audit" / "static" / "workbench.html"), "src/steel_opening_audit/static"),
    (str(REPO_ROOT / "data" / "templates" / "contract_rule_template.json"), "data/templates"),
    (str(REPO_ROOT / "data" / "templates" / "sample_contract_rule_v1.json"), "data/templates"),
    (str(REPO_ROOT / "data" / "templates" / "layer_map_template.json"), "data/templates"),
    (str(REPO_ROOT / "data" / "templates" / "layer_map_tekla_ac1015.json"), "data/templates"),
]

excludes = [
    "matplotlib",
    "scipy",
    "pandas",
    "IPython",
    "jupyter",
    "notebook",
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
    "torch",
    "cv2",
    "sklearn",
    "numba",
    "llvmlite",
    "sympy",
    "pytest",
    "sphinx",
    "bokeh",
    "dask",
]

a = Analysis(
    [str(REPO_ROOT / "scripts" / "launch_desktop.py")],
    pathex=[str(SRC_DIR)],
    binaries=shapely_bins,
    datas=datas,
    hiddenimports=[
        "steel_opening_audit",
        "steel_opening_audit.app_paths",
        "steel_opening_audit.desktop_app",
        "steel_opening_audit.workbench",
        "steel_opening_audit.pipeline",
        "steel_opening_audit.batch_runner",
        "steel_opening_audit.openings",
        "steel_opening_audit.detector",
        "steel_opening_audit.rules",
        "steel_opening_audit.exporter",
        "steel_opening_audit.svg_render",
        "steel_opening_audit.cad_extract",
        "steel_opening_audit.dwg_probe",
        "steel_opening_audit.inventory",
        "steel_opening_audit.acceptance",
        "ezdxf",
        "shapely",
        "numpy",
        "openpyxl",
        "pydantic",
        "sqlite3",
        "tkinter",
        "tkinter.filedialog",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="钢结构开口审查软件",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(SPEC_DIR / "app_icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="钢结构开口审查软件",
)
