"""第 1 小步桌面软件测试：用户数据目录分离、后台异步扫描、规则可视化保存与一键重判、桌面启动器自检。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

_ROOT = Path(__file__).resolve().parents[1]
for _p in (_ROOT / "src", _ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from generate_synthetic_fixtures import generate_fixtures
from steel_opening_audit.app_paths import ensure_user_rules_seeded, get_default_data_dir, get_node_executable
from steel_opening_audit.desktop_app import launch_desktop_app, pick_free_local_port
from steel_opening_audit.workbench import create_workbench_server


def _http_json(url: str, payload: dict | None = None) -> tuple[int, dict]:
    if payload is not None:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
    else:
        req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestDesktopApp(unittest.TestCase):
    def test_user_data_dir_isolation_and_launcher_self_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom_data = Path(tmp) / "isolated_user_data"
            old_env = os.environ.get("STEEL_AUDIT_DATA_DIR")
            os.environ["STEEL_AUDIT_DATA_DIR"] = str(custom_data)
            try:
                resolved = get_default_data_dir()
                self.assertEqual(resolved, custom_data.resolve())
                rules_dir = ensure_user_rules_seeded(resolved)
                self.assertTrue((rules_dir / "contract_rule_template.json").is_file())
                self.assertIsNotNone(get_node_executable())
                self.assertGreater(pick_free_local_port(0), 0)
                self.assertEqual(launch_desktop_app(data_dir=custom_data, preferred_port=0, headless_check=True), 0)
            finally:
                if old_env is None:
                    os.environ.pop("STEEL_AUDIT_DATA_DIR", None)
                else:
                    os.environ["STEEL_AUDIT_DATA_DIR"] = old_env

    def test_gui_async_scan_rule_save_and_one_click_rejudge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fx_dir = tmp_path / "fx_input"
            data_dir = tmp_path / "user_data"
            generate_fixtures(fx_dir)

            server = create_workbench_server(outputs_dir=data_dir, host="127.0.0.1", port=0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # 1. Check /api/app-info and seeded /api/rules
                st, info = _http_json(f"{base}/api/app-info")
                self.assertEqual(st, 200)
                self.assertEqual(Path(info["data_dir"]).resolve(), data_dir.resolve())

                st, rules_resp = _http_json(f"{base}/api/rules")
                self.assertEqual(st, 200)
                self.assertGreaterEqual(len(rules_resp["rules"]), 1)

                # 2. Launch background GUI scan job (UNCONFIGURED mode)
                st, scan_job = _http_json(
                    f"{base}/api/jobs/scan",
                    {
                        "input_dir": str(fx_dir),
                        "project_name": "桌面端新建扫描测试",
                        "mode": "single",
                        "rule_path": "",
                        "render_svg": True,
                    },
                )
                self.assertEqual(st, 200)
                jid = scan_job["job_id"]

                # Poll until COMPLETED
                final_job = None
                for _ in range(80):
                    st, j = _http_json(f"{base}/api/jobs/status?id={urllib.parse.quote(jid)}")
                    self.assertEqual(st, 200)
                    if j["status"] in ("COMPLETED", "FAILED"):
                        final_job = j
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(final_job)
                self.assertEqual(final_job["status"], "COMPLETED", f"Scan job failed: {final_job}")
                batch_key = final_job["result_batch_key"]
                self.assertTrue(batch_key)

                # 3. Save a CONFIRMED rule via GUI API (writes into user_data/rules/, never touching bundled template)
                st, saved = _http_json(
                    f"{base}/api/rules/save",
                    {
                        "rule_name": "桌面测试规则V1",
                        "rule_config": {
                            "status": "CONFIRMED",
                            "contract_ref": {"clause_number": "DESK-V1", "confirmed_by": "测试员"},
                            "rules": [
                                {"rule_id": "R-CIRCLE", "dimension_metric": "diameter_mm", "operator": ">", "threshold": 50.0, "scope": "single"},
                                {"rule_id": "R-EDGE-NOTCH", "dimension_metric": "removed_area_mm2", "operator": ">", "threshold": 0.0, "scope": "single"},
                            ],
                        },
                    },
                )
                self.assertEqual(st, 200)
                self.assertTrue(Path(saved["path"]).is_file())

                # 4. Run one-click GUI rejudge on newly scanned batch
                st, rej_job = _http_json(
                    f"{base}/api/jobs/rejudge",
                    {"batch": batch_key, "rule_path": saved["path"]},
                )
                self.assertEqual(st, 200)
                r_final = None
                for _ in range(80):
                    st, j = _http_json(f"{base}/api/jobs/status?id={urllib.parse.quote(rej_job['job_id'])}")
                    if j["status"] in ("COMPLETED", "FAILED"):
                        r_final = j
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(r_final)
                self.assertEqual(r_final["status"], "COMPLETED", f"Rejudge job failed: {r_final}")
                self.assertEqual(r_final["result_summary"]["group_counts"].get("优先查图"), 2)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
