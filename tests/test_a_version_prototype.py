"""A 版找图原型端到端与方案第 11 节核心场景（测试 01–08、11）回归测试。"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (_ROOT / "src", _ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import ezdxf
import openpyxl

from generate_synthetic_fixtures import generate_fixtures
from steel_opening_audit.cad_extract import extract_dxf_to_ir
from steel_opening_audit.detector import detect_drawing_evidences
from steel_opening_audit.models import RuleMatchStatus, SystemGroup
from steel_opening_audit.pipeline import rejudge_batch, run_audit_batch
from steel_opening_audit.rules import evaluate_evidence


class TestAVersionPrototype(unittest.TestCase):
    def test_section11_test01_04_05_06_07_08_11_end_to_end(self) -> None:
        """端到端覆盖：口径待核(01)、切角原边还原与分段圆(04)、重叠弧不合并(05)、块展开(06)、两路关联(07)、缺图与孤立零件(08)、规则变更无重扫重判(11)。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fx_dir = tmp_path / "fixtures"
            out_unconf = tmp_path / "out_unconf"
            out_rejudge = tmp_path / "out_rejudge"
            cache_dir = tmp_path / "cache"
            generate_fixtures(fx_dir)

            # 1. Run in UNCONFIGURED (口径待核) mode with SVG rendering
            rep1 = run_audit_batch(
                input_dir=fx_dir,
                output_dir=out_unconf,
                rule_path=None,
                cache_dir=cache_dir,
                render_svg=True,
                project_name="合成A版测试",
            )
            self.assertFalse(rep1["meta"]["rule_confirmed"])
            # Test 01: NO component may be excluded into 暂未发现 when rules are unconfigured!
            self.assertEqual(rep1["stats"]["group_counts"].get(SystemGroup.NOT_FOUND_YET.value, 0), 0)
            self.assertEqual(rep1["stats"]["unlinked_queue_count"], 1)  # P99_orphan

            # Verify 5-sheet Excel deliverable, banner, and zero broken relative links
            link_val = rep1["artifacts"]["link_validation"]
            self.assertGreater(link_val["checked_links"], 0)
            self.assertEqual(link_val["broken_links"], [])
            self.assertEqual(link_val["valid_links"], link_val["checked_links"])

            wb = openpyxl.load_workbook(rep1["artifacts"]["excel_workbook"])
            try:
                self.assertEqual(
                    wb.sheetnames,
                    [
                        "01_构件找图清单",
                        "02_证据明细",
                        "03_待核与缺图",
                        "04_全量文件",
                        "05_批次与审核",
                        "06_B版逐处开口清单",
                    ],
                )
                self.assertIn("仅查找线索，临界值未确认", str(wb["01_构件找图清单"]["A1"].value))
            finally:
                wb.close()

            # Verify SVG files exist and contain red evidence boxes
            svg_files = list((out_unconf / "evidence").glob("*.svg"))
            self.assertGreaterEqual(len(svg_files), 2)
            self.assertTrue(any('stroke="#dc2626"' in p.read_text(encoding="utf-8") for p in svg_files))

            # Verify P17 detections include: Case 1 corner notch ~2400 mm², 3-arc circle Φ60, AND overlapping arcs 待核
            p17_evs = [e for e in rep1["evidences"] if e.get("part_no") == "P17"]
            notch_evs = [e for e in p17_evs if e["shape_type"] == "边角切角"]
            self.assertTrue(notch_evs, "P17 必须检出 60×40 边角切角（测试 04）")
            self.assertAlmostEqual(notch_evs[0]["metrics"]["removed_area_mm2"]["low"] + notch_evs[0]["dim_uncertainty_mm"], 2400.0, delta=10.0)
            self.assertAlmostEqual(notch_evs[0]["metrics"]["convex_hull_diff_area_mm2"]["low"], 1200.0, delta=10.0)

            seg_circle_evs = [e for e in p17_evs if e["shape_type"] == "圆孔(分段圆弧)"]
            self.assertTrue(seg_circle_evs, "P17 必须检出 3 段弧组成的 Φ60 分段圆孔（测试 04）")

            overlap_evs = [e for e in p17_evs if e["shape_type"] == "重叠弧段待核"]
            self.assertTrue(overlap_evs, "P17 重叠半圆弧必须标为重叠弧段待核而非闭合孔（测试 05）")
            self.assertTrue(overlap_evs[0]["force_needs_review"])

            # 2. Test 11 + Test 07: Rejudge with confirmed test rules (> 50 mm circle, >= 1500 mm² notch) WITHOUT re-parsing
            confirmed_rule = {
                "status": "CONFIRMED",
                "contract_ref": {"clause_number": "TEST-CLAUSE-01", "confirmed_by": "测试结算员"},
                "rules": [
                    {"rule_id": "R-CIRCLE", "dimension_metric": "diameter_mm", "operator": ">", "threshold": 50.0, "scope": "single"},
                    {"rule_id": "R-EDGE-NOTCH", "dimension_metric": "removed_area_mm2", "operator": ">=", "threshold": 1500.0, "scope": "single"},
                ],
            }
            rule_file = tmp_path / "confirmed_rule.json"
            rule_file.write_text(json.dumps(confirmed_rule, ensure_ascii=False), encoding="utf-8")

            rep2 = rejudge_batch(rep1["artifacts"]["batch_json"], rule_file, out_rejudge)
            self.assertTrue(rep2["meta"]["rule_confirmed"])
            by_comp = {c["component_no"]: c for c in rep2["components"]}

            # G01 (direct + P17) AND G02 (no hole on G02 drawing, propagated from P17!) BOTH become 优先查图!
            self.assertEqual(by_comp["G01"]["system_group"], SystemGroup.PRIORITY_REVIEW.value)
            self.assertEqual(by_comp["G02"]["system_group"], SystemGroup.PRIORITY_REVIEW.value)
            # G01 stays deduplicated as 1 component row
            self.assertEqual(sum(1 for c in rep2["components"] if c["component_no"] == "G01"), 1)
            # G03 (missing drawing) stays 待核!
            self.assertEqual(by_comp["G03"]["system_group"], SystemGroup.NEEDS_REVIEW.value)
            # Rule-change diff records G01 & G02 transitions
            affected_nos = {d["component_no"] for d in rep2["rule_change_diff"]}
            self.assertTrue({"G01", "G02"}.issubset(affected_nos))

            # Verify Case 1 corner notch hit EXCEEDS (>= 1500 mm²) via reconstructed 2400 mm² (NOT missed by 1200 mm² hull!)
            p17_notches_rejudged = [e for e in rep2["evidences"] if e.get("part_no") == "P17" and e["shape_type"] == "边角切角"]
            self.assertTrue(all(e["rule_match_status"] == RuleMatchStatus.EXCEEDS.value for e in p17_notches_rejudged))

    def test_textless_rectangular_internal_hole_and_slotted_any_all_rules(self) -> None:
        """测试 04 无文字矩形内孔检测 + Tekla 风格长圆孔 4*D30(36x30) + ANY/ALL 多条件组合规则。"""
        with tempfile.TemporaryDirectory() as tmp:
            dxf_path = Path(tmp) / "plate_with_rect_hole.dxf"
            doc = ezdxf.new("R2018")
            msp = doc.modelspace()
            # 400 x 300 plate with a textless 100 x 80 rectangular internal hole
            msp.add_lwpolyline([(0, 0), (400, 0), (400, 300), (0, 300)], close=True, dxfattribs={"layer": "Part"})
            msp.add_lwpolyline([(150, 110), (250, 110), (250, 190), (150, 190)], close=True, dxfattribs={"layer": "Part"})
            # Tekla-style slotted hole text
            msp.add_text("4*D30(36x30)", dxfattribs={"layer": "BoltMark", "height": 10}).set_placement((20, 320))
            doc.saveas(str(dxf_path))

            ir = extract_dxf_to_ir(dxf_path, rel_path="plate_with_rect_hole.dxf")
            det = detect_drawing_evidences(ir)
            evs = det["evidences"]

            rect_evs = [e for e in evs if e["shape_type"] == "矩形内孔"]
            self.assertEqual(len(rect_evs), 1)
            self.assertAlmostEqual(rect_evs[0]["dim_value_mm"], 100.0, delta=0.5)
            self.assertAlmostEqual(rect_evs[0]["metrics"]["net_area_mm2"]["low"] + rect_evs[0]["metrics"]["net_area_mm2"]["high"], 16000.0, delta=100.0)

            slot_evs = [e for e in evs if e["shape_type"] == "长圆孔"]
            self.assertEqual(len(slot_evs), 1)
            self.assertEqual(slot_evs[0]["count_in_drawing"], 4)
            self.assertEqual(slot_evs[0]["metrics"]["overall_length_mm"]["low"], 36.0)
            self.assertEqual(slot_evs[0]["metrics"]["width_mm"]["low"], 30.0)

            # Evaluate ANY vs ALL rule on 36x30 slot: condition1 long > 35 (EXCEEDS), condition2 short > 35 (WITHIN)
            rule_any = {
                "status": "CONFIRMED",
                "rules": [
                    {
                        "rule_id": "R-RECT-SLOT",
                        "combination_logic": "ANY",
                        "conditions": [
                            {"dimension_metric": "long_side_mm", "operator": ">", "threshold": 35.0},
                            {"dimension_metric": "short_side_mm", "operator": ">", "threshold": 35.0},
                        ],
                    }
                ],
            }
            rule_all = {
                "status": "CONFIRMED",
                "rules": [
                    {
                        "rule_id": "R-RECT-SLOT",
                        "combination_logic": "ALL",
                        "conditions": [
                            {"dimension_metric": "long_side_mm", "operator": ">", "threshold": 35.0},
                            {"dimension_metric": "short_side_mm", "operator": ">", "threshold": 35.0},
                        ],
                    }
                ],
            }
            st_any, _ = evaluate_evidence(slot_evs[0], rule_any)
            st_all, _ = evaluate_evidence(slot_evs[0], rule_all)
            self.assertEqual(st_any, RuleMatchStatus.EXCEEDS)
            self.assertEqual(st_all, RuleMatchStatus.WITHIN_LIMIT)

    def test_no_double_count_internal_hole_as_notch_and_exclude_hollow_tube_bore(self) -> None:
        """方案第 05 节：排除内孔与外缺口重复统计，且不把方管横截面内腔（400x400壁厚10）误报为板件开孔。"""
        with tempfile.TemporaryDirectory() as tmp:
            dxf_path = Path(tmp) / "tube_and_plate.dxf"
            doc = ezdxf.new("R2018")
            msp = doc.modelspace()
            # 1) 400x400x10 hollow square tube section (bore 380x380) -> NOT a plate opening
            msp.add_lwpolyline([(0, 0), (400, 0), (400, 400), (0, 400)], close=True, dxfattribs={"layer": "Part"})
            msp.add_lwpolyline([(10, 10), (390, 10), (390, 390), (10, 390)], close=True, dxfattribs={"layer": "Part"})
            # 2) 500x300 plate with 120x80 internal hole -> ONLY 1 矩形内孔, ZERO 边槽/缺口!
            msp.add_lwpolyline([(600, 0), (1100, 0), (1100, 300), (600, 300)], close=True, dxfattribs={"layer": "Part"})
            msp.add_lwpolyline([(790, 110), (910, 110), (910, 190), (790, 190)], close=True, dxfattribs={"layer": "Part"})
            doc.saveas(str(dxf_path))

            ir = extract_dxf_to_ir(dxf_path, rel_path="tube_and_plate.dxf")
            det = detect_drawing_evidences(ir)
            holes = [e for e in det["evidences"] if e["shape_type"] == "矩形内孔"]
            notches = [e for e in det["evidences"] if e["source_channel"] == "几何切角/边槽"]
            self.assertEqual(len(holes), 1, "只应检出板件 120x80 内孔，不应把 400x400 方管内腔误报为开孔")
            self.assertAlmostEqual(holes[0]["dim_value_mm"], 120.0, delta=0.5)
            self.assertEqual(len(notches), 0, "内孔绝不能同时被重复计为外缺口/边槽")


if __name__ == "__main__":
    unittest.main()
