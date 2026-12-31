"""第一步资料盘点与 Excel 清单关联核对自动化测试。"""

from __future__ import annotations

from pathlib import Path
import shutil
import sys
import tempfile
import unittest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (_ROOT / "src", _ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import openpyxl

from generate_synthetic_fixtures import generate_fixtures
from steel_opening_audit import db
from steel_opening_audit.inventory import run_inventory
from steel_opening_audit.models import IssueType


class TestInventory(unittest.TestCase):
    def test_inventory_readonly_and_detects_all_required_anomalies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "mock_raw"
            out_dir = tmp_path / "out"
            db_path = out_dir / "audit.sqlite"

            generate_fixtures(raw_dir)
            # Add an exact duplicate of G02_R1.dxf in another subfolder
            dup_dir = raw_dir / "构件图" / "副本"
            dup_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(raw_dir / "构件图" / "G02_R1.dxf", dup_dir / "G02_R1_copy.dxf")

            # Add a stub .dwg with AC1032 header to verify header extraction
            (raw_dir / "构件图" / "G04_R1.dwg").write_bytes(b"AC1032\x00\x00\x00\x00dummy")

            before_snapshot = sorted(
                (p.relative_to(raw_dir).as_posix(), p.stat().st_size)
                for p in raw_dir.rglob("*")
                if p.is_file()
            )

            report = run_inventory(raw_dir, output_dir=out_dir, db_path=db_path, project_name="单测项目")

            # 1. Verify input directory strictly untouched (read-only invariant)
            after_snapshot = sorted(
                (p.relative_to(raw_dir).as_posix(), p.stat().st_size)
                for p in raw_dir.rglob("*")
                if p.is_file()
            )
            self.assertEqual(before_snapshot, after_snapshot)

            # 2. Verify statistics & 100% file traceability
            stats = report["stats"]
            self.assertEqual(stats["total_files"], 8)
            self.assertEqual(stats["dwg_count"], 1)
            self.assertEqual(stats["dxf_count"], 6)
            self.assertEqual(stats["excel_count"], 1)
            self.assertEqual(stats["duplicate_file_count"], 1)
            self.assertEqual(stats["bom_component_part_pairs"], 3)

            # 3. Verify DWG header version detected
            dwg_rec = next(f for f in report["files"] if f["file_ext"] == ".dwg")
            self.assertIn("AC1032", dwg_rec["dwg_header_version"])

            # 4. Verify leading zeros and uncached formula detected in Excel
            ex = report["excel_summaries"][0]
            sheet1 = next(s for s in ex["sheets"] if s["sheet_name"] == "构件清单")
            self.assertTrue(any("001" in s for s in sheet1["leading_zero_samples"]))
            self.assertIn("构件清单!G4", sheet1["formula_cells_missing_cache"])

            # 5. Verify P17 linked to both G01 and G02
            p17_parents = {
                r["component_no"] for r in report["bom_relations"] if r["part_no"] == "P17"
            }
            self.assertEqual(p17_parents, {"G01", "G02"})

            # 6. Verify all expected issue categories raised
            issue_types = {i["issue_type"] for i in report["issues"]}
            self.assertIn(IssueType.DUPLICATE_FILE_CONTENT.value, issue_types)
            self.assertIn(IssueType.SAME_NO_DIFF_REVISION.value, issue_types)
            self.assertIn(IssueType.EXCEL_FORMULA_NO_CACHE.value, issue_types)
            self.assertIn(IssueType.BOM_MISSING_COMPONENT_CAD.value, issue_types)  # G03
            self.assertIn(IssueType.BOM_MISSING_PART_CAD.value, issue_types)       # P88
            self.assertIn(IssueType.ORPHAN_PART_CAD.value, issue_types)            # P99

            # 7. Verify Excel report artifact has 4 expected sheets
            xlsx_path = Path(report["artifacts"]["excel_report"])
            self.assertTrue(xlsx_path.is_file())
            wb = openpyxl.load_workbook(str(xlsx_path))
            try:
                self.assertEqual(
                    wb.sheetnames,
                    ["01_盘点总览", "02_全量文件清单", "03_Excel结构与关联", "04_待核与异常"],
                )
            finally:
                wb.close()

            # 8. Verify SQLite persistence
            conn = db.connect_db(db_path)
            try:
                file_cnt = conn.execute("SELECT COUNT(*) FROM source_files").fetchone()[0]
                rel_cnt = conn.execute("SELECT COUNT(*) FROM bom_relations").fetchone()[0]
                iss_cnt = conn.execute("SELECT COUNT(*) FROM issues").fetchone()[0]
                self.assertEqual(file_cnt, 8)
                self.assertEqual(rel_cnt, len(report["bom_relations"]))
                self.assertEqual(iss_cnt, len(report["issues"]))
            finally:
                conn.close()

    def test_flat_folder_erp_bom_role_reconciliation_and_batch_qty(self) -> None:
        """适配典型钢构深化清单结构：单平铺图纸目录、构件编号带前缀+构件名称短号、图纸列核对、批次合计数量核验。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "flat_project"
            cad_dir = raw_dir / "CAD图纸"
            cad_dir.mkdir(parents=True, exist_ok=True)

            # Create stub AC1015 DWG files in one flat directory
            for name in ("A1-BL8.dwg", "A1-BL9.dwg", "A1-P210.dwg"):
                (cad_dir / name).write_bytes(b"AC1015\x00\x00" + name.encode("ascii"))

            # Workbook 1: 构件清单 with ERP prefix 构件编号 + short 构件名称 + 图纸 column
            wb1 = openpyxl.Workbook()
            ws1 = wb1.active
            ws1.title = "Sheet1"
            ws1.append(["单体", "区域", "构件编号", "构件名称", "原构件号", "数量", "图纸"])
            ws1.append(["1号车间", "C区", "PRJ-A1-BL8", "A1-BL8", "A1-BL8", 1, "A1-BL8.dwg A1-P210.dwg"])
            ws1.append(["1号车间", "C区", "PRJ-A1-BL9", "A1-BL9", "A1-BL9", 5, "A1-BL9.dwg A1-P210.dwg"])
            wb1.save(str(raw_dir / "构件清单.xlsx"))
            wb1.close()

            # Workbook 2: 零件所属清单 (batch-total qty!) + 零件清单
            wb2 = openpyxl.Workbook()
            ws2a = wb2.active
            ws2a.title = "零件所属清单"
            ws2a.append(["零件编码", "所属构件", "规格", "数量"])
            ws2a.append(["A1-P210", "A1-BL8", "PL8*100", 4])
            ws2a.append(["A1-P210", "A1-BL9", "PL8*100", 20])  # 5 components * 4 = 20 (batch total)
            ws2a.append(["A1-D115", "A1-BL8", "PD273*8", 1])   # pipe part without separate DWG, covered by parent
            ws2b = wb2.create_sheet("零件清单")
            ws2b.append(["零件编码", "规格", "数量"])
            ws2b.append(["A1-P210", "PL8*100", 24])
            ws2b.append(["A1-D115", "PD273*8", 1])
            wb2.save(str(raw_dir / "零件清单.xlsx"))
            wb2.close()

            report = run_inventory(raw_dir)
            stats = report["stats"]
            self.assertEqual(stats["component_cad_count"], 2)
            self.assertEqual(stats["part_cad_count"], 1)
            self.assertEqual(stats["unknown_cad_count"], 0)
            self.assertEqual(stats["bom_shared_part_count"], 1)
            self.assertEqual(stats["bom_declared_cad_count"], 3)
            self.assertEqual(stats["parts_without_individual_cad_covered_by_parent"], 1)
            self.assertEqual(stats["issue_count"], 0)
            self.assertIn("批次合计数量", stats["bom_qty_semantics"])


if __name__ == "__main__":
    unittest.main()
