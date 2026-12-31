"""方案第 10 节：A 版冻结盲测验收指标评估器。

同时报告 5 项强制指标：
1. 文件可追溯率（目标 100%）+ 真实解析成功率
2. 主动找图召回率（仅统计落入「优先查图」且有真实超限证据的构件；无正例记「不适用」，不得报满分）
3. 错分与遗漏数（人工确认应查构件中落入「暂未发现」或未列出的数量，盲测目标为 0）
4. 重点复核占比（优先查图 + 待核 去重数 ÷ 有效构件数）+ 优先查图有真实证据占比 + 未决异常数
5. 工时变化（可选传入人工基准工时与工具辅助工时）
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any


def load_ground_truth(gt_path: str | Path) -> list[dict[str, Any]]:
    """加载人工复核基准清单（JSON 或 CSV）。

    JSON 格式: [{"component_no": "G01", "has_exceeding_opening": true, "status": "CONFIRMED", "note": "..."}]
    CSV 列: component_no, has_exceeding_opening (1/0/true/false/是/否), status (CONFIRMED/UNDECIDED), note
    """
    path = Path(gt_path)
    if path.suffix.lower() == ".json":
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else raw.get("components", [])

    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            raw_flag = str(row.get("has_exceeding_opening") or "").strip().lower()
            has_open = raw_flag in ("1", "true", "yes", "y", "是", "有", "确认有超限开口")
            rows.append(
                {
                    "component_no": str(row.get("component_no") or "").strip(),
                    "has_exceeding_opening": has_open,
                    "status": str(row.get("status") or "CONFIRMED").strip().upper() or "CONFIRMED",
                    "note": str(row.get("note") or "").strip(),
                }
            )
    return rows


def evaluate_acceptance(
    batch_report: dict[str, Any],
    ground_truth: list[dict[str, Any]],
    manual_hours: float | None = None,
    tool_hours: float | None = None,
    recall_target: float = 0.95,
    time_saving_target: float = 0.30,
) -> dict[str, Any]:
    """按方案第 10 节口径计算全部 5 项验收指标并给出逐项判定。"""
    files = batch_report.get("files") or []
    cad_files = [f for f in files if f.get("file_ext", "").lower() in (".dwg", ".dxf")]
    total_files = len(files)
    traceable_files = sum(1 for f in files if f.get("parse_status"))
    traceability_rate = (traceable_files / total_files) if total_files else 1.0

    cad_ok = sum(1 for f in cad_files if f.get("parse_status") == "解析成功")
    cad_parse_success_rate = (cad_ok / len(cad_files)) if cad_files else None

    comp_map = {c["component_no"].upper(): c for c in (batch_report.get("components") or [])}
    ev_by_comp: dict[str, list[dict[str, Any]]] = {}
    for ev in batch_report.get("evidences") or []:
        c_no = ev.get("component_no")
        if c_no:
            ev_by_comp.setdefault(c_no.upper(), []).append(ev)

    # Separate undecided ground-truth items per Section 10 ("口径未定项单列，结论未定前不计入已判定样本")
    undecided_gt = [g for g in ground_truth if str(g.get("status", "CONFIRMED")).upper() != "CONFIRMED"]
    confirmed_gt = [g for g in ground_truth if str(g.get("status", "CONFIRMED")).upper() == "CONFIRMED" and g.get("component_no")]

    positives = [g for g in confirmed_gt if bool(g.get("has_exceeding_opening"))]
    proactive_hits: list[str] = []
    needs_review_positives: list[str] = []
    misclassified_or_missed: list[dict[str, str]] = []

    for g in positives:
        c_no = g["component_no"]
        c_u = c_no.upper()
        comp = comp_map.get(c_u)
        if comp is None:
            misclassified_or_missed.append({"component_no": c_no, "reason": "完全未列入构件清单"})
            continue
        grp = comp.get("system_group")
        if grp == "优先查图":
            # Must have at least one EXCEEDS evidence (not pure unrelated noise)
            has_real_exceed = any(e.get("rule_match_status") == "超限线索" for e in ev_by_comp.get(c_u, []))
            if has_real_exceed:
                proactive_hits.append(c_no)
            else:
                needs_review_positives.append(c_no)
        elif grp == "待核":
            needs_review_positives.append(c_no)
        else:
            misclassified_or_missed.append({"component_no": c_no, "reason": f"错分至「{grp}」"})

    if len(positives) == 0:
        proactive_recall: float | str = "不适用"
        recall_passed: bool | None = None
    else:
        proactive_recall = round(len(proactive_hits) / len(positives), 4)
        recall_passed = proactive_recall >= recall_target

    misclass_count = len(misclassified_or_missed)
    misclass_passed = misclass_count == 0

    total_comps = len(comp_map)
    priority_comps = [c for c in comp_map.values() if c.get("system_group") == "优先查图"]
    needs_review_comps = [c for c in comp_map.values() if c.get("system_group") == "待核"]
    focus_count = len(priority_comps) + len(needs_review_comps)
    focus_ratio = round(focus_count / total_comps, 4) if total_comps else 0.0

    # Precision of 优先查图 against confirmed ground truth
    gt_pos_set = {g["component_no"].upper() for g in positives}
    priority_confirmed_hits = sum(1 for c in priority_comps if c["component_no"].upper() in gt_pos_set)
    priority_precision = round(priority_confirmed_hits / len(priority_comps), 4) if priority_comps else None

    unresolved_issues = sum(1 for i in (batch_report.get("issues") or []) if i.get("status", "未解决") != "已解决")

    time_saving_ratio: float | None = None
    time_passed: bool | None = None
    if manual_hours is not None and tool_hours is not None and manual_hours > 0:
        time_saving_ratio = round((manual_hours - tool_hours) / manual_hours, 4)
        time_passed = time_saving_ratio >= time_saving_target

    overall_pass = (
        traceability_rate == 1.0
        and misclass_passed
        and (recall_passed is True or recall_passed is None)
        and (time_passed is True or time_passed is None)
    )

    return {
        "batch_id": batch_report.get("meta", {}).get("batch_id"),
        "project_name": batch_report.get("meta", {}).get("project_name"),
        "overall_acceptance_pass": overall_pass,
        "metrics": {
            "file_traceability_rate": round(traceability_rate, 4),
            "file_traceability_pass": traceability_rate == 1.0,
            "cad_parse_success_rate": round(cad_parse_success_rate, 4) if cad_parse_success_rate is not None else "不适用",
            "positive_sample_count": len(positives),
            "undecided_sample_count": len(undecided_gt),
            "proactive_hit_count": len(proactive_hits),
            "needs_review_positive_count": len(needs_review_positives),
            "proactive_recall_rate": proactive_recall,
            "proactive_recall_target": recall_target,
            "proactive_recall_pass": recall_passed,
            "misclassified_or_missed_count": misclass_count,
            "misclassified_or_missed_pass": misclass_passed,
            "focus_review_ratio": focus_ratio,
            "priority_true_positive_ratio": priority_precision,
            "unresolved_issue_count": unresolved_issues,
            "manual_hours": manual_hours,
            "tool_hours": tool_hours,
            "time_saving_ratio": time_saving_ratio,
            "time_saving_pass": time_passed,
        },
        "details": {
            "proactive_hits": sorted(proactive_hits),
            "needs_review_positives": sorted(needs_review_positives),
            "misclassified_or_missed": misclassified_or_missed,
            "undecided_samples": [g.get("component_no") for g in undecided_gt],
        },
    }


def write_acceptance_report(result: dict[str, Any], output_dir: str | Path) -> dict[str, str]:
    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "acceptance_report.json"
    md_path = out / "acceptance_report.md"

    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    m = result["metrics"]
    recall_txt = f"{m['proactive_recall_rate']*100:.2f}%" if isinstance(m["proactive_recall_rate"], float) else str(m["proactive_recall_rate"])
    parse_txt = f"{m['cad_parse_success_rate']*100:.2f}%" if isinstance(m["cad_parse_success_rate"], float) else str(m["cad_parse_success_rate"])
    time_txt = f"{m['time_saving_ratio']*100:.2f}%" if isinstance(m["time_saving_ratio"], float) else "未提供工时基准"

    lines = [
        "# A 版冻结盲测验收报告",
        "",
        f"- 批次号：`{result.get('batch_id')}` | 项目：`{result.get('project_name')}`",
        f"- 综合判定：**{'通过' if result['overall_acceptance_pass'] else '未通过（需查因整改）'}**",
        "",
        "| 验收指标 | 实测值 | 建议目标 | 判定 |",
        "| --- | --- | --- | --- |",
        f"| 文件可追溯率 | {m['file_traceability_rate']*100:.2f}%（真实图纸解析率 {parse_txt}） | 100% | {'通过' if m['file_traceability_pass'] else '不通过'} |",
        f"| 主动找图召回率 | {recall_txt}（{m['proactive_hit_count']}/{m['positive_sample_count']}，另 {m['needs_review_positive_count']} 个在待核） | ≥ {m['proactive_recall_target']*100:.0f}% | {'不适用' if m['proactive_recall_pass'] is None else ('通过' if m['proactive_recall_pass'] else '不通过')} |",
        f"| 错分与遗漏数 | {m['misclassified_or_missed_count']} | 0 | {'通过' if m['misclassified_or_missed_pass'] else '不通过'} |",
        f"| 重点复核占比 | {m['focus_review_ratio']*100:.2f}%（未决异常 {m['unresolved_issue_count']} 条） | 报告对照 | 参考指标 |",
        f"| 工时变化 | {time_txt} | ≥ 30% | {'未测' if m['time_saving_pass'] is None else ('通过' if m['time_saving_pass'] else '不通过')} |",
        "",
    ]
    if result["details"]["misclassified_or_missed"]:
        lines.append("## 错分与遗漏明细（发现一例即须查因）")
        lines.append("")
        for item in result["details"]["misclassified_or_missed"]:
            lines.append(f"- `{item['component_no']}`：{item['reason']}")
        lines.append("")

    md_path.write_text("\n".join(lines), encoding="utf-8")
    return {"json_report": str(json_path), "markdown_report": str(md_path)}
