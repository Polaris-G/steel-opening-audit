"""全项目多批次编排、跨批次合同重判与工作台人工基准导出（衔接方案第 02 / 07 / 10 节）。"""

from __future__ import annotations

import csv
from datetime import datetime
import json
from pathlib import Path
from typing import Any

from . import db
from .inventory import CAD_EXTENSIONS
from .pipeline import rejudge_batch, run_audit_batch
from .rules import load_rule_config, validate_rule_config

CANCELED_KEYWORDS = ("取消加工", "甲方制作", "作废")
CHANGE_ORDER_KEYWORDS = ("变更联系单", "变更单", "设计变更")


def classify_batch_folders(raw_root: str | Path) -> list[dict[str, Any]]:
    """扫描多批次根目录，按业务性质分类：ACTIVE / CHANGE_ORDER / CANCELED_EXCLUDED。"""
    root = Path(raw_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"输入根目录不存在: {root}")

    batches: list[dict[str, Any]] = []
    for sub in sorted(p for p in root.iterdir() if p.is_dir()):
        name = sub.name
        cad_count = sum(1 for f in sub.rglob("*") if f.is_file() and f.suffix.lower() in CAD_EXTENSIONS)
        xlsx_count = sum(1 for f in sub.rglob("*") if f.is_file() and f.suffix.lower() in (".xlsx", ".xlsm", ".xls"))
        if any(k in name for k in CANCELED_KEYWORDS):
            category = "CANCELED_EXCLUDED"
        elif any(k in name for k in CHANGE_ORDER_KEYWORDS):
            category = "CHANGE_ORDER"
        else:
            category = "ACTIVE"
        batches.append(
            {
                "folder_name": name,
                "abs_path": str(sub),
                "category": category,
                "cad_count": cad_count,
                "excel_count": xlsx_count,
            }
        )
    return batches


