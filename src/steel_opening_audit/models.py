"""核心领域枚举、数据结构与基础判定口径（对应方案第 02/03/05/06/07 节）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
from typing import Any


class SystemGroup(str, Enum):
    """方案第 06 节：系统分组（与人工结论独立保存）。"""

    PRIORITY_REVIEW = "优先查图"
    NEEDS_REVIEW = "待核"
    NOT_FOUND_YET = "暂未发现"
    UNLINKED = "待关联"


class RuleMatchStatus(str, Enum):
    """方案第 02 节：单项规则判定结果。"""

    EXCEEDS = "超限线索"
    WITHIN_LIMIT = "该项未超"
    BORDERLINE = "临界待核"
    RULE_UNCONFIGURED = "口径待核"


class ComparisonOp(str, Enum):
    """方案第 02 节：比较运算符。"""

    GT = ">"
    GTE = ">="


class FileRole(str, Enum):
    """输入文件业务分类。"""

    COMPONENT_CAD = "构件图"
    PART_CAD = "零件图"
    UNKNOWN_CAD = "未分类图纸"
    BOM_EXCEL = "Excel清单"
    OTHER = "其他文件"


class ParseStatus(str, Enum):
    """文件解析状态。"""

    OK = "解析成功"
    PARTIAL = "解析不完整"
    FAILED = "解析失败"
    UNSUPPORTED = "不支持格式"
    BACKEND_UNAVAILABLE = "缺少解析后端"
    PENDING = "待解析"


class IssueType(str, Enum):
    """异常与待核类型（对应方案第 03/04/07/11 节）。"""

    SAME_NO_DIFF_REVISION = "同号异版冲突"
    DUPLICATE_FILE_CONTENT = "完全重复文件"
    BOM_MISSING_COMPONENT_CAD = "清单构件缺图"
    BOM_MISSING_PART_CAD = "清单零件缺图"
    PART_NO_INDIVIDUAL_CAD = "零件无单独图(随构件图审查)"
    BOM_DECLARED_CAD_MISSING = "清单图纸列声明文件缺失"
    CANCELED_OR_OWNER_BATCH = "取消加工/甲方制作批次警示"
    CHANGE_ORDER_BATCH = "变更联系单替换批次提示"
    ORPHAN_PART_CAD = "孤立零件待关联"
    CAD_NOT_IN_BOM = "图纸无清单"
    EXCEL_FORMULA_NO_CACHE = "Excel公式无缓存结果"
    EXCEL_LEADING_ZERO_RISK = "Excel前导零或文本编号提示"
    EXCEL_NO_RELATION_TABLE = "清单缺少构件零件关联"
    CAD_PARSE_FAILED = "图纸解析失败"
    CAD_BACKEND_UNAVAILABLE = "缺少DWG解析后端"
    CAD_XREF_DETECTED = "图纸存在外部参照"
    CAD_PROXY_ENTITY = "图纸存在代理实体"
    CAD_HAND_EDITED_DIM = "图纸存在手改尺寸标注"
    CAD_GARBLED_TEXT = "图纸存在疑似乱码"
    CAD_EMPTY_DRAWING = "空图"


def evaluate_interval_rule(
    low: float | None,
    high: float | None,
    threshold: float | None,
    operator: ComparisonOp | str | None,
) -> RuleMatchStatus:
    """方案第 02 节：保留测量不确定区间、未舍入判定。

    - threshold 或 operator 为空 -> 口径待核（严禁使用默认示例值）
    - 测量上下界缺失或逆序 -> 临界待核
    - 严格大于 '>'：low > T 才判超限，high <= T 才判未超，其余临界待核
    - 大于等于 '>='：low >= T 才判超限，high < T 才判未超，其余临界待核
    """
    if threshold is None or operator is None:
        return RuleMatchStatus.RULE_UNCONFIGURED
    if low is None or high is None or math.isnan(low) or math.isnan(high) or low > high:
        return RuleMatchStatus.BORDERLINE

    op = ComparisonOp(operator) if not isinstance(operator, ComparisonOp) else operator
    if op == ComparisonOp.GT:
        if low > threshold:
            return RuleMatchStatus.EXCEEDS
        if high <= threshold:
            return RuleMatchStatus.WITHIN_LIMIT
        return RuleMatchStatus.BORDERLINE

    if op == ComparisonOp.GTE:
        if low >= threshold:
            return RuleMatchStatus.EXCEEDS
        if high < threshold:
            return RuleMatchStatus.WITHIN_LIMIT
        return RuleMatchStatus.BORDERLINE

    return RuleMatchStatus.RULE_UNCONFIGURED


def calc_circle_area_mm2(diameter_mm: float) -> float:
    """方案第 08 节：圆孔面积 = π * d^2 / 4。"""
    if diameter_mm < 0:
        raise ValueError("diameter_mm must be non-negative")
    return math.pi * (diameter_mm ** 2) / 4.0


def calc_slot_area_mm2(width_mm: float, total_length_mm: float) -> float:
    """方案第 08 节：标准两端半圆长圆孔面积 = 宽*(总长-宽) + π*宽^2/4。"""
    if width_mm < 0 or total_length_mm < width_mm:
        raise ValueError("total_length_mm must be >= width_mm >= 0")
    return width_mm * (total_length_mm - width_mm) + math.pi * (width_mm ** 2) / 4.0


def calc_plate_weight_kg(
    area_mm2: float,
    thickness_mm: float,
    density_kg_per_mm3: float = 0.00000785,
) -> float:
    """方案第 08 节：单处减重/板重（kg）= 面积（mm²）× 板厚（mm）× 密度（kg/mm³）。"""
    if area_mm2 < 0 or thickness_mm < 0 or density_kg_per_mm3 <= 0:
        raise ValueError("area_mm2, thickness_mm must be >= 0 and density > 0")
    return area_mm2 * thickness_mm * density_kg_per_mm3


@dataclass
class InventoryIssue:
    issue_type: str
    severity: str
    scope_desc: str
    reason: str
    suggested_action: str
    rel_path: str | None = None
    component_no: str | None = None
    part_no: str | None = None


@dataclass
class ScannedFileRecord:
    rel_path: str
    abs_path: str
    file_ext: str
    file_size: int
    sha256: str
    file_role: str
    drawing_no: str | None = None
    revision: str | None = None
    dedup_target_rel_path: str | None = None
    dwg_header_version: str | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class ExcelSheetSummary:
    sheet_name: str
    max_row: int
    max_col: int
    merged_ranges: list[str]
    header_row_idx: int | None
    headers: list[str]
    detected_columns: dict[str, int]
    formula_cells_total: int
    formula_cells_missing_cache: list[str]
    leading_zero_samples: list[str]
    relation_rows_extracted: int


@dataclass
class ExcelFileSummary:
    rel_path: str
    sha256: str
    status: str
    error: str | None = None
    sheets: list[ExcelSheetSummary] = field(default_factory=list)


@dataclass
class BomRelationRecord:
    component_no: str | None
    part_no: str | None
    qty_per_component: str | None
    total_qty: str | None
    building_no: str | None
    revision: str | None
    source_file: str
    source_sheet: str
    source_row: int
    full_component_code: str | None = None
    spec: str | None = None
    declared_cad_files: list[str] = field(default_factory=list)


@dataclass
class CadProbeResult:
    rel_path: str
    abs_path: str
    file_ext: str
    file_size: int
    sha256: str
    backend: str
    parse_status: str
    elapsed_ms: float
    dwg_header_version: str | None = None
    dxf_version: str | None = None
    encoding: str | None = None
    recovered: bool = False
    audit_error_count: int = 0
    layouts: list[str] = field(default_factory=list)
    viewport_count: int = 0
    viewports: list[dict[str, Any]] = field(default_factory=list)
    entity_counts: dict[str, int] = field(default_factory=dict)
    total_entities: int = 0
    layers_used: list[str] = field(default_factory=list)
    block_stats: dict[str, Any] = field(default_factory=dict)
    xrefs: list[str] = field(default_factory=list)
    proxy_entity_count: int = 0
    hand_edited_dimensions: list[dict[str, Any]] = field(default_factory=list)
    text_stats: dict[str, Any] = field(default_factory=dict)
    hole_callouts: list[dict[str, Any]] = field(default_factory=list)
    arc_diagnostics: dict[str, Any] = field(default_factory=dict)
    issues: list[dict[str, str]] = field(default_factory=list)
    error: str | None = None
