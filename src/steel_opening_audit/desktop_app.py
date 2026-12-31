"""无黑框独立桌面窗口启动器（使用本机 Edge/Chrome App 模式运行独立桌面窗口，关闭窗口自动安全停服）。"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import webbrowser

from .app_paths import APP_NAME, get_default_data_dir
from .workbench import create_workbench_server

BROWSER_CANDIDATES = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
)


def find_app_mode_browser() -> Path | None:
    """查找支持 --app 独立桌面窗口模式的本机 Edge 或 Chrome。"""
    for p in BROWSER_CANDIDATES:
        if p.is_file():
            return p
    for name in ("msedge", "msedge.exe", "chrome", "chrome.exe"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def pick_free_local_port(preferred: int = 8765) -> int:
    """优先绑定 preferred 端口；已被占用时自动向系统申请空闲回环端口。"""
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return int(s.getsockname()[1])
            except OSError:
                continue
    return 0


def launch_desktop_app(
    data_dir: str | Path | None = None,
    preferred_port: int = 8765,
    headless_check: bool = False,
) -> int:
    """启动本地独立桌面应用：启动 127.0.0.1 服务 -> 拉起独立应用窗口 -> 关闭窗口后清理退出。"""
    resolved_data = Path(data_dir).resolve() if data_dir else get_default_data_dir()
    resolved_data.mkdir(parents=True, exist_ok=True)
    port = pick_free_local_port(preferred_port)

    server = create_workbench_server(
        outputs_dir=resolved_data,
        host="127.0.0.1",
        port=port,
        cache_dir=resolved_data / "cache" / "cad_ir",
    )
    actual_port = int(server.server_address[1])
    url = f"http://127.0.0.1:{actual_port}/"

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    if headless_check:
        server.shutdown()
        server.server_close()
        return 0

    browser_exe = find_app_mode_browser()
    profile_dir = Path(tempfile.mkdtemp(prefix="steel_opening_audit_app_"))
    try:
        if browser_exe is not None:
            cmd = [
                str(browser_exe),
                f"--app={url}",
                f"--user-data-dir={profile_dir}",
                "--window-size=1440,900",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
            ]
            # Wait until user closes the standalone app window
            proc = subprocess.Popen(cmd)
            proc.wait()
        else:
            webbrowser.open(url)
            print(f"{APP_NAME} 已在浏览器打开：{url}（按 Ctrl+C 退出）")
            while server_thread.is_alive():
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(profile_dir, ignore_errors=True)
    return 0
