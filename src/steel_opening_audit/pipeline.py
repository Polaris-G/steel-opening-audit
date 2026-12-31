"""A 版找图原型端到端编排器：两路找图、零件向上关联父构件、分组汇总、SQLite 持久化、SVG 渲染与无重扫重判。"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
from typing import Any

from . import __version__, db
from .cad_extract import extract_cad_files
from .detector import detect_drawing_evidences
from .exporter import export_audit_workbook
from .inventory import CAD_EXTENSIONS, run_inventory
from .models import FileRole, ParseStatus, RuleMatchStatus, SystemGroup
from .openings import consolidate_evidences_to_openings
from .rules import evaluate_evidence, is_rule_configured, load_rule_config
from .svg_render import render_evidence_svg


def _aggregate_and_judge(
    inv_report: dict[str, Any],
    detections_by_rel: dict[str, dict[str, Any]],
    ir_by_rel: dict[str, dict[str, Any]] | None,
    rule_config: dict[str, Any],
    batch_id: str,
    project_name: str,
    parser_backend: str,
    output_dir: Path,
    render_svg: bool = False,
) -> dict[str, Any]:
    """核心汇合与规则判定（纯内存可复用：同时支持首次批扫与阈值变更后一键重判）。"""
    rule_confirmed = is_rule_configured(rule_config)
    rule_version = (rule_config.get("contract_ref") or {}).get("clause_number") or (
        "CONFIRMED" if rule_confirmed else "UNCONFIGURED"
    )

    files = [dict(f) for f in inv_report["files"]]
    file_by_rel = {f["rel_path"]: f for f in files}
    bom_relations = inv_report["bom_relations"]
    issues = [dict(i) for i in inv_report["issues"]]

    # Build component & part registries from BOM + CAD files
    comp_meta: dict[str, dict[str, Any]] = {}
    part_to_parents: dict[str, set[str]] = defaultdict(set)
    comp_to_parts: dict[str, set[str]] = defaultdict(set)

    for rel in bom_relations:
        c_no = rel.get("component_no")
        p_no = rel.get("part_no")
        if c_no:
            c_u = c_no.upper()
            entry = comp_meta.setdefault(
                c_u,
                {
                    "component_no": c_no,
                    "building_no": rel.get("building_no") or "",
                    "revision": rel.get("revision") or "",
                    "quantity": None,
                },
            )
            if not entry["building_no"] and rel.get("building_no"):
                entry["building_no"] = rel["building_no"]
            if not entry["revision"] and rel.get("revision"):
                entry["revision"] = rel["revision"]
            if not p_no and rel.get("total_qty") is not None:
                try:
                    entry["quantity"] = float(rel["total_qty"])
                except ValueError:
                    pass
        if c_no and p_no:
            c_u, p_u = c_no.upper(), p_no.upper()
            part_to_parents[p_u].add(c_u)
            comp_to_parts[c_u].add(p_u)

    # Index CAD files by component / part drawing_no
    comp_cads: dict[str, list[dict[str, Any]]] = defaultdict(list)
    part_cads: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unlinked_cads: list[dict[str, Any]] = []

    for f in files:
        if f["file_ext"] not in CAD_EXTENSIONS:
            f["parse_status"] = ParseStatus.OK.value
            f["link_status"] = "清单文件"
            f["effective_basis"] = "原始清单"
            continue

        det = detections_by_rel.get(f["rel_path"])
        tb_date = None
        if det is not None:
            f["parse_status"] = det.get("parse_status") or ParseStatus.OK.value
            tb = det.get("titleblock") or {}
            tb_rev = tb.get("revision")
            tb_date = tb.get("issue_date")
            if tb_rev and not f.get("revision"):
                f["revision"] = tb_rev
            if tb_date:
                f["issue_date"] = tb_date
        else:
            f["parse_status"] = "未抽样(待全量扫描)"

        rev_basis = f"版次:{f.get('revision') or '未标'}" + (f" / 发行:{tb_date}" if tb_date else "")
        d_no = (f.get("drawing_no") or "").upper()
        role = f["file_role"]
        if role == FileRole.COMPONENT_CAD.value and d_no:
            comp_cads[d_no].append(f)
            comp_meta.setdefault(
                d_no,
                {
                    "component_no": f["drawing_no"],
                    "building_no": "",
                    "revision": f.get("revision") or "",
                    "quantity": None,
                },
            )
            f["link_status"] = "已关联构件"
            f["effective_basis"] = rev_basis
        elif role == FileRole.PART_CAD.value and d_no:
            part_cads[d_no].append(f)
            if d_no in part_to_parents:
                f["link_status"] = f"已关联 {len(part_to_parents[d_no])} 个父构件"
            else:
                f["link_status"] = "待关联（无父构件）"
                unlinked_cads.append(f)
            f["effective_basis"] = rev_basis
        else:
            f["link_status"] = "待关联（未归属）"
            f["effective_basis"] = "待人工确认"
            unlinked_cads.append(f)

    # Collect per-file parse issues into global issues list
    for rel_path, det in sorted(detections_by_rel.items()):
        f = file_by_rel.get(rel_path)
        for iss in det.get("issues") or []:
            issues.append(
                {
                    "issue_type": iss.get("issue_type") or "图纸解析提示",
                    "severity": "高" if det.get("parse_status") in (ParseStatus.FAILED.value, ParseStatus.BACKEND_UNAVAILABLE.value) else "中",
                    "scope_desc": rel_path,
                    "rel_path": rel_path,
                    "component_no": f["drawing_no"] if (f and f["file_role"] == FileRole.COMPONENT_CAD.value) else None,
                    "part_no": f["drawing_no"] if (f and f["file_role"] == FileRole.PART_CAD.value) else None,
                    "reason": iss.get("detail") or "",
                    "suggested_action": "核查原图或解析状态，未解决前相关构件保持待核",
                    "status": "未解决",
                }
            )

    # Render SVG overlays once per drawing (only for drawings that actually have evidences)
    svg_by_rel: dict[str, str] = {}
    if render_svg and ir_by_rel is not None:
        ev_dir = output_dir / "evidence"
        for rel_path, det in sorted(detections_by_rel.items()):
            raw_evs = det.get("evidences") or []
            if not raw_evs:
                continue
            ir = ir_by_rel.get(rel_path)
            if not ir:
                continue
            safe_stem = Path(rel_path).stem.replace(" ", "_")
            rev_tag = (file_by_rel.get(rel_path, {}).get("revision") or "R0").replace(" ", "")
            svg_path = ev_dir / f"{safe_stem}_{rev_tag}.svg"
            # Assign temporary labels for overlay boxes
            labeled = [dict(e, evidence_id=f"C{i}") for i, e in enumerate(raw_evs, start=1)]
            render_evidence_svg(ir, labeled, svg_path, title=f"{rel_path} ({len(raw_evs)} clues)")
            svg_by_rel[rel_path] = str(svg_path.resolve())

    # Expand drawing evidences to (1) direct component rows, (2) parent components of part drawings, (3) unlinked queue
    all_evidences: list[dict[str, Any]] = []
    evidences_by_comp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    ev_seq = 0

    def emit_evidence(
        raw_ev: dict[str, Any],
        f: dict[str, Any],
        det: dict[str, Any],
        comp_no: str | None,
        part_no: str | None,
    ) -> None:
        nonlocal ev_seq
        ev_seq += 1
        match_status, match_reason = evaluate_evidence(raw_ev, rule_config)
        ev_record = {
            "evidence_id": f"EV-{ev_seq:05d}",
            "component_no": comp_no,
            "part_no": part_no,
            "source_channel": raw_ev["source_channel"],
            "source_rel_path": f["rel_path"],
            "source_file_abs": f["abs_path"],
            "layer": raw_ev.get("layer") or "",
            "entity_handle": raw_ev.get("entity_handle") or "",
            "scale_label": (det.get("scale_info") or {}).get("scale_label") or "",
            "shape_type": raw_ev.get("shape_type") or "",
            "raw_text": raw_ev.get("raw_text") or "",
            "dim_summary": raw_ev.get("dim_summary") or "",
            "bbox": raw_ev.get("bbox"),
            "count_in_drawing": raw_ev.get("count_in_drawing") or 1,
            "dim_value_mm": raw_ev.get("dim_value_mm"),
            "dim_uncertainty_mm": raw_ev.get("dim_uncertainty_mm"),
            "dim_source": raw_ev.get("dim_source") or "",
            "metrics": raw_ev.get("metrics") or {},
            "force_needs_review": bool(raw_ev.get("force_needs_review")),
            "force_review_reason": raw_ev.get("force_review_reason"),
            "rule_match_status": match_status.value,
            "rule_reason": match_reason,
            "svg_abs_path": svg_by_rel.get(f["rel_path"]),
        }
        all_evidences.append(ev_record)
        if comp_no is not None:
            evidences_by_comp[comp_no.upper()].append(ev_record)

    for rel_path, det in sorted(detections_by_rel.items()):
        f = file_by_rel.get(rel_path)
        if not f:
            continue
        raw_evs = det.get("evidences") or []
        if not raw_evs:
            continue
        d_no_raw = f.get("drawing_no") or Path(rel_path).stem
        d_u = d_no_raw.upper()
        role = f["file_role"]

        if role == FileRole.COMPONENT_CAD.value:
            comp_display = comp_meta.get(d_u, {}).get("component_no") or d_no_raw
            for raw_ev in raw_evs:
                emit_evidence(raw_ev, f, det, comp_no=comp_display, part_no=None)
        elif role == FileRole.PART_CAD.value:
            parents = sorted(part_to_parents.get(d_u, set()))
            if parents:
                for p_comp_u in parents:
                    comp_display = comp_meta.get(p_comp_u, {}).get("component_no") or p_comp_u
                    for raw_ev in raw_evs:
                        emit_evidence(raw_ev, f, det, comp_no=comp_display, part_no=d_no_raw)
            else:
                for raw_ev in raw_evs:
                    emit_evidence(raw_ev, f, det, comp_no=None, part_no=d_no_raw)
        else:
            for raw_ev in raw_evs:
                emit_evidence(raw_ev, f, det, comp_no=None, part_no=None)

    # Index issues per component (direct component_no or via child part_no)
    issues_by_comp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    global_batch_issues: list[dict[str, Any]] = []
    for iss in issues:
        if iss.get("severity") == "低":
            continue
        c_no = iss.get("component_no")
        p_no = iss.get("part_no")
        attached = False
        if c_no:
            issues_by_comp[c_no.upper()].append(iss)
            attached = True
        if p_no and p_no.upper() in part_to_parents:
            for parent_c in part_to_parents[p_no.upper()]:
                issues_by_comp[parent_c].append(iss)
            attached = True
        if not attached and iss.get("issue_type") in ("Excel公式无缓存结果", "清单缺少构件零件关联"):
            global_batch_issues.append(iss)

    # Build final deduplicated component table with strict Section 06 grouping order:
    # 优先查图 > 待核 > 暂未发现
    components_out: list[dict[str, Any]] = []
    group_counts: Counter[str] = Counter()

    for c_u in sorted(comp_meta.keys()):
        cm = comp_meta[c_u]
        c_files = comp_cads.get(c_u, [])
        child_parts = sorted(comp_to_parts.get(c_u, set()))
        linked_part_files: list[str] = []
        unscanned_files: list[str] = []
        failed_or_partial_files: list[str] = []

        for cf in c_files:
            if cf["parse_status"] == "未抽样(待全量扫描)":
                unscanned_files.append(Path(cf["rel_path"]).name)
            elif cf["parse_status"] != ParseStatus.OK.value:
                failed_or_partial_files.append(f"{Path(cf['rel_path']).name}({cf['parse_status']})")
            if not cm.get("revision") and cf.get("revision"):
                cm["revision"] = cf["revision"]

        for p_u in child_parts:
            for pf in part_cads.get(p_u, []):
                linked_part_files.append(Path(pf["rel_path"]).name)
                if pf["parse_status"] == "未抽样(待全量扫描)":
                    unscanned_files.append(Path(pf["rel_path"]).name)
                elif pf["parse_status"] != ParseStatus.OK.value:
                    failed_or_partial_files.append(f"{Path(pf['rel_path']).name}({pf['parse_status']})")

        c_evs = evidences_by_comp.get(c_u, [])
        c_issues = issues_by_comp.get(c_u, [])

        unresolved: list[str] = []
        if not c_files:
            unresolved.append("缺构件原图")
        if len(c_files) > 1:
            unresolved.append(f"同号多版/多图({len(c_files)}份)待定有效版")
        if unscanned_files:
            unresolved.append(f"含未抽样图纸({len(unscanned_files)}张)")
        if failed_or_partial_files:
            unresolved.append("解析异常:" + ",".join(failed_or_partial_files[:3]))
        for iss in c_issues:
            tag = f"{iss['issue_type']}"
            if tag not in unresolved:
                unresolved.append(tag)

        has_exceeds = any(e["rule_match_status"] == RuleMatchStatus.EXCEEDS.value for e in c_evs)
        has_borderline_or_unconf = any(
            e["rule_match_status"] in (RuleMatchStatus.BORDERLINE.value, RuleMatchStatus.RULE_UNCONFIGURED.value)
            for e in c_evs
        )

        # Strict grouping order (Proposal Section 06)
        if has_exceeds:
            sys_group = SystemGroup.PRIORITY_REVIEW.value
            exceed_evs = [e for e in c_evs if e["rule_match_status"] == RuleMatchStatus.EXCEEDS.value]
            sources = sorted({e["part_no"] or "构件图" for e in exceed_evs})
            reason = f"命中超限线索 {len(exceed_evs)} 条（来源：{', '.join(sources[:5])}）"
            if unresolved:
                reason += f"；另存未结事项：{'、'.join(unresolved[:3])}"
        elif (not rule_confirmed) or has_borderline_or_unconf or unresolved or global_batch_issues:
            sys_group = SystemGroup.NEEDS_REVIEW.value
            reasons: list[str] = []
            if not rule_confirmed:
                reasons.append(f"临界值未确认(口径待核)，已采集线索 {len(c_evs)} 条")
            elif has_borderline_or_unconf:
                reasons.append("存在临界尺寸或口径待核线索")
            if unresolved:
                reasons.append("；".join(unresolved[:4]))
            if global_batch_issues and not reasons:
                reasons.append("批次存在待核清单异常")
            reason = "；".join(reasons)
        else:
            sys_group = SystemGroup.NOT_FOUND_YET.value
            reason = (
                f"资料齐全且已解析，规则已确认，全部 {len(c_evs)} 条线索均未超限（试点期仍须人工对照）"
                if c_evs
                else "资料齐全且已解析，规则已确认，未发现开口线索（试点期仍须人工对照）"
            )

        group_counts[sys_group] += 1

        # Build concise top evidence summary for estimator quick scan
        top_summary = ""
        if c_evs:
            # Sort by rule match priority then dim_value descending
            prio = {"超限线索": 0, "临界待核": 1, "口径待核": 2, "该项未超": 3}
            ranked = sorted(
                c_evs,
                key=lambda e: (prio.get(e["rule_match_status"], 9), -(e["dim_value_mm"] or 0.0)),
            )
            top_summary = " | ".join(
                f"[{(e['part_no'] or '构件图')}] {e['dim_summary'] or e['raw_text'] or e['shape_type']}"
                for e in ranked[:3]
            )

        components_out.append(
            {
                "component_no": cm["component_no"],
                "building_no": cm.get("building_no") or "",
                "revision": cm.get("revision") or (c_files[0].get("revision") if c_files else "") or "",
                "quantity": cm.get("quantity"),
                "system_group": sys_group,
                "manual_conclusion": "",
                "reason": reason,
                "evidence_count": len(c_evs),
                "top_evidence_summary": top_summary[:260],
                "component_cad_abs": c_files[0]["abs_path"] if c_files else None,
                "linked_part_files": sorted(set(linked_part_files)),
                "unresolved_items": unresolved,
            }
        )

    # Sort components for estimator workflow: 优先查图 -> 待核(有线索优先) -> 暂未发现
    group_order = {"优先查图": 0, "待核": 1, "暂未发现": 2}
    components_out.sort(key=lambda c: (group_order.get(c["system_group"], 9), -c["evidence_count"], c["component_no"]))

    # B-version consolidation: merge multi-channel/same-location evidences into per-opening records
    openings_out = consolidate_evidences_to_openings(
        evidences=all_evidences,
        components=components_out,
        bom_relations=bom_relations,
        bom_qty_semantics=inv_report["stats"].get("bom_qty_semantics"),
    )

    cad_total = sum(1 for f in files if f["file_ext"] in CAD_EXTENSIONS)
    cad_scanned = len(detections_by_rel)
    has_unresolved_items = bool(issues) or group_counts.get("待核", 0) > 0 or len(unlinked_cads) > 0

    return {
        "meta": {
            "batch_id": batch_id,
            "project_name": project_name,
            "input_dir": inv_report["stats"]["input_dir"],
            "rule_status": rule_config.get("status") or "UNCONFIGURED",
            "rule_confirmed": rule_confirmed,
            "rule_version": rule_version,
            "parser_backend": parser_backend,
            "algorithm_version": f"steel-opening-audit {__version__}",
            "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "has_unresolved_items": has_unresolved_items,
        },
        "stats": {
            "total_files": len(files),
            "cad_total_count": cad_total,
            "cad_scanned_count": cad_scanned,
            "component_total": len(components_out),
            "group_counts": dict(group_counts),
            "unlinked_queue_count": len(unlinked_cads),
            "evidence_total": len(all_evidences),
            "opening_total": len(openings_out),
            "opening_conflict_count": sum(1 for o in openings_out if o.get("dim_conflict")),
            "issue_total": len(issues),
            "bom_qty_semantics": inv_report["stats"].get("bom_qty_semantics"),
        },
        "components": components_out,
        "evidences": all_evidences,
        "openings": openings_out,
        "issues": issues,
        "files": files,
        "unlinked_cads": [{"rel_path": u["rel_path"], "drawing_no": u.get("drawing_no")} for u in unlinked_cads],
        # Preserve raw inventory + per-file detections so `rejudge` NEVER needs to re-parse CAD!
        "_cache_payload": {
            "inventory_report": inv_report,
            "detections_by_rel": detections_by_rel,
        },
    }


def _persist_batch_to_sqlite(batch_report: dict[str, Any], rule_config: dict[str, Any], db_path: Path) -> None:
    db.init_db(db_path)
    conn = db.connect_db(db_path)
    try:
        meta = batch_report["meta"]
        project_id = db.create_project(conn, meta["project_name"], meta["input_dir"])
        rule_id = db.create_rule_snapshot(
            conn,
            project_id=project_id,
            version_tag=str(meta.get("rule_version") or "UNCONFIGURED"),
            status="CONFIRMED" if meta["rule_confirmed"] else "UNCONFIGURED",
            rules_payload=rule_config,
            clause_source=(rule_config.get("contract_ref") or {}).get("clause_number"),
            approved_by=(rule_config.get("contract_ref") or {}).get("confirmed_by"),
        )
        batch_id = meta["batch_id"]
        conn.execute(
            """
            INSERT INTO batches(
                batch_id, project_id, rule_snapshot_id, parser_backend,
                parser_version, layer_template_version, status, started_at, finished_at, stats_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                project_id,
                rule_id,
                meta["parser_backend"],
                meta["algorithm_version"],
                "tekla-ac1015/default",
                "COMPLETED",
                db.utc_now_iso(),
                db.utc_now_iso(),
                json.dumps(batch_report["stats"], ensure_ascii=False),
            ),
        )

        file_id_by_rel: dict[str, str] = {}
        for f in batch_report["files"]:
            fid = db.new_id("fil")
            dedup_fid = file_id_by_rel.get(f["dedup_target_rel_path"]) if f.get("dedup_target_rel_path") else None
            conn.execute(
                """
                INSERT INTO source_files(
                    file_id, batch_id, rel_path, abs_path, file_ext, file_size,
                    sha256, file_role, drawing_no, revision, parse_status,
                    link_status, dedup_target_file_id, effective_basis
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fid,
                    batch_id,
                    f["rel_path"],
                    f["abs_path"],
                    f["file_ext"],
                    f["file_size"],
                    f["sha256"],
                    f["file_role"],
                    f.get("drawing_no"),
                    f.get("revision"),
                    f.get("parse_status") or "",
                    f.get("link_status") or "",
                    dedup_fid,
                    f.get("effective_basis") or "",
                ),
            )
            file_id_by_rel[f["rel_path"]] = fid

        for comp in batch_report["components"]:
            conn.execute(
                """
                INSERT INTO components(
                    component_id, batch_id, building_no, component_no, revision,
                    quantity, system_group, manual_conclusion, has_unresolved_issues
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    db.new_id("cmp"),
                    batch_id,
                    comp.get("building_no"),
                    comp["component_no"],
                    comp.get("revision"),
                    comp.get("quantity"),
                    comp["system_group"],
                    comp.get("manual_conclusion"),
                    1 if comp.get("unresolved_items") else 0,
                ),
            )

        for ev in batch_report["evidences"]:
            sfid = file_id_by_rel.get(ev["source_rel_path"])
            if not sfid:
                continue
            conn.execute(
                """
                INSERT INTO evidences(
                    evidence_id, batch_id, component_no, part_no, source_file_id,
                    layout_name, viewport_id, entity_handle, source_channel, raw_text,
                    geometry_json, bbox_json, dim_value_mm, dim_uncertainty_mm,
                    dim_source, rule_match_status, rule_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev["evidence_id"],
                    batch_id,
                    ev.get("component_no"),
                    ev.get("part_no"),
                    sfid,
                    "Model",
                    ev.get("scale_label"),
                    ev.get("entity_handle"),
                    ev.get("source_channel"),
                    ev.get("raw_text"),
                    json.dumps({"shape_type": ev.get("shape_type"), "metrics": ev.get("metrics")}, ensure_ascii=False),
                    json.dumps(ev.get("bbox")),
                    ev.get("dim_value_mm"),
                    ev.get("dim_uncertainty_mm"),
                    ev.get("dim_source"),
                    ev.get("rule_match_status"),
                    ev.get("rule_reason"),
                ),
            )

        for op in batch_report.get("openings") or []:
            conn.execute(
                """
                INSERT INTO openings(
                    opening_id, batch_id, component_no, part_no, target_type, target_no,
                    source_rel_path, shape_type, location_json, view_evidence_ids_json,
                    cross_view_evidence_ids_json, dim_value_mm, dim_uncertainty_mm,
                    dim_source, dim_conflict_json, metrics_json, count_in_part,
                    is_quantity_group, parts_per_component, batch_part_qty, component_qty,
                    location_verified, dim_verified, qty_verified, measurable_flag,
                    review_note, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    op["opening_id"],
                    batch_id,
                    op.get("component_no"),
                    op.get("part_no"),
                    op.get("target_type") or "component",
                    op.get("target_no") or "",
                    op.get("source_rel_path") or "",
                    op.get("shape_type") or "",
                    json.dumps(op.get("location") or {}, ensure_ascii=False),
                    json.dumps(op.get("view_evidence_ids") or [], ensure_ascii=False),
                    json.dumps(op.get("cross_view_evidence_ids") or [], ensure_ascii=False),
                    op.get("dim_value_mm"),
                    op.get("dim_uncertainty_mm"),
                    op.get("dim_source") or "",
                    json.dumps(op.get("dim_conflict"), ensure_ascii=False) if op.get("dim_conflict") else None,
                    json.dumps(op.get("metrics") or {}, ensure_ascii=False),
                    op.get("count_in_part") or 1,
                    1 if op.get("is_quantity_group") else 0,
                    op.get("parts_per_component"),
                    op.get("batch_part_qty"),
                    op.get("component_qty"),
                    1 if op.get("location_verified") else 0,
                    1 if op.get("dim_verified") else 0,
                    1 if op.get("qty_verified") else 0,
                    1 if op.get("measurable_flag") else 0,
                    op.get("review_note") or "",
                    op.get("status") or "ACTIVE",
                ),
            )

        for iss in batch_report["issues"]:
            conn.execute(
                """
                INSERT INTO issues(
                    issue_id, batch_id, issue_type, severity, scope_desc,
                    file_id, component_no, part_no, reason, suggested_action, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    db.new_id("iss"),
                    batch_id,
                    iss.get("issue_type") or "",
                    iss.get("severity") or "中",
                    iss.get("scope_desc") or "",
                    file_id_by_rel.get(iss.get("rel_path") or ""),
                    iss.get("component_no"),
                    iss.get("part_no"),
                    iss.get("reason") or "",
                    iss.get("suggested_action") or "",
                    iss.get("status") or "未解决",
                ),
            )

        conn.commit()
    finally:
        conn.close()


def run_audit_batch(
    input_dir: str | Path,
    output_dir: str | Path,
    rule_path: str | Path | None = None,
    backend: str = "auto",
    oda_path: str | Path | None = None,
    cache_dir: str | Path | None = None,
    limit: int | None = None,
    sample_components: list[str] | None = None,
    render_svg: bool = False,
    project_name: str = "默认项目",
    progress_cb: Any = None,
) -> dict[str, Any]:
    """执行 A/B 版完整找图扫描批次：只读盘点 -> 缓存抽取 -> 多通道检测 -> 两路汇总 -> SQLite + 6 表 Excel。"""
    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    cache_root = Path(cache_dir).resolve() if cache_dir else (Path("outputs") / "cache" / "cad_ir").resolve()

    if progress_cb:
        progress_cb("资料盘点", 0, 100, f"正在只读盘点资料与 Excel 清单：{Path(input_dir).name}")
    rule_config = load_rule_config(rule_path)
    inv_report = run_inventory(input_dir=input_dir)

    all_cad_files = [f for f in inv_report["files"] if f["file_ext"] in CAD_EXTENSIONS]
    selected_cads = all_cad_files

    if sample_components:
        target_comps = {c.strip().upper() for c in sample_components if c.strip()}
        target_parts: set[str] = set()
        for rel in inv_report["bom_relations"]:
            c_no = (rel.get("component_no") or "").upper()
            p_no = (rel.get("part_no") or "").upper()
            if c_no in target_comps and p_no:
                target_parts.add(p_no)
        allowed_nos = target_comps | target_parts
        selected_cads = [f for f in all_cad_files if (f.get("drawing_no") or "").upper() in allowed_nos]
    elif limit is not None and limit > 0:
        selected_cads = all_cad_files[:limit]

    ir_by_rel = extract_cad_files(
        selected_cads,
        cache_dir=cache_root,
        backend=backend,
        oda_path=oda_path,
        progress_cb=progress_cb,
    )

    if progress_cb:
        progress_cb("开口检测", len(ir_by_rel), max(len(ir_by_rel), 1), f"正在执行多通道开口检测与 B 版归并（{len(ir_by_rel)} 张图）")
    detections_by_rel = {rel: detect_drawing_evidences(ir) for rel, ir in ir_by_rel.items()}
    batch_id = db.new_id("batch")
    actual_backends = sorted({ir.get("backend") or backend for ir in ir_by_rel.values()}) if ir_by_rel else [backend]

    batch_report = _aggregate_and_judge(
        inv_report=inv_report,
        detections_by_rel=detections_by_rel,
        ir_by_rel=ir_by_rel if render_svg else None,
        rule_config=rule_config,
        batch_id=batch_id,
        project_name=project_name,
        parser_backend="+".join(actual_backends),
        output_dir=out,
        render_svg=render_svg,
    )

    # Write SQLite, Excel 5-sheet workbook, and full batch JSON (for rule-only rejudge!)
    db_path = out / "audit.sqlite"
    _persist_batch_to_sqlite(batch_report, rule_config, db_path)

    xlsx_path = out / f"构件找图底稿_{batch_id}.xlsx"
    link_info = export_audit_workbook(batch_report, xlsx_path)

    batch_report["artifacts"] = {
        "excel_workbook": link_info["excel_path"],
        "sqlite_db": str(db_path),
        "batch_json": str(out / "batch_result.json"),
        "link_validation": {
            "checked_links": link_info["checked_links"],
            "valid_links": link_info["valid_links"],
            "broken_links": link_info["broken_links"],
        },
    }
    (out / "batch_result.json").write_text(json.dumps(batch_report, ensure_ascii=False, indent=2), encoding="utf-8")
    if progress_cb:
        progress_cb("完成", 1, 1, f"扫描与导出完成（构件 {batch_report['stats']['component_total']}，线索 {batch_report['stats']['evidence_total']}）")
    return batch_report


def rejudge_batch(
    prev_batch_json: str | Path,
    new_rule_path: str | Path,
    output_dir: str | Path,
) -> dict[str, Any]:
    """方案第 02/09 节：规则变更时不重扫图纸，直接基于批次缓存重判并输出前后受影响构件对照。"""
    prev = json.loads(Path(prev_batch_json).read_text(encoding="utf-8"))
    cache_payload = prev.get("_cache_payload")
    if not cache_payload:
        raise ValueError("历史批次 JSON 缺少 _cache_payload，无法无重扫重判")

    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    new_rule = load_rule_config(new_rule_path)
    new_batch_id = db.new_id("rejudge")

    new_report = _aggregate_and_judge(
        inv_report=cache_payload["inventory_report"],
        detections_by_rel=cache_payload["detections_by_rel"],
        ir_by_rel=None,
        rule_config=new_rule,
        batch_id=new_batch_id,
        project_name=prev["meta"]["project_name"],
        parser_backend=prev["meta"]["parser_backend"] + " (cache-rejudge)",
        output_dir=out,
        render_svg=False,
    )

    prev_groups = {c["component_no"]: c["system_group"] for c in prev["components"]}
    diff_rows = []
    for c in new_report["components"]:
        old_g = prev_groups.get(c["component_no"])
        new_g = c["system_group"]
        if old_g != new_g:
            diff_rows.append(
                {
                    "component_no": c["component_no"],
                    "prev_group": old_g,
                    "new_group": new_g,
                    "reviewer": "规则变更重判",
                    "reason": f"规则由 {prev['meta']['rule_version']} 变更为 {new_report['meta']['rule_version']}：{c['reason']}",
                }
            )
    new_report["rule_change_diff"] = diff_rows
    new_report["stats"]["affected_components_count"] = len(diff_rows)

    db_path = out / "audit.sqlite"
    _persist_batch_to_sqlite(new_report, new_rule, db_path)
    xlsx_path = out / f"构件找图底稿_{new_batch_id}.xlsx"
    link_info = export_audit_workbook(new_report, xlsx_path)

    new_report["artifacts"] = {
        "excel_workbook": link_info["excel_path"],
        "sqlite_db": str(db_path),
        "batch_json": str(out / "batch_result.json"),
        "link_validation": {
            "checked_links": link_info["checked_links"],
            "valid_links": link_info["valid_links"],
            "broken_links": link_info["broken_links"],
        },
    }
    (out / "batch_result.json").write_text(json.dumps(new_report, ensure_ascii=False, indent=2), encoding="utf-8")
    return new_report
