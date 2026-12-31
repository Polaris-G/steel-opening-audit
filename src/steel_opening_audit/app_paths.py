"""运行路径与数据目录分离管理（同时兼容源码开发态与 PyInstaller 独立桌面安装态）。

核心设计：
- 只读程序资源（static HTML、tools/libredwg_probe、内置模板、内置 Node 运行时）位于安装目录（_MEIPASS 或源码根）；
- 用户数据目录（批次结果、audit.sqlite、CAD IR 缓存、用户自定义合同规则）独立存放，覆盖升级安装包时绝不丢失历史审核数据。
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


APP_NAME = "钢结构开口审查软件"
USER_DATA_DIR_NAME = "钢结构开口审查数据"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_resource_root() -> Path:
    """只读程序资源根目录（源码态=项目根目录，打包态=可执行文件目录或 _MEIPASS）。"""
    env_res = os.environ.get("STEEL_AUDIT_RESOURCE_ROOT")
    if env_res and Path(env_res).is_dir():
        return Path(env_res).resolve()
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass and Path(meipass).is_dir():
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def get_node_executable() -> str | None:
    """优先使用安装包内置的独立 Node 运行时，其次回退系统 PATH 中的 node。"""
    env_node = os.environ.get("STEEL_AUDIT_NODE_EXE")
    if env_node and Path(env_node).is_file():
        return str(Path(env_node).resolve())

    res_root = get_resource_root()
    candidates = [
        res_root / "runtime" / "node" / "node.exe",
        res_root / "node" / "node.exe",
        Path(sys.executable).resolve().parent / "runtime" / "node" / "node.exe",
    ]
    for c in candidates:
        if c.is_file():
            return str(c.resolve())

    return shutil.which("node")


def get_libredwg_probe_dir(repo_root: Path | None = None) -> Path:
    """定位 tools/libredwg_probe 目录（兼容打包态与源码态）。"""
    base = repo_root if repo_root is not None else get_resource_root()
    cand = base / "tools" / "libredwg_probe"
    if cand.is_dir():
        return cand
    if is_frozen():
        alt = Path(sys.executable).resolve().parent / "tools" / "libredwg_probe"
        if alt.is_dir():
            return alt
    return cand


def get_default_data_dir() -> Path:
    """返回与程序本体分离的默认用户数据根目录。

    - 若设置环境变量 STEEL_AUDIT_DATA_DIR，优先使用；
    - 打包安装态：默认使用 `%USERPROFILE%/Documents/钢结构开口审查数据`，升级软件绝不覆盖用户数据；
    - 源码开发态：默认使用项目根下的 `outputs/`，直接兼容既有批次。
    """
    env_dir = os.environ.get("STEEL_AUDIT_DATA_DIR")
    if env_dir:
        p = Path(env_dir).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    if is_frozen():
        docs = Path.home() / "Documents"
        base = docs if docs.is_dir() else Path.home()
        p = (base / USER_DATA_DIR_NAME).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    p = (get_resource_root() / "outputs").resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_bundled_templates_dir() -> Path:
    """查找内置 data/templates 目录（兼容 PyInstaller _MEIPASS 与安装目录）。"""
    candidates = [get_resource_root() / "data" / "templates"]
    if is_frozen():
        candidates.append(Path(sys.executable).resolve().parent / "data" / "templates")
    for c in candidates:
        if c.is_dir():
            return c
    return candidates[0]


def ensure_user_rules_seeded(data_dir: Path) -> Path:
    """确保用户数据目录的 rules/ 存在，并首次复制内置模板供界面直接选用/编辑（不覆盖已有文件）。"""
    rules_dir = data_dir / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    tpl_dir = get_bundled_templates_dir()
    if tpl_dir.is_dir():
        for f in tpl_dir.glob("*.json"):
            if "layer_map" in f.name:
                continue
            dst = rules_dir / f.name
            if not dst.exists():
                try:
                    shutil.copy2(f, dst)
                except OSError:
                    pass
    return rules_dir
