"""第一步 CAD 解析探针测试（嵌套镜像块、多视口、手改标注、中文、圆弧去重、DWG 缺失后端兜底）。"""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (_ROOT / "src", _ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from generate_synthetic_fixtures import generate_fixtures
from steel_opening_audit.dwg_probe import (
    HOLE_DIAMETER_RE,
    _angles_overlap,
    normalize_cad_text,
    probe_cad_file,
    probe_directory,
)
from steel_opening_audit.models import IssueType, ParseStatus


class TestDwgProbe(unittest.TestCase):
    def test_normalize_cad_text_diameter_symbols(self) -> None:
        self.assertEqual(normalize_cad_text("2-%%c60 穿管孔"), "2-Φ60 穿管孔")
        self.assertEqual(normalize_cad_text("4x\\U+220532"), "4xΦ32")
        self.assertEqual(normalize_cad_text("φ50 / Ø52"), "Φ50 / Φ52")

    def test_hole_diameter_regex_supports_compact_no_hyphen_boltmark(self) -> None:
        cases = [
            ("8Φ22", [(8, 22.0)]),
            ("1Φ50", [(1, 50.0)]),
            ("14Φ42", [(14, 42.0)]),
            ("2-Φ60", [(2, 60.0)]),
            ("4×Φ32.5", [(4, 32.5)]),
            ("Φ60", [(1, 60.0)]),
        ]
        for text, expected in cases:
            got = [
                (int(m.group("qty")) if m.group("qty") else 1, float(m.group("dia")))
                for m in HOLE_DIAMETER_RE.finditer(text)
            ]
            self.assertEqual(got, expected, f"Failed for {text}")

    def test_angles_overlap_edge_cases(self) -> None:
        # Adjacent semicircles do NOT overlap
        self.assertFalse(_angles_overlap(0.0, 180.0, 180.0, 360.0))
        # Partial 10-deg overlap where neither midpoint is inside the other MUST be detected
        self.assertTrue(_angles_overlap(0.0, 180.0, 170.0, 350.0))
        # Identical arcs overlap
        self.assertTrue(_angles_overlap(30.0, 210.0, 30.0, 210.0))

    def test_probe_synthetic_fixtures_and_dwg_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fx_dir = tmp_path / "fixtures"
            out_dir = tmp_path / "probe_out"
            generate_fixtures(fx_dir)

            # Add a stub DWG file to test graceful backend-unavailable traceability
            dwg_stub = fx_dir / "构件图" / "G05_R1.dwg"
            dwg_stub.write_bytes(b"AC1032\x00\x00\x00\x00stub")

            payload = probe_directory(fx_dir, output_dir=out_dir, backend="oda_ezdxf", oda_path=tmp_path / "missing_oda.exe")
            self.assertTrue(Path(payload["artifacts"]["json_report"]).is_file())
            self.assertTrue(Path(payload["artifacts"]["markdown_summary"]).is_file())

            by_name = {Path(r["rel_path"]).name: r for r in payload["results"]}

            # Verify G01_R2.dxf: nested mirrored rotated block, 2 viewports, hand-edited dim, Chinese, %%c60
            g01 = by_name["G01_R2.dxf"]
            self.assertEqual(g01["parse_status"], ParseStatus.OK.value)
            self.assertGreaterEqual(g01["block_stats"]["max_nesting_depth"], 2)
            self.assertEqual(g01["block_stats"]["mirrored_count"], 1)
            self.assertEqual(g01["block_stats"]["rotated_count"], 1)
            self.assertGreaterEqual(g01["block_stats"]["virtual_circles_resolved"], 1)
            self.assertEqual(g01["viewport_count"], 2)
            vp_scales = sorted(vp["scale_ratio"] for vp in g01["viewports"])
            self.assertEqual(vp_scales, [0.1, 0.5])
            self.assertEqual(len(g01["hand_edited_dimensions"]), 1)
            self.assertIn("手改", g01["hand_edited_dimensions"][0]["override_text"])
            self.assertGreaterEqual(g01["text_stats"]["chinese_text_entities"], 2)
            self.assertTrue(
                any(
                    h["qty"] == 2 and h["diameter_mm"] == 60.0
                    for c in g01["hole_callouts"]
                    for h in c["diameter_hits"]
                )
            )
            self.assertTrue(any(i["issue_type"] == IssueType.CAD_HAND_EDITED_DIM.value for i in g01["issues"]))

            # Verify P17_R1.dxf: segmented 3-arc circle AND overlapping semicircles
            p17 = by_name["P17_R1.dxf"]
            self.assertEqual(p17["parse_status"], ParseStatus.OK.value)
            self.assertEqual(p17["arc_diagnostics"]["segmented_circle_candidates_ge_270deg"], 1)
            self.assertGreaterEqual(p17["arc_diagnostics"]["overlapping_arc_pairs"], 1)

            # Verify DWG stub returns traceable BACKEND_UNAVAILABLE with header version
            g05 = probe_cad_file(dwg_stub, rel_path="构件图/G05_R1.dwg", backend="oda_ezdxf", oda_path=tmp_path / "missing_oda.exe")
            self.assertEqual(g05.parse_status, ParseStatus.BACKEND_UNAVAILABLE.value)
            self.assertIn("AC1032", g05.dwg_header_version or "")


if __name__ == "__main__":
    unittest.main()
