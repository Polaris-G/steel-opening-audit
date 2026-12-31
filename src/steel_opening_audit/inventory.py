"""第一步核心工具 1：原始资料盘点、SHA-256 去重与 Excel 清单关联核对（只读输入目录）。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

from . import db
from .models import (
    BomRelationRecord,
    ExcelFileSummary,
    ExcelSheetSummary,
    FileRole,
    InventoryIssue,
    IssueType,
    ParseStatus,
    ScannedFileRecord,
)

CAD_EXTENSIONS = {".dwg", ".dxf"}
EXCEL_EXTENSIONS = {".xlsx", ".xlsm", ".xls"}

DWG_VERSION_MAP = {
    "AC1009": "R11/R12",
    "AC1012": "R13",
    "AC1014": "R14",
    "AC1015": "AutoCAD 2000/2002",
    "AC1018": "AutoCAD 2004/2005/2006",
    "AC1021": "AutoCAD 2007/2008/2009",
    "AC1024": "AutoCAD 2010/2011/2012",
    "AC1027": "AutoCAD 2013-2017",
    "AC1032": "AutoCAD 2018-2026",
}

REV_PATTERN = re.compile(
    r"(?:^|[_\-\s(（])(?P<rev>(?:R|REV|V|版)[0-9A-Za-z]+)(?:[)）]?)$",
    re.IGNORECASE,
)

COMPONENT_FOLDER_HINTS = ("构件", "装配", "assembly", "component", "gj")
PART_FOLDER_HINTS = ("零件", "板件", "part", "plate", "lj")

HEADER_KEYWORD_MAP: dict[str, tuple[str, ...]] = {
    "building_no": ("楼号", "区域", "分包", "单体", "区段", "building"),
    "component_mark": ("原构件号", "构件名称", "所属构件", "构件号"),
    "component_full_code": ("构件编号", "主构件", "assembly", "component"),
    "part_no": ("零件编码", "零件号", "零件编号", "零件名称", "板件号", "子件号", "part"),
    "revision": ("版次", "版本", "rev", "revision"),
    "qty_per_component": ("单件数", "每构件数", "单构件数量", "单件数量", "qty_per"),
    "total_qty": ("总数量", "合计数量", "总数", "数量", "件数", "qty", "quantity"),
    "spec": ("规格", "截面", "spec", "profile"),
    "thickness": ("板厚", "厚度", "thickness"),
    "weight": ("单重", "总重", "净重", "毛重", "重量", "weight"),
    "drawing_refs": ("图纸", "图号", "drawing"),
}

CAD_REF_RE = re.compile(r"([A-Za-z0-9_\-\u4e00-\u9fff]+)\.(?:dwg|dxf)", re.IGNORECASE)


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def read_dwg_header_version(path: Path) -> str | None:
    try:
        with path.open("rb") as f:
            head = f.read(6)
        code = head.decode("ascii", errors="ignore").strip()
        if code.startswith("AC10"):
            label = DWG_VERSION_MAP.get(code)
            return f"{code} ({label})" if label else code
        return f"UNKNOWN_HEADER({head.hex()})"
    except OSError:
        return None


def parse_cad_filename_hints(rel_path: Path) -> tuple[str, str | None, str | None, list[str]]:
    """保守地从目录与文件名提取候选角色、图号/编号与版次（不做强行归属）。"""
    notes: list[str] = []
    stem = rel_path.stem.strip()
    revision: str | None = None
    drawing_no = stem

    rev_match = REV_PATTERN.search(stem)
    if rev_match:
        revision = rev_match.group("rev").upper()
        drawing_no = stem[: rev_match.start()].strip("_- （()）") or stem

    # Remove trailing descriptive suffix after orphan/test markers only if clearly separated
    lower_parts = [p.lower() for p in rel_path.parts[:-1]]
    role = FileRole.UNKNOWN_CAD.value
    if any(any(h in p for h in COMPONENT_FOLDER_HINTS) for p in lower_parts):
        role = FileRole.COMPONENT_CAD.value
    elif any(any(h in p for h in PART_FOLDER_HINTS) for p in lower_parts):
        role = FileRole.PART_CAD.value
    else:
        # Conservative prefix heuristic, explicitly noted as filename-inferred
        upper_no = drawing_no.upper()
        if re.match(r"^(?:P|PL|LJ)\d+", upper_no):
            role = FileRole.PART_CAD.value
            notes.append("角色按文件名前缀候选推断，需结合图签与清单确认")
        elif re.match(r"^(?:G|GL|GZ|GJ|KL|KJ|Z|L)\d+", upper_no):
            role = FileRole.COMPONENT_CAD.value
            notes.append("角色按文件名前缀候选推断，需结合图签与清单确认")
        else:
            notes.append("未识别构件图/零件图角色，待结合图签核实")

    # Normalize base drawing no for orphan marker suffix like P99_orphan -> keep P99 as candidate
    base_token = re.split(r"[\s]+", drawing_no)[0]
    if "_" in base_token and re.match(r"^[A-Za-z]+\d+_", base_token):
        candidate = base_token.split("_", 1)[0]
        notes.append(f"文件名含附加后缀，候选编号取 {candidate}")
        drawing_no = candidate

    return role, drawing_no or None, revision, notes


def _build_merged_lookup(ws: openpyxl.worksheet.worksheet.Worksheet) -> dict[tuple[int, int], Any]:
    lookup: dict[tuple[int, int], Any] = {}
    for cell_range in ws.merged_cells.ranges:
        top_left_val = ws.cell(cell_range.min_row, cell_range.min_col).value
        for r in range(cell_range.min_row, cell_range.max_row + 1):
            for c in range(cell_range.min_col, cell_range.max_col + 1):
                lookup[(r, c)] = top_left_val
    return lookup


def _cell_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val).strip()


def _match_header_field(header_text: str) -> str | None:
    norm = re.sub(r"\s+", "", header_text).lower()
    if not norm:
        return None
    # Match specific columns before generic ones (e.g. 单构件数量 before 数量)
    ordered_keys = (
        "building_no",
        "component_mark",
        "component_full_code",
        "part_no",
        "revision",
        "qty_per_component",
        "total_qty",
        "spec",
        "thickness",
        "weight",
        "drawing_refs",
    )
    for field_name in ordered_keys:
        for kw in HEADER_KEYWORD_MAP[field_name]:
            if kw in norm:
                return field_name
    return None


def inspect_excel_file(
    path: Path,
    rel_path_str: str,
    sha256: str,
) -> tuple[ExcelFileSummary, list[BomRelationRecord], list[InventoryIssue]]:
    """只读检查 Excel 清单：多表、合并表头、前导零、无缓存公式及构件-零件关联。"""
    issues: list[InventoryIssue] = []
    relations: list[BomRelationRecord] = []

    if path.suffix.lower() == ".xls":
        summary = ExcelFileSummary(
            rel_path=rel_path_str,
            sha256=sha256,
            status=ParseStatus.UNSUPPORTED.value,
            error="旧版 .xls 格式暂不直接解析，请另存副本为 .xlsx 后放入处理目录（保留原文件只读）",
        )
        issues.append(
            InventoryIssue(
                issue_type=IssueType.CAD_PARSE_FAILED.value,
                severity="高",
                scope_desc=rel_path_str,
                reason="Excel 为旧版 .xls 二进制格式，openpyxl 不直接支持",
                suggested_action="使用 Excel 另存副本为 .xlsx，不修改原文件",
                rel_path=rel_path_str,
            )
        )
        return summary, relations, issues

    wb_formula = None
    wb_value = None
    try:
        wb_formula = openpyxl.load_workbook(str(path), data_only=False)
        wb_value = openpyxl.load_workbook(str(path), data_only=True)
    except Exception as exc:
        summary = ExcelFileSummary(
            rel_path=rel_path_str,
            sha256=sha256,
            status=ParseStatus.FAILED.value,
            error=f"{type(exc).__name__}: {exc}",
        )
        issues.append(
            InventoryIssue(
                issue_type=IssueType.CAD_PARSE_FAILED.value,
                severity="高",
                scope_desc=rel_path_str,
                reason=f"无法读取 Excel 清单: {exc}",
                suggested_action="检查文件是否损坏或加密，导出未加密副本后重试",
                rel_path=rel_path_str,
            )
        )
        return summary, relations, issues

    sheets_out: list[ExcelSheetSummary] = []
    try:
        for sheet_name in wb_formula.sheetnames:
            ws_f = wb_formula[sheet_name]
            ws_v = wb_value[sheet_name]
            merged_ranges = [str(r) for r in ws_f.merged_cells.ranges]
            merged_lookup = _build_merged_lookup(ws_v)

            max_row = ws_f.max_row or 0
            max_col = ws_f.max_column or 0

            # Detect header row within first 15 rows
            best_row_idx: int | None = None
            best_cols: dict[str, int] = {}
            best_headers: list[str] = []
            scan_limit = min(max_row, 15)
            for r_idx in range(1, scan_limit + 1):
                row_headers: list[str] = []
                detected: dict[str, int] = {}
                for c_idx in range(1, max_col + 1):
                    val = ws_v.cell(r_idx, c_idx).value
                    if val is None and (r_idx, c_idx) in merged_lookup:
                        val = merged_lookup[(r_idx, c_idx)]
                    text = _cell_text(val)
                    # Combine with parent merged row above if this looks like a sub-header
                    if r_idx > 1:
                        above = ws_v.cell(r_idx - 1, c_idx).value
                        if above is None and (r_idx - 1, c_idx) in merged_lookup:
                            above = merged_lookup[(r_idx - 1, c_idx)]
                        above_text = _cell_text(above)
                        if above_text and text and above_text != text and len(above_text) <= 16:
                            combined = f"{above_text}/{text}"
                        else:
                            combined = text or above_text
                    else:
                        combined = text
                    row_headers.append(combined)
                    field_key = _match_header_field(text) or _match_header_field(combined)
                    if field_key and field_key not in detected:
                        detected[field_key] = c_idx
                if len(detected) > len(best_cols) and len(detected) >= 2:
                    best_row_idx = r_idx
                    best_cols = detected
                    best_headers = row_headers

            formula_total = 0
            formula_missing_cache: list[str] = []
            leading_zero_samples: list[str] = []
            rel_count = 0

            for r_idx in range(1, max_row + 1):
                for c_idx in range(1, max_col + 1):
                    f_cell = ws_f.cell(r_idx, c_idx)
                    v_cell = ws_v.cell(r_idx, c_idx)
                    if isinstance(f_cell.value, str) and f_cell.value.startswith("="):
                        formula_total += 1
                        if v_cell.value is None:
                            formula_missing_cache.append(f"{sheet_name}!{f_cell.coordinate}")
                    elif isinstance(v_cell.value, str):
                        s = v_cell.value.strip()
                        if re.fullmatch(r"0\d+", s) and len(leading_zero_samples) < 10:
                            leading_zero_samples.append(f"{sheet_name}!{v_cell.coordinate}={s}")

            if formula_missing_cache:
                issues.append(
                    InventoryIssue(
                        issue_type=IssueType.EXCEL_FORMULA_NO_CACHE.value,
                        severity="中",
                        scope_desc=f"{rel_path_str} :: {sheet_name}",
                        reason=f"发现 {len(formula_missing_cache)} 个公式单元格缺少缓存计算结果（示例: {', '.join(formula_missing_cache[:5])}）",
                        suggested_action="用 Excel 打开清单触发重算并另存副本，或在导入时对相关数值标为待核",
                        rel_path=rel_path_str,
                    )
                )

            has_comp_col = "component_mark" in best_cols or "component_full_code" in best_cols
            if best_row_idx is not None and (has_comp_col or "part_no" in best_cols):
                for r_idx in range(best_row_idx + 1, max_row + 1):
                    def _get_col(field_name: str) -> str | None:
                        col = best_cols.get(field_name)
                        if not col:
                            return None
                        raw_v = ws_v.cell(r_idx, col).value
                        if raw_v is None and (r_idx, col) in merged_lookup:
                            raw_v = merged_lookup[(r_idx, col)]
                        t = _cell_text(raw_v)
                        return t or None

                    comp_mark = _get_col("component_mark")
                    comp_full = _get_col("component_full_code")
                    comp_no = comp_mark or comp_full
                    part_no = _get_col("part_no")
                    if not comp_no and not part_no:
                        continue
                    # Skip summary rows like 合计/总计
                    if (comp_no and any(k in comp_no for k in ("合计", "总计", "小计"))) or (
                        part_no and any(k in part_no for k in ("合计", "总计", "小计"))
                    ):
                        continue
                    raw_refs = _get_col("drawing_refs") or ""
                    declared_cads = [m.group(1).strip() for m in CAD_REF_RE.finditer(raw_refs)]
                    relations.append(
                        BomRelationRecord(
                            component_no=comp_no,
                            part_no=part_no,
                            qty_per_component=_get_col("qty_per_component"),
                            total_qty=_get_col("total_qty"),
                            building_no=_get_col("building_no"),
                            revision=_get_col("revision"),
                            source_file=rel_path_str,
                            source_sheet=sheet_name,
                            source_row=r_idx,
                            full_component_code=comp_full if comp_full and comp_full != comp_no else None,
                            spec=_get_col("spec"),
                            declared_cad_files=declared_cads,
                        )
                    )
                    rel_count += 1

            sheets_out.append(
                ExcelSheetSummary(
                    sheet_name=sheet_name,
                    max_row=max_row,
                    max_col=max_col,
                    merged_ranges=merged_ranges,
                    header_row_idx=best_row_idx,
                    headers=best_headers,
                    detected_columns=best_cols,
                    formula_cells_total=formula_total,
                    formula_cells_missing_cache=formula_missing_cache,
                    leading_zero_samples=leading_zero_samples,
                    relation_rows_extracted=rel_count,
                )
            )
    finally:
        if wb_formula is not None:
            wb_formula.close()
        if wb_value is not None:
            wb_value.close()

    return (
        ExcelFileSummary(
            rel_path=rel_path_str,
            sha256=sha256,
            status=ParseStatus.OK.value,
            sheets=sheets_out,
        ),
        relations,
        issues,
    )


def run_inventory(
    input_dir: str | Path,
    output_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    project_name: str = "默认项目",
) -> dict[str, Any]:
    """对输入目录执行严格只读盘点，输出统计、全量文件、Excel 结构与待核异常。"""
    root = Path(input_dir).resolve()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"输入目录不存在或不是文件夹: {root}")

    files: list[ScannedFileRecord] = []
    excel_summaries: list[ExcelFileSummary] = []
    bom_relations: list[BomRelationRecord] = []
    issues: list[InventoryIssue] = []

    seen_sha256: dict[str, str] = {}
    cad_by_drawing_no: dict[str, list[ScannedFileRecord]] = defaultdict(list)

    # Detect special batch folders (e.g. 取消加工 / 甲方制作 / 变更联系单)
    canceled_folders: set[str] = set()
    change_order_folders: set[str] = set()
    check_dirs = [root] + [p for p in root.rglob("*") if p.is_dir()]
    for d in check_dirs:
        dname = d.name
        rel_d = "." if d == root else d.relative_to(root).as_posix()
        if any(k in dname for k in ("取消加工", "甲方制作", "作废")):
            canceled_folders.add(rel_d)
            issues.append(
                InventoryIssue(
                    issue_type=IssueType.CANCELED_OR_OWNER_BATCH.value,
                    severity="高",
                    scope_desc=dname,
                    reason=f"目录「{dname}」含取消加工/甲方制作标识，严禁未经核实直接计入加工结算范围",
                    suggested_action="与原下发批次核对扣减或剔除清单，确认结算边界后再纳入汇总",
                )
            )
        if any(k in dname for k in ("变更联系单", "变更单", "设计变更")):
            change_order_folders.add(rel_d)
            issues.append(
                InventoryIssue(
                    issue_type=IssueType.CHANGE_ORDER_BATCH.value,
                    severity="中",
                    scope_desc=dname,
                    reason=f"目录「{dname}」为变更联系单批次，图签版次可能仍标 0，需按发行日期与联系单附件对照原批次替换",
                    suggested_action="核对附带联系单图片/文档并逐项对照原批次同号构件的有效版次",
                )
            )

    all_paths = sorted(p for p in root.rglob("*") if p.is_file() and not p.name.startswith("~$"))

    for path in all_paths:
        rel_path = path.relative_to(root)
        rel_str = rel_path.as_posix()
        ext = path.suffix.lower()
        size = path.stat().st_size
        sha256 = compute_sha256(path)
        dedup_target: str | None = None
        if sha256 in seen_sha256:
            dedup_target = seen_sha256[sha256]
            issues.append(
                InventoryIssue(
                    issue_type=IssueType.DUPLICATE_FILE_CONTENT.value,
                    severity="低",
                    scope_desc=rel_str,
                    reason=f"文件内容与 {dedup_target} 完全一致（SHA-256 相同），可共享解析缓存但保留原路径记录",
                    suggested_action="核实是否为重复下发图纸，避免清单重复计量",
                    rel_path=rel_str,
                )
            )
        else:
            seen_sha256[sha256] = rel_str

        if ext in CAD_EXTENSIONS:
            role, drawing_no, revision, notes = parse_cad_filename_hints(rel_path)
            dwg_ver = read_dwg_header_version(path) if ext == ".dwg" else None
            rec = ScannedFileRecord(
                rel_path=rel_str,
                abs_path=str(path),
                file_ext=ext,
                file_size=size,
                sha256=sha256,
                file_role=role,
                drawing_no=drawing_no,
                revision=revision,
                dedup_target_rel_path=dedup_target,
                dwg_header_version=dwg_ver,
                notes=notes,
            )
            files.append(rec)
            if drawing_no:
                cad_by_drawing_no[drawing_no.upper()].append(rec)
        elif ext in EXCEL_EXTENSIONS:
            rec = ScannedFileRecord(
                rel_path=rel_str,
                abs_path=str(path),
                file_ext=ext,
                file_size=size,
                sha256=sha256,
                file_role=FileRole.BOM_EXCEL.value,
                dedup_target_rel_path=dedup_target,
            )
            files.append(rec)
            ex_sum, ex_rels, ex_issues = inspect_excel_file(path, rel_str, sha256)
            excel_summaries.append(ex_sum)
            bom_relations.extend(ex_rels)
            issues.extend(ex_issues)
        else:
            files.append(
                ScannedFileRecord(
                    rel_path=rel_str,
                    abs_path=str(path),
                    file_ext=ext or "(无扩展名)",
                    file_size=size,
                    sha256=sha256,
                    file_role=FileRole.OTHER.value,
                    dedup_target_rel_path=dedup_target,
                    notes=["非 DWG/DXF/Excel 文件，已记录路径保证 100% 可追溯"],
                )
            )

    # Cross-check BOM vs CAD (build BOM registries first so flat CAD folders get BOM-verified roles)
    bom_components = {r.component_no.upper(): r.component_no for r in bom_relations if r.component_no}
    bom_parts = {r.part_no.upper(): r.part_no for r in bom_relations if r.part_no}
    bom_pairs = {
        (r.component_no.upper(), r.part_no.upper())
        for r in bom_relations
        if r.component_no and r.part_no
    }
    part_to_parents: dict[str, set[str]] = defaultdict(set)
    for c_u, p_u in bom_pairs:
        part_to_parents[p_u].add(c_u)
    declared_cad_set = {
        d.upper()
        for r in bom_relations
        for d in r.declared_cad_files
        if d
    }

    # Reconcile CAD drawing_no & role against BOM (prevents flat folders or prefixes like A1-C from misclassifying)
    cad_by_drawing_no.clear()
    for rec in files:
        if rec.file_ext not in CAD_EXTENSIONS:
            continue
        stem = Path(rec.rel_path).stem.strip()
        stem_u = stem.upper()
        if stem_u in bom_components or stem_u in bom_parts:
            rec.drawing_no = stem
            rec.revision = None
        key_u = (rec.drawing_no or stem).upper()
        if key_u in bom_components and key_u not in bom_parts:
            rec.file_role = FileRole.COMPONENT_CAD.value
            rec.notes = [n for n in rec.notes if "候选推断" not in n and "未识别" not in n]
            rec.notes.append("角色经清单构件表核实")
        elif key_u in bom_parts and key_u not in bom_components:
            rec.file_role = FileRole.PART_CAD.value
            rec.notes = [n for n in rec.notes if "候选推断" not in n and "未识别" not in n]
            rec.notes.append("角色经清单零件表核实")
        elif key_u in bom_components and key_u in bom_parts:
            rec.file_role = FileRole.COMPONENT_CAD.value
            rec.notes = [n for n in rec.notes if "候选推断" not in n and "未识别" not in n]
            rec.notes.append("编号同时出现在构件与零件清单中（单件即构件）")
        if rec.drawing_no:
            cad_by_drawing_no[rec.drawing_no.upper()].append(rec)

    # Check same drawing_no with different content / revisions (同号异版)
    for norm_no, recs in sorted(cad_by_drawing_no.items()):
        distinct_hashes = {r.sha256 for r in recs}
        distinct_revs = {r.revision or "(未标版次)" for r in recs}
        if len(distinct_hashes) > 1:
            file_list = ", ".join(f"{r.rel_path}[{r.revision or '无版次'}]" for r in recs)
            issues.append(
                InventoryIssue(
                    issue_type=IssueType.SAME_NO_DIFF_REVISION.value,
                    severity="高",
                    scope_desc=f"编号 {norm_no}",
                    reason=f"同号存在 {len(distinct_hashes)} 份不同内容文件（版次集合: {', '.join(sorted(distinct_revs))}）：{file_list}",
                    suggested_action="人工确认有效版次，禁止按文件修改时间自动选择",
                    component_no=norm_no if any(r.file_role == FileRole.COMPONENT_CAD.value for r in recs) else None,
                    part_no=norm_no if any(r.file_role == FileRole.PART_CAD.value for r in recs) else None,
                )
            )

    if excel_summaries and not bom_pairs:
        issues.append(
            InventoryIssue(
                issue_type=IssueType.EXCEL_NO_RELATION_TABLE.value,
                severity="高",
                scope_desc="全部 Excel 清单",
                reason="未从 Excel 清单中提取到明确的「构件号 ↔ 零件号」所属关系，可能是仅含汇总表或表头命名特殊",
                suggested_action="检查 Excel 列映射配置，或后续尝试从构件图明细表提取所属关系并人工确认",
            )
        )

    cad_components = {
        r.drawing_no.upper()
        for r in files
        if r.file_role == FileRole.COMPONENT_CAD.value and r.drawing_no
    }
    cad_parts = {
        r.drawing_no.upper()
        for r in files
        if r.file_role == FileRole.PART_CAD.value and r.drawing_no
    }
    all_cad_nos = {r.drawing_no.upper() for r in files if r.file_ext in CAD_EXTENSIONS and r.drawing_no}

    for norm_c, raw_c in sorted(bom_components.items()):
        if norm_c not in cad_components and norm_c not in all_cad_nos:
            issues.append(
                InventoryIssue(
                    issue_type=IssueType.BOM_MISSING_COMPONENT_CAD.value,
                    severity="高",
                    scope_desc=f"构件 {raw_c}",
                    reason=f"清单中存在构件 {raw_c}，但目录中未找到对应构件图",
                    suggested_action="补齐构件原图；在补图前仍保留该构件在找图清单中并标为待核",
                    component_no=raw_c,
                )
            )

    # Check declared CAD files from BOM '图纸' column if present
    for decl in sorted(declared_cad_set):
        if decl not in all_cad_nos:
            issues.append(
                InventoryIssue(
                    issue_type=IssueType.BOM_DECLARED_CAD_MISSING.value,
                    severity="高",
                    scope_desc=f"图纸 {decl}",
                    reason=f"清单「图纸」列声明需要 {decl}.dwg/.dxf，但输入目录未找到该文件",
                    suggested_action="核实深化厂下发包是否漏图并补齐",
                )
            )

    parts_covered_by_parent_only = 0
    for norm_p, raw_p in sorted(bom_parts.items()):
        if norm_p not in cad_parts and norm_p not in all_cad_nos:
            parents = part_to_parents.get(norm_p, set())
            all_parents_have_cad = bool(parents) and all(p_c in all_cad_nos for p_c in parents)
            if declared_cad_set and norm_p not in declared_cad_set and all_parents_have_cad:
                parts_covered_by_parent_only += 1
            else:
                issues.append(
                    InventoryIssue(
                        issue_type=IssueType.BOM_MISSING_PART_CAD.value,
                        severity="中",
                        scope_desc=f"零件 {raw_p}",
                        reason=f"清单中存在零件 {raw_p}，但目录中未找到对应零件图",
                        suggested_action="补齐零件图或核实是否仅在构件详图中表达",
                        part_no=raw_p,
                    )
                )

    # Quantity semantics reconciliation (when both part summary sheet & relation sheet exist)
    def _to_float(val: str | None) -> float | None:
        if val is None:
            return None
        try:
            return float(val)
        except ValueError:
            return None

    comp_qty_map: dict[str, float] = {}
    part_summary_qty: dict[str, float] = {}
    rel_sum_qty: dict[str, float] = defaultdict(float)
    rel_weighted_qty: dict[str, float] = defaultdict(float)
    for r in bom_relations:
        q = _to_float(r.total_qty)
        if r.component_no and not r.part_no and q is not None:
            comp_qty_map[r.component_no.upper()] = q
        elif r.part_no and not r.component_no and q is not None:
            part_summary_qty[r.part_no.upper()] = q
    for r in bom_relations:
        q = _to_float(r.total_qty)
        if r.component_no and r.part_no and q is not None:
            p_u = r.part_no.upper()
            c_u = r.component_no.upper()
            rel_sum_qty[p_u] += q
            rel_weighted_qty[p_u] += q * comp_qty_map.get(c_u, 1.0)

    bom_qty_semantics = "待人工确认"
    if part_summary_qty and rel_sum_qty:
        common = set(part_summary_qty) & set(rel_sum_qty)
        direct_hits = sum(1 for p in common if abs(rel_sum_qty[p] - part_summary_qty[p]) < 1e-6)
        weighted_hits = sum(1 for p in common if abs(rel_weighted_qty[p] - part_summary_qty[p]) < 1e-6)
        if common and direct_hits == len(common) and direct_hits > weighted_hits:
            bom_qty_semantics = f"已核对：关联表数量为批次合计数量（{direct_hits}/{len(common)} 匹配，严禁再乘构件数）"
        elif common and weighted_hits == len(common) and weighted_hits > direct_hits:
            bom_qty_semantics = f"已核对：关联表数量为单构件数量（{weighted_hits}/{len(common)} 乘构件数后匹配汇总表）"
        elif common and direct_hits == len(common) and weighted_hits == len(common):
            bom_qty_semantics = f"单件构件(构件数量均为1)，关联表与汇总表数量一致（{direct_hits}/{len(common)}）"
        elif common:
            bom_qty_semantics = f"存在差异（直加匹配 {direct_hits}/{len(common)}，乘构件数匹配 {weighted_hits}/{len(common)}，待核）"

    for rec in files:
        if rec.file_ext not in CAD_EXTENSIONS or not rec.drawing_no:
            continue
        norm_no = rec.drawing_no.upper()
        if rec.file_role == FileRole.PART_CAD.value and norm_no not in bom_parts:
            issues.append(
                InventoryIssue(
                    issue_type=IssueType.ORPHAN_PART_CAD.value,
                    severity="高",
                    scope_desc=rec.rel_path,
                    reason=f"零件图 {rec.drawing_no} 在清单中无所属父构件记录，进入「待关联」队列",
                    suggested_action="按批次追查所属父构件并人工补绑，未解决前对应批次标为关联不完整",
                    rel_path=rec.rel_path,
                    part_no=rec.drawing_no,
                )
            )
        elif rec.file_role == FileRole.COMPONENT_CAD.value and bom_components and norm_no not in bom_components:
            issues.append(
                InventoryIssue(
                    issue_type=IssueType.CAD_NOT_IN_BOM.value,
                    severity="中",
                    scope_desc=rec.rel_path,
                    reason=f"构件图 {rec.drawing_no} 未出现在已读取的 Excel 清单中",
                    suggested_action="核实是否遗漏分包清单或为废图",
                    rel_path=rec.rel_path,
                    component_no=rec.drawing_no,
                )
            )

    stats = {
        "input_dir": str(root),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total_files": len(files),
        "dwg_count": sum(1 for f in files if f.file_ext == ".dwg"),
        "dxf_count": sum(1 for f in files if f.file_ext == ".dxf"),
        "excel_count": sum(1 for f in files if f.file_ext in EXCEL_EXTENSIONS),
        "other_file_count": sum(1 for f in files if f.file_role == FileRole.OTHER.value),
        "duplicate_file_count": sum(1 for f in files if f.dedup_target_rel_path is not None),
        "component_cad_count": sum(1 for f in files if f.file_role == FileRole.COMPONENT_CAD.value),
        "part_cad_count": sum(1 for f in files if f.file_role == FileRole.PART_CAD.value),
        "unknown_cad_count": sum(1 for f in files if f.file_role == FileRole.UNKNOWN_CAD.value),
        "bom_component_count": len(bom_components),
        "bom_part_count": len(bom_parts),
        "bom_component_part_pairs": len(bom_pairs),
        "bom_shared_part_count": sum(1 for parents in part_to_parents.values() if len(parents) > 1),
        "bom_declared_cad_count": len(declared_cad_set),
        "parts_without_individual_cad_covered_by_parent": parts_covered_by_parent_only,
        "bom_qty_semantics": bom_qty_semantics,
        "canceled_batch_folders": sorted(canceled_folders),
        "change_order_batch_folders": sorted(change_order_folders),
        "issue_count": len(issues),
        "traceability_rate": 1.0 if files else 1.0,
    }

    report: dict[str, Any] = {
        "stats": stats,
        "files": [asdict(f) for f in files],
        "excel_summaries": [asdict(e) for e in excel_summaries],
        "bom_relations": [asdict(r) for r in bom_relations],
        "issues": [asdict(i) for i in issues],
    }

    if output_dir is not None:
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        json_path = out / "inventory_report.json"
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        xlsx_path = out / "inventory_report.xlsx"
        export_inventory_excel(report, xlsx_path)
        report["artifacts"] = {
            "json_report": str(json_path),
            "excel_report": str(xlsx_path),
        }

    if db_path is not None:
        persist_inventory_to_db(report, db_path=db_path, project_name=project_name)

    return report


def export_inventory_excel(report: dict[str, Any], xlsx_path: Path) -> Path:
    """导出第一步资料盘点 Excel 报告（4 张工作表）。"""
    wb = openpyxl.Workbook()
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")

    def style_header(ws: openpyxl.worksheet.worksheet.Worksheet, headers: list[str]) -> None:
        ws.append(headers)
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(1, col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")

    # Sheet 1: 总览统计
    ws1 = wb.active
    ws1.title = "01_盘点总览"
    style_header(ws1, ["统计项", "数值"])
    label_map = [
        ("输入目录（只读）", "input_dir"),
        ("生成时间", "generated_at"),
        ("文件总数（100% 追溯）", "total_files"),
        ("DWG 数量", "dwg_count"),
        ("DXF 数量", "dxf_count"),
        ("Excel 数量", "excel_count"),
        ("其他文件数量", "other_file_count"),
        ("完全重复文件数（SHA-256 相同）", "duplicate_file_count"),
        ("候选构件图数量", "component_cad_count"),
        ("候选零件图数量", "part_cad_count"),
        ("未分类图纸数量", "unknown_cad_count"),
        ("清单构件数（去重）", "bom_component_count"),
        ("清单零件数（去重）", "bom_part_count"),
        ("已提取构件-零件关联对数", "bom_component_part_pairs"),
        ("多构件共用零件数", "bom_shared_part_count"),
        ("清单图纸列声明文件数", "bom_declared_cad_count"),
        ("无单独零件图(随构件图审查)零件数", "parts_without_individual_cad_covered_by_parent"),
        ("关联表数量层级核对结论", "bom_qty_semantics"),
        ("发现异常/待核条数", "issue_count"),
    ]
    for label, key in label_map:
        ws1.append([label, report["stats"].get(key)])
    ws1.column_dimensions["A"].width = 34
    ws1.column_dimensions["B"].width = 56

    # Sheet 2: 全量文件
    ws2 = wb.create_sheet("02_全量文件清单")
    style_header(
        ws2,
        ["相对路径", "扩展名", "字节数", "文件分类", "候选编号", "候选版次", "DWG头版本", "去重指向", "SHA-256(前16位)", "备注"],
    )
    for f in report["files"]:
        ws2.append(
            [
                f["rel_path"],
                f["file_ext"],
                f["file_size"],
                f["file_role"],
                f["drawing_no"] or "",
                f["revision"] or "",
                f["dwg_header_version"] or "",
                f["dedup_target_rel_path"] or "",
                f["sha256"][:16],
                "；".join(f.get("notes") or []),
            ]
        )

    # Sheet 3: Excel 清单结构与关联
    ws3 = wb.create_sheet("03_Excel结构与关联")
    style_header(
        ws3,
        ["清单文件", "工作表", "行数", "列数", "表头行", "识别列映射", "合并区域数", "公式总数", "无缓存公式数", "前导零示例", "提取关联行数"],
    )
    for ex in report["excel_summaries"]:
        if not ex["sheets"]:
            ws3.append([ex["rel_path"], ex["status"], 0, 0, "", ex.get("error") or "", 0, 0, 0, "", 0])
            continue
        for s in ex["sheets"]:
            ws3.append(
                [
                    ex["rel_path"],
                    s["sheet_name"],
                    s["max_row"],
                    s["max_col"],
                    s["header_row_idx"] or "",
                    json.dumps(s["detected_columns"], ensure_ascii=False),
                    len(s["merged_ranges"]),
                    s["formula_cells_total"],
                    len(s["formula_cells_missing_cache"]),
                    ", ".join(s["leading_zero_samples"][:3]),
                    s["relation_rows_extracted"],
                ]
            )

    # Sheet 4: 待核与异常
    ws4 = wb.create_sheet("04_待核与异常")
    style_header(ws4, ["异常类型", "严重度", "影响范围", "构件号", "零件号", "源文件", "原因", "建议处理动作"])
    for iss in report["issues"]:
        ws4.append(
            [
                iss["issue_type"],
                iss["severity"],
                iss["scope_desc"],
                iss.get("component_no") or "",
                iss.get("part_no") or "",
                iss.get("rel_path") or "",
                iss["reason"],
                iss["suggested_action"],
            ]
        )

    for ws in (ws2, ws3, ws4):
        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=8)
            ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 4, 12), 48)

    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(xlsx_path))
    wb.close()
    return xlsx_path


def persist_inventory_to_db(
    report: dict[str, Any],
    db_path: str | Path,
    project_name: str = "默认项目",
) -> str:
    """将盘点结果写入 SQLite 追溯库，返回 batch_id。"""
    db.init_db(db_path)
    conn = db.connect_db(db_path)
    try:
        project_id = db.create_project(conn, project_name, report["stats"]["input_dir"])
        batch_id = db.create_batch(
            conn,
            project_id=project_id,
            parser_backend="inventory_only",
            parser_version="0.1.0",
            status="RUNNING",
        )
        file_id_by_rel: dict[str, str] = {}
        for f in report["files"]:
            fid = db.new_id("fil")
            dedup_fid = file_id_by_rel.get(f["dedup_target_rel_path"]) if f["dedup_target_rel_path"] else None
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
                    f["drawing_no"],
                    f["revision"],
                    ParseStatus.PENDING.value if f["file_ext"] in CAD_EXTENSIONS else ParseStatus.OK.value,
                    "待核对",
                    dedup_fid,
                    "待人工确认有效版次",
                ),
            )
            file_id_by_rel[f["rel_path"]] = fid

        for rel in report["bom_relations"]:
            conn.execute(
                """
                INSERT INTO bom_relations(
                    relation_id, batch_id, component_no, part_no,
                    qty_per_component, total_qty, qty_meaning,
                    source_file_id, source_sheet, source_row, confirmed
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    db.new_id("rel"),
                    batch_id,
                    rel["component_no"],
                    rel["part_no"],
                    rel["qty_per_component"],
                    rel["total_qty"],
                    "待确认",
                    file_id_by_rel.get(rel["source_file"]),
                    rel["source_sheet"],
                    rel["source_row"],
                ),
            )

        for iss in report["issues"]:
            conn.execute(
                """
                INSERT INTO issues(
                    issue_id, batch_id, issue_type, severity, scope_desc,
                    file_id, component_no, part_no, reason, suggested_action
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    db.new_id("iss"),
                    batch_id,
                    iss["issue_type"],
                    iss["severity"],
                    iss["scope_desc"],
                    file_id_by_rel.get(iss.get("rel_path") or ""),
                    iss.get("component_no"),
                    iss.get("part_no"),
                    iss["reason"],
                    iss["suggested_action"],
                ),
            )

        db.finish_batch(conn, batch_id, "COMPLETED", report["stats"])
        conn.commit()
        return batch_id
    finally:
        conn.close()
