"""生成第一步合成验证样例（DXF + Excel 清单）到 data/fixtures/，严禁写入 data/raw/。

覆盖方案关键场景：
- 方案 03/07：P17 同时归属 G01 与 G02；G02 构件图不标孔；G03 清单无图；P99 孤立零件待关联；G01 同号异版（R1/R2）
- 方案 04/11：中文文字、%%c/Φ 孔径标注、镜像嵌套旋转块、多视口不同比例、手改尺寸覆写、分段圆弧孔、重叠半圆弧
- 方案 05：算例一（200×120 板右上角切 60×40）与算例二（2000×1000 板单孔 Φ60）
- 方案 03 Excel：多工作表、合并表头、编号前导零（'001'）、公式无缓存结果
"""

from __future__ import annotations

import argparse
from pathlib import Path

import ezdxf
import openpyxl


def _ensure_layers(doc: ezdxf.document.Drawing) -> None:
    for name in ("OUTLINE", "BOLT_HOLE", "DIMENSION", "TEXT_NOTE", "TITLEBLOCK"):
        if name not in doc.layers:
            doc.layers.add(name)


def build_g01_r2(path: Path) -> None:
    doc = ezdxf.new("R2018")
    _ensure_layers(doc)
    msp = doc.modelspace()

    # Main plate outline
    msp.add_lwpolyline([(0, 0), (1200, 0), (1200, 400), (0, 400)], close=True, dxfattribs={"layer": "OUTLINE"})

    # Nested block: inner block has a Φ60 hole, outer block inserts inner block, then mirrored + rotated in modelspace
    inner = doc.blocks.new(name="INNER_HOLE_BLK")
    inner.add_circle((50, 50), radius=30.0, dxfattribs={"layer": "BOLT_HOLE"})

    outer = doc.blocks.new(name="OUTER_PLATE_BLK")
    outer.add_blockref("INNER_HOLE_BLK", (100, 20), dxfattribs={"xscale": 1.0, "yscale": 1.0})

    msp.add_blockref(
        "OUTER_PLATE_BLK",
        (600, 200),
        dxfattribs={"xscale": -1.0, "yscale": 1.0, "rotation": 90.0, "layer": "BOLT_HOLE"},
    )

    # Chinese titleblock + hole callout using %%c
    msp.add_text("构件号：G01 版次：R2 钢梁构件图", dxfattribs={"layer": "TITLEBLOCK", "height": 15}).set_placement((20, -60))
    msp.add_mtext("详图说明：2-%%c60 穿管孔（详见零件 P17）", dxfattribs={"layer": "TEXT_NOTE", "char_height": 12}).set_location((200, 450))

    # Hand-edited dimension override (scheme section 04 / test 06)
    dim = msp.add_linear_dim(base=(0, -120), p1=(0, 0), p2=(1200, 0), text="1200(手改核对)", dxfattribs={"layer": "DIMENSION"})
    dim.render()

    # PaperSpace layout with 2 viewports at different scales (main 1:10 and detail 1:2)
    psp = doc.layouts.get("Layout1")
    psp.add_viewport(center=(100, 150), size=(140, 80), view_center_point=(600, 200), view_height=800.0)
    psp.add_viewport(center=(260, 150), size=(100, 100), view_center_point=(600, 200), view_height=200.0)

    doc.saveas(str(path))


def build_g01_r1(path: Path) -> None:
    """同号异版样例：与 G01_R2 内容不同，用于检验同号异版冲突检测。"""
    doc = ezdxf.new("R2018")
    _ensure_layers(doc)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (1180, 0), (1180, 400), (0, 400)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp.add_text("构件号：G01 版次：R1 旧版钢梁图", dxfattribs={"layer": "TITLEBLOCK", "height": 15}).set_placement((20, -60))
    doc.saveas(str(path))


def build_g02_r1(path: Path) -> None:
    """方案 03/07 示例：G02 构件图本身未单独标孔，依赖下属零件 P17 向上关联命中。"""
    doc = ezdxf.new("R2018")
    _ensure_layers(doc)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (1000, 0), (1000, 350), (0, 350)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp.add_text("构件号：G02 版次：R1 构件总图（板件详图见零件图）", dxfattribs={"layer": "TITLEBLOCK", "height": 15}).set_placement((20, -60))
    doc.saveas(str(path))