def run_multi_batch_scan(
    raw_root: str | Path,
    output_root: str | Path,
    rule_path: str | Path | None = None,
    backend: str = "libredwg_node",
    oda_path: str | Path | None = None,
    cache_dir: str | Path | None = None,
    render_svg: bool = False,
    include_folders: list[str] | None = None,
    include_canceled: bool = False,
    progress_cb: Any = None,
) -> dict[str, Any]:
    """对多批次原始目录执行隔离批扫：默认跳过「取消加工/甲方制作」并独立留痕，共用 SHA-256 缓存支持断点续跑。"""
    if rule_path is not None:
        cfg = load_rule_config(rule_path)
        errs = validate_rule_config(cfg, require_confirmed=False)
        if errs:
            raise ValueError("合同规则校验失败：" + "；".join(errs))

    out_root = Path(output_root).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    cache_root = Path(cache_dir).resolve() if cache_dir else (Path("outputs") / "cache" / "cad_ir").resolve()

    discovered = classify_batch_folders(raw_root)
    if include_folders:
        allow = set(include_folders)
        discovered = [b for b in discovered if b["folder_name"] in allow]

    scanned_batches: list[dict[str, Any]] = []
    excluded_canceled: list[dict[str, Any]] = []

    total_active = sum(1 for x in discovered if x["category"] != "CANCELED_EXCLUDED" or include_canceled)
    done_active = 0
    for b in discovered:
        if b["category"] == "CANCELED_EXCLUDED" and not include_canceled:
            excluded_canceled.append(
                {
                    **b,
                    "reason": "目录含「取消加工/甲方制作」标识，默认不计入结算扫描范围（已留痕防误算）",
                }
            )
            continue

        done_active += 1
        batch_out = out_root / b["folder_name"]
        if progress_cb:
            progress_cb(
                "多批次扫描",
                done_active - 1,
                max(total_active, 1),
                f"[{done_active}/{total_active}] 正在扫描：{b['folder_name']}（{b['cad_count']} 张图）",
            )
        rep = run_audit_batch(
            input_dir=b["abs_path"],
            output_dir=batch_out,
            rule_path=rule_path,
            backend=backend,
            oda_path=oda_path,
            cache_dir=cache_root,
            render_svg=render_svg,
            project_name=b["folder_name"],
            progress_cb=(
                (lambda st, cur, tot, msg, bn=b["folder_name"], idx=done_active, t_act=total_active: progress_cb(
                    st, cur, tot, f"[{idx}/{t_act} {bn}] {msg}"
                ))
                if progress_cb
                else None
            ),
        )
        scanned_batches.append(
            {
                "folder_name": b["folder_name"],
                "category": b["category"],
                "batch_id": rep["meta"]["batch_id"],
                "batch_json": rep["artifacts"]["batch_json"],
                "excel_workbook": rep["artifacts"]["excel_workbook"],
                "rule_status": rep["meta"]["rule_status"],
                "stats": rep["stats"],
                "link_validation": rep["artifacts"]["link_validation"],
            }
        )

    summary = {
        "raw_root": str(Path(raw_root).resolve()),
        "output_root": str(out_root),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "rule_path": str(Path(rule_path).resolve()) if rule_path else None,
        "scanned_batch_count": len(scanned_batches),
        "excluded_canceled_count": len(excluded_canceled),
        "total_cad_scanned": sum(b["stats"]["cad_scanned_count"] for b in scanned_batches),
        "total_components": sum(b["stats"]["component_total"] for b in scanned_batches),
        "total_evidences": sum(b["stats"]["evidence_total"] for b in scanned_batches),
        "total_openings": sum(b["stats"].get("opening_total", 0) for b in scanned_batches),
        "scanned_batches": scanned_batches,
        "excluded_canceled_batches": excluded_canceled,
    }

    (out_root / "project_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_root / "project_summary.md").write_text(_render_project_summary_md(summary), encoding="utf-8")
    return summary


def run_multi_batch_rejudge(
    project_output_dir: str | Path,
    rule_path: str | Path,
    output_root: str | Path,
) -> dict[str, Any]:
    """对已完成扫描的多批次项目执行无重扫一键合同重判（严格校验规则已 CONFIRMED）。"""
    cfg = load_rule_config(rule_path)
    errs = validate_rule_config(cfg, require_confirmed=True)
    if errs:
        raise ValueError("合同规则未通过 CONFIRMED 校验：\n- " + "\n- ".join(errs))

    proj_dir = Path(project_output_dir).resolve()
    out_root = Path(output_root).resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    batch_jsons = sorted(proj_dir.rglob("batch_result.json"))
    if not batch_jsons:
        raise FileNotFoundError(f"目录中未找到任何 batch_result.json: {proj_dir}")

    rejudged_batches: list[dict[str, Any]] = []
    all_diffs: list[dict[str, Any]] = []

    for bj in batch_jsons:
        rel_folder = bj.parent.relative_to(proj_dir).as_posix()
        target_out = out_root / (rel_folder if rel_folder != "." else "rejudged")
        rep = rejudge_batch(bj, rule_path, target_out)
        diffs = rep.get("rule_change_diff") or []
        for d in diffs:
            all_diffs.append({"batch_folder": rel_folder, **d})
        rejudged_batches.append(
            {
                "batch_folder": rel_folder,
                "batch_id": rep["meta"]["batch_id"],
                "batch_json": rep["artifacts"]["batch_json"],
                "excel_workbook": rep["artifacts"]["excel_workbook"],
                "stats": rep["stats"],
                "affected_count": len(diffs),
            }
        )

    summary = {
        "source_project_dir": str(proj_dir),
        "rule_path": str(Path(rule_path).resolve()),
        "rule_version": (cfg.get("contract_ref") or {}).get("clause_number") or "CONFIRMED",
        "confirmed_by": (cfg.get("contract_ref") or {}).get("confirmed_by"),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "rejudged_batch_count": len(rejudged_batches),
        "total_affected_components": len(all_diffs),
        "group_totals": {
            "优先查图": sum(b["stats"]["group_counts"].get("优先查图", 0) for b in rejudged_batches),
            "待核": sum(b["stats"]["group_counts"].get("待核", 0) for b in rejudged_batches),
            "暂未发现": sum(b["stats"]["group_counts"].get("暂未发现", 0) for b in rejudged_batches),
        },
        "rejudged_batches": rejudged_batches,
        "affected_components": all_diffs,
    }
    (out_root / "rejudge_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def export_ground_truth_csv(
    batch_dir: str | Path,
    out_csv_path: str | Path,
) -> dict[str, Any]:
    """从指定批次（含工作台 SQLite 人工复核记录）导出方案第 10 节盲测基准 CSV。

    映射规则：
    - 人工结论「确认有超限开口」 -> has_exceeding_opening=true, status=CONFIRMED
    - 人工结论「已核未见超限」   -> has_exceeding_opening=false, status=CONFIRMED
    - 人工结论「保留待核」或未审 -> has_exceeding_opening=, status=UNDECIDED（待人工填写，不计入已判定样本）
    """
    bdir = Path(batch_dir).resolve()
    bj = bdir / "batch_result.json"
    db_path = bdir / "audit.sqlite"
    if not bj.is_file():
        raise FileNotFoundError(f"未找到 batch_result.json: {bj}")

    data = json.loads(bj.read_text(encoding="utf-8"))
    conclusions: dict[str, str] = {}
    if db_path.is_file():
        conn = db.connect_db(db_path)
        try:
            for r in conn.execute("SELECT component_no, manual_conclusion FROM components").fetchall():
                conclusions[r["component_no"].upper()] = (r["manual_conclusion"] or "").strip()
        finally:
            conn.close()

    out = Path(out_csv_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    confirmed_pos = 0
    confirmed_neg = 0
    undecided = 0

    with out.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["component_no", "has_exceeding_opening", "status", "system_group", "manual_conclusion", "note"])
        for c in data.get("components") or []:
            cno = c["component_no"]
            mc = conclusions.get(cno.upper(), (c.get("manual_conclusion") or "").strip())
            if mc == "确认有超限开口":
                flag, st = "true", "CONFIRMED"
                confirmed_pos += 1
            elif mc == "已核未见超限":
                flag, st = "false", "CONFIRMED"
                confirmed_neg += 1
            else:
                flag, st = "", "UNDECIDED"
                undecided += 1
            writer.writerow([cno, flag, st, c.get("system_group") or "", mc, c.get("top_evidence_summary") or ""])

    return {
        "csv_path": str(out),
        "total_components": confirmed_pos + confirmed_neg + undecided,
        "confirmed_positive": confirmed_pos,
        "confirmed_negative": confirmed_neg,
        "undecided": undecided,
    }


def _render_project_summary_md(summary: dict[str, Any]) -> str:
    lines = [
        "# 多批次项目扫描汇总报告",
        "",
        f"- 原始根目录（只读）：`{summary['raw_root']}`",
        f"- 生成时间：{summary['generated_at']} | 规则文件：`{summary['rule_path'] or '未配置（口径待核）'}`",
        f"- 已扫描批次：{summary['scanned_batch_count']} | 已隔离取消/甲方制作批次：{summary['excluded_canceled_count']}",
        f"- 累计扫描图纸：{summary['total_cad_scanned']} | 累计构件：{summary['total_components']} | 线索：{summary['total_evidences']} | B 版归并开口：{summary['total_openings']}",
        "",
        "## 已扫描批次明细",
        "",
        "| 批次目录 | 性质 | 图纸数 | 构件数 | 优先查图 | 待核 | 暂未发现 | 线索数 | B版开口 | 链接校验 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for b in summary["scanned_batches"]:
        st = b["stats"]
        gc = st.get("group_counts") or {}
        lv = b["link_validation"]
        lines.append(
            f"| `{b['folder_name']}` | {b['category']} | {st['cad_scanned_count']}/{st['cad_total_count']} | "
            f"{st['component_total']} | {gc.get('优先查图', 0)} | {gc.get('待核', 0)} | {gc.get('暂未发现', 0)} | "
            f"{st['evidence_total']} | {st.get('opening_total', 0)} | {lv['valid_links']}/{lv['checked_links']} |"
        )
    if summary["excluded_canceled_batches"]:
        lines.extend(["", "## 已隔离的取消加工 / 甲方制作批次（未计入结算汇总）", ""])
        for ex in summary["excluded_canceled_batches"]:
            lines.append(f"- `{ex['folder_name']}`（{ex['cad_count']} DWG, {ex['excel_count']} Excel）：{ex['reason']}")
    lines.append("")
    return "\n".join(lines)
