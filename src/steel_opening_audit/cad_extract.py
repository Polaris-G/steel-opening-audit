"""统一 CAD 中间表示（CAD IR）抽取与分文件 SHA-256 缓存管理（DXF ezdxf + DWG LibreDWG/ODA）。"""

from __future__ import annotations

from collections import Counter
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

import ezdxf
from ezdxf import recover

from .app_paths import get_libredwg_probe_dir
from .dwg_probe import convert_dwg_with_oda, detect_libredwg_node, detect_oda_converter
from .inventory import compute_sha256, read_dwg_header_version
from .models import IssueType, ParseStatus

CAD_IR_SCHEMA = "cad_ir_v1"
SCALE_RE = re.compile(r"^1\s*[:：]\s*(\d+(?:\.\d+)?)$")
GARBLED_RE = re.compile(r"(\ufffd|\\M\+\d[0-9A-Fa-f]{4}|\\U\+[0-9A-Fa-f]{4})")


def _r4(val: Any) -> float:
    try:
        n = float(val)
        return round(n, 4) if math.isfinite(n) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _update_bbox(bbox: list[float], x: float, y: float) -> None:
    if not (math.isfinite(x) and math.isfinite(y)):
        return
    if x < bbox[0]:
        bbox[0] = x
    if y < bbox[1]:
        bbox[1] = y
    if x > bbox[2]:
        bbox[2] = x
    if y > bbox[3]:
        bbox[3] = y


def _extract_dxf_entity_into(
    ent: Any,
    layout_name: str,
    from_block: bool,
    texts: list[dict[str, Any]],
    circles: list[dict[str, Any]],
    arcs: list[dict[str, Any]],
    lines: list[dict[str, Any]],
    polylines: list[dict[str, Any]],
    hand_edited_dims: list[dict[str, Any]],
    title_scales: list[dict[str, Any]],
    sheet_bbox: list[float],
    overall_bbox: list[float],
    garbled_counter: list[int],
    depth: int = 0,
) -> None:
    etype = ent.dxftype()
    layer = getattr(ent.dxf, "layer", "0") or "0"
    ltype = getattr(ent.dxf, "linetype", "BYLAYER") or "BYLAYER"
    handle = getattr(ent.dxf, "handle", "") or ""

    if etype == "INSERT" and depth < 6:
        try:
            for v_ent in ent.virtual_entities():
                _extract_dxf_entity_into(
                    v_ent,
                    layout_name,
                    True,
                    texts,
                    circles,
                    arcs,
                    lines,
                    polylines,
                    hand_edited_dims,
                    title_scales,
                    sheet_bbox,
                    overall_bbox,
                    garbled_counter,
                    depth=depth + 1,
                )
        except Exception:
            pass
        return

    if etype == "LINE":
        x1, y1 = _r4(ent.dxf.start.x), _r4(ent.dxf.start.y)
        x2, y2 = _r4(ent.dxf.end.x), _r4(ent.dxf.end.y)
        _update_bbox(overall_bbox, x1, y1)
        _update_bbox(overall_bbox, x2, y2)
        if layer == "DrawingSheet":
            _update_bbox(sheet_bbox, x1, y1)
            _update_bbox(sheet_bbox, x2, y2)
        if layer != "OtherObjectType":
            lines.append({"layer": layer, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "linetype": ltype, "handle": handle})
    elif etype == "CIRCLE":
        cx, cy, r = _r4(ent.dxf.center.x), _r4(ent.dxf.center.y), _r4(ent.dxf.radius)
        _update_bbox(overall_bbox, cx - r, cy - r)
        _update_bbox(overall_bbox, cx + r, cy + r)
        if layer != "OtherObjectType" and r > 0:
            circles.append(
                {
                    "layer": layer,
                    "cx": cx,
                    "cy": cy,
                    "r": r,
                    "linetype": ltype,
                    "handle": handle,
                    "from_block": from_block,
                }
            )
    elif etype == "ARC":
        cx, cy, r = _r4(ent.dxf.center.x), _r4(ent.dxf.center.y), _r4(ent.dxf.radius)
        _update_bbox(overall_bbox, cx - r, cy - r)
        _update_bbox(overall_bbox, cx + r, cy + r)
        if layer != "OtherObjectType" and r > 0:
            arcs.append(
                {
                    "layer": layer,
                    "cx": cx,
                    "cy": cy,
                    "r": r,
                    "start_deg": round(float(ent.dxf.start_angle) % 360.0, 3),
                    "end_deg": round(float(ent.dxf.end_angle) % 360.0, 3),
                    "linetype": ltype,
                    "handle": handle,
                }
            )
    elif etype == "LWPOLYLINE":
        if layer != "OtherObjectType":
            raw_pts = list(ent.get_points("xyb"))
            if len(raw_pts) >= 2:
                pts = [[_r4(p[0]), _r4(p[1])] for p in raw_pts]
                bulges = [_r4(p[2]) for p in raw_pts]
                for px, py in pts:
                    _update_bbox(overall_bbox, px, py)
                polylines.append(
                    {
                        "layer": layer,
                        "points": pts,
                        "closed": bool(ent.closed),
                        "has_arc": any(abs(b) > 1e-5 for b in bulges),
                        "bulges": bulges,
                        "linetype": ltype,
                        "handle": handle,
                    }
                )
    elif etype == "TEXT":
        raw = (getattr(ent.dxf, "text", "") or "").strip()
        if raw:
            if GARBLED_RE.search(raw):
                garbled_counter[0] += 1
            ins = getattr(ent.dxf, "insert", None)
            x, y = (_r4(ins.x), _r4(ins.y)) if ins is not None else (0.0, 0.0)
            h = _r4(getattr(ent.dxf, "height", 0.0))
            texts.append({"layer": layer, "text": raw, "x": x, "y": y, "height": h, "entity_type": "TEXT", "handle": handle})
            sm = SCALE_RE.match(raw)
            if sm:
                title_scales.append({"text": raw, "denom": float(sm.group(1)), "layer": layer, "x": x, "y": y})
    elif etype == "MTEXT":
        try:
            raw = (ent.plain_text() or "").strip()
        except Exception:
            raw = (getattr(ent, "text", "") or "").strip()
        if raw:
            if GARBLED_RE.search(raw):
                garbled_counter[0] += 1
            ins = getattr(ent.dxf, "insert", None)
            x, y = (_r4(ins.x), _r4(ins.y)) if ins is not None else (0.0, 0.0)
            h = _r4(getattr(ent.dxf, "char_height", 0.0))
            texts.append({"layer": layer, "text": raw, "x": x, "y": y, "height": h, "entity_type": "MTEXT", "handle": handle})
            sm = SCALE_RE.match(raw)
            if sm:
                title_scales.append({"text": raw, "denom": float(sm.group(1)), "layer": layer, "x": x, "y": y})
    elif etype == "DIMENSION":
        raw = (getattr(ent.dxf, "text", "") or "").strip()
        if raw and raw != "<>":
            hand_edited_dims.append(
                {
                    "layout": layout_name,
                    "handle": handle,
                    "layer": layer,
                    "override_text": raw[:120],
                    "actual_measurement": getattr(ent.dxf, "actual_measurement", None),
                }
            )
            texts.append({"layer": layer, "text": raw, "x": 0.0, "y": 0.0, "height": 0.0, "entity_type": "DIMENSION", "handle": handle})


