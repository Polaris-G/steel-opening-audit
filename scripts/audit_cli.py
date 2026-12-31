"""跨终端统一 CLI 启动脚本（兼容 Windows PowerShell / CMD / Git Bash，无需手动设置 PYTHONPATH）。"""

from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from steel_opening_audit.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
