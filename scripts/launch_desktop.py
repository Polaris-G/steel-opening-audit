"""桌面软件独立启动入口（同时作为源码直接启动脚本与后续 PyInstaller .exe 入口）。"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

if not getattr(sys, "frozen", False):
    ROOT = Path(__file__).resolve().parents[1]
    SRC = ROOT / "src"
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))

from steel_opening_audit.desktop_app import launch_desktop_app  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="启动钢结构构件开口审查软件（桌面独立窗口）")
    parser.add_argument("--data-dir", default=None, help="可选：指定独立用户数据目录")
    parser.add_argument("--port", type=int, default=8765, help="首选本地回环端口（默认 8765）")
    parser.add_argument("--self-check", action="store_true", help="仅自检启动链路后立即退出")
    args = parser.parse_args()
    return launch_desktop_app(data_dir=args.data_dir, preferred_port=args.port, headless_check=args.self_check)


if __name__ == "__main__":
    raise SystemExit(main())
