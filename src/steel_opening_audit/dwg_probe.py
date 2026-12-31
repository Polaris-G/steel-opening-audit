"""第一步核心工具 2：DWG/DXF 解析探针与双路径对比框架（ezdxf / ODA / LibreDWG）。"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any

import ezdxf
from ezdxf import recover

from .app_paths import get_libredwg_probe_dir, get_node_executable
from .inventory import CAD_EXTENSIONS, compute_sha256, read_dwg_header_version
from .models import CadProbeResult, IssueType, ParseStatus

CHINESE_RE = re.compile(r"[\u4e00-\u9fff]")
GARBLED_RE = re.compile(r"(\ufffd|\\M\+\d[0-9A-Fa-f]{4}|\\U\+[0-9A-Fa-f]{4})")
HOLE_DIAMETER_RE = re.compile(
    r"(?:(?P<qty>\d+)\s*(?:[-xX×*]\s*)?)?[ΦφØø]\s*(?P<dia>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
HOLE_KEYWORD_RE = re.compile(r"(开槽|割孔|切角|穿管|长圆孔|过焊孔|套管孔|方孔|圆孔|螺栓孔|开口|预留孔|穿线孔|排水孔|工艺孔)")

ODA_COMMON_PATHS = (
    Path(r"C:\Program Files\ODA"),
    Path(r"C:\Program Files (x86)\ODA"),
    Path(r"D:\Program Files\ODA"),
    Path(r"D:\ODA"),
    Path(r"E:\ODA"),
)


def normalize_cad_text(raw: str) -> str:
    """方案第 04 节：归一化 Φ/φ/%%c/Ø 及常见 CAD 符号。"""
    text = raw.replace("%%c", "Φ").replace("%%C", "Φ")
    text = text.replace("\\U+2205", "Φ").replace("\\u+2205", "Φ")
    text = text.replace("φ", "Φ").replace("Ø", "Φ").replace("ø", "Φ")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def detect_oda_converter(explicit_path: str | Path | None = None) -> Path | None:
    """查找本机 ODAFileConverter.exe，不依赖猜测。"""
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    env_path = os.environ.get("ODA_FILE_CONVERTER")
    if env_path:
        candidates.append(Path(env_path))
    which_oda = shutil.which("ODAFileConverter") or shutil.which("ODAFileConverter.exe")
    if which_oda:
        candidates.append(Path(which_oda))

    for c in candidates:
        if c.is_file():
            return c
        if c.is_dir():
            exe = c / "ODAFileConverter.exe"
            if exe.is_file():
                return exe

    for base in ODA_COMMON_PATHS:
        if not base.exists():
            continue
        for exe in base.rglob("ODAFileConverter.exe"):
            if exe.is_file():
                return exe
    return None


def detect_libredwg_node(repo_root: Path | None = None) -> dict[str, Any]:
    """检测 Node.js（含独立打包内置运行时）及本地 @mlightcad/libredwg-web 探针状态。"""
    node_bin = get_node_executable()
    probe_dir = get_libredwg_probe_dir(repo_root)
    pkg_dir = probe_dir / "node_modules" / "@mlightcad" / "libredwg-web"
    script_path = probe_dir / "probe_dwg.mjs"
    installed = pkg_dir.exists() and script_path.is_file()
    return {
        "node_available": node_bin is not None,
        "node_path": node_bin,
        "libredwg_installed": installed,
        "libredwg_path": str(pkg_dir) if pkg_dir.exists() else None,
        "probe_script": str(script_path) if script_path.is_file() else None,
        "license_notice": "@mlightcad/libredwg-web 0.10.4 标注 GPL-3.0，仅作解析对比评估，正式分发前需确认许可条款",
    }


def probe_dwgs_with_libredwg_batch(
    items: list[tuple[Path, str]],
    repo_root: Path | None = None,
    timeout_sec: int = 300,
) -> list[CadProbeResult]:
    """单进程批量调用 Node.js LibreDWG 探针解析多个 DWG（复用 WASM，严格只读原文件）。"""
    info = detect_libredwg_node(repo_root)
    if not info["node_available"] or not info["libredwg_installed"]:
        raise RuntimeError("Node.js 或 tools/libredwg_probe/@mlightcad/libredwg-web 未就绪")

    import tempfile

    manifest = [{"abs_path": str(p.resolve()), "rel_path": rel} for p, rel in items]
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
        json.dump(manifest, tf, ensure_ascii=False)
        manifest_path = Path(tf.name)
    try:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = subprocess.run(
            [info["node_path"], info["probe_script"], "--list", str(manifest_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_sec,
            creationflags=creation_flags,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"LibreDWG 探针执行失败 (exit={proc.returncode}): {proc.stderr.strip()}")
        raw_list = json.loads(proc.stdout)
        return [CadProbeResult(**row) for row in raw_list]
    finally:
        manifest_path.unlink(missing_ok=True)


def _block_nesting_depth(doc: ezdxf.document.Drawing, block_name: str, visited: set[str] | None = None) -> int:
    seen = set() if visited is None else set(visited)
    if block_name in seen or block_name not in doc.blocks:
        return 0
    seen.add(block_name)
    block = doc.blocks.get(block_name)
    max_child = 0
    for ent in block:
        if ent.dxftype() == "INSERT":
            child_depth = 1 + _block_nesting_depth(doc, ent.dxf.name, seen)
            if child_depth > max_child:
                max_child = child_depth
    return max_child


def _angular_span_deg(start_deg: float, end_deg: float) -> float:
    span = (end_deg - start_deg) % 360.0
    return 360.0 if span == 0.0 else span


def _angles_overlap(s1: float, e1: float, s2: float, e2: float, tol: float = 0.5) -> bool:
    """判断两段逆时针圆弧是否存在重叠角度（大于容差）。"""
    span1 = _angular_span_deg(s1, e1)
    span2 = _angular_span_deg(s2, e2)

    def strictly_inside(start: float, span: float, angle: float) -> bool:
        delta = (angle - start) % 360.0
        return tol < delta < (span - tol)

    end1 = (s1 + span1) % 360.0
    end2 = (s2 + span2) % 360.0
    mid1 = (s1 + span1 / 2.0) % 360.0
    mid2 = (s2 + span2 / 2.0) % 360.0

    for pt in (s2, mid2, end2):
        if strictly_inside(s1, span1, pt):
            return True
    for pt in (s1, mid1, end1):
        if strictly_inside(s2, span2, pt):
            return True
    # Identical or near-identical intervals
    start_diff = min((s1 - s2) % 360.0, (s2 - s1) % 360.0)
    if start_diff <= tol and abs(span1 - span2) <= tol:
        return True
    return False


def _analyze_arcs(arcs: list[tuple[float, float, float, float, float, str]]) -> dict[str, Any]:
    """检测重叠弧段与同心同半径分段圆弧（方案第 04 节 / 测试 04 & 05）。"""
    overlapping_pairs = 0
    clusters: list[list[tuple[float, float, float, float, float, str]]] = []

    for arc in arcs:
        cx, cy, r, _, _, _ = arc
        placed = False
        for cluster in clusters:
            c0x, c0y, c0r, _, _, _ = cluster[0]
            if math.hypot(cx - c0x, cy - c0y) <= 0.2 and abs(r - c0r) <= 0.2:
                cluster.append(arc)
                placed = True
                break
        if not placed:
            clusters.append([arc])

    multi_arc_circle_candidates = 0
    for cluster in clusters:
        if len(cluster) < 2:
            continue
        has_overlap = False
        for i in range(len(cluster)):
            for j in range(i + 1, len(cluster)):
                if _angles_overlap(cluster[i][3], cluster[i][4], cluster[j][3], cluster[j][4]):
                    overlapping_pairs += 1
                    has_overlap = True
        # Compute merged coverage on a 360-degree grid (0.5 deg buckets) to avoid double counting overlaps
        covered = [False] * 720
        for _, _, _, s_deg, e_deg, _ in cluster:
            span = _angular_span_deg(s_deg, e_deg)
            steps = max(1, int(math.ceil(span * 2)))
            for k in range(steps):
                idx = int(((s_deg + (k * span / steps)) % 360.0) * 2) % 720
                covered[idx] = True
        coverage_deg = sum(covered) * 0.5
        if coverage_deg >= 270.0 and not has_overlap:
            multi_arc_circle_candidates += 1

    return {
        "arc_entity_count": len(arcs),
        "concentric_arc_clusters": sum(1 for c in clusters if len(c) >= 2),
        "overlapping_arc_pairs": overlapping_pairs,
        "segmented_circle_candidates_ge_270deg": multi_arc_circle_candidates,
    }


def probe_dxf_file(
    dxf_path: str | Path,
    rel_path: str | None = None,
    backend_name: str = "ezdxf",
    original_abs_path: str | None = None,
    original_ext: str | None = None,
    original_size: int | None = None,
    original_sha256: str | None = None,
    dwg_header_version: str | None = None,
) -> CadProbeResult:
    """使用 ezdxf 深度探查 DXF 文件的图元、块变换、视口、手改标注、中文、圆弧与异常。"""
    path = Path(dxf_path).resolve()
    t0 = time.perf_counter()
    rel = rel_path or path.name
    sha = original_sha256 or compute_sha256(path)
    fsize = original_size if original_size is not None else path.stat().st_size
    fext = original_ext or path.suffix.lower()
    abs_p = original_abs_path or str(path)

    recovered = False
    audit_errors = 0
    try:
        doc = ezdxf.readfile(str(path))
    except Exception as first_exc:
        try:
            doc, auditor = recover.readfile(str(path))
            recovered = True
            audit_errors = len(auditor.errors)
        except Exception as rec_exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            return CadProbeResult(
                rel_path=rel,
                abs_path=abs_p,
                file_ext=fext,
                file_size=fsize,
                sha256=sha,
                backend=backend_name,
                parse_status=ParseStatus.FAILED.value,
                elapsed_ms=round(elapsed, 2),
                dwg_header_version=dwg_header_version,
                issues=[
                    {
                        "issue_type": IssueType.CAD_PARSE_FAILED.value,
                        "detail": f"常规读取失败({first_exc})；修复读取亦失败({rec_exc})",
                    }
                ],
                error=f"{type(rec_exc).__name__}: {rec_exc}",
            )

    entity_counts: Counter[str] = Counter()
    layers_used: set[str] = set()
    layouts_list: list[str] = []
    viewports_info: list[dict[str, Any]] = []
    xrefs: list[str] = []
    proxy_count = 0
    hand_edited_dims: list[dict[str, Any]] = []
    hole_callouts: list[dict[str, Any]] = []
    arcs_collected: list[tuple[float, float, float, float, float, str]] = []
    issues: list[dict[str, str]] = []

    insert_total = 0
    insert_max_depth = 0
    insert_rotated = 0
    insert_non_uniform_scale = 0
    insert_mirrored = 0
    virtual_circles_from_blocks = 0

    chinese_text_entities = 0
    garbled_text_entities = 0
    text_entity_total = 0
    bulged_lwpolylines = 0

    # Check XREFs in block table
    for blk in doc.blocks:
        try:
            is_xref = bool(getattr(blk, "is_xref", False) or (blk.block.dxf.flags & 4) or (blk.block.dxf.flags & 8))
        except Exception:
            is_xref = False
        if is_xref:
            xrefs.append(blk.name)

    def inspect_text_value(raw_text: str, layout_name: str, handle: str, layer: str, etype: str) -> None:
        nonlocal chinese_text_entities, garbled_text_entities, text_entity_total
        if not raw_text:
            return
        text_entity_total += 1
        if CHINESE_RE.search(raw_text):
            chinese_text_entities += 1
        if GARBLED_RE.search(raw_text):
            garbled_text_entities += 1
        norm = normalize_cad_text(raw_text)
        dia_matches = list(HOLE_DIAMETER_RE.finditer(norm))
        kw_match = HOLE_KEYWORD_RE.search(norm)
        if dia_matches or kw_match:
            hole_callouts.append(
                {
                    "layout": layout_name,
                    "handle": handle,
                    "layer": layer,
                    "entity_type": etype,
                    "raw_text": raw_text[:120],
                    "normalized_text": norm[:120],
                    "diameter_hits": [
                        {"qty": int(m.group("qty")) if m.group("qty") else 1, "diameter_mm": float(m.group("dia"))}
                        for m in dia_matches
                    ],
                }
            )

    for layout in doc.layouts:
        layout_name = layout.name
        layouts_list.append(layout_name)
        for ent in layout:
            etype = ent.dxftype()
            entity_counts[etype] += 1
            layer = getattr(ent.dxf, "layer", "0")
            layers_used.add(layer)
            handle = getattr(ent.dxf, "handle", "")

            if etype in ("ACAD_PROXY_ENTITY", "PROXY_ENTITY"):
                proxy_count += 1
            elif etype == "VIEWPORT" and not layout.is_modelspace:
                vp_id = getattr(ent.dxf, "id", 0)
                if vp_id != 1:
                    height = float(getattr(ent.dxf, "height", 0.0) or 0.0)
                    view_h = float(getattr(ent.dxf, "view_height", 0.0) or 0.0)
                    scale = round(height / view_h, 6) if view_h > 1e-9 else None
                    viewports_info.append(
                        {
                            "layout": layout_name,
                            "handle": handle,
                            "vp_id": vp_id,
                            "width": round(float(getattr(ent.dxf, "width", 0.0) or 0.0), 3),
                            "height": round(height, 3),
                            "view_height": round(view_h, 3),
                            "scale_ratio": scale,
                        }
                    )
            elif etype == "INSERT":
                insert_total += 1
                depth = 1 + _block_nesting_depth(doc, ent.dxf.name)
                if depth > insert_max_depth:
                    insert_max_depth = depth
                rot = float(getattr(ent.dxf, "rotation", 0.0) or 0.0)
                xs = float(getattr(ent.dxf, "xscale", 1.0) or 1.0)
                ys = float(getattr(ent.dxf, "yscale", 1.0) or 1.0)
                if abs(rot % 360.0) > 1e-6:
                    insert_rotated += 1
                if abs(abs(xs) - abs(ys)) > 1e-6:
                    insert_non_uniform_scale += 1
                if xs < 0 or ys < 0:
                    insert_mirrored += 1
                # Verify ezdxf virtual explosion resolves transformed geometry inside nested/mirrored blocks
                try:
                    for v_ent in ent.virtual_entities():
                        if v_ent.dxftype() == "CIRCLE":
                            virtual_circles_from_blocks += 1
                        elif v_ent.dxftype() == "INSERT":
                            for vv_ent in v_ent.virtual_entities():
                                if vv_ent.dxftype() == "CIRCLE":
                                    virtual_circles_from_blocks += 1
                except Exception:
                    pass
            elif etype == "DIMENSION":
                override_text = getattr(ent.dxf, "text", "") or ""
                stripped = override_text.strip()
                if stripped and stripped != "<>":
                    hand_edited_dims.append(
                        {
                            "layout": layout_name,
                            "handle": handle,
                            "layer": layer,
                            "override_text": stripped[:120],
                            "actual_measurement": getattr(ent.dxf, "actual_measurement", None),
                        }
                    )
                    inspect_text_value(stripped, layout_name, handle, layer, etype)
            elif etype == "TEXT":
                inspect_text_value(getattr(ent.dxf, "text", "") or "", layout_name, handle, layer, etype)
            elif etype == "MTEXT":
                try:
                    plain = ent.plain_text()
                except Exception:
                    plain = getattr(ent, "text", "") or ""
                inspect_text_value(plain, layout_name, handle, layer, etype)
            elif etype == "ARC":
                center = ent.dxf.center
                arcs_collected.append(
                    (
                        float(center.x),
                        float(center.y),
                        float(ent.dxf.radius),
                        float(ent.dxf.start_angle),
                        float(ent.dxf.end_angle),
                        handle,
                    )
                )
            elif etype == "LWPOLYLINE":
                try:
                    if ent.has_arc:
                        bulged_lwpolylines += 1
                except Exception:
                    pass

    total_entities = sum(entity_counts.values())
    arc_diag = _analyze_arcs(arcs_collected)
    arc_diag["circle_entity_count"] = entity_counts.get("CIRCLE", 0)
    arc_diag["bulged_lwpolyline_count"] = bulged_lwpolylines

    if total_entities == 0:
        issues.append({"issue_type": IssueType.CAD_EMPTY_DRAWING.value, "detail": "图纸中未读取到任何图元"})
    if xrefs:
        issues.append({"issue_type": IssueType.CAD_XREF_DETECTED.value, "detail": f"检测到外部参照: {', '.join(xrefs)}"})
    if proxy_count > 0:
        issues.append({"issue_type": IssueType.CAD_PROXY_ENTITY.value, "detail": f"检测到 {proxy_count} 个代理实体，可能存在未解析几何"})
    if hand_edited_dims:
        issues.append({"issue_type": IssueType.CAD_HAND_EDITED_DIM.value, "detail": f"检测到 {len(hand_edited_dims)} 处手改尺寸覆写，不能作为唯一比例依据"})
    if garbled_text_entities > 0:
        issues.append({"issue_type": IssueType.CAD_GARBLED_TEXT.value, "detail": f"检测到 {garbled_text_entities} 条疑似编码未解或乱码文字"})

    parse_status = ParseStatus.OK.value
    if total_entities == 0 or recovered or xrefs or proxy_count > 0:
        parse_status = ParseStatus.PARTIAL.value

    elapsed = (time.perf_counter() - t0) * 1000.0
    return CadProbeResult(
        rel_path=rel,
        abs_path=abs_p,
        file_ext=fext,
        file_size=fsize,
        sha256=sha,
        backend=backend_name,
        parse_status=parse_status,
        elapsed_ms=round(elapsed, 2),
        dwg_header_version=dwg_header_version,
        dxf_version=doc.dxfversion,
        encoding=getattr(doc, "encoding", None),
        recovered=recovered,
        audit_error_count=audit_errors,
        layouts=layouts_list,
        viewport_count=len(viewports_info),
        viewports=viewports_info,
        entity_counts=dict(sorted(entity_counts.items())),
        total_entities=total_entities,
        layers_used=sorted(layers_used),
        block_stats={
            "insert_total": insert_total,
            "max_nesting_depth": insert_max_depth,
            "rotated_count": insert_rotated,
            "non_uniform_scale_count": insert_non_uniform_scale,
            "mirrored_count": insert_mirrored,
            "virtual_circles_resolved": virtual_circles_from_blocks,
        },
        xrefs=xrefs,
        proxy_entity_count=proxy_count,
        hand_edited_dimensions=hand_edited_dims,
        text_stats={
            "text_entity_total": text_entity_total,
            "chinese_text_entities": chinese_text_entities,
            "garbled_text_entities": garbled_text_entities,
            "hole_callout_count": len(hole_callouts),
        },
        hole_callouts=hole_callouts,
        arc_diagnostics=arc_diag,
        issues=issues,
    )


def convert_dwg_with_oda(
    dwg_path: Path,
    oda_exe: Path,
    cache_root: Path,
    sha256: str,
    timeout_sec: int = 120,
) -> Path:
    """在隔离缓存目录调用 ODA File Converter 将单个 DWG 转为 ACAD2018 DXF（原目录严格只读）。"""
    work_dir = cache_root / sha256[:12]
    in_dir = work_dir / "in"
    out_dir = work_dir / "out"
    out_dxf = out_dir / f"{dwg_path.stem}.dxf"
    if out_dxf.is_file():
        return out_dxf

    in_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    staged_dwg = in_dir / dwg_path.name
    if not staged_dwg.exists():
        shutil.copy2(dwg_path, staged_dwg)

    cmd = [
        str(oda_exe),
        str(in_dir),
        str(out_dir),
        "ACAD2018",
        "DXF",
        "0",
        "1",
        dwg_path.name,
    ]
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec, creationflags=creation_flags)
    if proc.returncode != 0 or not out_dxf.is_file():
        raise RuntimeError(
            f"ODA 转换失败 (exit={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip() or '未生成目标DXF'}"
        )
    return out_dxf


def probe_cad_file(
    file_path: str | Path,
    rel_path: str | None = None,
    backend: str = "auto",
    oda_path: str | Path | None = None,
    cache_dir: str | Path | None = None,
) -> CadProbeResult:
    """对单个 DWG/DXF 文件执行探针解析，失败或缺少后端时输出可追溯记录。"""
    path = Path(file_path).resolve()
    rel = rel_path or path.name
    ext = path.suffix.lower()
    sha = compute_sha256(path)
    fsize = path.stat().st_size

    if ext == ".dxf":
        return probe_dxf_file(path, rel_path=rel, backend_name="ezdxf")

    if ext != ".dwg":
        return CadProbeResult(
            rel_path=rel,
            abs_path=str(path),
            file_ext=ext,
            file_size=fsize,
            sha256=sha,
            backend=backend,
            parse_status=ParseStatus.UNSUPPORTED.value,
            elapsed_ms=0.0,
            error=f"不支持的 CAD 扩展名: {ext}",
        )

    dwg_ver = read_dwg_header_version(path)
    t0 = time.perf_counter()

    if backend in ("auto", "oda_ezdxf"):
        oda_exe = detect_oda_converter(oda_path)
        if oda_exe is not None:
            cache_root = Path(cache_dir) if cache_dir else Path("outputs") / "cache" / "dxf_convert"
            try:
                converted_dxf = convert_dwg_with_oda(path, oda_exe, cache_root, sha)
                return probe_dxf_file(
                    converted_dxf,
                    rel_path=rel,
                    backend_name="oda_ezdxf",
                    original_abs_path=str(path),
                    original_ext=".dwg",
                    original_size=fsize,
                    original_sha256=sha,
                    dwg_header_version=dwg_ver,
                )
            except Exception as exc:
                elapsed = (time.perf_counter() - t0) * 1000.0
                return CadProbeResult(
                    rel_path=rel,
                    abs_path=str(path),
                    file_ext=".dwg",
                    file_size=fsize,
                    sha256=sha,
                    backend="oda_ezdxf",
                    parse_status=ParseStatus.FAILED.value,
                    elapsed_ms=round(elapsed, 2),
                    dwg_header_version=dwg_ver,
                    issues=[{"issue_type": IssueType.CAD_PARSE_FAILED.value, "detail": str(exc)}],
                    error=str(exc),
                )

    if backend in ("auto", "libredwg_node"):
        ld_info = detect_libredwg_node()
        if ld_info["node_available"] and ld_info["libredwg_installed"]:
            try:
                return probe_dwgs_with_libredwg_batch([(path, rel)])[0]
            except Exception as exc:
                elapsed = (time.perf_counter() - t0) * 1000.0
                return CadProbeResult(
                    rel_path=rel,
                    abs_path=str(path),
                    file_ext=".dwg",
                    file_size=fsize,
                    sha256=sha,
                    backend="libredwg_node",
                    parse_status=ParseStatus.FAILED.value,
                    elapsed_ms=round(elapsed, 2),
                    dwg_header_version=dwg_ver,
                    issues=[{"issue_type": IssueType.CAD_PARSE_FAILED.value, "detail": str(exc)}],
                    error=str(exc),
                )

    elapsed = (time.perf_counter() - t0) * 1000.0
    return CadProbeResult(
        rel_path=rel,
        abs_path=str(path),
        file_ext=".dwg",
        file_size=fsize,
        sha256=sha,
        backend=backend,
        parse_status=ParseStatus.BACKEND_UNAVAILABLE.value,
        elapsed_ms=round(elapsed, 2),
        dwg_header_version=dwg_ver,
        issues=[
            {
                "issue_type": IssueType.CAD_BACKEND_UNAVAILABLE.value,
                "detail": "本机未检测到 ODA File Converter，且未启用 Node LibreDWG 后端；已提取 DWG 文件头版本并保留待核",
            }
        ],
        error="缺少可用 DWG 解析后端（请安装 ODA File Converter 并通过 --oda-path 指定，或使用 libredwg_node 评估后端）",
    )


def probe_directory(
    input_dir: str | Path,
    output_dir: str | Path | None = None,
    backend: str = "auto",
    oda_path: str | Path | None = None,
    limit: int | None = None,
    file_list: list[Path] | None = None,
) -> dict[str, Any]:
    """批量探查目录中全部（或抽样）DWG/DXF 文件，输出 JSON 与 Markdown 验证摘要。"""
    root = Path(input_dir).resolve()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"输入目录不存在: {root}")

    cache_dir = (Path(output_dir) / "cache" / "dxf_convert") if output_dir else Path("outputs") / "cache" / "dxf_convert"
    if file_list is not None:
        cad_files = [Path(p).resolve() for p in file_list]
    else:
        cad_files = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in CAD_EXTENSIONS)
    if limit is not None and limit > 0:
        cad_files = cad_files[:limit]

    oda_exe = detect_oda_converter(oda_path)
    ld_info = detect_libredwg_node()
    use_libredwg_batch = (
        (backend == "libredwg_node" or (backend == "auto" and oda_exe is None))
        and ld_info["node_available"]
        and ld_info["libredwg_installed"]
    )

    dxf_items = [(p, p.relative_to(root).as_posix()) for p in cad_files if p.suffix.lower() == ".dxf"]
    dwg_items = [(p, p.relative_to(root).as_posix()) for p in cad_files if p.suffix.lower() == ".dwg"]

    results_by_rel: dict[str, CadProbeResult] = {}
    for p, rel in dxf_items:
        results_by_rel[rel] = probe_cad_file(p, rel_path=rel, backend=backend, oda_path=oda_path, cache_dir=cache_dir)

    if dwg_items and use_libredwg_batch:
        # Process in chunks of 50 to keep memory bounded and prevent single-batch timeouts
        chunk_size = 50
        for idx in range(0, len(dwg_items), chunk_size):
            chunk = dwg_items[idx : idx + chunk_size]
            for res in probe_dwgs_with_libredwg_batch(chunk):
                results_by_rel[res.rel_path] = res
    else:
        for p, rel in dwg_items:
            results_by_rel[rel] = probe_cad_file(p, rel_path=rel, backend=backend, oda_path=oda_path, cache_dir=cache_dir)

    results = [results_by_rel[p.relative_to(root).as_posix()] for p in cad_files if p.relative_to(root).as_posix() in results_by_rel]

    status_counts = Counter(r.parse_status for r in results)
    summary = {
        "input_dir": str(root),
        "backend_requested": backend,
        "oda_detected": str(oda_exe) if oda_exe else None,
        "libredwg_detected": bool(ld_info["libredwg_installed"]),
        "cad_file_count": len(results),
        "status_counts": dict(status_counts),
        "total_elapsed_ms": round(sum(r.elapsed_ms for r in results), 2),
        "slowest_file": max(results, key=lambda x: x.elapsed_ms).rel_path if results else None,
    }

    payload = {
        "summary": summary,
        "results": [asdict(r) for r in results],
    }

    if output_dir is not None:
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        json_path = out / "cad_probe_report.json"
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        md_path = out / "cad_probe_summary.md"
        md_path.write_text(_render_probe_markdown(summary, results), encoding="utf-8")
        payload["artifacts"] = {
            "json_report": str(json_path),
            "markdown_summary": str(md_path),
        }

    return payload


def _render_probe_markdown(summary: dict[str, Any], results: list[CadProbeResult]) -> str:
    lines = [
        "# CAD 解析探针验证报告",
        "",
        f"- 输入目录（只读）：`{summary['input_dir']}`",
        f"- 请求后端：`{summary['backend_requested']}` | 检测到 ODA：`{summary['oda_detected'] or '未安装'}`",
        f"- 扫描图纸数：{summary['cad_file_count']} | 状态分布：{json.dumps(summary['status_counts'], ensure_ascii=False)}",
        f"- 累计解析耗时：{summary['total_elapsed_ms']} ms | 最慢文件：`{summary['slowest_file'] or '-'}`",
        "",
        "| 文件 | 状态 | 版本 | 耗时(ms) | 图元数 | 视口 | 块(最大深度/镜像) | 手改标注 | 孔径文字线索 | 重叠弧/分段圆 | 异常/提示 |",
        "| --- | --- | --- | ---: | ---: | ---: | --- | ---: | ---: | --- | --- |",
    ]
    for r in results:
        ver = r.dxf_version or r.dwg_header_version or "-"
        blk = r.block_stats
        blk_str = f"{blk.get('insert_total', 0)} (深{blk.get('max_nesting_depth', 0)}/镜{blk.get('mirrored_count', 0)})"
        arc = r.arc_diagnostics
        arc_str = f"{arc.get('overlapping_arc_pairs', 0)}/{arc.get('segmented_circle_candidates_ge_270deg', 0)}"
        iss_str = "；".join(i["issue_type"] for i in r.issues) if r.issues else "无"
        lines.append(
            f"| `{r.rel_path}` | {r.parse_status} | {ver} | {r.elapsed_ms} | {r.total_entities} | "
            f"{r.viewport_count} | {blk_str} | {len(r.hand_edited_dimensions)} | "
            f"{len(r.hole_callouts)} | {arc_str} | {iss_str} |"
        )
    lines.append("")
    return "\n".join(lines)
