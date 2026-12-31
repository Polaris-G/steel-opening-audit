"""B 版增强回归测试（方案第 08 节 & 测试 10）：多证归并、异位不混、冲突并列、数量组、拆分、交互框选与独立终审。"""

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
from steel_opening_audit.openings import consolidate_evidences_to_openings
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


class TestBVersionOpenings(unittest.TestCase):
    def test_consolidation_merges_same_opening_keeps_distinct_locations_and_flags_conflict(self) -> None:
        """方案第 08 节：同位文字+几何归并；异位同尺寸分列；标注与几何冲突并列显示；数量组保留且不虚构坐标。"""
        components = [{"component_no": "G01", "quantity": 3}]
        bom_relations = [{"component_no": "G01", "part_no": "P17", "total_qty": "6"}]
        evidences = [
            # 1. Text 2-Φ60 + Geometry 2 circles Φ60 on P17 -> MUST merge into 1 quantity-group opening
            {
                "evidence_id": "EV-00001",
                "component_no": "G01",
                "part_no": "P17",
                "source_rel_path": "P17.dwg",
                "source_channel": "文字/引线",
                "shape_type": "圆孔/螺栓孔",
                "raw_text": "2-Φ60",
                "count_in_drawing": 2,
                "bbox": [100, 100, 130, 115],
                "dim_value_mm": 60.0,
                "dim_uncertainty_mm": 0.0,
                "dim_source": "标注原文",
            },
            {
                "evidence_id": "EV-00002",
                "component_no": "G01",
                "part_no": "P17",
                "source_rel_path": "P17.dwg",
                "source_channel": "几何圆孔",
                "shape_type": "圆孔/螺栓孔",
                "count_in_drawing": 2,
                "bbox": [90, 80, 140, 120],
                "dim_value_mm": 60.2,
                "dim_uncertainty_mm": 0.5,
                "dim_source": "几何换算",
            },
            # 2. Two SAME-SIZE rectangular holes at DIFFERENT positions on P17 -> MUST stay 2 separate openings!
            {
                "evidence_id": "EV-00003",
                "component_no": "G01",
                "part_no": "P17",
                "source_rel_path": "P17.dwg",
                "source_channel": "几何内孔",
                "shape_type": "矩形内孔",
                "count_in_drawing": 1,
                "bbox": [10, 10, 50, 40],
                "dim_value_mm": 100.0,
                "dim_uncertainty_mm": 0.5,
                "dim_source": "内环几何换算",
            },
            {
                "evidence_id": "EV-00004",
                "component_no": "G01",
                "part_no": "P17",
                "source_rel_path": "P17.dwg",
                "source_channel": "几何内孔",
                "shape_type": "矩形内孔",
                "count_in_drawing": 1,
                "bbox": [400, 400, 440, 430],
                "dim_value_mm": 100.0,
                "dim_uncertainty_mm": 0.5,
                "dim_source": "内环几何换算",
            },
            # 3. Conflict on G01 component drawing: text says Φ60, adjacent geometry says Φ48 -> side-by-side conflict!
            {
                "evidence_id": "EV-00005",
                "component_no": "G01",
                "part_no": None,
                "source_rel_path": "G01.dwg",
                "source_channel": "文字/引线",
                "shape_type": "圆孔/螺栓孔",
                "raw_text": "1-Φ60",
                "count_in_drawing": 1,
                "bbox": [200, 200, 220, 210],
                "dim_value_mm": 60.0,
                "dim_uncertainty_mm": 0.0,
                "dim_source": "标注原文",
            },
            {
                "evidence_id": "EV-00006",
                "component_no": "G01",
                "part_no": None,
                "source_rel_path": "G01.dwg",
                "source_channel": "几何圆孔",
                "shape_type": "圆孔/螺栓孔",
                "count_in_drawing": 1,
                "bbox": [195, 195, 225, 225],
                "dim_value_mm": 48.0,
                "dim_uncertainty_mm": 0.5,
                "dim_source": "几何换算",
            },
        ]

        ops = consolidate_evidences_to_openings(
            evidences,
            components,
            bom_relations=bom_relations,
            bom_qty_semantics="已核对：关联表数量为批次合计数量（1/1 匹配）",
        )
        # Expect 4 openings total: 1 merged circle on P17 + 2 distinct rect holes on P17 + 1 conflicted circle on G01
        self.assertEqual(len(ops), 4)

        p17_circle = next(o for o in ops if o["part_no"] == "P17" and o["shape_family"] == "CIRCLE")
        self.assertEqual(set(p17_circle["view_evidence_ids"]), {"EV-00001", "EV-00002"})
        self.assertEqual(p17_circle["count_in_part"], 2)
        self.assertTrue(p17_circle["is_quantity_group"])
        self.assertEqual(p17_circle["batch_part_qty"], 6.0)
        self.assertEqual(p17_circle["component_qty"], 3.0)
        self.assertEqual(p17_circle["parts_per_component"], 2.0)
        self.assertIsNone(p17_circle["dim_conflict"])
        # All 4 B-version signoffs MUST start False
        self.assertFalse(p17_circle["location_verified"])
        self.assertFalse(p17_circle["dim_verified"])
        self.assertFalse(p17_circle["qty_verified"])
        self.assertFalse(p17_circle["measurable_flag"])

        p17_rects = [o for o in ops if o["part_no"] == "P17" and o["shape_family"] == "RECT"]
        self.assertEqual(len(p17_rects), 2, "同尺寸不同位置的两处矩形内孔必须分列为 2 处开口")

        g01_circle = next(o for o in ops if o["part_no"] is None and o["shape_family"] == "CIRCLE")
        self.assertIsNotNone(g01_circle["dim_conflict"], "标注 Φ60 与几何 Φ48 冲突必须并列显示")
        self.assertEqual(g01_circle["dim_conflict"]["text_value_mm"], 60.0)
        self.assertEqual(g01_circle["dim_conflict"]["geom_value_mm"], 48.0)
        self.assertIsNone(g01_circle["dim_value_mm"], "存在冲突时不应强行覆盖为单一数值，应待人工核定")

    def test_workbench_b_version_api_independent_signoff_split_manual_bbox_and_sheet6(self) -> None:
        """测试 10 + 方案 08：A 版构件确认不自动勾选 B 版逐处核完；支持拆分、交互框选（允许尺寸留空）与导出第 6 表。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fx_dir = tmp_path / "fixtures"
            out_root = tmp_path / "outputs"
            batch_dir = out_root / "b_demo"
            cache_dir = out_root / "cache" / "cad_ir"
            generate_fixtures(fx_dir)

            run_audit_batch(
                input_dir=fx_dir,
                output_dir=batch_dir,
                cache_dir=cache_dir,
                render_svg=True,
                project_name="B版API单测",
            )

            server = create_workbench_server(outputs_dir=out_root, host="127.0.0.1", port=0, cache_dir=cache_dir)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # 1. Confirm G01 in A-version (1 确认有超限开口) -> verify B-version openings stay UNVERIFIED (Test 10!)
                st, _ = _http_json(
                    f"{base}/api/review",
                    {"batch": "b_demo", "component_no": "G01", "new_status": "确认有超限开口", "reviewer": "李工", "reason": "A版确认"},
                )
                self.assertEqual(st, 200)

                st, g01 = _http_json(f"{base}/api/component?batch=b_demo&component_no=G01")
                self.assertEqual(st, 200)
                self.assertGreater(len(g01["openings"]), 0)
                self.assertEqual(g01["b_progress"]["verified_openings"], 0, "确认构件有开口绝不能自动勾选逐处核完")

                # 2. Pick a merged/quantity-group opening and SPLIT it!
                splittable = next(
                    o for o in g01["openings"] if len(o["view_evidence_ids"]) >= 2 or (o["count_in_part"] or 1) >= 2
                )
                st, sp_res = _http_json(
                    f"{base}/api/opening/split",
                    {"batch": "b_demo", "opening_id": splittable["opening_id"], "reviewer": "李工", "reason": "按实拆分核验"},
                )
                self.assertEqual(st, 200)
                self.assertGreaterEqual(len(sp_res["child_opening_ids"]), 2)
                child_id = sp_res["child_opening_ids"][0]

                # 3. Verify per-opening B-version signoff on the first split child
                st, rev_res = _http_json(
                    f"{base}/api/opening/review",
                    {
                        "batch": "b_demo",
                        "opening_id": child_id,
                        "location_verified": True,
                        "dim_verified": True,
                        "qty_verified": True,
                        "measurable_flag": True,
                        "dim_value_mm": 60.0,
                        "count_in_part": 1,
                        "review_note": "实测核定 Φ60 贯穿孔",
                        "reviewer": "李工",
                    },
                )
                self.assertEqual(st, 200)
                self.assertTrue(rev_res["ok"])

                # 4. Add manually boxed opening with BLANK dimension (测不准的尺寸留空!)
                target_rel = g01["drawings"][0]["rel_path"]
                st, mb_res = _http_json(
                    f"{base}/api/opening/manual-bbox",
                    {
                        "batch": "b_demo",
                        "component_no": "G01",
                        "source_rel_path": target_rel,
                        "bbox": [100.0, 50.0, 220.0, 140.0],
                        "shape_type": "异形孔/管件开槽",
                        "dim_value_mm": None,
                        "count_in_part": 1,
                        "part_no": "",
                        "review_note": "斜投影尺寸留空待现场复尺",
                        "reviewer": "李工",
                    },
                )
                self.assertEqual(st, 200)
                man_op_id = mb_res["opening_id"]

                # Verify SVG now includes the manually boxed purple opening!
                with urllib.request.urlopen(
                    f"{base}/api/svg?batch=b_demo&rel_path={urllib.parse.quote(target_rel)}", timeout=5
                ) as r:
                    svg_txt = r.read().decode("utf-8")
                    self.assertIn(man_op_id, svg_txt)
                    self.assertIn("#7c3aed", svg_txt)

                # 5. Export reviewed Excel and verify Sheet 6 contains split parent (SPLIT), verified child, and manual box
                st, exp = _http_json(f"{base}/api/export-excel", {"batch": "b_demo"})
                self.assertEqual(st, 200)
                wb = openpyxl.load_workbook(exp["excel_path"])
                try:
                    self.assertIn("06_B版逐处开口清单", wb.sheetnames)
                    ws6 = wb["06_B版逐处开口清单"]
                    rows_by_id = {ws6.cell(r, 1).value: [ws6.cell(r, c).value for c in range(1, 24)] for r in range(2, ws6.max_row + 1)}
                    self.assertEqual(rows_by_id[splittable["opening_id"]][22], "SPLIT")
                    self.assertEqual(rows_by_id[child_id][17], "是")  # 已定位
                    self.assertEqual(rows_by_id[child_id][20], "是")  # 纳入计量
                    self.assertIn(man_op_id, rows_by_id)
                    self.assertEqual(rows_by_id[man_op_id][12], None)  # 测不准尺寸留空
                finally:
                    wb.close()
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
