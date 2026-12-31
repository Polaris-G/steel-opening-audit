"""方案第 07 节：A 版 5 表可追溯 Excel 找图底稿导出器（含相对超链接与链接校验）。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


def _make_rel_link(target_abs: str | Path | None, base_dir: Path) -> str | None:
    if not target_abs:
        return None
    target = Path(target_abs).resolve()
    try:
        rel = os.path.relpath(str(target), start=str(base_dir.resolve()))
        return Path(rel).as_posix()
    except ValueError:
        return str(target)


def export_audit_workbook(
    batch_report: dict[str, Any],
    xlsx_path: str | Path,
) -> dict[str, Any]:
    """按方案第 07 节规范导出 5 张工作表 Excel 底稿，并校验全部生成链接。"""
    out_path = Path(xlsx_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    base_dir = out_path.parent

    wb = openpyxl.Workbook()

    title_font = Font(bold=True, size=11, color="9C0006")
    title_fill = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
    ok_banner_font = Font(bold=True, size=11, color="006100")
    ok_banner_fill = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    link_font = Font(color="0563C1", underline="single")

    group_fills = {
        "优先查图": PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid"),
        "待核": PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid"),
        "暂未发现": PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid"),
        "待关联": PatternFill(start_color="EDEDED", end_color="EDEDED", fill_type="solid"),
    }

    meta = batch_report["meta"]
    rule_confirmed = bool(meta.get("rule_confirmed"))
    has_unresolved = bool(meta.get("has_unresolved_items"))
    banner_parts: list[str] = [f"批次：{meta['batch_id']} | 项目：{meta['project_name']}"]
    if not rule_confirmed:
        banner_parts.append("【仅查找线索，临界值未确认】")
    else:
        banner_parts.append(f"【规则已确认：{meta.get('rule_version') or '已配置'}】")
    if has_unresolved:
        banner_parts.append("【状态：复核中（含未结事项）】")
    else:
        banner_parts.append("【状态：待人工复核确认】")
    banner_text = " ".join(banner_parts)

    checked_links = 0
    valid_links = 0
    broken_links: list[str] = []

    def set_link_cell(ws: Any, row_idx: int, col_idx: int, label: str, target_abs: str | None) -> None:
        nonlocal checked_links, valid_links
        cell = ws.cell(row_idx, col_idx)
        if not target_abs:
            cell.value = "（缺失/未生成）"
            return
        rel = _make_rel_link(target_abs, base_dir)
        cell.value = label
        if rel:
            cell.hyperlink = rel
            cell.font = link_font
            checked_links += 1
            resolved = (base_dir / rel).resolve() if not Path(rel).is_absolute() else Path(rel)
            if resolved.is_file():
                valid_links += 1
            else:
                broken_links.append(rel)

    def style_header_row(ws: Any, row_idx: int, headers: list[str]) -> None:
        for c_idx, text in enumerate(headers, start=1):
            cell = ws.cell(row_idx, c_idx, text)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    # =========================================================================
    # Sheet 1: 01_构件找图清单
    # =========================================================================
    ws1 = wb.active
    ws1.title = "01_构件找图清单"
    headers1 = [
        "楼号/区域",
        "构件号",
        "数量",
        "版次",
        "系统分组",
        "人工结论(1确认/2待核/3未见超限)",
        "命中或待核理由",
        "线索数",
        "代表线索摘要",
        "原图链接",
        "关联零件图",
        "未结事项",
    ]
    ws1.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(headers1))
    b1 = ws1.cell(1, 1, banner_text)
    b1.font = title_font if (not rule_confirmed or has_unresolved) else ok_banner_font
    b1.fill = title_fill if (not rule_confirmed or has_unresolved) else ok_banner_fill
    b1.alignment = Alignment(horizontal="left", vertical="center")
    ws1.row_dimensions[1].height = 24
    style_header_row(ws1, 2, headers1)
    ws1.freeze_panes = "A3"

    for idx, comp in enumerate(batch_report["components"], start=3):
        ws1.cell(idx, 1, comp.get("building_no") or "")
        ws1.cell(idx, 2, comp["component_no"])
        ws1.cell(idx, 3, comp.get("quantity") if comp.get("quantity") is not None else "")
        ws1.cell(idx, 4, comp.get("revision") or "")
        grp_cell = ws1.cell(idx, 5, comp["system_group"])
        if comp["system_group"] in group_fills:
            grp_cell.fill = group_fills[comp["system_group"]]
        ws1.cell(idx, 6, comp.get("manual_conclusion") or "")
        ws1.cell(idx, 7, comp.get("reason") or "")
        ws1.cell(idx, 8, comp.get("evidence_count", 0))
        ws1.cell(idx, 9, comp.get("top_evidence_summary") or "")
        set_link_cell(
            ws1,
            idx,
            10,
            f"打开原图({Path(comp['component_cad_abs']).name})" if comp.get("component_cad_abs") else "缺构件图",
            comp.get("component_cad_abs"),
        )
        ws1.cell(idx, 11, ", ".join(comp.get("linked_part_files") or [])[:200])
        ws1.cell(idx, 12, "；".join(comp.get("unresolved_items") or []))

    # =========================================================================
    # Sheet 2: 02_证据明细
    # =========================================================================
    ws2 = wb.create_sheet("02_证据明细")
    headers2 = [
        "证据号",
        "所属构件",
        "来源零件号",
        "线索通道",
        "源文件链接",
        "图层",
        "视图比例",
        "形状类型",
        "标注原文",
        "图面位置(bbox)",
        "数量",
        "代表尺寸(mm/mm²)",
        "不确定度",
        "尺寸来源",
        "规则判定",
        "判定理由",
        "证据叠加图(SVG)",
    ]
    style_header_row(ws2, 1, headers2)
    ws2.freeze_panes = "A2"

    for idx, ev in enumerate(batch_report["evidences"], start=2):
        ws2.cell(idx, 1, ev["evidence_id"])
        ws2.cell(idx, 2, ev.get("component_no") or "（待关联）")
        ws2.cell(idx, 3, ev.get("part_no") or "")
        ws2.cell(idx, 4, ev.get("source_channel") or "")
        set_link_cell(
            ws2,
            idx,
            5,
            Path(ev["source_file_abs"]).name if ev.get("source_file_abs") else (ev.get("source_rel_path") or ""),
            ev.get("source_file_abs"),
        )
        ws2.cell(idx, 6, ev.get("layer") or "")
        ws2.cell(idx, 7, ev.get("scale_label") or "")
        ws2.cell(idx, 8, ev.get("shape_type") or "")
        ws2.cell(idx, 9, ev.get("raw_text") or ev.get("dim_summary") or "")
        ws2.cell(idx, 10, json.dumps(ev.get("bbox")) if ev.get("bbox") else "")
        ws2.cell(idx, 11, ev.get("count_in_drawing") or 1)
        ws2.cell(idx, 12, ev.get("dim_value_mm") if ev.get("dim_value_mm") is not None else "")
        ws2.cell(idx, 13, ev.get("dim_uncertainty_mm") if ev.get("dim_uncertainty_mm") is not None else "")
        ws2.cell(idx, 14, ev.get("dim_source") or "")
        ws2.cell(idx, 15, ev.get("rule_match_status") or "")
        ws2.cell(idx, 16, ev.get("rule_reason") or "")
        set_link_cell(
            ws2,
            idx,
            17,
            Path(ev["svg_abs_path"]).name if ev.get("svg_abs_path") else "未生成",
            ev.get("svg_abs_path"),
        )

    # =========================================================================
    # Sheet 3: 03_待核与缺图
    # =========================================================================
    ws3 = wb.create_sheet("03_待核与缺图")
    headers3 = ["异常类型", "严重度", "影响范围", "构件号", "零件号", "源文件", "原因", "建议补充项", "处理人", "解决状态"]
    style_header_row(ws3, 1, headers3)
    ws3.freeze_panes = "A2"

    for idx, iss in enumerate(batch_report["issues"], start=2):
        ws3.cell(idx, 1, iss.get("issue_type") or "")
        ws3.cell(idx, 2, iss.get("severity") or "")
        ws3.cell(idx, 3, iss.get("scope_desc") or "")
        ws3.cell(idx, 4, iss.get("component_no") or "")
        ws3.cell(idx, 5, iss.get("part_no") or "")
        ws3.cell(idx, 6, iss.get("rel_path") or "")
        ws3.cell(idx, 7, iss.get("reason") or "")
        ws3.cell(idx, 8, iss.get("suggested_action") or "")
        ws3.cell(idx, 9, iss.get("handler") or "")
        ws3.cell(idx, 10, iss.get("status") or "未解决")

    # =========================================================================
    # Sheet 4: 04_全量文件
    # =========================================================================
    ws4 = wb.create_sheet("04_全量文件")
    headers4 = [
        "相对路径",
        "原文件链接",
        "扩展名",
        "文件指纹(SHA-256前16位)",
        "文件角色",
        "图号/编号",
        "版次",
        "解析状态",
        "关联状态",
        "去重去向",
        "有效版依据",
    ]
    style_header_row(ws4, 1, headers4)
    ws4.freeze_panes = "A2"

    for idx, f in enumerate(batch_report["files"], start=2):
        ws4.cell(idx, 1, f["rel_path"])
        set_link_cell(ws4, idx, 2, Path(f["abs_path"]).name, f["abs_path"])
        ws4.cell(idx, 3, f["file_ext"])
        ws4.cell(idx, 4, f["sha256"][:16])
        ws4.cell(idx, 5, f["file_role"])
        ws4.cell(idx, 6, f.get("drawing_no") or "")
        ws4.cell(idx, 7, f.get("revision") or "")
        ws4.cell(idx, 8, f.get("parse_status") or "")
        ws4.cell(idx, 9, f.get("link_status") or "")
        ws4.cell(idx, 10, f.get("dedup_target_rel_path") or "")
        ws4.cell(idx, 11, f.get("effective_basis") or "")

    # =========================================================================
    # Sheet 5: 05_批次与审核
    # =========================================================================
    ws5 = wb.create_sheet("05_批次与审核")
    style_header_row(ws5, 1, ["项目/统计字段", "数值/内容"])
    stats = batch_report["stats"]
    link_summary = f"{valid_links}/{checked_links} 有效（断链 {len(broken_links)}）"
    summary_rows = [
        ("底稿状态提示", banner_text),
        ("批次号", meta["batch_id"]),
        ("项目名称", meta["project_name"]),
        ("原始输入目录（只读）", meta["input_dir"]),
        ("合同规则状态", meta["rule_status"]),
        ("合同规则版本", meta.get("rule_version") or "未配置"),
        ("解析后端", meta["parser_backend"]),
        ("算法版本", meta["algorithm_version"]),
        ("运行时间", meta["finished_at"]),
        ("全量输入文件数", stats["total_files"]),
        ("本次已解析图纸数 / 总图纸数", f"{stats['cad_scanned_count']} / {stats['cad_total_count']}"),
        ("有效构件总数（去重）", stats["component_total"]),
        ("  - 优先查图", stats["group_counts"].get("优先查图", 0)),
        ("  - 待核", stats["group_counts"].get("待核", 0)),
        ("  - 暂未发现", stats["group_counts"].get("暂未发现", 0)),
        ("独立异常队列：待关联零件/图纸数", stats["unlinked_queue_count"]),
        ("证据总条数（展开至所属构件）", stats["evidence_total"]),
        ("B 版逐处开口归并总数（活跃）", sum(1 for o in (batch_report.get("openings") or []) if o.get("status", "ACTIVE") == "ACTIVE")),
        ("待核与异常总条数", stats["issue_total"]),
        ("清单数量层级校核结论", stats.get("bom_qty_semantics") or "待确认"),
        ("导出相对链接逐条校验结果", link_summary),
    ]
    for r_i, (k, v) in enumerate(summary_rows, start=2):
        ws5.cell(r_i, 1, k)
        ws5.cell(r_i, 2, v)

    # Append rule-change / review-history section if present
    diff_rows = batch_report.get("rule_change_diff") or []
    start_row = len(summary_rows) + 4
    ws5.cell(start_row, 1, "规则变更前后受影响构件对照 / 审核记录").font = Font(bold=True)
    style_header_row(ws5, start_row + 1, ["构件号", "变更前分组", "变更后分组", "审核人", "变更/审核理由"])
    for offset, d in enumerate(diff_rows, start=start_row + 2):
        ws5.cell(offset, 1, d.get("component_no") or "")
        ws5.cell(offset, 2, d.get("prev_group") or "")
        ws5.cell(offset, 3, d.get("new_group") or "")
        ws5.cell(offset, 4, d.get("reviewer") or "系统重判")
        ws5.cell(offset, 5, d.get("reason") or "")

    # =========================================================================
    # Sheet 6: 06_B版逐处开口清单 (Scheme Section 08)
    # =========================================================================
    sheets_to_fit = [ws1, ws2, ws3, ws4, ws5]
    openings = batch_report.get("openings")
    if openings is not None:
        ws6 = wb.create_sheet("06_B版逐处开口清单")
        headers6 = [
            "开口编号",
            "所属构件",
            "作用零件",
            "来源图纸",
            "形状类型",
            "归并证据号",
            "跨视图对应证据",
            "每件开口数",
            "是否数量组",
            "推算每构件零件数",
            "清单批次零件数",
            "构件数量",
            "代表尺寸(mm/mm²)",
            "不确定度",
            "尺寸来源",
            "标注与几何冲突明细",
            "图面位置(bbox)",
            "已定位",
            "尺寸已核",
            "数量已核",
            "纳入计量",
            "逐处终审理由",
            "记录状态",
        ]
        style_header_row(ws6, 1, headers6)
        ws6.freeze_panes = "A2"
        for idx, op in enumerate(openings, start=2):
            ws6.cell(idx, 1, op.get("opening_id") or "")
            ws6.cell(idx, 2, op.get("component_no") or "（待关联）")
            ws6.cell(idx, 3, op.get("part_no") or "构件装配面")
            ws6.cell(idx, 4, op.get("source_rel_path") or "")
            ws6.cell(idx, 5, op.get("shape_type") or "")
            ws6.cell(idx, 6, ", ".join(op.get("view_evidence_ids") or []))
            ws6.cell(idx, 7, ", ".join(op.get("cross_view_evidence_ids") or []))
            ws6.cell(idx, 8, op.get("count_in_part") or 1)
            ws6.cell(idx, 9, "是(数量组)" if op.get("is_quantity_group") else "否")
            ws6.cell(idx, 10, op.get("parts_per_component") if op.get("parts_per_component") is not None else "")
            ws6.cell(idx, 11, op.get("batch_part_qty") if op.get("batch_part_qty") is not None else "")
            ws6.cell(idx, 12, op.get("component_qty") if op.get("component_qty") is not None else "")
            ws6.cell(idx, 13, op.get("dim_value_mm") if op.get("dim_value_mm") is not None else "")
            ws6.cell(idx, 14, op.get("dim_uncertainty_mm") if op.get("dim_uncertainty_mm") is not None else "")
            ws6.cell(idx, 15, op.get("dim_source") or "")
            ws6.cell(idx, 16, json.dumps(op["dim_conflict"], ensure_ascii=False) if op.get("dim_conflict") else "")
            loc = op.get("location") or {}
            ws6.cell(idx, 17, json.dumps(loc.get("bbox")) if loc.get("bbox") else "")
            ws6.cell(idx, 18, "是" if op.get("location_verified") else "否")
            ws6.cell(idx, 19, "是" if op.get("dim_verified") else "否")
            ws6.cell(idx, 20, "是" if op.get("qty_verified") else "否")
            ws6.cell(idx, 21, "是" if op.get("measurable_flag") else "否")
            ws6.cell(idx, 22, op.get("review_note") or "")
            ws6.cell(idx, 23, op.get("status") or "ACTIVE")
        sheets_to_fit.append(ws6)

    # Auto-fit columns cleanly (use get_column_letter so merged Row 1 banner cells don't fail)
    for ws in sheets_to_fit:
        for col_idx, col in enumerate(ws.columns, start=1):
            col_letter = get_column_letter(col_idx)
            max_len = 0
            for cell in col:
                if cell.row == 1 and ws is ws1:
                    continue
                val_len = len(str(cell.value or ""))
                if val_len > max_len:
                    max_len = val_len
            ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 46)

    wb.save(str(out_path))
    wb.close()

    return {
        "excel_path": str(out_path),
        "checked_links": checked_links,
        "valid_links": valid_links,
        "broken_links": broken_links,
    }