def build_p17_r1(path: Path) -> None:
    """零件图 P17：含 2-Φ60 孔、算例一缺角板、算例二大板单孔、分段圆弧孔与重叠半圆弧。"""
    doc = ezdxf.new("R2018")
    _ensure_layers(doc)
    msp = doc.modelspace()

    # Case 1 (Section 05): 200 x 120 plate with 60 x 40 notch at top-right
    msp.add_lwpolyline(
        [(0, 0), (200, 0), (200, 80), (140, 80), (140, 120), (0, 120)],
        close=True,
        dxfattribs={"layer": "OUTLINE"},
    )
    msp.add_text("算例一板件 200x120 右上角切角 60x40", dxfattribs={"layer": "TEXT_NOTE", "height": 8}).set_placement((0, -25))

    # Case 2 (Section 05): 2000 x 1000 plate with single Φ60 hole (shifted right to x=400)
    msp.add_lwpolyline(
        [(400, 0), (2400, 0), (2400, 1000), (400, 1000)],
        close=True,
        dxfattribs={"layer": "OUTLINE"},
    )
    msp.add_circle((900, 500), radius=30.0, dxfattribs={"layer": "BOLT_HOLE"})
    msp.add_circle((1100, 500), radius=30.0, dxfattribs={"layer": "BOLT_HOLE"})
    msp.add_text("零件号：P17 2-Φ60 贯穿孔 厚10mm", dxfattribs={"layer": "TEXT_NOTE", "height": 15}).set_placement((420, -40))

    # Segmented circle made of 3 non-overlapping arcs covering 360 deg (Test 04)
    msp.add_arc((1500, 500), radius=30.0, start_angle=0.0, end_angle=120.0, dxfattribs={"layer": "BOLT_HOLE"})
    msp.add_arc((1500, 500), radius=30.0, start_angle=120.0, end_angle=240.0, dxfattribs={"layer": "BOLT_HOLE"})
    msp.add_arc((1500, 500), radius=30.0, start_angle=240.0, end_angle=360.0, dxfattribs={"layer": "BOLT_HOLE"})

    # Two overlapping semicircles at same center (Test 05: must be flagged as overlapping, not naively summed)
    msp.add_arc((1800, 500), radius=30.0, start_angle=0.0, end_angle=180.0, dxfattribs={"layer": "BOLT_HOLE"})
    msp.add_arc((1800, 500), radius=30.0, start_angle=30.0, end_angle=210.0, dxfattribs={"layer": "BOLT_HOLE"})

    doc.saveas(str(path))


def build_p99_orphan(path: Path) -> None:
    """孤立零件图：清单中无父构件，检验「待关联」异常捕获。"""
    doc = ezdxf.new("R2018")
    _ensure_layers(doc)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (300, 0), (300, 200), (0, 200)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((150, 100), radius=35.0, dxfattribs={"layer": "BOLT_HOLE"})
    msp.add_text("零件号：P99 1-Φ70 孤立测试件", dxfattribs={"layer": "TEXT_NOTE", "height": 12}).set_placement((10, -30))
    doc.saveas(str(path))


def build_bom_excel(path: Path) -> None:
    """构造多表、合并表头、文本前导零与无缓存公式的 Excel 清单样例。"""
    wb = openpyxl.Workbook()

    # Sheet 1: 构件清单 (merged title & merged header group + leading zero ID + formula without cache)
    ws1 = wb.active
    ws1.title = "构件清单"
    ws1.merge_cells("A1:G1")
    ws1["A1"] = "合成测试项目——钢结构构件清单（仅用于第一步解析验证）"

    ws1.merge_cells("A2:C2")
    ws1["A2"] = "构件基础信息"
    ws1.merge_cells("D2:G2")
    ws1["D2"] = "计量信息"

    headers1 = ["序号", "楼号", "构件号", "版次", "总数量", "单重(kg)", "总重(kg)"]
    for idx, text in enumerate(headers1, start=1):
        ws1.cell(3, idx, text)

    rows1 = [
        ("001", "1#楼", "G01", "R2", 3, 520.0, "=E4*F4"),  # Formula intentionally has no cached value
        ("002", "1#楼", "G02", "R1", 2, 410.0, 820.0),
        ("003", "1#楼", "G03", "R1", 1, None, None),       # G03 missing DWG + missing weight
    ]
    for r_offset, row in enumerate(rows1, start=4):
        for c_idx, val in enumerate(row, start=1):
            cell = ws1.cell(r_offset, c_idx, val)
            if c_idx == 1:
                cell.number_format = "@"

    # Sheet 2: 零件关联表 (P17 shared by G01 and G02; P88 missing part drawing)
    ws2 = wb.create_sheet("零件关联表")
    ws2.append(["构件号", "零件号", "单构件数量", "总数量", "规格", "板厚(mm)", "单重(kg)"])
    ws2.append(["G01", "P17", 2, 6, "PL10x2000x1000", 10, 156.778])
    ws2.append(["G02", "P17", 1, 2, "PL10x2000x1000", 10, 156.778])
    ws2.append(["G01", "P88", 4, 12, "PL12x300x200", 12, 5.652])  # P88 has no DXF -> BOM_MISSING_PART_CAD

    wb.save(str(path))
    wb.close()


def generate_fixtures(target_dir: Path) -> list[Path]:
    comp_dir = target_dir / "构件图"
    part_dir = target_dir / "零件图"
    bom_dir = target_dir / "清单"
    for d in (comp_dir, part_dir, bom_dir):
        d.mkdir(parents=True, exist_ok=True)

    created = [
        comp_dir / "G01_R2.dxf",
        comp_dir / "G01_R1.dxf",
        comp_dir / "G02_R1.dxf",
        part_dir / "P17_R1.dxf",
        part_dir / "P99_orphan.dxf",
        bom_dir / "BOM_sample.xlsx",
    ]
    build_g01_r2(created[0])
    build_g01_r1(created[1])
    build_g02_r1(created[2])
    build_p17_r1(created[3])
    build_p99_orphan(created[4])
    build_bom_excel(created[5])
    return created


def main() -> int:
    parser = argparse.ArgumentParser(description="生成第一步合成 DXF + Excel 验证样例到 data/fixtures/")
    parser.add_argument(
        "--output",
        default=str(Path(__file__).resolve().parents[1] / "data" / "fixtures"),
        help="合成样例输出目录（默认 data/fixtures）",
    )
    args = parser.parse_args()
    out = Path(args.output).resolve()
    if "raw" in {p.lower() for p in out.parts}:
        raise SystemExit("拒绝写入包含 raw 的目录，请输出到 data/fixtures 或临时目录")
    created = generate_fixtures(out)
    for p in created:
        print(f"GENERATED: {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
