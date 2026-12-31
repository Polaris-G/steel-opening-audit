"""合同规则判定引擎（对应方案第 02 节：口径待核、>/≥ 区间比较、ANY/ALL 多条件组合、规则变更重判）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import ComparisonOp, RuleMatchStatus, evaluate_interval_rule

# Map opening shape_type from detector -> rule_id in contract_rule_template.json
SHAPE_TO_RULE_ID = {
    "圆孔/螺栓孔": "R-CIRCLE",
    "圆孔(分段圆弧)": "R-CIRCLE",
    "疑似圆孔(未闭合弧≥270°)": "R-CIRCLE",
    "矩形内孔": "R-RECT-SLOT",
    "方孔/矩形孔": "R-RECT-SLOT",
    "长圆孔": "R-RECT-SLOT",
    "边角切角": "R-EDGE-NOTCH",
    "边槽/缺口": "R-EDGE-NOTCH",
    "过焊孔": "R-EDGE-NOTCH",
    "异形内孔": "R-IRREGULAR",
    "文字开孔线索": "R-IRREGULAR",
    "重叠弧段待核": "R-IRREGULAR",
}


def load_rule_config(rule_path: str | Path | None = None) -> dict[str, Any]:
    """加载合同规则 JSON；未传入时返回严格的 UNCONFIGURED 空模板（绝不预置示例阈值）。"""
    if rule_path is None:
        default_tpl = Path(__file__).resolve().parents[2] / "data" / "templates" / "contract_rule_template.json"
        if default_tpl.is_file():
            return json.loads(default_tpl.read_text(encoding="utf-8"))
        return {"status": "UNCONFIGURED", "rules": []}
    return json.loads(Path(rule_path).read_text(encoding="utf-8"))


def is_rule_configured(rule_config: dict[str, Any]) -> bool:
    return str(rule_config.get("status", "UNCONFIGURED")).upper() == "CONFIRMED"


def validate_rule_config(rule_config: dict[str, Any], require_confirmed: bool = False) -> list[str]:
    """校验合同规则 JSON 完整性，返回错误列表（空列表表示校验通过）。"""
    errors: list[str] = []
    status = str(rule_config.get("status", "")).upper()
    if status not in ("UNCONFIGURED", "CONFIRMED"):
        errors.append(f"status 必须为 UNCONFIGURED 或 CONFIRMED（当前为 {status!r}）")
    if require_confirmed and status != "CONFIRMED":
        errors.append("执行合同重判前，请先将规则文件 status 改为 CONFIRMED 并填写合同条款与临界值")

    rules = rule_config.get("rules")
    if not isinstance(rules, list) or not rules:
        errors.append("rules 必须为非空数组")
        return errors

    if status == "CONFIRMED":
        ref = rule_config.get("contract_ref") or {}
        if not ref.get("clause_number") and not ref.get("clause_text"):
            errors.append("CONFIRMED 规则必须至少填写 contract_ref.clause_number 或 clause_text（方案第 02 节）")
        if not ref.get("confirmed_by"):
            errors.append("CONFIRMED 规则必须填写 contract_ref.confirmed_by（确认人）")

        configured_count = 0
        for r in rules:
            rid = r.get("rule_id") or "(无rule_id)"
            conds = r.get("conditions")
            if isinstance(conds, list) and conds:
                logic = str(r.get("combination_logic") or "").upper()
                if logic not in ("ANY", "ALL"):
                    errors.append(f"规则 {rid} 含多条件但 combination_logic 未设为 ANY 或 ALL")
                for idx, c in enumerate(conds, start=1):
                    if c.get("threshold") is not None:
                        configured_count += 1
                        if c.get("operator") not in (">", ">="):
                            errors.append(f"规则 {rid} 条件 #{idx} 的 operator 必须为 '>' 或 '>='")
                        if not c.get("dimension_metric"):
                            errors.append(f"规则 {rid} 条件 #{idx} 缺少 dimension_metric")
            elif r.get("threshold") is not None:
                configured_count += 1
                if r.get("operator") not in (">", ">="):
                    errors.append(f"规则 {rid} 的 operator 必须为 '>' 或 '>='")
                if not r.get("dimension_metric"):
                    errors.append(f"规则 {rid} 缺少 dimension_metric")

        if configured_count == 0:
            errors.append("CONFIRMED 规则中未配置任何有效 threshold（至少填写一类开口的临界值）")

    return errors


def _extract_metric_interval(evidence: dict[str, Any], metric_name: str) -> tuple[float | None, float | None]:
    """从证据字典提取指定比较量的未舍入区间 [low, high]。"""
    metrics = evidence.get("metrics") or {}
    if metric_name in metrics:
        m = metrics[metric_name]
        if isinstance(m, dict):
            return m.get("low"), m.get("high")
        if isinstance(m, (int, float)):
            return float(m), float(m)

    # Fallback to primary dim_value_mm +/- dim_uncertainty_mm for diameter
    if metric_name == "diameter_mm" and evidence.get("dim_value_mm") is not None:
        val = float(evidence["dim_value_mm"])
        unc = float(evidence.get("dim_uncertainty_mm") or 0.0)
        return val - unc, val + unc
    return None, None


def _evaluate_condition_list(
    evidence: dict[str, Any],
    conditions: list[dict[str, Any]],
    logic: str,
) -> tuple[RuleMatchStatus, str]:
    """方案第 02 节：多条件组合（ANY 任一满足 / ALL 同时满足）。"""
    if not conditions:
        return RuleMatchStatus.RULE_UNCONFIGURED, "规则条件列表为空（口径待核）"

    sub_results: list[tuple[RuleMatchStatus, str]] = []
    for cond in conditions:
        metric = cond.get("dimension_metric")
        op = cond.get("operator")
        thr = cond.get("threshold")
        if not metric or op is None or thr is None:
            sub_results.append((RuleMatchStatus.RULE_UNCONFIGURED, f"{metric or '?'} 未填阈值"))
            continue
        low, high = _extract_metric_interval(evidence, metric)
        st = evaluate_interval_rule(low, high, float(thr), op)
        val_txt = "缺失" if low is None else (f"{low:.3g}" if abs(low - (high or low)) < 1e-6 else f"[{low:.3g}, {high:.3g}]")
        sub_results.append((st, f"{metric}={val_txt} {op} {thr} -> {st.value}"))

    statuses = [s for s, _ in sub_results]
    detail = "；".join(msg for _, msg in sub_results)
    logic_u = (logic or "").upper()

    if logic_u == "ANY":
        if any(s == RuleMatchStatus.EXCEEDS for s in statuses):
            return RuleMatchStatus.EXCEEDS, f"任一满足命中：{detail}"
        if all(s == RuleMatchStatus.WITHIN_LIMIT for s in statuses):
            return RuleMatchStatus.WITHIN_LIMIT, f"全部条件未超：{detail}"
        if any(s == RuleMatchStatus.RULE_UNCONFIGURED for s in statuses):
            return RuleMatchStatus.RULE_UNCONFIGURED, f"存在未配置条件：{detail}"
        return RuleMatchStatus.BORDERLINE, f"任一满足存在临界/缺失项：{detail}"

    if logic_u == "ALL":
        if all(s == RuleMatchStatus.EXCEEDS for s in statuses):
            return RuleMatchStatus.EXCEEDS, f"同时满足命中：{detail}"
        if any(s == RuleMatchStatus.WITHIN_LIMIT for s in statuses):
            return RuleMatchStatus.WITHIN_LIMIT, f"存在明确未超项：{detail}"
        if any(s == RuleMatchStatus.RULE_UNCONFIGURED for s in statuses):
            return RuleMatchStatus.RULE_UNCONFIGURED, f"存在未配置条件：{detail}"
        return RuleMatchStatus.BORDERLINE, f"同时满足存在临界/缺失项：{detail}"

    return RuleMatchStatus.RULE_UNCONFIGURED, f"组合逻辑未配置（{logic}）：{detail}"


def evaluate_evidence(
    evidence: dict[str, Any],
    rule_config: dict[str, Any],
) -> tuple[RuleMatchStatus, str]:
    """对单条开口线索执行合同规则判定。"""
    if not is_rule_configured(rule_config):
        return RuleMatchStatus.RULE_UNCONFIGURED, "仅查找线索，临界值未确认（口径待核）"

    shape_type = evidence.get("shape_type") or ""
    if evidence.get("force_needs_review"):
        return RuleMatchStatus.BORDERLINE, evidence.get("force_review_reason") or "几何或比例信息不足，转待核"

    rule_id = SHAPE_TO_RULE_ID.get(shape_type, "R-IRREGULAR")
    rules_by_id = {r.get("rule_id"): r for r in (rule_config.get("rules") or [])}
    rule = rules_by_id.get(rule_id)
    if not rule:
        return RuleMatchStatus.RULE_UNCONFIGURED, f"未找到适用规则 {rule_id}（口径待核）"

    # Aggregate-scope rules cannot eliminate individual small openings upfront (Section 02)
    if str(rule.get("scope", "single")).lower() == "aggregate":
        return RuleMatchStatus.BORDERLINE, f"规则 {rule_id} 为合计量口径，需先核实分组与数量，不得提前剔除单孔"

    # Multi-condition rule (e.g. R-RECT-SLOT with ANY / ALL)
    conditions = rule.get("conditions")
    if isinstance(conditions, list) and conditions:
        return _evaluate_condition_list(evidence, conditions, str(rule.get("combination_logic") or ""))

    # Single-condition rule
    metric = rule.get("dimension_metric")
    op = rule.get("operator")
    thr = rule.get("threshold")
    if not metric or op is None or thr is None:
        return RuleMatchStatus.RULE_UNCONFIGURED, f"规则 {rule_id} 临界值或比较量未配置（口径待核）"

    low, high = _extract_metric_interval(evidence, metric)
    st = evaluate_interval_rule(low, high, float(thr), ComparisonOp(op))
    if low is None or high is None:
        return RuleMatchStatus.BORDERLINE, f"规则 {rule_id}({metric} {op} {thr})：缺少可信测量区间，保留待核"
    val_txt = f"{low:.3g}" if abs(low - high) < 1e-6 else f"[{low:.3g}, {high:.3g}]"
    return st, f"规则 {rule_id}：{metric}={val_txt} {op} {thr} -> {st.value}"
