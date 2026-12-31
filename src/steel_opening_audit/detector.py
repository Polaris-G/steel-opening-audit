"""A 版多通道开口线索检测引擎（文字/引线 + 圆孔/弧段/长圆孔 + Part层内孔与原边还原切角 + 分视图比例校核）。"""

from __future__ import annotations

from collections import defaultdict
import math
import re
from typing import Any

from shapely.geometry import LineString, MultiPolygon, Polygon
from shapely.ops import polygonize, unary_union

from .dwg_probe import _angles_overlap, _angular_span_deg, normalize_cad_text
from .models import calc_circle_area_mm2, calc_slot_area_mm2

# Slotted hole syntax: 4*D30(36x30), 4*D16(16x22), 2-Φ30(40×30)
SLOTTED_TEXT_RE = re.compile(
    r"(?:(?P<qty>\d+)\s*(?:[-xX×*]\s*)?)?[DΦφØø]\s*(?P<dia>\d+(?:\.\d+)?)\s*[(（]\s*(?P<a>\d+(?:\.\d+)?)\s*[xX×*]\s*(?P<b>\d+(?:\.\d+)?)\s*[)）]",
    re.IGNORECASE,
)

# Standard round hole syntax: 8Φ22, 1Φ50, 2-Φ60, 4×Φ32, Φ60
ROUND_TEXT_RE = re.compile(
    r"(?:(?P<qty>\d+)\s*(?:[-xX×*]\s*)?)?[ΦφØø]\s*(?P<dia>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)

# BoltMark-specific D-diameter without parentheses: e.g. 4*D30, 2-D22
BOLTMARK_D_RE = re.compile(
    r"(?:(?P<qty>\d+)\s*(?:[-xX×*]\s*)?)D\s*(?P<dia>\d+(?:\.\d+)?)(?!\s*[(（])",
    re.IGNORECASE,
)

# Keyword & rectangular opening text hints
OPENING_KEYWORD_RE = re.compile(
    r"(开槽|割孔|切角|穿管|长圆孔|过焊孔|套管孔|方孔|圆孔|螺栓孔|预留孔|穿线孔|排水孔|工艺孔|开孔|开口)"
)
RECT_DIM_RE = re.compile(r"(?P<a>\d+(?:\.\d+)?)\s*[xX×*]\s*(?P<b>\d+(?:\.\d+)?)")

# Boilerplate / steel section specs that must NOT trigger false opening callouts
BOILERPLATE_TEXT_RE = re.compile(
    r"(零件前缀|项目前缀|焊接要求|工艺隔板|设计证号|主合同号|二维码|构件材料表|零件材料表)"
)
SECTION_SPEC_RE = re.compile(
    r"^(?:PL|BH|PD|HW|HM|HN|H|P|C|L|T|Z|□|○)\s*\d+(?:\.\d+)?(?:\s*[*×xX]\s*\d+(?:\.\d+)?)+$",
    re.IGNORECASE,
)

HIDDEN_LINETYPE_HINTS = ("XKITLINE01", "HIDDEN", "DASH", "CENTER", "PHANTOM", "DOT")
NON_PART_OUTLINE_LAYERS = {
    "BOLT",
    "BOLTMARK",
    "PARTMARK",
    "Z-DIMENSIONS",
    "DIMENSION",
    "DRAWINGSHEET",
    "OTHEROBJECTTYPE",
    "TITLEBLOCK",
    "TEXT_NOTE",
    "SECTION",
    "LEVELTEXT",
    "文本",
    "GRAPHICOBJECT",
}


def _is_hidden_linetype(linetype: str | None) -> bool:
    lt = (linetype or "").upper()
    return any(h in lt for h in HIDDEN_LINETYPE_HINTS)


def _calibrate_drawing_scale(ir: dict[str, Any]) -> dict[str, Any]:
    """根据图签比例、图幅外框、PaperSpace 视口与多剖面特征判断比例与可信度。"""
    tb = ir.get("titleblock") or {}
    title_scales = tb.get("title_scales") or []
    viewports = ir.get("viewports") or []
    hand_dims = ir.get("hand_edited_dims") or []
    texts = ir.get("texts") or []
    has_sheet = bool(ir.get("has_drawing_sheet_frame"))

    # Count section markers (e.g. A-A, B-B, C-C...) to detect multi-section assembly drawings
    section_markers = sum(1 for t in texts if (t.get("layer") or "").upper() == "SECTION")
    distinct_title_denoms = sorted({float(s["denom"]) for s in title_scales if s.get("denom") and float(s["denom"]) > 0})
    distinct_vp_scales = sorted({float(vp["scale_ratio"]) for vp in viewports if vp.get("scale_ratio")})

    # Case 1: Single clear titleblock scale (e.g. Tekla A4/A3 sheet: 1:6, 1:10, 1:35)
    if len(distinct_title_denoms) == 1:
        denom = distinct_title_denoms[0]
        multi_section_risk = section_markers >= 6
        return {
            "scale_factor": denom,
            "scale_label": f"1:{denom:g}",
            "scale_source": "图签比例",
            "scale_trusted": True,
            "multi_scale_risk": multi_section_risk or len(distinct_vp_scales) > 1 or bool(hand_dims),
            "note": (
                f"图签比例 1:{denom:g}，但含 {section_markers} 处剖面标记，局部视图可能存在异比例"
                if multi_section_risk
                else f"图签比例 1:{denom:g}"
            ),
        }

    # Case 2: Multiple conflicting titleblock scales
    if len(distinct_title_denoms) > 1:
        return {
            "scale_factor": None,
            "scale_label": ",".join(f"1:{d:g}" for d in distinct_title_denoms),
            "scale_source": "多图签比例冲突",
            "scale_trusted": False,
            "multi_scale_risk": True,
            "note": f"图面存在多个不同比例标注（{distinct_title_denoms}），未做分视图归属前不输出推算毫米值",
        }

    # Case 3: No A4/A3 sheet frame -> standard CAD ModelSpace 1:1 (DXF or 1:1 DWG)
    if not has_sheet:
        multi_vp = len(distinct_vp_scales) > 1
        return {
            "scale_factor": 1.0,
            "scale_label": "1:1(模型空间)",
            "scale_source": "模型空间1:1" if not (multi_vp or hand_dims) else "模型空间1:1(含多视口/手改标注提示)",
            "scale_trusted": True,
            "multi_scale_risk": multi_vp or bool(hand_dims),
            "note": (
                "存在多比例视口或手改标注，尺寸以模型空间几何与原始标注交叉核对"
                if (multi_vp or hand_dims)
                else "模型空间 1:1 坐标"
            ),
        }

    # Case 4: Has sheet frame (scaled paper drawing) but NO scale found -> conservatively uncalibrated!
    return {
        "scale_factor": None,
        "scale_label": "比例未知",
        "scale_source": "未标定",
        "scale_trusted": False,
        "multi_scale_risk": True,
        "note": "存在图幅外框但未识别出图比例，保守不输出推算毫米值，转待核",
    }


def _detect_text_evidences(ir: dict[str, Any]) -> tuple[list[dict[str, Any]], set[float]]:
    """通道 1：文字与引线线索提取（兼容 8Φ22、1Φ50、4*D30(36x30)、2-%%c60、开槽/切角说明）。"""
    evidences: list[dict[str, Any]] = []
    known_boltmark_dias: set[float] = set()

    for t in ir.get("texts") or []:
        raw = str(t.get("text") or "").strip()
        if not raw or BOILERPLATE_TEXT_RE.search(raw) or SECTION_SPEC_RE.match(raw):
            continue
        layer = str(t.get("layer") or "0")
        norm = normalize_cad_text(raw)
        x = float(t.get("x") or 0.0)
        y = float(t.get("y") or 0.0)
        h = max(float(t.get("height") or 4.0), 4.0)
        bbox = [round(x - h, 2), round(y - h, 2), round(x + max(len(norm), 4) * h * 0.7, 2), round(y + h * 1.5, 2)]

        matched_any = False

        # 1a. Slotted hole text: 4*D30(36x30), 4*D16(16x22)
        for m in SLOTTED_TEXT_RE.finditer(norm):
            matched_any = True
            qty = int(m.group("qty")) if m.group("qty") else 1
            a = float(m.group("a"))
            b = float(m.group("b"))
            width = min(a, b)
            total_len = max(a, b)
            area = calc_slot_area_mm2(width, total_len)
            known_boltmark_dias.add(width)
            known_boltmark_dias.add(float(m.group("dia")))
            evidences.append(
                {
                    "source_channel": "文字/引线",
                    "shape_type": "长圆孔",
                    "layer": layer,
                    "entity_handle": t.get("handle") or "",
                    "raw_text": raw,
                    "normalized_text": norm,
                    "count_in_drawing": qty,
                    "bbox": bbox,
                    "dim_value_mm": round(total_len, 3),
                    "dim_uncertainty_mm": 0.0,
                    "dim_source": "标注原文",
                    "dim_summary": f"{qty}处 长圆孔 {total_len:g}×{width:g} mm (面积 {area:.1f} mm²)",
                    "metrics": {
                        "width_mm": {"low": width, "high": width},
                        "short_side_mm": {"low": width, "high": width},
                        "long_side_mm": {"low": total_len, "high": total_len},
                        "overall_length_mm": {"low": total_len, "high": total_len},
                        "net_area_mm2": {"low": area, "high": area},
                        "single_area_mm2": {"low": area, "high": area},
                        "diameter_mm": {"low": float(m.group("dia")), "high": float(m.group("dia"))},
                    },
                    "force_needs_review": False,
                }
            )

        # Remove already-matched slotted substrings before running round-hole regex
        rem = SLOTTED_TEXT_RE.sub(" ", norm) if matched_any else norm

        # 1b. Round hole text: 8Φ22, 1Φ50, 2-Φ60
        for m in ROUND_TEXT_RE.finditer(rem):
            matched_any = True
            qty = int(m.group("qty")) if m.group("qty") else 1
            dia = float(m.group("dia"))
            if dia <= 0:
                continue
            area = calc_circle_area_mm2(dia)
            known_boltmark_dias.add(dia)
            evidences.append(
                {
                    "source_channel": "文字/引线",
                    "shape_type": "圆孔/螺栓孔",
                    "layer": layer,
                    "entity_handle": t.get("handle") or "",
                    "raw_text": raw,
                    "normalized_text": norm,
                    "count_in_drawing": qty,
                    "bbox": bbox,
                    "dim_value_mm": round(dia, 3),
                    "dim_uncertainty_mm": 0.0,
                    "dim_source": "标注原文",
                    "dim_summary": f"{qty}-Φ{dia:g} mm (单孔面积 {area:.1f} mm²)",
                    "metrics": {
                        "diameter_mm": {"low": dia, "high": dia},
                        "single_area_mm2": {"low": area, "high": area},
                    },
                    "force_needs_review": False,
                }
            )

        # 1c. BoltMark-layer D-prefix without parentheses (e.g. 4*D30)
        if layer.upper() == "BOLTMARK":
            for m in BOLTMARK_D_RE.finditer(rem):
                matched_any = True
                qty = int(m.group("qty")) if m.group("qty") else 1
                dia = float(m.group("dia"))
                if dia <= 0:
                    continue
                area = calc_circle_area_mm2(dia)
                known_boltmark_dias.add(dia)
                evidences.append(
                    {
                        "source_channel": "文字/引线",
                        "shape_type": "圆孔/螺栓孔",
                        "layer": layer,
                        "entity_handle": t.get("handle") or "",
                        "raw_text": raw,
                        "normalized_text": norm,
                        "count_in_drawing": qty,
                        "bbox": bbox,
                        "dim_value_mm": round(dia, 3),
                        "dim_uncertainty_mm": 0.0,
                        "dim_source": "标注原文",
                        "dim_summary": f"{qty}-D{dia:g} mm (单孔面积 {area:.1f} mm²)",
                        "metrics": {
                            "diameter_mm": {"low": dia, "high": dia},
                            "single_area_mm2": {"low": area, "high": area},
                        },
                        "force_needs_review": False,
                    }
                )

        # 1d. Keyword callouts without explicit Φ/D (e.g. "边槽", "割孔 200x150", "穿管预留孔")
        if not matched_any and OPENING_KEYWORD_RE.search(norm):
            rect_m = RECT_DIM_RE.search(norm)
            if rect_m:
                a, b = float(rect_m.group("a")), float(rect_m.group("b"))
                long_s, short_s = max(a, b), min(a, b)
                area = long_s * short_s
                shape = "边槽/缺口" if any(k in norm for k in ("切角", "边槽", "过焊孔")) else "方孔/矩形孔"
                evidences.append(
                    {
                        "source_channel": "文字/引线",
                        "shape_type": shape,
                        "layer": layer,
                        "entity_handle": t.get("handle") or "",
                        "raw_text": raw,
                        "normalized_text": norm,
                        "count_in_drawing": 1,
                        "bbox": bbox,
                        "dim_value_mm": round(long_s, 3),
                        "dim_uncertainty_mm": 0.0,
                        "dim_source": "标注原文",
                        "dim_summary": f"{norm} ({long_s:g}×{short_s:g} mm, 面积 {area:.1f} mm²)",
                        "metrics": {
                            "long_side_mm": {"low": long_s, "high": long_s},
                            "short_side_mm": {"low": short_s, "high": short_s},
                            "net_area_mm2": {"low": area, "high": area},
                            "removed_area_mm2": {"low": area, "high": area},
                        },
                        "force_needs_review": False,
                    }
                )
            else:
                evidences.append(
                    {
                        "source_channel": "文字/引线",
                        "shape_type": "文字开孔线索",
                        "layer": layer,
                        "entity_handle": t.get("handle") or "",
                        "raw_text": raw,
                        "normalized_text": norm,
                        "count_in_drawing": 1,
                        "bbox": bbox,
                        "dim_value_mm": None,
                        "dim_uncertainty_mm": None,
                        "dim_source": "仅文字无数值",
                        "dim_summary": f"文字提及开孔（无明确尺寸）：{norm}",
                        "metrics": {},
                        "force_needs_review": True,
                        "force_review_reason": "文字提及开口但未提取到明确数值，需人工核图",
                    }
                )

    return evidences, known_boltmark_dias


def _detect_circle_and_arc_evidences(
    ir: dict[str, Any],
    scale_info: dict[str, Any],
    known_boltmark_dias: set[float],
) -> list[dict[str, Any]]:
    """通道 2：几何圆孔（含嵌套块展开圆）、分段圆弧孔与重叠弧段检测。"""
    evidences: list[dict[str, Any]] = []
    scale = scale_info.get("scale_factor")
    multi_scale_risk = bool(scale_info.get("multi_scale_risk"))

    # 2a. Group CIRCLE entities by (layer, quantized drawing diameter)
    circle_groups: dict[tuple[str, float], list[dict[str, Any]]] = defaultdict(list)
    for c in ir.get("circles") or []:
        r = float(c.get("r") or 0.0)
        if r <= 1e-6:
            continue
        layer = str(c.get("layer") or "0")
        q_dia = round(r * 2.0, 2)
        circle_groups[(layer, q_dia)].append(c)

    for (layer, dwg_dia), group in sorted(circle_groups.items()):
        xs = [float(c["cx"]) for c in group]
        ys = [float(c["cy"]) for c in group]
        r_max = max(float(c["r"]) for c in group)
        bbox = [
            round(min(xs) - r_max, 2),
            round(min(ys) - r_max, 2),
            round(max(xs) + r_max, 2),
            round(max(ys) + r_max, 2),
        ]
        from_blk_cnt = sum(1 for c in group if c.get("from_block"))
        blk_note = f"（含块展开 {from_blk_cnt} 个）" if from_blk_cnt else ""

        if scale is None:
            evidences.append(
                {
                    "source_channel": "几何圆孔",
                    "shape_type": "圆孔/螺栓孔",
                    "layer": layer,
                    "entity_handle": group[0].get("handle") or "",
                    "raw_text": "",
                    "normalized_text": "",
                    "count_in_drawing": len(group),
                    "bbox": bbox,
                    "dim_value_mm": None,
                    "dim_uncertainty_mm": None,
                    "dim_source": "比例未标定",
                    "dim_summary": f"{len(group)}处 几何圆(图面径 {dwg_dia:g}，比例未标定){blk_note}",
                    "metrics": {},
                    "force_needs_review": True,
                    "force_review_reason": scale_info.get("note") or "视图比例未标定，不输出推算毫米值",
                }
            )
            continue

        dia_mm = dwg_dia * scale
        # Cross-check against BoltMark diameters to detect multi-scale section views
        matched_bm = any(abs(dia_mm - bm_d) <= 1.0 for bm_d in known_boltmark_dias) if known_boltmark_dias else False
        if matched_bm:
            unc = 0.5
            dim_src = f"几何换算(与标注吻合, {scale_info['scale_label']})"
            force_rev = False
            force_reason = None
        elif multi_scale_risk:
            # Conservative uncertainty when multi-section view may have local scale difference
            unc = round(max(2.0, dia_mm * 0.15), 2)
            dim_src = f"几何换算(多剖面/多视口待核, {scale_info['scale_label']})"
            force_rev = True
            force_reason = "图纸含多剖面/多视口或手改标注，该圆径未与文字标注精确吻合，需人工复核视图比例"
        else:
            unc = round(max(0.5, 0.05 * scale), 2)
            dim_src = f"几何换算({scale_info['scale_label']})"
            force_rev = False
            force_reason = None

        low_d = max(0.0, dia_mm - unc)
        high_d = dia_mm + unc
        low_area = calc_circle_area_mm2(low_d)
        high_area = calc_circle_area_mm2(high_d)
        evidences.append(
            {
                "source_channel": "几何圆孔",
                "shape_type": "圆孔/螺栓孔",
                "layer": layer,
                "entity_handle": group[0].get("handle") or "",
                "raw_text": "",
                "normalized_text": "",
                "count_in_drawing": len(group),
                "bbox": bbox,
                "dim_value_mm": round(dia_mm, 2),
                "dim_uncertainty_mm": unc,
                "dim_source": dim_src,
                "dim_summary": f"{len(group)}处 几何圆 Φ{dia_mm:.1f}±{unc:g} mm{blk_note}",
                "metrics": {
                    "diameter_mm": {"low": low_d, "high": high_d},
                    "single_area_mm2": {"low": low_area, "high": high_area},
                },
                "force_needs_review": force_rev,
                "force_review_reason": force_reason,
            }
        )

    # 2b. Concentric ARC clustering (segmented circles & overlapping arc guard — Tests 04 & 05)
    # Keep visible & hidden linetypes in separate clusters so front/back corner fillets don't collide
    arcs = ir.get("arcs") or []
    clusters: list[list[dict[str, Any]]] = []
    for arc in arcs:
        cx, cy, r = float(arc["cx"]), float(arc["cy"]), float(arc["r"])
        if r <= 1e-6:
            continue
        is_hid = _is_hidden_linetype(arc.get("linetype"))
        placed = False
        for cl in clusters:
            a0 = cl[0]
            if (
                a0.get("layer") == arc.get("layer")
                and _is_hidden_linetype(a0.get("linetype")) == is_hid
                and math.hypot(cx - float(a0["cx"]), cy - float(a0["cy"])) <= 0.25
                and abs(r - float(a0["r"])) <= 0.25
            ):
                cl.append(arc)
                placed = True
                break
        if not placed:
            clusters.append([arc])

    for cl in clusters:
        if len(cl) < 2:
            continue
        has_overlap = False
        for i in range(len(cl)):
            for j in range(i + 1, len(cl)):
                if _angles_overlap(
                    float(cl[i]["start_deg"]),
                    float(cl[i]["end_deg"]),
                    float(cl[j]["start_deg"]),
                    float(cl[j]["end_deg"]),
                ):
                    has_overlap = True
                    break
            if has_overlap:
                break

        raw_span_sum = 0.0
        covered = [False] * 720
        for a in cl:
            s_deg = float(a["start_deg"])
            span = _angular_span_deg(s_deg, float(a["end_deg"]))
            raw_span_sum += span
            steps = max(1, int(math.ceil(span * 2)))
            for k in range(steps):
                idx = int(((s_deg + (k * span / steps)) % 360.0) * 2) % 720
                covered[idx] = True
        cov_deg = sum(covered) * 0.5

        cx, cy, r = float(cl[0]["cx"]), float(cl[0]["cy"]), float(cl[0]["r"])
        layer = str(cl[0].get("layer") or "0")
        bbox = [round(cx - r, 2), round(cy - r, 2), round(cx + r, 2), round(cy + r, 2)]

        if has_overlap:
            # Test 05: flag overlapping arcs that could mimic a hole (raw sum >= 270 deg or merged >= 180 deg);
            # ignore small projected corner fillets (e.g. two 70 deg bends)
            if raw_span_sum < 270.0 and cov_deg < 180.0:
                continue
            evidences.append(
                {
                    "source_channel": "几何弧段",
                    "shape_type": "重叠弧段待核",
                    "layer": layer,
                    "entity_handle": cl[0].get("handle") or "",
                    "raw_text": "",
                    "normalized_text": "",
                    "count_in_drawing": len(cl),
                    "bbox": bbox,
                    "dim_value_mm": round(2.0 * r * scale, 2) if scale else None,
                    "dim_uncertainty_mm": None,
                    "dim_source": "重叠弧段不合并",
                    "dim_summary": f"检测到 {len(cl)} 段同心重叠圆弧（去重后覆盖 {cov_deg:.0f}°），禁止拼合成整圆，转待核",
                    "metrics": {},
                    "force_needs_review": True,
                    "force_review_reason": "同心圆弧存在重叠，不能盲目合并为闭合圆孔，需人工核实",
                }
            )
            continue

        if cov_deg >= 270.0:
            is_closed = cov_deg >= 355.0
            shape = "圆孔(分段圆弧)" if is_closed else "疑似圆孔(未闭合弧≥270°)"
            dia_mm = 2.0 * r * scale if scale else None
            unc = round(max(0.5, 0.05 * scale), 2) if scale else None
            metrics: dict[str, Any] = {}
            if dia_mm is not None and unc is not None:
                low_d = max(0.0, dia_mm - unc)
                high_d = dia_mm + unc
                metrics = {
                    "diameter_mm": {"low": low_d, "high": high_d},
                    "single_area_mm2": {"low": calc_circle_area_mm2(low_d), "high": calc_circle_area_mm2(high_d)},
                }
            evidences.append(
                {
                    "source_channel": "几何弧段",
                    "shape_type": shape,
                    "layer": layer,
                    "entity_handle": cl[0].get("handle") or "",
                    "raw_text": "",
                    "normalized_text": "",
                    "count_in_drawing": 1,
                    "bbox": bbox,
                    "dim_value_mm": round(dia_mm, 2) if dia_mm is not None else None,
                    "dim_uncertainty_mm": unc,
                    "dim_source": f"分段弧几何换算({scale_info['scale_label']})" if scale else "比例未标定",
                    "dim_summary": (
                        f"{len(cl)}段圆弧覆盖 {cov_deg:.0f}° (Φ{dia_mm:.1f} mm)"
                        if dia_mm is not None
                        else f"{len(cl)}段圆弧覆盖 {cov_deg:.0f}° (比例未标定)"
                    ),
                    "metrics": metrics,
                    "force_needs_review": (not is_closed) or (scale is None),
                    "force_review_reason": (
                        None
                        if (is_closed and scale is not None)
                        else ("圆弧覆盖不足 360°，不能单凭角度认定闭合" if not is_closed else "视图比例未标定")
                    ),
                }
            )

    return evidences


def _arc_to_segments(arc: dict[str, Any], steps: int = 12) -> list[LineString]:
    cx, cy, r = float(arc["cx"]), float(arc["cy"]), float(arc["r"])
    s_deg = float(arc["start_deg"])
    span = _angular_span_deg(s_deg, float(arc["end_deg"]))
    n = max(4, min(steps, int(math.ceil(span / 15.0))))
    pts = []
    for k in range(n + 1):
        ang = math.radians(s_deg + span * k / n)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    return [LineString([pts[i], pts[i + 1]]) for i in range(len(pts) - 1)]


def _polygon_obb_dims(poly: Polygon) -> tuple[float, float]:
    rect = poly.minimum_rotated_rectangle
    coords = list(rect.exterior.coords)
    if len(coords) < 4:
        minx, miny, maxx, maxy = poly.bounds
        dx, dy = maxx - minx, maxy - miny
        return max(dx, dy), min(dx, dy)
    e1 = math.hypot(coords[1][0] - coords[0][0], coords[1][1] - coords[0][1])
    e2 = math.hypot(coords[2][0] - coords[1][0], coords[2][1] - coords[1][1])
    return max(e1, e2), min(e1, e2)


def _check_obb_original_edge_support(poly: Polygon, obb: Polygon, tol: float) -> bool:
    """检查多边形是否在 OBB 的 4 条外边上均有可靠实边支撑（排除把三角/斜板外接矩形误当毛板）。"""
    coords = list(obb.exterior.coords)
    if len(coords) < 5:
        return False
    boundary = poly.boundary
    supported_sides = 0
    for i in range(4):
        side = LineString([coords[i], coords[i + 1]])
        side_len = side.length
        if side_len <= 1e-6:
            continue
        inter = boundary.intersection(side.buffer(tol))
        overlap_len = inter.length
        if overlap_len >= side_len * 0.15:
            supported_sides += 1
    return supported_sides == 4


def _detect_part_polygon_openings(
    ir: dict[str, Any],
    scale_info: dict[str, Any],
) -> list[dict[str, Any]]:
    """通道 3：Part/OUTLINE 可见实线闭合多边形的内孔与原边延长切角/边槽检测（方案第 04/05 节防漏核心）。"""
    evidences: list[dict[str, Any]] = []
    scale = scale_info.get("scale_factor")
    segments: list[LineString] = []
    direct_polys: list[Polygon] = []

    # Collect visible solid lines on outline / Part layers
    for ln in ir.get("lines") or []:
        layer_u = str(ln.get("layer") or "0").upper()
        if layer_u in NON_PART_OUTLINE_LAYERS:
            continue
        if _is_hidden_linetype(ln.get("linetype")):
            continue
        x1, y1, x2, y2 = float(ln["x1"]), float(ln["y1"]), float(ln["x2"]), float(ln["y2"])
        if math.hypot(x2 - x1, y2 - y1) > 1e-5:
            segments.append(LineString([(x1, y1), (x2, y2)]))

    # Collect visible Part arcs (skip tiny fillet arcs if needed, include real cope arcs)
    for arc in ir.get("arcs") or []:
        layer_u = str(arc.get("layer") or "0").upper()
        if layer_u in NON_PART_OUTLINE_LAYERS:
            continue
        if _is_hidden_linetype(arc.get("linetype")):
            continue
        if float(arc.get("r") or 0.0) > 1e-4:
            segments.extend(_arc_to_segments(arc))

    # Collect visible closed polylines
    for pl in ir.get("polylines") or []:
        layer_u = str(pl.get("layer") or "0").upper()
        if layer_u in NON_PART_OUTLINE_LAYERS:
            continue
        if _is_hidden_linetype(pl.get("linetype")):
            continue
        pts = pl.get("points") or []
        if len(pts) >= 3 and pl.get("closed"):
            try:
                poly = Polygon(pts)
                if not poly.is_valid:
                    poly = poly.buffer(0)
                if isinstance(poly, Polygon) and poly.area > 1e-4:
                    direct_polys.append(poly)
            except Exception:
                pass
        elif len(pts) >= 2:
            for i in range(len(pts) - 1):
                if math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) > 1e-5:
                    segments.append(LineString([pts[i], pts[i + 1]]))

    # Polygonize line/arc network (bounded for safety on huge assembly sheets)
    polygons: list[Polygon] = list(direct_polys)
    if segments and len(segments) <= 2500:
        try:
            merged = unary_union(segments)
            for p in polygonize(merged):
                if isinstance(p, Polygon) and p.is_valid and p.area > 1e-3:
                    polygons.append(p)
        except Exception:
            pass

    if not polygons:
        return evidences

    # Filter tiny slivers (e.g., drawing markers / thickness side-views thinner than 0.8 dwg units when on scaled sheet)
    # Sort descending by area
    polygons.sort(key=lambda p: p.area, reverse=True)
    # Deduplicate near-identical polygons
    unique_polys: list[Polygon] = []
    for p in polygons:
        if any(abs(p.area - q.area) <= max(1e-3, 0.01 * p.area) and p.centroid.distance(q.centroid) < 0.5 for q in unique_polys):
            continue
        unique_polys.append(p)

    # Guard against overly dense multi-member assembly line intersections producing dozens of overlapping faces
    is_complex_assembly = len(unique_polys) > 20

    def _is_hollow_tube_cross_section(outer_p: Polygon, inner_p: Polygon) -> bool:
        """排除方管/矩形管横截面内腔（如 P400*400*10*10 内腔 380×380，四壁等厚且面积占比高）。"""
        ratio = inner_p.area / outer_p.area if outer_p.area > 1e-9 else 0.0
        if ratio < 0.72:
            return False
        o_minx, o_miny, o_maxx, o_maxy = outer_p.bounds
        i_minx, i_miny, i_maxx, i_maxy = inner_p.bounds
        margins = [i_minx - o_minx, o_maxx - i_maxx, i_miny - o_miny, o_maxy - i_maxy]
        if min(margins) <= 0:
            return False
        o_min_dim = min(o_maxx - o_minx, o_maxy - o_miny)
        return (max(margins) / min(margins) <= 1.6) and (max(margins) <= o_min_dim * 0.15)

    # 3a. Internal holes: either polygon.interiors OR a smaller polygon strictly contained inside a larger plate polygon
    internal_hole_indices: set[int] = set()
    for i, outer in enumerate(unique_polys):
        outer_shell = Polygon(outer.exterior)
        # Explicit interior rings
        for ring in outer.interiors:
            hole_poly = Polygon(ring)
            if hole_poly.area <= 1e-3:
                continue
            if _is_hollow_tube_cross_section(outer_shell, hole_poly):
                continue
            evidences.append(_build_internal_hole_evidence(hole_poly, scale_info))

        # Nested polygon strictly inside outer (only check when not overly fragmented assembly)
        if not is_complex_assembly:
            for j in range(i + 1, len(unique_polys)):
                if j in internal_hole_indices:
                    continue
                inner = unique_polys[j]
                if inner.area >= outer_shell.area * 0.95:
                    continue
                if outer_shell.contains(inner.representative_point()) and outer_shell.buffer(1e-4).contains(inner):
                    # Ensure inner isn't touching outer boundary (that would be a split face, not an internal hole)
                    if inner.boundary.distance(outer_shell.boundary) > 1e-3:
                        internal_hole_indices.add(j)
                        if not _is_hollow_tube_cross_section(outer_shell, inner):
                            evidences.append(_build_internal_hole_evidence(inner, scale_info))

    # 3b. Edge notches / corner cutouts on outer plate polygons (Proposal Section 05 Case 1 ANTI-MISS!)
    # CRITICAL: operate on Polygon(poly.exterior) to strictly prevent double-counting internal holes as edge notches!
    if is_complex_assembly:
        return evidences

    for idx, poly in enumerate(unique_polys):
        if idx in internal_hole_indices:
            continue
        poly_filled = Polygon(poly.exterior)
        if not poly_filled.is_valid:
            poly_filled = poly_filled.buffer(0)
        if not isinstance(poly_filled, Polygon) or poly_filled.area <= 1e-3:
            continue
        hull = poly_filled.convex_hull
        hull_diff = hull.difference(poly_filled)
        if hull_diff.is_empty or hull_diff.area <= max(1e-3, poly_filled.area * 0.005):
            continue

        obb = poly_filled.minimum_rotated_rectangle
        edge_tol = max(0.05, math.sqrt(poly_filled.area) * 0.005)
        has_reliable_orig_edges = _check_obb_original_edge_support(poly_filled, obb, tol=edge_tol)

        if has_reliable_orig_edges:
            removed_geom = obb.difference(poly_filled)
            pieces = (
                list(removed_geom.geoms)
                if isinstance(removed_geom, MultiPolygon)
                else ([removed_geom] if isinstance(removed_geom, Polygon) else [])
            )
            for piece in pieces:
                if piece.area <= max(1e-3, poly.area * 0.005):
                    continue
                # Match corresponding convex-hull diff area for audit comparison (Case 1 proof!)
                local_hull_diff = hull_diff.intersection(piece.buffer(edge_tol))
                hull_diff_area_dwg = local_hull_diff.area if not local_hull_diff.is_empty else 0.0

                long_dwg, short_dwg = _polygon_obb_dims(piece)
                minx, miny, maxx, maxy = piece.bounds
                bbox = [round(minx, 2), round(miny, 2), round(maxx, 2), round(maxy, 2)]

                # Determine whether piece touches an OBB corner (切角) vs mid-edge (边槽)
                obb_corners = list(obb.exterior.coords)[:4]
                touches_corner = any(piece.distance(Polygon([(cx, cy), (cx + 1e-4, cy), (cx, cy + 1e-4)])) <= edge_tol * 2 for cx, cy in obb_corners)
                shape_name = "边角切角" if touches_corner else "边槽/缺口"

                if scale is not None:
                    area_mm2 = piece.area * (scale ** 2)
                    hull_area_mm2 = hull_diff_area_dwg * (scale ** 2)
                    width_mm = long_dwg * scale
                    depth_mm = short_dwg * scale
                    if area_mm2 < 25.0:  # Ignore sub-5x5mm numerical micro-artifacts
                        continue
                    area_unc = round(area_mm2 * 0.02, 2)
                    dim_unc = round(max(0.5, 0.05 * scale), 2)
                    evidences.append(
                        {
                            "source_channel": "几何切角/边槽",
                            "shape_type": shape_name,
                            "layer": "Part",
                            "entity_handle": "",
                            "raw_text": "",
                            "normalized_text": "",
                            "count_in_drawing": 1,
                            "bbox": bbox,
                            "dim_value_mm": round(area_mm2, 1),
                            "dim_uncertainty_mm": area_unc,
                            "dim_source": f"原边延长还原({scale_info['scale_label']})",
                            "dim_summary": (
                                f"{shape_name} {width_mm:.1f}×{depth_mm:.1f} mm, "
                                f"原边还原缺失面积 {area_mm2:.1f} mm² (凸包差 {hull_area_mm2:.1f} mm²)"
                            ),
                            "metrics": {
                                "removed_area_mm2": {"low": max(0.0, area_mm2 - area_unc), "high": area_mm2 + area_unc},
                                "convex_hull_diff_area_mm2": {"low": hull_area_mm2, "high": hull_area_mm2},
                                "opening_width_mm": {"low": max(0.0, width_mm - dim_unc), "high": width_mm + dim_unc},
                                "depth_mm": {"low": max(0.0, depth_mm - dim_unc), "high": depth_mm + dim_unc},
                                "long_side_mm": {"low": max(0.0, width_mm - dim_unc), "high": width_mm + dim_unc},
                                "short_side_mm": {"low": max(0.0, depth_mm - dim_unc), "high": depth_mm + dim_unc},
                            },
                            "force_needs_review": False,
                        }
                    )
                else:
                    evidences.append(
                        {
                            "source_channel": "几何切角/边槽",
                            "shape_type": shape_name,
                            "layer": "Part",
                            "entity_handle": "",
                            "raw_text": "",
                            "normalized_text": "",
                            "count_in_drawing": 1,
                            "bbox": bbox,
                            "dim_value_mm": None,
                            "dim_uncertainty_mm": None,
                            "dim_source": "比例未标定",
                            "dim_summary": f"{shape_name}（比例未标定，保留位置待核）",
                            "metrics": {},
                            "force_needs_review": True,
                            "force_review_reason": "视图比例未标定，切角/边槽仅保留图面位置转待核",
                        }
                    )
        else:
            # Proposal Section 05: do NOT blindly treat bounding box as original blank plate!
            pieces = (
                list(hull_diff.geoms)
                if isinstance(hull_diff, MultiPolygon)
                else ([hull_diff] if isinstance(hull_diff, Polygon) else [])
            )
            for piece in pieces:
                if piece.area <= max(1e-3, poly.area * 0.015):
                    continue
                minx, miny, maxx, maxy = piece.bounds
                evidences.append(
                    {
                        "source_channel": "几何切角/边槽",
                        "shape_type": "边槽/缺口",
                        "layer": "Part",
                        "entity_handle": "",
                        "raw_text": "",
                        "normalized_text": "",
                        "count_in_drawing": 1,
                        "bbox": [round(minx, 2), round(miny, 2), round(maxx, 2), round(maxy, 2)],
                        "dim_value_mm": None,
                        "dim_uncertainty_mm": None,
                        "dim_source": "基准边不明",
                        "dim_summary": "检测到板件轮廓向内凹陷，但无可靠原板基准边（不按外接矩形直接推定），转待核",
                        "metrics": {},
                        "force_needs_review": True,
                        "force_review_reason": "存在凹陷缺口但原板基准边不明确，需人工结合原图核实",
                    }
                )

    return evidences


