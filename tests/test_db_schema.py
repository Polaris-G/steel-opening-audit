"""SQLite 追溯库结构与不可变审计日志测试。"""

from __future__ import annotations

from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from steel_opening_audit import db


class TestDbSchema(unittest.TestCase):
    def test_init_db_creates_all_traceability_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "audit.sqlite"
            db.init_db(db_path)
            tables = set(db.get_table_names(db_path))
            expected = {
                "schema_meta",
                "projects",
                "rule_snapshots",
                "batches",
                "source_files",
                "components",
                "parts",
                "bom_relations",
                "file_entity_links",
                "evidences",
                "openings",
                "review_decisions",
                "issues",
            }
            self.assertTrue(expected.issubset(tables))

    def test_rule_snapshot_status_check_and_append_only_review_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "audit.sqlite"
            db.init_db(db_path)
            conn = db.connect_db(db_path)
            try:
                prj_id = db.create_project(conn, "测试项目", "data/raw")
                with self.assertRaises(sqlite3.IntegrityError):
                    db.create_rule_snapshot(conn, prj_id, "v1", "INVALID_STATUS", {})

                rule_id = db.create_rule_snapshot(conn, prj_id, "v0", "UNCONFIGURED", {"rules": []})
                batch_id = db.create_batch(conn, prj_id, "ezdxf", "1.4.5", rule_snapshot_id=rule_id)

                d1 = db.append_review_decision(
                    conn, batch_id, "component", "G01", "优先查图", "确认有超限开口", "张工", "核对 P17 2-Φ60 超限"
                )
                d2 = db.append_review_decision(
                    conn, batch_id, "component", "G01", "确认有超限开口", "保留待核", "李工", "等待核实有效版次"
                )
                conn.commit()
                self.assertNotEqual(d1, d2)

                rows = conn.execute(
                    "SELECT prev_status, new_status, reviewer FROM review_decisions WHERE batch_id = ? ORDER BY rowid",
                    (batch_id,),
                ).fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual((rows[0]["prev_status"], rows[0]["new_status"]), ("优先查图", "确认有超限开口"))
                self.assertEqual((rows[1]["prev_status"], rows[1]["new_status"]), ("确认有超限开口", "保留待核"))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
