"""B 版逐处开口归并引擎（方案第 08 节：同位多证归并、异位分列、标注与几何冲突并列、数量组与多视图对应）。"""

from __future__ import annotations

from collections import defaultdict
import math
from typing import Any


def _shape_family(shape_type: str) -> str:
    st = shape_type or ""
    if "圆孔" in st or "螺栓孔" in st:
        return "CIRCLE"
    if "长圆孔" in st:
        return "SLOT"
    if "矩形" in st or "方孔" in st:
        return "RECT"
    if "切角" in st or "边槽" in st or "缺口" in st or "过焊孔" in st:
        return "NOTCH"
    return "OTHER"


def _bbox_iou(b1: list[float] | None, b2: list[float] | None) -> float:
    if not b1 or not b2 or len(b1) != 4 or len(b2) != 4:
        return 0.0
    x1 = max(float(b1[0]), float(b2[0]))
    y1 = max(float(b1[1]), float(b2[1]))
    x2 = min(float(b1[2]), float(b2[2]))
    y2 = min(float(b1[3]), float(b2[3]))
    if x2 <= x1 or y2 <= y1:
        return 0.0
    inter = (x2 - x1) * (y2 - y1)
    a1 = max(0.0, (float(b1[2]) - float(b1[0])) * (float(b1[3]) - float(b1[1])))
    a2 = max(0.0, (float(b2[2]) - float(b2[0])) * (float(b2[3]) - float(b2[1])))
    union = a1 + a2 - inter
    return (inter / union) if union > 1e-9 else 0.0


def _bbox_distance(b1: list[float] | None, b2: list[float] | None) -> float:
    if not b1 or not b2 or len(b1) != 4 or len(b2) != 4:
        return float("inf")
    dx = max(0.0, float(b1[0]) - float(b2[2]), float(b2[0]) - float(b1[2]))
    dy = max(0.0, float(b1[1]) - float(b2[3]), float(b2[1]) - float(b1[3]))
    return math.hypot(dx, dy)