def extract_dxf_to_ir(
    dxf_path: Path,
    rel_path: str,
    backend_name: str = "ezdxf",
    original_abs_path: str | None = None,
    original_ext: str | None = None,
    original_size: int | None = None,
    original_sha256: str | None = None,
    dwg_header_version: str | None = None,
) -> dict[str, Any]:
    """用 ezdxf 将 DXF 文件抽取为统一 CAD IR（含嵌套/镜像块展开与视口比例）。"""
    t0 = time.perf_counter()
    path = dxf_path.resolve()
    sha = original_sha256 or compute_sha256(path)
    fsize = original_size if original_size is not None else path.stat().st_size
    fext = original_ext or path.suffix.lower()
    abs_p = original_abs_path or str(path)

    recovered = False
    try:
        doc = ezdxf.readfile(str(path))
    except Exception as first_exc:
        try:
            doc, _ = recover.readfile(str(path))
            recovered = True
        except Exception as rec_exc:
            return {
                "extractor_version": f"{CAD_IR_SCHEMA}_ezdxf_{ezdxf.__version__}",
                "backend": backend_name,
                "rel_path": rel_path,
                "abs_path": abs_p,
                "file_ext": fext,
                "file_size": fsize,
                "sha256": sha,
                "dwg_header_version": dwg_header_version,
                "dxf_version": None,
                "parse_status": ParseStatus.FAILED.value,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "error": f"{type(rec_exc).__name__}: {rec_exc}",
                "issues": [{"issue_type": IssueType.CAD_PARSE_FAILED.value, "detail": f"常规/修复均失败: {first_exc} / {rec_exc}"}],
                "layers": [],
                "viewports": [],
                "xrefs": [],
                "proxy_entity_count": 0,
                "hand_edited_dims": [],
                "sheet_bbox": None,
                "has_drawing_sheet_frame": False,
                "titleblock": {},
                "texts": [],
                "circles": [],
                "arcs": [],
                "lines": [],
                "polylines": [],
                "entity_counts": {},
                "skipped_titleblock_geom_count": 0,
            }

    entity_counts: Counter[str] = Counter()
    texts: list[dict[str, Any]] = []
    circles: list[dict[str, Any]] = []
    arcs: list[dict[str, Any]] = []
    lines: list[dict[str, Any]] = []
    polylines: list[dict[str, Any]] = []
    hand_edited_dims: list[dict[str, Any]] = []
    title_scales: list[dict[str, Any]] = []
    viewports: list[dict[str, Any]] = []
    xrefs: list[str] = []
    proxy_count = 0
    sheet_bbox = [float("inf"), float("inf"), float("-inf"), float("-inf")]
    overall_bbox = [float("inf"), float("inf"), float("-inf"), float("-inf")]
    garbled_counter = [0]

    for blk in doc.blocks:
        try:
            if getattr(blk, "is_xref", False) or (blk.block.dxf.flags & 4) or (blk.block.dxf.flags & 8):
                xrefs.append(blk.name)
        except Exception:
            pass

    for layout in doc.layouts:
        for ent in layout:
            et = ent.dxftype()
            entity_counts[et] += 1
            if et in ("ACAD_PROXY_ENTITY", "PROXY_ENTITY"):
                proxy_count += 1
                continue
            if et == "VIEWPORT" and not layout.is_modelspace:
                vp_id = getattr(ent.dxf, "id", 0)
                if vp_id != 1:
                    h = float(getattr(ent.dxf, "height", 0.0) or 0.0)
                    vh = float(getattr(ent.dxf, "view_height", 0.0) or 0.0)
                    scale = round(h / vh, 6) if vh > 1e-9 else None
                    viewports.append(
                        {
                            "layout": layout.name,
                            "handle": getattr(ent.dxf, "handle", ""),
                            "width": _r4(getattr(ent.dxf, "width", 0.0)),
                            "height": _r4(h),
                            "view_height": _r4(vh),
                            "scale_ratio": scale,
                        }
                    )
                continue
            _extract_dxf_entity_into(
                ent,
                layout.name,
                False,
                texts,
                circles,
                arcs,
                lines,
                polylines,
                hand_edited_dims,
                title_scales,
                sheet_bbox,
                overall_bbox,
                garbled_counter,
            )

    total_ent = sum(entity_counts.values())
    issues: list[dict[str, str]] = []
    if total_ent == 0:
        issues.append({"issue_type": IssueType.CAD_EMPTY_DRAWING.value, "detail": "图纸中无图元"})
    if xrefs:
        issues.append({"issue_type": IssueType.CAD_XREF_DETECTED.value, "detail": ", ".join(xrefs)})
    if proxy_count > 0:
        issues.append({"issue_type": IssueType.CAD_PROXY_ENTITY.value, "detail": f"代理实体 {proxy_count} 个"})
    if hand_edited_dims:
        issues.append({"issue_type": IssueType.CAD_HAND_EDITED_DIM.value, "detail": f"手改标注 {len(hand_edited_dims)} 处"})
    if garbled_counter[0] > 0:
        issues.append({"issue_type": IssueType.CAD_GARBLED_TEXT.value, "detail": f"疑似乱码 {garbled_counter[0]} 条"})

    parse_status = ParseStatus.PARTIAL.value if (total_ent == 0 or recovered or xrefs or proxy_count > 0) else ParseStatus.OK.value
    final_sheet_bbox = (
        sheet_bbox if math.isfinite(sheet_bbox[0]) else (overall_bbox if math.isfinite(overall_bbox[0]) else None)
    )

    return {
        "extractor_version": f"{CAD_IR_SCHEMA}_ezdxf_{ezdxf.__version__}",
        "backend": backend_name,
        "rel_path": rel_path,
        "abs_path": abs_p,
        "file_ext": fext,
        "file_size": fsize,
        "sha256": sha,
        "dwg_header_version": dwg_header_version,
        "dxf_version": doc.dxfversion,
        "parse_status": parse_status,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "error": None,
        "issues": issues,
        "layers": sorted(l.dxf.name for l in doc.layers),
        "viewports": viewports,
        "xrefs": xrefs,
        "proxy_entity_count": proxy_count,
        "hand_edited_dims": hand_edited_dims,
        "sheet_bbox": final_sheet_bbox,
        "has_drawing_sheet_frame": math.isfinite(sheet_bbox[0]),
        "titleblock": {
            "drawing_type": None,
            "drawing_no_label": None,
            "title_scales": title_scales,
            "revision": None,
            "issue_date": None,
            "special_notes": [],
        },
        "texts": texts,
        "circles": circles,
        "arcs": arcs,
        "lines": lines,
        "polylines": polylines,
        "entity_counts": dict(sorted(entity_counts.items())),
        "skipped_titleblock_geom_count": 0,
    }


