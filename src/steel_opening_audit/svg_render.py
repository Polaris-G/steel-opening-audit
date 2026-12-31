"""轻量纯 Python SVG 证据叠加图渲染器（红框标注线索位置，绝不改动原图）。"""

from __future__ import annotations

import html
import math
from pathlib import Path
from typing import Any


def render_evidence_svg(
    ir: dict[str, Any],
    evidences: list[dict[str, Any]],
    out_svg_path: str | Path,
    title: str = "",
) -> Path:
    """将 CAD IR 几何轮廓与命中线索红框渲染为独立可缩放 SVG 文件。"""
    out = Path(out_svg_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    # Determine bounding box from sheet_bbox or geometries
    bbox = ir.get("sheet_bbox")
    if not bbox or len(bbox) != 4 or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in bbox):
        minx, miny, maxx, maxy = 0.0, 0.0, 300.0, 210.0
    else:
        minx, miny, maxx, maxy = [float(v) for v in bbox]
        if maxx - minx < 1e-3:
            maxx = minx + 100.0
        if maxy - miny < 1e-3:
            maxy = miny + 100.0

    w = maxx - minx
    h = maxy - miny
    pad = max(w, h) * 0.03
    vx0, vy0 = minx - pad, miny - pad
    vw, vh = w + 2 * pad, h + 2 * pad

    # Map CAD Y-up -> SVG Y-down
    def sy(y: float) -> float:
        return (miny + maxy) - y

    stroke_thin = max(vw, vh) * 0.0012
    stroke_med = max(vw, vh) * 0.0020
    stroke_red = max(vw, vh) * 0.0026
    font_size = max(vw, vh) * 0.0085

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vx0:.2f} {vy0:.2f} {vw:.2f} {vh:.2f}" '
        f'data-miny="{miny:.4f}" data-maxy="{maxy:.4f}" '
        f'width="1200" height="{max(400, int(1200 * vh / max(vw, 1e-3)))}">',
        '<rect x="-1000000" y="-1000000" width="2000000" height="2000000" fill="#ffffff"/>',
        f'<title>{html.escape(title or str(ir.get("rel_path") or "Evidence"))}</title>',
    ]

    # Draw lines (cap very dense sheets cleanly while keeping all Part/Bolt lines)
    lines = ir.get("lines") or []
    part_lines = []
    other_lines = []
    for ln in lines:
        ly = str(ln.get("layer") or "0").upper()
        if ly in ("PART", "OUTLINE", "BOLT", "DRAWINGSHEET"):
            part_lines.append(ln)
        else:
            other_lines.append(ln)

    parts.append(f'<g stroke="#cbd5e1" stroke-width="{stroke_thin:.3f}" fill="none">')
    for ln in other_lines[:3000]:
        parts.append(
            f'<line x1="{ln["x1"]}" y1="{sy(ln["y1"]):.3f}" x2="{ln["x2"]}" y2="{sy(ln["y2"]):.3f}"/>'
        )
    parts.append("</g>")

    parts.append(f'<g stroke="#334155" stroke-width="{stroke_med:.3f}" fill="none">')
    for ln in part_lines[:5000]:
        lt = str(ln.get("linetype") or "").upper()
        dash = f' stroke-dasharray="{stroke_red * 2:.2f},{stroke_red * 1.5:.2f}" stroke="#94a3b8"' if "01" in lt or "HID" in lt or "DASH" in lt else ""
        parts.append(
            f'<line x1="{ln["x1"]}" y1="{sy(ln["y1"]):.3f}" x2="{ln["x2"]}" y2="{sy(ln["y2"]):.3f}"{dash}/>'
        )
    parts.append("</g>")

    # Draw polylines
    polys = ir.get("polylines") or []
    if polys:
        parts.append(f'<g stroke="#1e293b" stroke-width="{stroke_med:.3f}" fill="none">')
        for pl in polys[:1000]:
            pts = pl.get("points") or []
            if len(pts) < 2:
                continue
            pts_str = " ".join(f"{p[0]},{sy(p[1]):.3f}" for p in pts)
            tag = "polygon" if pl.get("closed") else "polyline"
            parts.append(f'<{tag} points="{pts_str}"/>')
        parts.append("</g>")

    # Draw circles
    circles = ir.get("circles") or []
    if circles:
        parts.append(f'<g stroke="#2563eb" stroke-width="{stroke_med:.3f}" fill="none">')
        for c in circles[:2000]:
            parts.append(f'<circle cx="{c["cx"]}" cy="{sy(c["cy"]):.3f}" r="{c["r"]}"/>')
        parts.append("</g>")

    # Draw arcs
    arcs = ir.get("arcs") or []
    if arcs:
        parts.append(f'<g stroke="#0f766e" stroke-width="{stroke_med:.3f}" fill="none">')
        for a in arcs[:2000]:
            cx, cy, r = float(a["cx"]), float(a["cy"]), float(a["r"])
            s_rad = math.radians(float(a["start_deg"]))
            e_rad = math.radians(float(a["end_deg"]))
            span = (float(a["end_deg"]) - float(a["start_deg"])) % 360.0
            if span == 0:
                span = 360.0
            x1, y1 = cx + r * math.cos(s_rad), sy(cy + r * math.sin(s_rad))
            x2, y2 = cx + r * math.cos(e_rad), sy(cy + r * math.sin(e_rad))
            large_arc = 1 if span > 180.0 else 0
            # Y-flipped sweep flag = 0 for CCW in CAD
            parts.append(f'<path d="M {x1:.3f} {y1:.3f} A {r:.3f} {r:.3f} 0 {large_arc} 0 {x2:.3f} {y2:.3f}"/>')
        parts.append("</g>")

    # Red highlight boxes for evidences
    parts.append('<g id="evidences">')
    box_pad = max(vw, vh) * 0.008
    for idx, ev in enumerate(evidences, start=1):
        eb = ev.get("bbox")
        if not eb or len(eb) != 4:
            continue
        bx1, by1, bx2, by2 = [float(v) for v in eb]
        rx = min(bx1, bx2) - box_pad
        ry = sy(max(by1, by2)) - box_pad
        rw = max(abs(bx2 - bx1) + 2 * box_pad, box_pad * 2)
        rh = max(abs(by2 - by1) + 2 * box_pad, box_pad * 2)
        ev_id = str(ev.get("evidence_id") or f"E{idx}")
        is_manual_op = ev_id.startswith("OP-MAN")
        box_stroke = "#7c3aed" if is_manual_op else "#dc2626"
        box_fill = "rgba(124,58,237,0.10)" if is_manual_op else "rgba(220,38,38,0.06)"
        lbl_fill = "#6d28d9" if is_manual_op else "#b91c1c"
        tooltip = f"{ev_id}: {ev.get('shape_type', '')} {ev.get('dim_summary') or ev.get('dim_value_mm') or ''}"
        parts.append(
            f'<rect class="ev-box" data-ev-id="{html.escape(ev_id)}" '
            f'data-rx="{rx:.2f}" data-ry="{ry:.2f}" data-rw="{rw:.2f}" data-rh="{rh:.2f}" '
            f'x="{rx:.2f}" y="{ry:.2f}" width="{rw:.2f}" height="{rh:.2f}" '
            f'fill="{box_fill}" stroke="{box_stroke}" stroke-width="1.6" vector-effect="non-scaling-stroke" '
            f'stroke-dasharray="5,3"><title>{html.escape(tooltip[:120])}</title></rect>'
        )
        parts.append(
            f'<text class="ev-label" data-ev-id="{html.escape(ev_id)}" '
            f'x="{rx:.2f}" y="{max(vy0 + font_size, ry - box_pad * 0.2):.2f}" '
            f'fill="{lbl_fill}" stroke="#ffffff" stroke-width="{font_size * 0.25:.3f}" paint-order="stroke" '
            f'font-family="sans-serif" font-size="{font_size:.2f}" font-weight="bold">'
            f"{html.escape(ev_id)}</text>"
        )
    parts.append("</g>")
    parts.append("</svg>")

    out.write_text("\n".join(parts), encoding="utf-8")
    return out