def _to_float_or_none(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        v = float(val)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _build_qty_hierarchy(
    comp_no: str | None,
    part_no: str | None,
    components_by_no: dict[str, dict[str, Any]],
    bom_pair_qty: dict[tuple[str, str], float],
    bom_is_batch_total: bool,
) -> tuple[float | None, float | None, float | None]:
    """返回 (parts_per_component, batch_part_qty, component_qty)，严禁臆造或重复乘构件数。"""
    comp_qty: float | None = None
    if comp_no:
        comp = components_by_no.get(comp_no.upper())
        if comp:
            comp_qty = _to_float_or_none(comp.get("quantity"))

    if not comp_no or not part_no:
        return (1.0 if comp_no else None), comp_qty, comp_qty

    raw_pair_qty = bom_pair_qty.get((comp_no.upper(), part_no.upper()))
    if raw_pair_qty is None:
        return None, None, comp_qty

    if bom_is_batch_total:
        batch_part_qty = raw_pair_qty
        parts_per_comp = (
            round(batch_part_qty / comp_qty, 4)
            if (comp_qty is not None and comp_qty > 0)
            else None
        )
        return parts_per_comp, batch_part_qty, comp_qty

    # Otherwise leave batch_part_qty uncalculated if semantics unconfirmed
    return None, raw_pair_qty, comp_qty


def consolidate_evidences_to_openings(
    evidences: list[dict[str, Any]],
    components: list[dict[str, Any]],
    bom_relations: list[dict[str, Any]] | None = None,
    bom_qty_semantics: str | None = None,
) -> list[dict[str, Any]]:
    """将 A 版原始证据按方案第 08 节规则归并为 B 版「逐处开口」对象。

    核心规则：
    1. 按 (所属构件, 作用零件, 来源图纸, 形状大类) 分桶：
       - 同一图纸上的「标注原文」与「几何换算」若数量一致且尺寸相近（或单处空间相近/同径匹配），合并为一处开口并保留全部证据号；
       - 若同一图纸的文字标注与几何实测在同一处冲突（例如文字写 Φ60 但几何量出 Φ50），并列记录 dim_conflict，转人工核实；
       - 相同尺寸但在图纸不同位置（bbox 不重叠且分离）的几何证据，保持为各自独立的开口，严禁混为一处！
    2. 跨视图对应（构件图 vs 零件图）：不强行跨图吞并坐标，但在 cross_view_evidence_ids 中记录多视图对应证据号供核对。
    3. 数量组保护：如“2-Φ60”“8Φ22”未分清逐孔坐标时设置 is_quantity_group=True、count_in_part=N，绝不虚构 N 个坐标。
    4. 人工终审状态默认全部为 False（location_verified / dim_verified / qty_verified / measurable_flag），不随 A 版构件确认自动勾选。
    """
    components_by_no = {c["component_no"].upper(): c for c in components if c.get("component_no")}
    bom_pair_qty: dict[tuple[str, str], float] = {}
    for rel in bom_relations or []:
        c_no = rel.get("component_no")
        p_no = rel.get("part_no")
        q = _to_float_or_none(rel.get("total_qty"))
        if c_no and p_no and q is not None:
            key = (c_no.upper(), p_no.upper())
            bom_pair_qty[key] = bom_pair_qty.get(key, 0.0) + q

    sem_txt = bom_qty_semantics or ""
    bom_is_batch_total = ("批次合计数量" in sem_txt) or ("构件数量均为1" in sem_txt)

    # Group evidences by (component_no, part_no, source_rel_path, shape_family)
    buckets: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for ev in evidences:
        comp_no = ev.get("component_no") or ""
        part_no = ev.get("part_no") or ""
        src_rel = ev.get("source_rel_path") or ""
        fam = _shape_family(ev.get("shape_type") or "")
        buckets[(comp_no, part_no, src_rel, fam)].append(ev)

    openings: list[dict[str, Any]] = []
    op_seq = 0

    for (comp_no, part_no, src_rel, fam), bucket in sorted(buckets.items()):
        text_evs = [e for e in bucket if e.get("source_channel") == "文字/引线"]
        geom_evs = [e for e in bucket if e.get("source_channel") != "文字/引线"]

        # Step 1: Merge spatially overlapping geometry evidences ONLY when they overlap strongly (IoU >= 0.45)
        # Same size at DIFFERENT locations MUST stay separate openings!
        geom_clusters: list[list[dict[str, Any]]] = []
        for ge in geom_evs:
            placed = False
            for cl in geom_clusters:
                if any(_bbox_iou(ge.get("bbox"), existing.get("bbox")) >= 0.45 for existing in cl):
                    cl.append(ge)
                    placed = True
                    break
            if not placed:
                geom_clusters.append([ge])

        # Step 2: Match text callouts to corresponding geometry clusters on the SAME drawing
        used_geom_indices: set[int] = set()
        merged_groups: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []  # (text_list, geom_list)

        for te in text_evs:
            te_dim = _to_float_or_none(te.get("dim_value_mm"))
            te_cnt = int(te.get("count_in_drawing") or 1)
            best_idx: int | None = None
            best_score = float("inf")

            for g_idx, cl in enumerate(geom_clusters):
                if g_idx in used_geom_indices:
                    continue
                rep_g = cl[0]
                g_dim = _to_float_or_none(rep_g.get("dim_value_mm"))
                g_cnt = int(rep_g.get("count_in_drawing") or 1)
                g_unc = float(rep_g.get("dim_uncertainty_mm") or 1.5)
                dist = _bbox_distance(te.get("bbox"), rep_g.get("bbox"))

                # Match condition 1: matching diameter/dimension within tolerance (with compatible count or sole group)
                dim_close = te_dim is not None and g_dim is not None and abs(te_dim - g_dim) <= max(1.5, g_unc)
                # Match condition 2: spatially adjacent callout pointing to same opening (even if dimensions conflict!)
                spatially_paired = (
                    (len(text_evs) == 1 and len(geom_clusters) == 1 and te_cnt == g_cnt)
                    or (dist <= 25.0 and te_cnt == g_cnt)
                )
                if dim_close or spatially_paired:
                    score = (0.0 if dim_close else 500.0) + (0.0 if te_cnt == g_cnt else 100.0) + min(dist, 400.0)
                    if score < best_score:
                        best_score = score
                        best_idx = g_idx

            if best_idx is not None:
                used_geom_indices.add(best_idx)
                merged_groups.append(([te], geom_clusters[best_idx]))
            else:
                # Try merging duplicate text callouts of identical text & nearby location (e.g. repeated view callout)
                merged_into_prev = False
                for prev_texts, prev_geoms in merged_groups:
                    if not prev_texts:
                        continue
                    pt = prev_texts[0]
                    if (
                        pt.get("raw_text") == te.get("raw_text")
                        and pt.get("dim_value_mm") == te.get("dim_value_mm")
                        and _bbox_iou(pt.get("bbox"), te.get("bbox")) >= 0.45
                    ):
                        prev_texts.append(te)
                        merged_into_prev = True
                        break
                if not merged_into_prev:
                    merged_groups.append(([te], []))

        # Remaining unmatched geometry clusters become standalone openings (each distinct location = separate opening)
        for g_idx, cl in enumerate(geom_clusters):
            if g_idx not in used_geom_indices:
                merged_groups.append(([], cl))

        parts_per_comp, batch_part_qty, comp_qty = _build_qty_hierarchy(
            comp_no or None,
            part_no or None,
            components_by_no,
            bom_pair_qty,
            bom_is_batch_total,
        )

        # Emit opening records
        for t_list, g_list in merged_groups:
            op_seq += 1
            all_evs = t_list + g_list
            ev_ids = [e["evidence_id"] for e in all_evs if e.get("evidence_id")]
            primary_t = t_list[0] if t_list else None
            primary_g = g_list[0] if g_list else None

            # Prefer geometry bbox for accurate visual localization on drawing; fallback to text bbox
            loc_bbox = (primary_g.get("bbox") if primary_g else None) or (primary_t.get("bbox") if primary_t else None)
            shape_type = (primary_t.get("shape_type") if primary_t else None) or (primary_g.get("shape_type") if primary_g else "未知开口")

            # Dimension & conflict detection (Section 08: 标注与几何冲突时并列显示)
            t_dim = _to_float_or_none(primary_t.get("dim_value_mm")) if primary_t else None
            g_dim = _to_float_or_none(primary_g.get("dim_value_mm")) if primary_g else None
            g_unc = _to_float_or_none(primary_g.get("dim_uncertainty_mm")) if primary_g else None

            dim_conflict: dict[str, Any] | None = None
            if t_dim is not None and g_dim is not None:
                tol = max(1.5, g_unc or 1.0)
                if abs(t_dim - g_dim) > tol:
                    dim_conflict = {
                        "text_value_mm": t_dim,
                        "text_raw": primary_t.get("raw_text") or primary_t.get("dim_summary"),
                        "geom_value_mm": g_dim,
                        "geom_uncertainty_mm": g_unc,
                        "geom_source": primary_g.get("dim_source"),
                        "delta_mm": round(abs(t_dim - g_dim), 2),
                    }
                    dim_val = None  # Force manual resolution / keep blank or show conflict side-by-side
                    dim_unc = None
                    dim_src = f"标注与几何冲突(标注 {t_dim:g} vs 几何 {g_dim:g})"
                else:
                    dim_val = t_dim
                    dim_unc = 0.0
                    dim_src = f"标注原文(与几何吻合 {g_dim:g}±{g_unc or 0:g})"
            elif t_dim is not None:
                dim_val = t_dim
                dim_unc = 0.0
                dim_src = primary_t.get("dim_source") or "标注原文"
            elif g_dim is not None:
                dim_val = g_dim
                dim_unc = g_unc
                dim_src = primary_g.get("dim_source") or "几何换算"
            else:
                dim_val = None
                dim_unc = None
                dim_src = (primary_t or primary_g or {}).get("dim_source") or "未测出(待人工补录)"

            # Count & quantity-group preservation (NEVER fabricate individual coordinates for N-ΦX)
            t_cnt = int(primary_t.get("count_in_drawing") or 1) if primary_t else None
            g_cnt = int(primary_g.get("count_in_drawing") or 1) if primary_g else None
            if t_cnt is not None and g_cnt is not None and t_cnt != g_cnt:
                count_in_part = max(t_cnt, g_cnt)
                if dim_conflict is None:
                    dim_conflict = {}
                dim_conflict["count_conflict"] = {"text_count": t_cnt, "geom_count": g_cnt}
            else:
                count_in_part = t_cnt if t_cnt is not None else (g_cnt if g_cnt is not None else 1)

            is_qty_group = count_in_part > 1
            metrics = (primary_t.get("metrics") if (primary_t and primary_t.get("metrics")) else None) or (
                primary_g.get("metrics") if primary_g else {}
            )

            target_type = "part" if part_no else "component"
            target_no = part_no if part_no else (comp_no or "未关联")

            openings.append(
                {
                    "opening_id": f"OP-{op_seq:05d}",
                    "component_no": comp_no or None,
                    "part_no": part_no or None,
                    "target_type": target_type,
                    "target_no": target_no,
                    "source_rel_path": src_rel,
                    "shape_type": shape_type,
                    "shape_family": fam,
                    "location": {"bbox": loc_bbox, "layer": (primary_g or primary_t or {}).get("layer") or ""},
                    "view_evidence_ids": ev_ids,
                    "cross_view_evidence_ids": [],
                    "dim_value_mm": dim_val,
                    "dim_uncertainty_mm": dim_unc,
                    "dim_source": dim_src,
                    "dim_conflict": dim_conflict,
                    "metrics": metrics or {},
                    "count_in_part": count_in_part,
                    "is_quantity_group": is_qty_group,
                    "parts_per_component": parts_per_comp,
                    "batch_part_qty": batch_part_qty,
                    "component_qty": comp_qty,
                    # B-version per-opening signoff ALWAYS starts unverified (Test 10!)
                    "location_verified": False,
                    "dim_verified": False,
                    "qty_verified": False,
                    "measurable_flag": False,
                    "review_note": "",
                    "status": "ACTIVE",
                }
            )

    # Step 3: Populate cross-view correspondence links (component drawing <-> child part drawings of same component)
    by_comp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for op in openings:
        if op["component_no"]:
            by_comp[op["component_no"].upper()].append(op)

    for comp_ops in by_comp.values():
        for i, op_a in enumerate(comp_ops):
            for j, op_b in enumerate(comp_ops):
                if i == j or op_a["source_rel_path"] == op_b["source_rel_path"]:
                    continue
                if op_a["shape_family"] != op_b["shape_family"]:
                    continue
                da = _to_float_or_none(op_a.get("dim_value_mm"))
                db_v = _to_float_or_none(op_b.get("dim_value_mm"))
                if da is not None and db_v is not None and abs(da - db_v) <= 2.0:
                    for eid in op_b["view_evidence_ids"]:
                        if eid not in op_a["cross_view_evidence_ids"]:
                            op_a["cross_view_evidence_ids"].append(eid)

    return openings