def extract_cad_files(
    cad_items: list[dict[str, Any]],
    cache_dir: str | Path,
    backend: str = "auto",
    oda_path: str | Path | None = None,
    force_rebuild: bool = False,
    chunk_size: int = 50,
    repo_root: Path | None = None,
    progress_cb: Any = None,
) -> dict[str, dict[str, Any]]:
    """批量抽取 CAD 中间表示，命中 SHA-256 缓存直接复用（同指纹不同路径共享缓存）。

    cad_items 每项需含: rel_path, abs_path, file_ext, sha256, file_size
    返回: {rel_path: ir_dict}
    """
    cache_root = Path(cache_dir)
    cache_root.mkdir(parents=True, exist_ok=True)
    probe_dir = get_libredwg_probe_dir(repo_root)
    extract_script = probe_dir / "extract_dwg.mjs"
    ld_info = detect_libredwg_node(repo_root)
    total_cad = len(cad_items)
    done_cad = 0
    oda_exe = detect_oda_converter(oda_path)

    use_oda = backend == "oda_ezdxf" or (backend == "auto" and oda_exe is not None)
    use_libredwg = (
        (backend == "libredwg_node" or (backend == "auto" and not use_oda))
        and ld_info["node_available"]
        and ld_info["libredwg_installed"]
        and extract_script.is_file()
    )

    ir_by_rel: dict[str, dict[str, Any]] = {}
    pending_dwg_by_sha: dict[str, dict[str, Any]] = {}
    sha_to_rels: dict[str, list[dict[str, Any]]] = {}

    for item in cad_items:
        rel = item["rel_path"]
        ext = item["file_ext"].lower()
        sha = item["sha256"]
        backend_tag = "ezdxf" if ext == ".dxf" else ("oda" if use_oda else ("libredwg" if use_libredwg else "none"))
        cache_file = cache_root / f"{sha[:16]}_{CAD_IR_SCHEMA}_{backend_tag}.json"

        if not force_rebuild and cache_file.is_file():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                # Preserve this specific file's rel_path & abs_path even when sharing cache across duplicates
                cached = dict(cached)
                cached["rel_path"] = rel
                cached["abs_path"] = item["abs_path"]
                cached["from_cache"] = True
                ir_by_rel[rel] = cached
                done_cad += 1
                continue
            except Exception:
                pass

        if ext == ".dxf":
            ir = extract_dxf_to_ir(
                Path(item["abs_path"]),
                rel_path=rel,
                original_sha256=sha,
                original_size=item["file_size"],
            )
            cache_file.write_text(json.dumps(ir, ensure_ascii=False), encoding="utf-8")
            ir["from_cache"] = False
            ir_by_rel[rel] = ir
            done_cad += 1
        elif ext == ".dwg":
            sha_to_rels.setdefault(sha, []).append(item)
            if sha not in pending_dwg_by_sha:
                pending_dwg_by_sha[sha] = {
                    "abs_path": str(Path(item["abs_path"]).resolve()),
                    "rel_path": rel,
                    "cache_file": str(cache_file.resolve()),
                    "sha256": sha,
                    "file_size": item["file_size"],
                }

    if progress_cb and total_cad > 0:
        progress_cb("CAD抽取", done_cad, total_cad, f"命中缓存 {done_cad}/{total_cad} 张，待解析 {len(pending_dwg_by_sha)} 张 DWG")

    # Process uncached DWGs
    pending_list = list(pending_dwg_by_sha.values())
    if pending_list:
        if use_oda and oda_exe is not None:
            dxf_cache = cache_root.parent / "dxf_convert"
            for entry in pending_list:
                p = Path(entry["abs_path"])
                dwg_ver = read_dwg_header_version(p)
                try:
                    dxf_p = convert_dwg_with_oda(p, oda_exe, dxf_cache, entry["sha256"])
                    ir = extract_dxf_to_ir(
                        dxf_p,
                        rel_path=entry["rel_path"],
                        backend_name="oda_ezdxf",
                        original_abs_path=entry["abs_path"],
                        original_ext=".dwg",
                        original_size=entry["file_size"],
                        original_sha256=entry["sha256"],
                        dwg_header_version=dwg_ver,
                    )
                except Exception as exc:
                    ir = {
                        "extractor_version": f"{CAD_IR_SCHEMA}_oda",
                        "backend": "oda_ezdxf",
                        "rel_path": entry["rel_path"],
                        "abs_path": entry["abs_path"],
                        "file_ext": ".dwg",
                        "file_size": entry["file_size"],
                        "sha256": entry["sha256"],
                        "dwg_header_version": dwg_ver,
                        "parse_status": ParseStatus.FAILED.value,
                        "elapsed_ms": 0.0,
                        "error": str(exc),
                        "issues": [{"issue_type": IssueType.CAD_PARSE_FAILED.value, "detail": str(exc)}],
                        "layers": [],
                        "viewports": [],
                        "xrefs": [],
                        "proxy_entity_count": 0,
                        "hand_edited_dims": [],
                        "sheet_bbox": None,
                        "has_drawing_sheet_frame": False,
                        "titleblock": {},
                        "texts": [],
                        "circles": [],
                        "arcs": [],
                        "lines": [],
                        "polylines": [],
                        "entity_counts": {},
                    }
                Path(entry["cache_file"]).write_text(json.dumps(ir, ensure_ascii=False), encoding="utf-8")
                for dup_item in sha_to_rels[entry["sha256"]]:
                    row = dict(ir)
                    row["rel_path"] = dup_item["rel_path"]
                    row["abs_path"] = dup_item["abs_path"]
                    row["from_cache"] = False
                    ir_by_rel[dup_item["rel_path"]] = row
        elif use_libredwg:
            for idx in range(0, len(pending_list), chunk_size):
                chunk = pending_list[idx : idx + chunk_size]
                with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
                    json.dump(chunk, tf, ensure_ascii=False)
                    manifest_path = Path(tf.name)
                try:
                    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
                    proc = subprocess.run(
                        [ld_info["node_path"], str(extract_script), "--manifest", str(manifest_path)],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        timeout=300,
                        creationflags=creation_flags,
                    )
                    if proc.returncode != 0:
                        raise RuntimeError(f"extract_dwg.mjs 失败 (exit={proc.returncode}): {proc.stderr.strip()}")
                finally:
                    manifest_path.unlink(missing_ok=True)
                for entry in chunk:
                    ir = json.loads(Path(entry["cache_file"]).read_text(encoding="utf-8"))
                    for dup_item in sha_to_rels[entry["sha256"]]:
                        row = dict(ir)
                        row["rel_path"] = dup_item["rel_path"]
                        row["abs_path"] = dup_item["abs_path"]
                        row["from_cache"] = False
                        ir_by_rel[dup_item["rel_path"]] = row
                        done_cad += 1
                if progress_cb:
                    progress_cb("CAD抽取", done_cad, total_cad, f"已解析 {done_cad}/{total_cad} 张图纸")
        else:
            for entry in pending_list:
                dwg_ver = read_dwg_header_version(Path(entry["abs_path"]))
                ir = {
                    "extractor_version": f"{CAD_IR_SCHEMA}_none",
                    "backend": backend,
                    "rel_path": entry["rel_path"],
                    "abs_path": entry["abs_path"],
                    "file_ext": ".dwg",
                    "file_size": entry["file_size"],
                    "sha256": entry["sha256"],
                    "dwg_header_version": dwg_ver,
                    "parse_status": ParseStatus.BACKEND_UNAVAILABLE.value,
                    "elapsed_ms": 0.0,
                    "error": "缺少 DWG 解析后端",
                    "issues": [{"issue_type": IssueType.CAD_BACKEND_UNAVAILABLE.value, "detail": "本机未配置可用的 DWG 解析后端"}],
                    "layers": [],
                    "viewports": [],
                    "xrefs": [],
                    "proxy_entity_count": 0,
                    "hand_edited_dims": [],
                    "sheet_bbox": None,
                    "has_drawing_sheet_frame": False,
                    "titleblock": {},
                    "texts": [],
                    "circles": [],
                    "arcs": [],
                    "lines": [],
                    "polylines": [],
                    "entity_counts": {},
                }
                for dup_item in sha_to_rels[entry["sha256"]]:
                    row = dict(ir)
                    row["rel_path"] = dup_item["rel_path"]
                    row["abs_path"] = dup_item["abs_path"]
                    row["from_cache"] = False
                    ir_by_rel[dup_item["rel_path"]] = row

    return ir_by_rel
