"""第三步自动化测试：多批次特殊目录警示、A 版工作台 HTTP API 与断点续审、方案第 10 节盲测验收指标。"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

_ROOT = Path(__file__).resolve().parents[1]
for _p in (_ROOT / "src", _ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import openpyxl

from generate_synthetic_fixtures import generate_fixtures
from steel_opening_audit.acceptance import evaluate_acceptance, write_acceptance_report
from steel_opening_audit.inventory import run_inventory
from steel_opening_audit.models import IssueType
from steel_opening_audit.pipeline import run_audit_batch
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
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestWorkbenchAndAcceptance(unittest.TestCase):
    def test_multi_batch_canceled_and_change_order_folder_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "multi_raw"
            (root / "取消加工--演示批次01（甲方制作）").mkdir(parents=True)
            (root / "变更联系单DEMO-02").mkdir(parents=True)
            (root / "取消加工--演示批次01（甲方制作）" / "DEMO-M1.dwg").write_bytes(b"AC1015\x00\x00a")
            (root / "变更联系单DEMO-02" / "联系单.jpg").write_bytes(b"\xff\xd8\xff\xe0jpg")

            rep = run_inventory(root)
            types = {i["issue_type"] for i in rep["issues"]}
            self.assertIn(IssueType.CANCELED_OR_OWNER_BATCH.value, types)
            self.assertIn(IssueType.CHANGE_ORDER_BATCH.value, types)

    def test_workbench_security_review_guard_manual_evidence_resume_and_export(self) -> None:
        # 1. Refuses non-loopback bind
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                create_workbench_server(outputs_dir=tmp, host="0.0.0.0", port=0)

            tmp_path = Path(tmp)
            fx_dir = tmp_path / "fixtures"
            out_root = tmp_path / "outputs"
            batch_dir = out_root / "batch_demo"
            cache_dir = out_root / "cache" / "cad_ir"
            generate_fixtures(fx_dir)

            run_audit_batch(
                input_dir=fx_dir,
                output_dir=batch_dir,
                cache_dir=cache_dir,
                render_svg=True,
                project_name="工作台单测项目",
            )

            server = create_workbench_server(outputs_dir=out_root, host="127.0.0.1", port=0, cache_dir=cache_dir)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # 2. Index HTML loads offline
                with urllib.request.urlopen(f"{base}/", timeout=5) as r:
                    html_txt = r.read().decode("utf-8")
                    self.assertIn("钢结构构件开口审查软件", html_txt)

                # 3. Discover batch & load overview
                st, batches = _http_json(f"{base}/api/batches")
                self.assertEqual(st, 200)
                self.assertEqual(len(batches["batches"]), 1)
                bkey = batches["batches"][0]["batch_key"]

                st, ov = _http_json(f"{base}/api/overview?batch={urllib.parse.quote(bkey)}")
                self.assertEqual(st, 200)
                self.assertEqual(ov["stats"]["component_total"], 3)

                # 4. Component detail + SVG with data-ev-id
                st, g01 = _http_json(f"{base}/api/component?batch={urllib.parse.quote(bkey)}&component_no=G01")
                self.assertEqual(st, 200)
                self.assertGreaterEqual(len(g01["drawings"]), 2)
                ev_drawing = next(d for d in g01["drawings"] if d["evidence_count"] > 0)
                rel_p = ev_drawing["rel_path"]
                with urllib.request.urlopen(
                    f"{base}/api/svg?batch={urllib.parse.quote(bkey)}&rel_path={urllib.parse.quote(rel_p)}", timeout=5
                ) as r:
                    svg_txt = r.read().decode("utf-8")
                    self.assertIn("<svg", svg_txt)
                    self.assertIn("data-ev-id=", svg_txt)

                # 5. Guard: G03 has missing drawing -> selecting 3 (已核未见超限) MUST be rejected with 400!
                st, err_resp = _http_json(
                    f"{base}/api/review",
                    {
                        "batch": bkey,
                        "component_no": "G03",
                        "new_status": "已核未见超限",
                        "reviewer": "王工",
                        "reason": "误点测试",
                    },
                )
                self.assertEqual(st, 400)
                self.assertIn("禁止直接选 3", err_resp["error"])

                # 6. Review G02 -> 1 (确认有超限开口) + add manual evidence + verify open-cad whitelist
                st, r_ok = _http_json(
                    f"{base}/api/review",
                    {
                        "batch": bkey,
                        "component_no": "G02",
                        "new_status": "确认有超限开口",
                        "reviewer": "王工",
                        "reason": "下属 P17 含 2-Φ60 孔",
                    },
                )
                self.assertEqual(st, 200)
                self.assertTrue(r_ok["ok"])

                st, man_ok = _http_json(
                    f"{base}/api/evidence/manual",
                    {
                        "batch": bkey,
                        "component_no": "G02",
                        "shape_type": "方孔/矩形孔",
                        "part_no": "P17",
                        "dim_value_mm": 120.0,
                        "description": "人工补录腹板穿管孔 120x80",
                        "reviewer": "王工",
                    },
                )
                self.assertEqual(st, 200)
                self.assertTrue(man_ok["ok"])

                # Security check: reject arbitrary path outside batch whitelist
                st, forbid = _http_json(
                    f"{base}/api/open-cad",
                    {"batch": bkey, "abs_path": str(Path(__file__).resolve())},
                )
                self.assertEqual(st, 403)
                self.assertIn("拒绝", forbid["error"])

                # Export reviewed Excel with human conclusions & audit history
                st, exp = _http_json(f"{base}/api/export-excel", {"batch": bkey})
                self.assertEqual(st, 200)
                self.assertEqual(exp["broken_links"], [])
                wb = openpyxl.load_workbook(exp["excel_path"])
                try:
                    ws1 = wb["01_构件找图清单"]
                    g02_row = next(r for r in range(3, ws1.max_row + 1) if ws1.cell(r, 2).value == "G02")
                    self.assertEqual(ws1.cell(g02_row, 6).value, "确认有超限开口")
                    ws2 = wb["02_证据明细"]
                    channels = [ws2.cell(r, 4).value for r in range(2, ws2.max_row + 1)]
                    self.assertIn("人工补录", channels)
                finally:
                    wb.close()
            finally:
                server.shutdown()
                server.server_close()

            # 7. Resumability check: start brand-new server instance and verify G02 conclusion + history survived!
            server2 = create_workbench_server(outputs_dir=out_root, host="127.0.0.1", port=0, cache_dir=cache_dir)
            port2 = server2.server_address[1]
            t2 = threading.Thread(target=server2.serve_forever, daemon=True)
            t2.start()
            try:
                st, g02 = _http_json(f"http://127.0.0.1:{port2}/api/component?batch={urllib.parse.quote(bkey)}&component_no=G02")
                self.assertEqual(st, 200)
                self.assertEqual(g02["component"]["manual_conclusion"], "确认有超限开口")
                self.assertGreaterEqual(len(g02["decisions"]), 2)
                self.assertTrue(any(e["source_channel"] == "人工补录" for e in g02["evidences"]))
            finally:
                server2.shutdown()
                server2.server_close()

    def test_section10_acceptance_metrics_examples(self) -> None:
        """方案第 10 节判读示例：96/100 召回 + 4 待核通过；1 例错分至暂未发现不通过；0 正例报不适用。"""
        # Build synthetic 100-positive batch matching Section 10 example
        comps = []
        evs = []
        gt = []
        for i in range(1, 101):
            cno = f"C{i:03d}"
            grp = "优先查图" if i <= 96 else "待核"
            comps.append({"component_no": cno, "system_group": grp})
            if i <= 96:
                evs.append({"component_no": cno, "rule_match_status": "超限线索"})
            gt.append({"component_no": cno, "has_exceeding_opening": True, "status": "CONFIRMED"})

        batch = {
            "meta": {"batch_id": "b1", "project_name": "盲测样例"},
            "files": [{"file_ext": ".dwg", "parse_status": "解析成功"}],
            "components": comps,
            "evidences": evs,
            "issues": [],
        }

        # Case 1: 96 proactive + 4 needs_review, 0 misclassified -> PASS
        res_pass = evaluate_acceptance(batch, gt, manual_hours=10.0, tool_hours=6.0)
        self.assertTrue(res_pass["overall_acceptance_pass"])
        self.assertEqual(res_pass["metrics"]["proactive_recall_rate"], 0.96)
        self.assertEqual(res_pass["metrics"]["misclassified_or_missed_count"], 0)
        self.assertEqual(res_pass["metrics"]["time_saving_ratio"], 0.4)

        # Case 2: 1 of the 4 待核 misclassified to 暂未发现 -> recall still 96%, overall FAIL!
        comps[99]["system_group"] = "暂未发现"
        res_fail = evaluate_acceptance(batch, gt)
        self.assertEqual(res_fail["metrics"]["proactive_recall_rate"], 0.96)
        self.assertEqual(res_fail["metrics"]["misclassified_or_missed_count"], 1)
        self.assertFalse(res_fail["overall_acceptance_pass"])

        # Case 3: 0 positive samples -> recall MUST be "不适用", NOT 100%!
        gt_zero = [{"component_no": "C001", "has_exceeding_opening": False, "status": "CONFIRMED"}]
        res_zero = evaluate_acceptance(batch, gt_zero)
        self.assertEqual(res_zero["metrics"]["proactive_recall_rate"], "不适用")

        with tempfile.TemporaryDirectory() as tmp:
            arts = write_acceptance_report(res_fail, tmp)
            self.assertTrue(Path(arts["markdown_report"]).is_file())
            self.assertIn("错分与遗漏明细", Path(arts["markdown_report"]).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
