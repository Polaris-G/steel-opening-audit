"""模板约束、边界规则判定（测试 01/02）与防漏算例（方案第 05/08 节）回归测试。"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shapely.geometry import Polygon

from steel_opening_audit.models import (
    ComparisonOp,
    RuleMatchStatus,
    calc_circle_area_mm2,
    calc_plate_weight_kg,
    calc_slot_area_mm2,
    evaluate_interval_rule,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestTemplatesAndRules(unittest.TestCase):
    def test_contract_rule_template_has_no_prefilled_thresholds(self) -> None:
        """方案第 02 节 / 测试 01：项目初始模板临界值必须留空，不得预置示例数值。"""
        tpl_path = REPO_ROOT / "data" / "templates" / "contract_rule_template.json"
        data = json.loads(tpl_path.read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "UNCONFIGURED")
        self.assertTrue(data["rounding_policy"]["compare_before_rounding"])
        for rule in data["rules"]:
            self.assertIsNone(rule.get("threshold"), f"规则 {rule['rule_id']} 不得预置临界值")
            self.assertIsNone(rule.get("operator"), f"规则 {rule['rule_id']} 不得预置比较符")

    def test_layer_template_forbids_layer_only_exclusion(self) -> None:
        """方案第 01/04 节 / 测试 03：不得按图层单独排除开口。"""
        tpl_path = REPO_ROOT / "data" / "templates" / "layer_map_template.json"
        data = json.loads(tpl_path.read_text(encoding="utf-8"))
        self.assertIs(data["never_exclude_by_layer_alone"], True)

    def test_interval_rule_boundaries_case01_and_case02(self) -> None:
        """方案第 02 节 / 测试 01 & 02：未填口径、严格大于、大于等于及不确定区间。"""
        # Test 01: unconfigured threshold -> 口径待核
        self.assertEqual(
            evaluate_interval_rule(60.0, 60.0, None, None),
            RuleMatchStatus.RULE_UNCONFIGURED,
        )
        # Test 02 (> 50 mm): Φ50 within, Φ52 exceeds, 51±2 ([49, 53]) borderline
        self.assertEqual(evaluate_interval_rule(50.0, 50.0, 50.0, ComparisonOp.GT), RuleMatchStatus.WITHIN_LIMIT)
        self.assertEqual(evaluate_interval_rule(52.0, 52.0, 50.0, ComparisonOp.GT), RuleMatchStatus.EXCEEDS)
        self.assertEqual(evaluate_interval_rule(49.0, 53.0, 50.0, ComparisonOp.GT), RuleMatchStatus.BORDERLINE)
        # Test 02 (>= 50 mm): Φ50 exceeds, 49.999 within, [49, 53] borderline
        self.assertEqual(evaluate_interval_rule(50.0, 50.0, 50.0, ComparisonOp.GTE), RuleMatchStatus.EXCEEDS)
        self.assertEqual(evaluate_interval_rule(49.999, 49.999, 50.0, ComparisonOp.GTE), RuleMatchStatus.WITHIN_LIMIT)
        self.assertEqual(evaluate_interval_rule(49.0, 53.0, 50.0, ComparisonOp.GTE), RuleMatchStatus.BORDERLINE)

    def test_section05_case1_rectangular_corner_notch_vs_convex_hull(self) -> None:
        """方案第 05 节算例一 / 测试 04：200×120 切角 60×40，原矩形还原 2400 mm² vs 凸包差 1200 mm²。"""
        original_plate = Polygon([(0, 0), (200, 0), (200, 120), (0, 120)])
        notched_plate = Polygon([(0, 0), (200, 0), (200, 80), (140, 80), (140, 120), (0, 120)])

        true_removed_area = original_plate.difference(notched_plate).area
        convex_hull_diff_area = notched_plate.convex_hull.difference(notched_plate).area

        self.assertAlmostEqual(true_removed_area, 2400.0, places=6)
        self.assertAlmostEqual(convex_hull_diff_area, 1200.0, places=6)
        # Under threshold >= 1500 mm²: true notch triggers, convex-hull diff misses!
        self.assertEqual(
            evaluate_interval_rule(true_removed_area, true_removed_area, 1500.0, ComparisonOp.GTE),
            RuleMatchStatus.EXCEEDS,
        )
        self.assertEqual(
            evaluate_interval_rule(convex_hull_diff_area, convex_hull_diff_area, 1500.0, ComparisonOp.GTE),
            RuleMatchStatus.WITHIN_LIMIT,
        )

    def test_section05_case2_weight_match_cannot_exclude_hole(self) -> None:
        """方案第 05 节算例二：2000×1000×10 钢板单孔 Φ60，减重 0.222 kg (0.141%)，面积偏差 0.142%。"""
        gross_area = 2000.0 * 1000.0
        hole_area = calc_circle_area_mm2(60.0)
        net_area = gross_area - hole_area

        gross_weight = calc_plate_weight_kg(gross_area, 10.0)
        hole_weight = calc_plate_weight_kg(hole_area, 10.0)
        net_weight = gross_weight - hole_weight

        weight_ratio_pct = (hole_weight / gross_weight) * 100.0
        area_dev_pct = ((gross_area - net_area) / net_area) * 100.0

        self.assertAlmostEqual(gross_weight, 157.000, places=3)
        self.assertAlmostEqual(net_weight, 156.778, places=3)
        self.assertAlmostEqual(hole_weight, 0.222, places=3)
        self.assertAlmostEqual(weight_ratio_pct, 0.141, places=3)
        self.assertAlmostEqual(area_dev_pct, 0.142, places=3)

    def test_section08_slot_and_quantity_weight_example(self) -> None:
        """方案第 08 节：12 个 Φ60 厚 10 mm 孔未舍入合计约 2.663 kg；标准长圆孔公式核验。"""
        total_deduct = 12 * calc_plate_weight_kg(calc_circle_area_mm2(60.0), 10.0)
        self.assertAlmostEqual(total_deduct, 2.663, places=3)
        # Slot width=40, total_length=100 -> rect 40*60 + circle dia 40
        slot_area = calc_slot_area_mm2(40.0, 100.0)
        self.assertAlmostEqual(slot_area, 2400.0 + calc_circle_area_mm2(40.0), places=6)


if __name__ == "__main__":
    unittest.main()
