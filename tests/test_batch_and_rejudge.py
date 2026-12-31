"""全项目多批次批扫、合同规则校验、跨批次一键重判与工作台基准导出闭环测试。"""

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

from generate_synthetic_fixtures import generate_fixtures
from steel_opening_audit.acceptance import evaluate_acceptance, load_ground_truth
from steel_opening_audit.batch_runner import (
    export_ground_truth_csv,
    run_multi_batch_rejudge,
    run_multi_batch_scan,
)
from steel_opening_audit.rules import load_rule_config, validate_rule_config
from steel_opening_audit.workbench import WorkbenchStore


class TestBatchAndRejudge(unittest.TestCase):
    def test_rule_validator_and_blank_template_remains_unconfigured(self) -> None:
        tpl = load_rule_config(_ROOT / "data" / "templates" / "contract_rule_template.json")
        self.assertEqual(tpl["status"], "UNCONFIGURED")
        self.assertEqual(validate_rule_config(tpl, require_confirmed=False), [])
        errs_req = validate_rule_config(tpl, require_confirmed=True)
        self.assertTrue(errs_req, "UNCONFIGURED 模板用于合同重判时必须被拦截")

        # Incomplete CONFIRMED rule must fail validation
        bad = {"status": "CONFIRMED", "contract_ref": {}, "rules": [{"rule_id": "R-CIRCLE", "threshold": None}]}
        bad_errs = validate_rule_config(bad, require_confirmed=True)
        self.assertGreaterEqual(len(bad_errs), 3)

        # Valid CONFIRMED rule passes
        good = {
            "status": "CONFIRMED",
            "contract_ref": {"clause_number": "第4.2条", "confirmed_by": "张工"},
            "rules": [{"rule_id": "R-CIRCLE", "dimension_metric": "diameter_mm", "operator": ">", "threshold": 50.0}],
        }
        self.assertEqual(validate_rule_config(good, require_confirmed=True), [])

    def test_multi_batch_scan_excludes_canceled_rejudges_and_exports_gt_to_acceptance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_root = tmp_path / "raw_multi"
            out_scan = tmp_path / "out_scan"
            out_rejudge = tmp_path / "out_rejudge"
            cache_dir = tmp_path / "cache"

            generate_fixtures(raw_root / "正常批次A")
            (raw_root / "取消加工--批次B（甲方制作）").mkdir(parents=True)
            (raw_root / "取消加工--批次B（甲方制作）" / "X1.dwg").write_bytes(b"AC1015\x00\x00x")

            # 1. Multi-batch scan skips canceled batch and records it in summary
            summary = run_multi_batch_scan(
                raw_root=raw_root,
                output_root=out_scan,
                cache_dir=cache_dir,
                render_svg=False,
            )
            self.assertEqual(summary["scanned_batch_count"], 1)
            self.assertEqual(summary["excluded_canceled_count"], 1)
            self.assertTrue((out_scan / "project_summary.md").is_file())

            # 2. Multi-batch rejudge rejects UNCONFIGURED rule, succeeds with CONFIRMED rule
            unconf_file = tmp_path / "unconf.json"
            unconf_file.write_text(json.dumps({"status": "UNCONFIGURED", "rules": [{"rule_id": "R-CIRCLE"}]}), encoding="utf-8")
            with self.assertRaises(ValueError):
                run_multi_batch_rejudge(out_scan, unconf_file, out_rejudge)

            conf_rule = {
                "status": "CONFIRMED",
                "contract_ref": {"clause_number": "测试条款-01", "confirmed_by": "测试结算员"},
                "rules": [
                    {"rule_id": "R-CIRCLE", "dimension_metric": "diameter_mm", "operator": ">", "threshold": 50.0, "scope": "single"},
                    {"rule_id": "R-EDGE-NOTCH", "dimension_metric": "removed_area_mm2", "operator": ">=", "threshold": 1500.0, "scope": "single"},
                ],
            }
            conf_file = tmp_path / "conf.json"
            conf_file.write_text(json.dumps(conf_rule, ensure_ascii=False), encoding="utf-8")

            rej_summary = run_multi_batch_rejudge(out_scan, conf_file, out_rejudge)
            self.assertEqual(rej_summary["rejudged_batch_count"], 1)
            self.assertGreaterEqual(rej_summary["total_affected_components"], 2)  # G01, G02 promoted to 优先查图
            self.assertEqual(rej_summary["group_totals"]["优先查图"], 2)

            # 3. Record workbench human reviews on rejudged batch -> export GT CSV -> run acceptance evaluation
            store = WorkbenchStore(outputs_dir=out_rejudge, cache_dir=cache_dir)
            store.submit_review("正常批次A", "G01", "确认有超限开口", "测试结算员", "P17超限")
            store.submit_review("正常批次A", "G02", "确认有超限开口", "测试结算员", "P17向上关联超限")
            store.submit_review("正常批次A", "G03", "保留待核", "测试结算员", "缺图待补")

            gt_csv = tmp_path / "gt.csv"
            gt_info = export_ground_truth_csv(out_rejudge / "正常批次A", gt_csv)
            self.assertEqual(gt_info["confirmed_positive"], 2)
            self.assertEqual(gt_info["undecided"], 1)

            rejudged_batch_json = json.loads((out_rejudge / "正常批次A" / "batch_result.json").read_text(encoding="utf-8"))
            acc = evaluate_acceptance(rejudged_batch_json, load_ground_truth(gt_csv))
            self.assertTrue(acc["overall_acceptance_pass"])
            self.assertEqual(acc["metrics"]["proactive_recall_rate"], 1.0)
            self.assertEqual(acc["metrics"]["misclassified_or_missed_count"], 0)
            self.assertEqual(acc["metrics"]["undecided_sample_count"], 1)


if __name__ == "__main__":
    unittest.main()