def _build_internal_hole_evidence(hole_poly: Polygon, scale_info: dict[str, Any]) -> dict[str, Any]:
    scale = scale_info.get("scale_factor")
    minx, miny, maxx, maxy = hole_poly.bounds
    bbox = [round(minx, 2), round(miny, 2), round(maxx, 2), round(maxy, 2)]
    long_dwg, short_dwg = _polygon_obb_dims(hole_poly)
    obb_area = hole_poly.minimum_rotated_rectangle.area
    rectangularity = hole_poly.area / obb_area if obb_area > 1e-9 else 0.0
    shape_type = "矩形内孔" if rectangularity >= 0.92 else "异形内孔"

    if scale is None:
        return {
            "source_channel": "几何内孔",
            "shape_type": shape_type,
            "layer": "Part",
            "entity_handle": "",
            "raw_text": "",
            "normalized_text": "",
            "count_in_drawing": 1,
            "bbox": bbox,
            "dim_value_mm": None,
            "dim_uncertainty_mm": None,
            "dim_source": "比例未标定",
            "dim_summary": f"{shape_type}（比例未标定，保留位置待核）",
            "metrics": {},
            "force_needs_review": True,
            "force_review_reason": "视图比例未标定，无法换算内孔真实尺寸",
        }

    long_mm = long_dwg * scale
    short_mm = short_dwg * scale
    area_mm2 = hole_poly.area * (scale ** 2)
    dim_unc = round(max(0.5, 0.05 * scale), 2)
    area_unc = round(area_mm2 * 0.02, 2)
    return {
        "source_channel": "几何内孔",
        "shape_type": shape_type,
        "layer": "Part",
        "entity_handle": "",
        "raw_text": "",
        "normalized_text": "",
        "count_in_drawing": 1,
        "bbox": bbox,
        "dim_value_mm": round(long_mm, 2),
        "dim_uncertainty_mm": dim_unc,
        "dim_source": f"内环几何换算({scale_info['scale_label']})",
        "dim_summary": f"{shape_type} {long_mm:.1f}×{short_mm:.1f} mm (净面积 {area_mm2:.1f} mm²)",
        "metrics": {
            "long_side_mm": {"low": max(0.0, long_mm - dim_unc), "high": long_mm + dim_unc},
            "short_side_mm": {"low": max(0.0, short_mm - dim_unc), "high": short_mm + dim_unc},
            "net_area_mm2": {"low": max(0.0, area_mm2 - area_unc), "high": area_mm2 + area_unc},
            "single_area_mm2": {"low": max(0.0, area_mm2 - area_unc), "high": area_mm2 + area_unc},
        },
        "force_needs_review": shape_type == "异形内孔",
        "force_review_reason": "异形内孔建议人工核实尺寸与计量口径" if shape_type == "异形内孔" else None,
    }


def detect_drawing_evidences(ir: dict[str, Any]) -> dict[str, Any]:
    """对单张已抽取的 CAD IR 执行全通道开口线索识别。"""
    scale_info = _calibrate_drawing_scale(ir)
    if ir.get("parse_status") not in ("解析成功", "解析不完整"):
        return {
            "rel_path": ir.get("rel_path"),
            "parse_status": ir.get("parse_status"),
            "scale_info": scale_info,
            "evidences": [],
            "issues": ir.get("issues") or [],
        }

    text_evs, known_bm_dias = _detect_text_evidences(ir)
    circle_arc_evs = _detect_circle_and_arc_evidences(ir, scale_info, known_bm_dias)
    poly_evs = _detect_part_polygon_openings(ir, scale_info)

    all_evs = text_evs + circle_arc_evs + poly_evs
    return {
        "rel_path": ir.get("rel_path"),
        "parse_status": ir.get("parse_status"),
        "scale_info": scale_info,
        "titleblock": ir.get("titleblock") or {},
        "evidences": all_evs,
        "issues": ir.get("issues") or [],
    }
