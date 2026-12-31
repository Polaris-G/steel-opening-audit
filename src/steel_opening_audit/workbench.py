"""第三步：A 版本地三栏复核工作台后端（仅监听 127.0.0.1，零外部依赖，SQLite 断点续审）。"""

from __future__ import annotations

from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
import threading
import urllib.parse
import uuid
from typing import Any

from . import __version__, db
from .app_paths import APP_NAME, ensure_user_rules_seeded, get_resource_root, is_frozen
from .batch_runner import run_multi_batch_scan
from .dwg_probe import detect_libredwg_node
from .exporter import export_audit_workbook
from .openings import consolidate_evidences_to_openings
from .pipeline import rejudge_batch, run_audit_batch
from .rules import load_rule_config, validate_rule_config
from .svg_render import render_evidence_svg

VALID_CONCLUSIONS = {
    "确认有超限开口",
    "保留待核",
    "已核未见超限",
    "",
}


def discover_batches(outputs_dir: Path) -> list[dict[str, Any]]:
    """自动发现 outputs/ 下含 batch_result.json 与 audit.sqlite 的已扫描批次。"""
    root = outputs_dir.resolve()
    if not root.exists():
        return []
    found: list[dict[str, Any]] = []
    for bj in sorted(root.rglob("batch_result.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        batch_dir = bj.parent
        db_path = batch_dir / "audit.sqlite"
        if not db_path.is_file():
            continue
        try:
            data = json.loads(bj.read_text(encoding="utf-8"))
            meta = data.get("meta") or {}
            stats = data.get("stats") or {}
            rel_key = batch_dir.relative_to(root).as_posix()
            # Count reviewed components directly from SQLite
            reviewed = 0
            conn = db.connect_db(db_path)
            try:
                reviewed = conn.execute(
                    "SELECT COUNT(*) FROM components WHERE manual_conclusion IS NOT NULL AND TRIM(manual_conclusion) != ''"
                ).fetchone()[0]
            finally:
                conn.close()
            found.append(
                {
                    "batch_key": rel_key,
                    "batch_id": meta.get("batch_id"),
                    "project_name": meta.get("project_name") or rel_key,
                    "rule_status": meta.get("rule_status") or "UNCONFIGURED",
                    "rule_confirmed": bool(meta.get("rule_confirmed")),
                    "finished_at": meta.get("finished_at") or "",
                    "component_total": stats.get("component_total", 0),
                    "reviewed_count": reviewed,
                    "evidence_total": stats.get("evidence_total", 0),
                    "issue_total": stats.get("issue_total", 0),
                }
            )
        except Exception:
            continue
    return found


def _safe_folder_slug(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name.strip())
    return cleaned[:48] or "project"


def _pick_native_folder(initial_dir: str | None = None) -> str:
    """调用 Windows 原生文件夹选择弹窗（tkinter，零外部依赖）。"""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    try:
        chosen = filedialog.askdirectory(
            title="选择包含图纸(DWG/DXF)与 Excel 清单的文件夹（只读）",
            initialdir=initial_dir if (initial_dir and Path(initial_dir).is_dir()) else None,
        )
        return str(Path(chosen).resolve()) if chosen else ""
    finally:
        root.destroy()


class JobManager:
    """管理桌面端后台异步扫描与合同重判任务，向前端提供实时进度。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}

    def create(self, kind: str, title: str) -> str:
        jid = f"job_{uuid.uuid4().hex[:10]}"
        with self._lock:
            self._jobs[jid] = {
                "job_id": jid,
                "kind": kind,
                "title": title,
                "status": "RUNNING",
                "stage": "准备中",
                "current": 0,
                "total": 100,
                "percent": 0,
                "message": "任务已提交...",
                "result_batch_key": None,
                "result_summary": None,
                "error": None,
                "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "finished_at": None,
            }
        return jid

    def update(self, jid: str, stage: str, current: int, total: int, message: str) -> None:
        pct = int(round((current / total) * 100)) if total > 0 else 0
        pct = max(0, min(99, pct))
        with self._lock:
            j = self._jobs.get(jid)
            if j and j["status"] == "RUNNING":
                j["stage"] = stage
                j["current"] = current
                j["total"] = total
                j["percent"] = pct
                j["message"] = message

    def complete(self, jid: str, batch_key: str | None, summary: dict[str, Any] | None, message: str) -> None:
        with self._lock:
            j = self._jobs.get(jid)
            if j:
                j["status"] = "COMPLETED"
                j["stage"] = "完成"
                j["percent"] = 100
                j["message"] = message
                j["result_batch_key"] = batch_key
                j["result_summary"] = summary
                j["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def fail(self, jid: str, error_msg: str) -> None:
        with self._lock:
            j = self._jobs.get(jid)
            if j:
                j["status"] = "FAILED"
                j["stage"] = "失败"
                j["error"] = error_msg
                j["message"] = f"任务失败：{error_msg}"
                j["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def get(self, jid: str) -> dict[str, Any] | None:
        with self._lock:
            j = self._jobs.get(jid)
            return dict(j) if j else None

    def list_recent(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in reversed(list(self._jobs.values()))[:20]]


class WorkbenchStore:
    """管理单个或多个输出批次的只读原图白名单、SQLite 断点续审状态、规则库与后台任务。"""

    def __init__(self, outputs_dir: str | Path, cache_dir: str | Path | None = None) -> None:
        self.outputs_dir = Path(outputs_dir).resolve()
        self.outputs_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir = Path(cache_dir).resolve() if cache_dir else (self.outputs_dir / "cache" / "cad_ir")
        self.rules_dir = ensure_user_rules_seeded(self.outputs_dir)
        self.jobs = JobManager()
        self._batch_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def get_app_info(self) -> dict[str, Any]:
        ld = detect_libredwg_node()
        return {
            "app_name": APP_NAME,
            "version": __version__,
            "is_frozen": is_frozen(),
            "data_dir": str(self.outputs_dir),
            "rules_dir": str(self.rules_dir),
            "cache_dir": str(self.cache_dir),
            "node_ready": bool(ld.get("node_available") and ld.get("libredwg_installed")),
        }

    def list_rules(self) -> list[dict[str, Any]]:
        """列出用户数据目录 rules/（以及源码开发态 data/templates/）下全部合同规则 JSON。"""
        items: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        search_dirs = [self.rules_dir]
        dev_tpl = get_resource_root() / "data" / "templates"
        if dev_tpl.is_dir() and dev_tpl.resolve() != self.rules_dir.resolve():
            search_dirs.append(dev_tpl)

        for d in search_dirs:
            for p in sorted(d.glob("*.json")):
                if "layer_map" in p.name or p.name in seen_names:
                    continue
                seen_names.add(p.name)
                try:
                    cfg = json.loads(p.read_text(encoding="utf-8"))
                    ref = cfg.get("contract_ref") or {}
                    items.append(
                        {
                            "name": p.stem,
                            "filename": p.name,
                            "path": str(p.resolve()),
                            "status": cfg.get("status") or "UNCONFIGURED",
                            "clause_number": ref.get("clause_number") or "",
                            "confirmed_by": ref.get("confirmed_by") or "",
                            "clause_text": ref.get("clause_text") or "",
                            "config": cfg,
                        }
                    )
                except Exception:
                    continue
        # Confirmed rules first
        items.sort(key=lambda x: (0 if x["status"] == "CONFIRMED" else 1, x["filename"]))
        return items

    def save_rule(self, rule_name: str, rule_config: dict[str, Any]) -> dict[str, Any]:
        """校验并保存规则到用户数据目录 rules/ 下（永不覆盖内置空白模板）。"""
        safe_stem = _safe_folder_slug(rule_name)
        if safe_stem in ("contract_rule_template", "sample_contract_rule_v1"):
            safe_stem = f"{safe_stem}_自定义"
        errs = validate_rule_config(rule_config, require_confirmed=(str(rule_config.get("status", "")).upper() == "CONFIRMED"))
        if errs:
            raise ValueError("规则校验未通过：" + "；".join(errs))

        target = self.rules_dir / f"{safe_stem}.json"
        target.write_text(json.dumps(rule_config, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "path": str(target.resolve()), "filename": target.name, "status": rule_config.get("status")}

    def start_scan_job(
        self,
        input_dir: str,
        project_name: str,
        mode: str = "single",
        rule_path: str | None = None,
        render_svg: bool = True,
    ) -> dict[str, Any]:
        """启动后台异步扫描任务（单批次或多批次），结果写入用户数据目录。"""
        in_path = Path(input_dir).resolve()
        if not in_path.is_dir():
            raise FileNotFoundError(f"输入目录不存在：{input_dir}")
        if rule_path:
            cfg = load_rule_config(rule_path)
            errs = validate_rule_config(cfg, require_confirmed=False)
            if errs:
                raise ValueError("规则校验失败：" + "；".join(errs))

        proj_title = project_name.strip() or in_path.name
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_folder_name = f"scan_{_safe_folder_slug(proj_title)}_{ts}"
        out_dir = self.outputs_dir / out_folder_name
        jid = self.jobs.create("scan", proj_title)

        def worker() -> None:
            try:
                def cb(stage: str, cur: int, tot: int, msg: str) -> None:
                    self.jobs.update(jid, stage, cur, tot, msg)

                if mode == "multi":
                    summary = run_multi_batch_scan(
                        raw_root=in_path,
                        output_root=out_dir,
                        rule_path=rule_path or None,
                        backend="auto",
                        cache_dir=self.cache_dir,
                        render_svg=render_svg,
                        progress_cb=cb,
                    )
                    first_key = None
                    if summary["scanned_batches"]:
                        first_bj = Path(summary["scanned_batches"][0]["batch_json"])
                        first_key = first_bj.parent.relative_to(self.outputs_dir).as_posix()
                    self.jobs.complete(
                        jid,
                        first_key,
                        {"scanned_batches": summary["scanned_batch_count"], "excluded_canceled": summary["excluded_canceled_count"]},
                        f"多批次扫描完成：共 {summary['scanned_batch_count']} 批（跳过取消加工 {summary['excluded_canceled_count']} 批），{summary['total_cad_scanned']} 张图",
                    )
                else:
                    rep = run_audit_batch(
                        input_dir=in_path,
                        output_dir=out_dir,
                        rule_path=rule_path or None,
                        backend="auto",
                        cache_dir=self.cache_dir,
                        render_svg=render_svg,
                        project_name=proj_title,
                        progress_cb=cb,
                    )
                    bkey = out_dir.relative_to(self.outputs_dir).as_posix()
                    self.jobs.complete(
                        jid,
                        bkey,
                        rep["stats"],
                        f"扫描完成：{rep['stats']['component_total']} 构件，{rep['stats']['evidence_total']} 线索，{rep['stats'].get('opening_total', 0)} 处开口",
                    )
            except Exception as exc:
                self.jobs.fail(jid, f"{type(exc).__name__}: {exc}")

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "job_id": jid, "output_dir": str(out_dir)}

    def start_rejudge_job(self, batch_key: str, rule_path: str) -> dict[str, Any]:
        """对已有批次按已确认合同规则启动无重扫一键重判任务。"""
        bdir, data = self._load_batch_json(batch_key)
        cfg = load_rule_config(rule_path)
        errs = validate_rule_config(cfg, require_confirmed=True)
        if errs:
            raise ValueError("合同重判仅允许使用已确认规则：" + "；".join(errs))

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        base_name = _safe_folder_slug(data["meta"].get("project_name") or bdir.name)
        out_dir = self.outputs_dir / f"rejudge_{base_name}_{ts}"
        jid = self.jobs.create("rejudge", f"重判：{data['meta'].get('project_name') or batch_key}")

        def worker() -> None:
            try:
                self.jobs.update(jid, "规则重判", 30, 100, "正在基于历史批次缓存执行合同规则重判（不重扫图纸）...")
                rep = rejudge_batch(bdir / "batch_result.json", rule_path, out_dir)
                new_key = out_dir.relative_to(self.outputs_dir).as_posix()
                gc = rep["stats"].get("group_counts") or {}
                self.jobs.complete(
                    jid,
                    new_key,
                    rep["stats"],
                    f"重判完成：优先查图 {gc.get('优先查图', 0)} / 待核 {gc.get('待核', 0)} / 暂未发现 {gc.get('暂未发现', 0)}（受影响 {len(rep.get('rule_change_diff') or [])} 个构件）",
                )
            except Exception as exc:
                self.jobs.fail(jid, f"{type(exc).__name__}: {exc}")

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "job_id": jid}

    def open_data_dir(self) -> dict[str, Any]:
        if sys.platform == "win32":
            os.startfile(str(self.outputs_dir))  # type: ignore[attr-defined]
            return {"ok": True, "message": f"已在资源管理器打开数据目录：{self.outputs_dir}"}
        return {"ok": True, "message": f"用户数据目录：{self.outputs_dir}"}

    def _resolve_batch_dir(self, batch_key: str) -> Path:
        candidate = (self.outputs_dir / batch_key).resolve()
        try:
            candidate.relative_to(self.outputs_dir)
        except ValueError as exc:
            raise PermissionError("非法的批次路径") from exc
        if not (candidate / "batch_result.json").is_file() or not (candidate / "audit.sqlite").is_file():
            raise FileNotFoundError(f"批次不存在或缺少 batch_result.json / audit.sqlite: {batch_key}")
        return candidate

    def _load_batch_json(self, batch_key: str) -> tuple[Path, dict[str, Any]]:
        bdir = self._resolve_batch_dir(batch_key)
        bj = bdir / "batch_result.json"
        mtime = bj.stat().st_mtime
        cached = self._batch_cache.get(batch_key)
        if cached and cached[0] == mtime:
            return bdir, cached[1]
        data = json.loads(bj.read_text(encoding="utf-8"))
        self._batch_cache[batch_key] = (mtime, data)
        return bdir, data

    def _ensure_openings_populated(self, bdir: Path, data: dict[str, Any]) -> None:
        """兼容旧版批次：自动升级 openings 表结构并在空表时按 B 版规则归并初始化（不重扫图纸）。"""
        db_path = bdir / "audit.sqlite"
        conn = db.connect_db(db_path)
        try:
            db.ensure_b_version_schema(conn)
            existing_cnt = conn.execute("SELECT COUNT(*) FROM openings").fetchone()[0]
            if existing_cnt == 0:
                openings = data.get("openings")
                if not openings:
                    bom_rels = ((data.get("_cache_payload") or {}).get("inventory_report") or {}).get("bom_relations") or []
                    openings = consolidate_evidences_to_openings(
                        evidences=data.get("evidences") or [],
                        components=data.get("components") or [],
                        bom_relations=bom_rels,
                        bom_qty_semantics=(data.get("stats") or {}).get("bom_qty_semantics"),
                    )
                batch_id = data["meta"]["batch_id"]
                for op in openings:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO openings(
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
            conn.commit()
        finally:
            conn.close()

    def _row_to_opening(self, r: Any) -> dict[str, Any]:
        return {
            "opening_id": r["opening_id"],
            "component_no": r["component_no"],
            "part_no": r["part_no"],
            "target_type": r["target_type"],
            "target_no": r["target_no"],
            "source_rel_path": r["source_rel_path"] or "",
            "shape_type": r["shape_type"],
            "location": json.loads(r["location_json"]) if r["location_json"] else {},
            "view_evidence_ids": json.loads(r["view_evidence_ids_json"]) if r["view_evidence_ids_json"] else [],
            "cross_view_evidence_ids": json.loads(r["cross_view_evidence_ids_json"]) if r["cross_view_evidence_ids_json"] else [],
            "dim_value_mm": r["dim_value_mm"],
            "dim_uncertainty_mm": r["dim_uncertainty_mm"],
            "dim_source": r["dim_source"] or "",
            "dim_conflict": json.loads(r["dim_conflict_json"]) if r["dim_conflict_json"] else None,
            "metrics": json.loads(r["metrics_json"]) if r["metrics_json"] else {},
            "count_in_part": r["count_in_part"] or 1,
            "is_quantity_group": bool(r["is_quantity_group"]),
            "parts_per_component": r["parts_per_component"],
            "batch_part_qty": r["batch_part_qty"],
            "component_qty": r["component_qty"],
            "location_verified": bool(r["location_verified"]),
            "dim_verified": bool(r["dim_verified"]),
            "qty_verified": bool(r["qty_verified"]),
            "measurable_flag": bool(r["measurable_flag"]),
            "review_note": r["review_note"] or "",
            "status": r["status"] or "ACTIVE",
        }

    def _load_sqlite_state(self, db_path: Path) -> dict[str, Any]:
        conn = db.connect_db(db_path)
        try:
            db.ensure_b_version_schema(conn)
            comp_rows = conn.execute(
                "SELECT component_no, manual_conclusion, has_unresolved_issues FROM components"
            ).fetchall()
            conclusions = {r["component_no"].upper(): (r["manual_conclusion"] or "") for r in comp_rows}

            manual_evs = conn.execute(
                """
                SELECT evidence_id, component_no, part_no, source_channel, raw_text,
                       geometry_json, bbox_json, dim_value_mm, dim_uncertainty_mm,
                       dim_source, rule_match_status, rule_reason
                FROM evidences
                WHERE source_channel = '人工补录'
                ORDER BY rowid ASC
                """
            ).fetchall()
            manual_ev_list = []
            for r in manual_evs:
                geom = json.loads(r["geometry_json"]) if r["geometry_json"] else {}
                manual_ev_list.append(
                    {
                        "evidence_id": r["evidence_id"],
                        "component_no": r["component_no"],
                        "part_no": r["part_no"] or "",
                        "source_channel": r["source_channel"],
                        "source_rel_path": "人工补录",
                        "source_file_abs": None,
                        "layer": "MANUAL",
                        "scale_label": "-",
                        "shape_type": geom.get("shape_type") or "人工补录开口",
                        "raw_text": r["raw_text"] or "",
                        "dim_summary": r["raw_text"] or "",
                        "bbox": json.loads(r["bbox_json"]) if r["bbox_json"] else None,
                        "count_in_drawing": geom.get("count_in_drawing") or 1,
                        "dim_value_mm": r["dim_value_mm"],
                        "dim_uncertainty_mm": r["dim_uncertainty_mm"],
                        "dim_source": r["dim_source"] or "人工实测/补录",
                        "rule_match_status": r["rule_match_status"] or "人工补录",
                        "rule_reason": r["rule_reason"] or "",
                        "svg_abs_path": None,
                    }
                )

            decisions = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT decision_id, target_type, target_id, prev_status, new_status,
                           reviewer, reason, decided_at
                    FROM review_decisions
                    ORDER BY rowid DESC
                    """
                ).fetchall()
            ]
            opening_rows = conn.execute("SELECT * FROM openings ORDER BY rowid ASC").fetchall()
            openings_list = [self._row_to_opening(r) for r in opening_rows]

            return {
                "conclusions": conclusions,
                "manual_evidences": manual_ev_list,
                "openings": openings_list,
                "decisions": decisions,
            }
        finally:
            conn.close()

    def get_overview(self, batch_key: str) -> dict[str, Any]:
        bdir, data = self._load_batch_json(batch_key)
        state = self._load_sqlite_state(bdir / "audit.sqlite")
        conclusions = state["conclusions"]
        manual_ev_counts: dict[str, int] = {}
        for me in state["manual_evidences"]:
            if me["component_no"]:
                k = me["component_no"].upper()
                manual_ev_counts[k] = manual_ev_counts.get(k, 0) + 1

        comps_merged = []
        reviewed_count = 0
        for c in data.get("components") or []:
            cu = c["component_no"].upper()
            mc = conclusions.get(cu, c.get("manual_conclusion") or "")
            if mc.strip():
                reviewed_count += 1
            item = dict(c)
            item["manual_conclusion"] = mc
            item["evidence_count"] = int(c.get("evidence_count", 0)) + manual_ev_counts.get(cu, 0)
            comps_merged.append(item)

        stats = dict(data.get("stats") or {})
        stats["reviewed_count"] = reviewed_count
        stats["remaining_count"] = max(0, len(comps_merged) - reviewed_count)

        return {
            "batch_key": batch_key,
            "meta": data.get("meta") or {},
            "stats": stats,
            "components": comps_merged,
            "unlinked_cads": data.get("unlinked_cads") or [],
            "issues": data.get("issues") or [],
        }

    def get_component_detail(self, batch_key: str, component_no: str) -> dict[str, Any]:
        bdir, data = self._load_batch_json(batch_key)
        self._ensure_openings_populated(bdir, data)
        state = self._load_sqlite_state(bdir / "audit.sqlite")
        cu = component_no.upper()

        comp = next((c for c in (data.get("components") or []) if c["component_no"].upper() == cu), None)
        if comp is None:
            raise FileNotFoundError(f"构件不存在: {component_no}")

        comp_out = dict(comp)
        comp_out["manual_conclusion"] = state["conclusions"].get(cu, comp.get("manual_conclusion") or "")

        # Gather all evidences (auto + manual additions)
        auto_evs = [e for e in (data.get("evidences") or []) if (e.get("component_no") or "").upper() == cu]
        manual_evs = [e for e in state["manual_evidences"] if (e.get("component_no") or "").upper() == cu]
        evidences = auto_evs + manual_evs

        # Build drawing tabs: component drawing(s) + all linked part drawings (keeping coordinates strictly per source drawing!)
        files_by_rel = {f["rel_path"]: f for f in (data.get("files") or [])}
        drawings: list[dict[str, Any]] = []
        seen_rels: set[str] = set()

        # 1. Component CADs (prioritize revisions with evidences first)
        comp_drawings_tmp: list[dict[str, Any]] = []
        for f in data.get("files") or []:
            if f.get("file_ext", "").lower() not in (".dwg", ".dxf"):
                continue
            if (f.get("drawing_no") or "").upper() == cu and f["rel_path"] not in seen_rels:
                seen_rels.add(f["rel_path"])
                comp_drawings_tmp.append(
                    {
                        "label": f"构件图: {Path(f['rel_path']).name}",
                        "role": "构件图",
                        "rel_path": f["rel_path"],
                        "abs_path": f["abs_path"],
                        "parse_status": f.get("parse_status") or "",
                        "revision": f.get("revision") or "",
                        "effective_basis": f.get("effective_basis") or "",
                        "evidence_count": sum(1 for e in auto_evs if e.get("source_rel_path") == f["rel_path"]),
                    }
                )
        comp_drawings_tmp.sort(key=lambda d: (-d["evidence_count"], d["label"]))
        drawings.extend(comp_drawings_tmp)

        # 2. Linked part CADs (prioritize ones that have evidences)
        linked_part_names = set(comp.get("linked_part_files") or [])
        ev_source_rels = {e.get("source_rel_path") for e in auto_evs if e.get("source_rel_path")}
        part_drawings_tmp: list[dict[str, Any]] = []
        for f in data.get("files") or []:
            if f.get("file_ext", "").lower() not in (".dwg", ".dxf"):
                continue
            if f["rel_path"] in seen_rels:
                continue
            fname = Path(f["rel_path"]).name
            if fname in linked_part_names or f["rel_path"] in ev_source_rels:
                seen_rels.add(f["rel_path"])
                part_drawings_tmp.append(
                    {
                        "label": f"零件图: {fname}",
                        "role": "零件图",
                        "rel_path": f["rel_path"],
                        "abs_path": f["abs_path"],
                        "parse_status": f.get("parse_status") or "",
                        "revision": f.get("revision") or "",
                        "effective_basis": f.get("effective_basis") or "",
                        "evidence_count": sum(1 for e in auto_evs if e.get("source_rel_path") == f["rel_path"]),
                    }
                )
        part_drawings_tmp.sort(key=lambda d: (-d["evidence_count"], d["label"]))
        drawings.extend(part_drawings_tmp)

        # Component-scoped issues + review decisions
        comp_issues = [
            i
            for i in (data.get("issues") or [])
            if (i.get("component_no") or "").upper() == cu or (i.get("rel_path") in seen_rels)
        ]
        comp_decisions = [d for d in state["decisions"] if (d.get("target_id") or "").upper() == cu]

        can_mark_clear = len(comp_out.get("unresolved_items") or []) == 0
        block_clear_reason = (
            ""
            if can_mark_clear
            else f"存在未解决缺项/异常，方案规定禁止直接选 3（已核未见超限）：{'；'.join(comp_out['unresolved_items'])}"
        )

        comp_openings = [
            op
            for op in state["openings"]
            if (op.get("component_no") or "").upper() == cu and op.get("status", "ACTIVE") == "ACTIVE"
        ]
        fully_verified_ops = sum(
            1 for op in comp_openings if op["location_verified"] and op["dim_verified"] and op["qty_verified"]
        )

        return {
            "component": comp_out,
            "drawings": drawings,
            "evidences": evidences,
            "openings": comp_openings,
            "b_progress": {
                "total_openings": len(comp_openings),
                "verified_openings": fully_verified_ops,
                "conflict_openings": sum(1 for op in comp_openings if op.get("dim_conflict")),
            },
            "issues": comp_issues,
            "decisions": comp_decisions,
            "can_mark_clear": can_mark_clear,
            "block_clear_reason": block_clear_reason,
            "file_count_known": len(files_by_rel),
        }

    def get_drawing_svg(self, batch_key: str, rel_path: str) -> str:
        """返回指定原图的红框 SVG 叠加图（已有直接读；未预渲染则从 CAD IR 缓存即时渲染）。"""
        bdir, data = self._load_batch_json(batch_key)
        f = next((x for x in (data.get("files") or []) if x["rel_path"] == rel_path), None)
        if f is None:
            raise FileNotFoundError(f"图纸不在本批次文件清单中: {rel_path}")

        # Gather all evidences + B-version manually boxed openings originating from THIS exact drawing
        self._ensure_openings_populated(bdir, data)
        state = self._load_sqlite_state(bdir / "audit.sqlite")
        raw_evs_on_file = [e for e in (data.get("evidences") or []) if e.get("source_rel_path") == rel_path]
        dedup_evs: list[dict[str, Any]] = []
        seen_box_keys: set[tuple[Any, ...]] = set()
        for e in raw_evs_on_file:
            bkey = (e.get("shape_type"), e.get("dim_value_mm"), tuple(e.get("bbox") or []))
            if bkey in seen_box_keys:
                continue
            seen_box_keys.add(bkey)
            dedup_evs.append(e)

        # Include ACTIVE B-version openings that have a custom bbox on this drawing (e.g. manual boxed or split)
        for op in state["openings"]:
            if op.get("status", "ACTIVE") != "ACTIVE" or op.get("source_rel_path") != rel_path:
                continue
            bbox = (op.get("location") or {}).get("bbox")
            if not bbox or len(bbox) != 4:
                continue
            # Always emit opening box keyed by opening_id so clicking B-version opening focuses its exact box
            dedup_evs.append(
                {
                    "evidence_id": op["opening_id"],
                    "shape_type": op["shape_type"],
                    "dim_value_mm": op["dim_value_mm"],
                    "dim_summary": f"{op['shape_type']} {op['dim_value_mm'] or '待测'} ({op['dim_source']})",
                    "bbox": bbox,
                }
            )

        # Render fresh/cached SVG with exact evidence_id attributes so Space-bar zoom targets the exact box
        ev_dir = bdir / "evidence_workbench"
        safe_name = f"{f['sha256'][:12]}_{Path(rel_path).stem}.svg"
        target_svg = ev_dir / safe_name

        # Locate cached CAD IR by sha256
        sha_prefix = f["sha256"][:16]
        ir_candidates = sorted(self.cache_dir.glob(f"{sha_prefix}_*.json"))
        if ir_candidates:
            ir = json.loads(ir_candidates[0].read_text(encoding="utf-8"))
            render_evidence_svg(ir, dedup_evs, target_svg, title=rel_path)
            return target_svg.read_text(encoding="utf-8")

        # Fallback: serve pre-rendered SVG if available
        for e in raw_evs_on_file:
            sp = e.get("svg_abs_path")
            if sp and Path(sp).is_file():
                return Path(sp).read_text(encoding="utf-8")

        # Graceful placeholder SVG when drawing wasn't extracted yet (e.g. unsampled or failed parse)
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 420" width="800" height="420">'
            '<rect width="800" height="420" fill="#f8fafc"/>'
            '<text x="400" y="195" text-anchor="middle" fill="#475569" font-size="20" font-family="sans-serif">'
            f'图纸尚未解析或未命中缓存：{rel_path}'
            '</text>'
            '<text x="400" y="232" text-anchor="middle" fill="#64748b" font-size="14" font-family="sans-serif">'
            '可运行全量 audit-scan 补齐缓存，或点击右上角“打开原图”用本地 CAD 查看'
            '</text></svg>'
        )

    def submit_review(
        self,
        batch_key: str,
        component_no: str,
        new_status: str,
        reviewer: str,
        reason: str,
    ) -> dict[str, Any]:
        """保存人工复核结论（1/2/3/撤销），严格拦截缺项未解决时选 3，并只追加审核日志。"""
        if new_status not in VALID_CONCLUSIONS:
            raise ValueError(f"无效的人工结论: {new_status}")
        bdir, data = self._load_batch_json(batch_key)
        cu = component_no.upper()
        comp = next((c for c in (data.get("components") or []) if c["component_no"].upper() == cu), None)
        if comp is None:
            raise FileNotFoundError(f"构件不存在: {component_no}")

        unresolved = comp.get("unresolved_items") or []
        if new_status == "已核未见超限" and unresolved:
            raise ValueError(
                f"禁止直接选 3（已核未见超限）：该构件存在未解决缺项/异常（{'；'.join(unresolved)}）"
            )

        db_path = bdir / "audit.sqlite"
        batch_id = data["meta"]["batch_id"]
        conn = db.connect_db(db_path)
        try:
            row = conn.execute(
                "SELECT component_id, manual_conclusion FROM components WHERE UPPER(component_no) = ?",
                (cu,),
            ).fetchone()
            prev_status = (row["manual_conclusion"] or "") if row else ""
            if row:
                conn.execute(
                    "UPDATE components SET manual_conclusion = ? WHERE component_id = ?",
                    (new_status, row["component_id"]),
                )
            dec_id = db.append_review_decision(
                conn,
                batch_id=batch_id,
                target_type="component",
                target_id=comp["component_no"],
                prev_status=prev_status or "(未复核)",
                new_status=new_status or "(撤销复核)",
                reviewer=reviewer.strip() or "结算员",
                reason=reason.strip() or ("人工快捷键复核" if new_status else "撤销原人工结论"),
            )
            conn.commit()
            return {
                "ok": True,
                "decision_id": dec_id,
                "component_no": comp["component_no"],
                "prev_status": prev_status,
                "new_status": new_status,
            }
        finally:
            conn.close()

    def add_manual_evidence(
        self,
        batch_key: str,
        component_no: str,
        shape_type: str,
        description: str,
        dim_value_mm: float | None,
        part_no: str,
        reviewer: str,
    ) -> dict[str, Any]:
        """人工补录遗漏开口线索，写入 SQLite evidences 并追加审核历史。"""
        bdir, data = self._load_batch_json(batch_key)
        cu = component_no.upper()
        comp = next((c for c in (data.get("components") or []) if c["component_no"].upper() == cu), None)
        if comp is None:
            raise FileNotFoundError(f"构件不存在: {component_no}")

        db_path = bdir / "audit.sqlite"
        batch_id = data["meta"]["batch_id"]
        conn = db.connect_db(db_path)
        try:
            # Find any source_file_id belonging to this batch so FK constraint holds cleanly
            sf_row = conn.execute(
                "SELECT file_id FROM source_files WHERE batch_id = ? AND UPPER(COALESCE(drawing_no,'')) = ? LIMIT 1",
                (batch_id, cu),
            ).fetchone()
            if sf_row is None:
                sf_row = conn.execute("SELECT file_id FROM source_files WHERE batch_id = ? LIMIT 1", (batch_id,)).fetchone()
            if sf_row is None:
                raise RuntimeError("批次缺少 source_files 记录，无法补录证据")

            ev_id = db.new_id("EV-MAN")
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
                    ev_id,
                    batch_id,
                    comp["component_no"],
                    part_no.strip() or None,
                    sf_row["file_id"],
                    "Manual",
                    "-",
                    "",
                    "人工补录",
                    description.strip(),
                    json.dumps({"shape_type": shape_type.strip() or "人工补录开口", "count_in_drawing": 1}, ensure_ascii=False),
                    None,
                    dim_value_mm,
                    0.0 if dim_value_mm is not None else None,
                    "人工实测/补录",
                    "人工补录",
                    f"由 {reviewer.strip() or '结算员'} 人工补录遗漏线索",
                ),
            )
            db.append_review_decision(
                conn,
                batch_id=batch_id,
                target_type="component",
                target_id=comp["component_no"],
                prev_status="自动线索",
                new_status=f"补录线索:{ev_id}",
                reviewer=reviewer.strip() or "结算员",
                reason=f"[{shape_type}] {description.strip()}",
            )
            conn.commit()
            return {"ok": True, "evidence_id": ev_id}
        finally:
            conn.close()

    def update_opening_review(
        self,
        batch_key: str,
        opening_id: str,
        location_verified: bool,
        dim_verified: bool,
        qty_verified: bool,
        measurable_flag: bool,
        dim_value_mm: float | None,
        count_in_part: int | None,
        review_note: str,
        reviewer: str,
    ) -> dict[str, Any]:
        """B 版逐处终审保存（独立勾选已定位/尺寸已核/数量已核/是否计量，支持人工补录或留空尺寸）。"""
        bdir, data = self._load_batch_json(batch_key)
        self._ensure_openings_populated(bdir, data)
        db_path = bdir / "audit.sqlite"
        batch_id = data["meta"]["batch_id"]
        conn = db.connect_db(db_path)
        try:
            row = conn.execute("SELECT * FROM openings WHERE opening_id = ?", (opening_id,)).fetchone()
            if row is None:
                raise FileNotFoundError(f"开口记录不存在: {opening_id}")
            old_dim = row["dim_value_mm"]
            new_dim_source = row["dim_source"] or ""
            dim_conflict_json = row["dim_conflict_json"]
            if dim_value_mm != old_dim and dim_value_mm is not None:
                new_dim_source = "人工实测/核定"
                dim_conflict_json = None  # Manual value resolves conflict while audit log retains history
            new_count = int(count_in_part) if (count_in_part is not None and int(count_in_part) >= 1) else (row["count_in_part"] or 1)
            conn.execute(
                """
                UPDATE openings
                SET location_verified = ?, dim_verified = ?, qty_verified = ?, measurable_flag = ?,
                    dim_value_mm = ?, dim_source = ?, dim_conflict_json = ?,
                    count_in_part = ?, is_quantity_group = ?, review_note = ?
                WHERE opening_id = ?
                """,
                (
                    1 if location_verified else 0,
                    1 if dim_verified else 0,
                    1 if qty_verified else 0,
                    1 if measurable_flag else 0,
                    dim_value_mm,
                    new_dim_source,
                    dim_conflict_json,
                    new_count,
                    1 if new_count > 1 else 0,
                    review_note.strip(),
                    opening_id,
                ),
            )
            summary = (
                f"定位:{int(location_verified)} 尺寸:{int(dim_verified)} 数量:{int(qty_verified)} "
                f"计量:{int(measurable_flag)} 尺寸值:{dim_value_mm if dim_value_mm is not None else '留空'} 数量:{new_count}"
            )
            db.append_review_decision(
                conn,
                batch_id=batch_id,
                target_type="opening",
                target_id=row["component_no"] or opening_id,
                prev_status=f"{opening_id}(尺寸:{old_dim})",
                new_status=f"{opening_id} 逐处终审",
                reviewer=reviewer.strip() or "结算员",
                reason=f"{summary} | {review_note.strip() or '逐处核验更新'}",
            )
            conn.commit()
            return {"ok": True, "opening_id": opening_id}
        finally:
            conn.close()

    def split_opening(
        self,
        batch_key: str,
        opening_id: str,
        reviewer: str,
        reason: str,
    ) -> dict[str, Any]:
        """方案第 08 节：人工拆分错误合并的开口或数量组，原记录标 SPLIT 保留依据，生成独立子开口。"""
        bdir, data = self._load_batch_json(batch_key)
        self._ensure_openings_populated(bdir, data)
        db_path = bdir / "audit.sqlite"
        batch_id = data["meta"]["batch_id"]
        ev_by_id = {e["evidence_id"]: e for e in (data.get("evidences") or [])}
        conn = db.connect_db(db_path)
        try:
            row = conn.execute("SELECT * FROM openings WHERE opening_id = ?", (opening_id,)).fetchone()
            if row is None:
                raise FileNotFoundError(f"开口记录不存在: {opening_id}")
            if row["status"] != "ACTIVE":
                raise ValueError(f"开口 {opening_id} 状态为 {row['status']}，不可重复拆分")

            ev_ids = json.loads(row["view_evidence_ids_json"]) if row["view_evidence_ids_json"] else []
            cnt = int(row["count_in_part"] or 1)
            new_ids: list[str] = []

            if len(ev_ids) >= 2:
                # Split by underlying evidences (each evidence becomes its own opening)
                for idx, eid in enumerate(ev_ids, start=1):
                    ev = ev_by_id.get(eid) or {}
                    child_id = f"{opening_id}_S{idx}"
                    new_ids.append(child_id)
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
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, ?, 'ACTIVE')
                        """,
                        (
                            child_id,
                            batch_id,
                            row["component_no"],
                            row["part_no"],
                            row["target_type"],
                            row["target_no"],
                            row["source_rel_path"],
                            ev.get("shape_type") or row["shape_type"],
                            json.dumps({"bbox": ev.get("bbox"), "layer": ev.get("layer") or ""}, ensure_ascii=False),
                            json.dumps([eid], ensure_ascii=False),
                            row["cross_view_evidence_ids_json"],
                            ev.get("dim_value_mm"),
                            ev.get("dim_uncertainty_mm"),
                            ev.get("dim_source") or "拆分独立证据",
                            None,
                            json.dumps(ev.get("metrics") or {}, ensure_ascii=False),
                            int(ev.get("count_in_drawing") or 1),
                            1 if int(ev.get("count_in_drawing") or 1) > 1 else 0,
                            row["parts_per_component"],
                            row["batch_part_qty"],
                            row["component_qty"],
                            f"从 {opening_id} 拆分（{reason.strip() or '人工拆分误合并'}）",
                        ),
                    )
            elif cnt >= 2:
                # Split quantity group (capped cleanly at 10 per split action to avoid accidental huge explosions)
                n_parts = min(cnt, 20)
                for idx in range(1, n_parts + 1):
                    child_id = f"{opening_id}_Q{idx}"
                    new_ids.append(child_id)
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
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, 0, 0, 0, 0, ?, 'ACTIVE')
                        """,
                        (
                            child_id,
                            batch_id,
                            row["component_no"],
                            row["part_no"],
                            row["target_type"],
                            row["target_no"],
                            row["source_rel_path"],
                            row["shape_type"],
                            row["location_json"],
                            row["view_evidence_ids_json"],
                            row["cross_view_evidence_ids_json"],
                            row["dim_value_mm"],
                            row["dim_uncertainty_mm"],
                            row["dim_source"],
                            row["dim_conflict_json"],
                            row["metrics_json"],
                            row["parts_per_component"],
                            row["batch_part_qty"],
                            row["component_qty"],
                            f"由数量组 {opening_id} 拆分第 {idx}/{n_parts} 处（位置待分别核定）",
                        ),
                    )
            else:
                raise ValueError(f"开口 {opening_id} 仅有单条证据且数量为 1，无需拆分")

            conn.execute(
                "UPDATE openings SET status = 'SPLIT', review_note = ? WHERE opening_id = ?",
                (f"已拆分为 {', '.join(new_ids)}：{reason.strip() or '人工拆分'}", opening_id),
            )
            db.append_review_decision(
                conn,
                batch_id=batch_id,
                target_type="opening",
                target_id=row["component_no"] or opening_id,
                prev_status=f"{opening_id}(ACTIVE)",
                new_status=f"拆分->{','.join(new_ids[:4])}",
                reviewer=reviewer.strip() or "结算员",
                reason=reason.strip() or "人工拆分错误合并/数量组",
            )
            conn.commit()
            return {"ok": True, "parent_opening_id": opening_id, "child_opening_ids": new_ids}
        finally:
            conn.close()

    def add_manual_boxed_opening(
        self,
        batch_key: str,
        component_no: str,
        source_rel_path: str,
        bbox: list[float],
        shape_type: str,
        dim_value_mm: float | None,
        count_in_part: int,
        part_no: str,
        review_note: str,
        reviewer: str,
    ) -> dict[str, Any]:
        """方案第 08/12 节：在图纸上交互式手工框选并补录一处开口（测不准时允许尺寸留空）。"""
        if not isinstance(bbox, list) or len(bbox) != 4:
            raise ValueError("bbox 必须为 4 个数字 [x1, y1, x2, y2]")
        bdir, data = self._load_batch_json(batch_key)
        self._ensure_openings_populated(bdir, data)
        cu = component_no.upper()
        comp = next((c for c in (data.get("components") or []) if c["component_no"].upper() == cu), None)
        if comp is None:
            raise FileNotFoundError(f"构件不存在: {component_no}")

        db_path = bdir / "audit.sqlite"
        batch_id = data["meta"]["batch_id"]
        op_id = db.new_id("OP-MAN")
        clean_bbox = [round(float(v), 2) for v in bbox]
        cnt = max(1, int(count_in_part or 1))
        dim_src = "人工框选实测" if dim_value_mm is not None else "人工框选(尺寸留空待补)"
        part_clean = part_no.strip() or None

        conn = db.connect_db(db_path)
        try:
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
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, '{}', ?, ?, NULL, NULL, ?, 1, ?, 0, 0, ?, 'ACTIVE')
                """,
                (
                    op_id,
                    batch_id,
                    comp["component_no"],
                    part_clean,
                    "part" if part_clean else "component",
                    part_clean or comp["component_no"],
                    source_rel_path,
                    shape_type.strip() or "人工框选开口",
                    json.dumps({"bbox": clean_bbox, "layer": "MANUAL_BOX"}, ensure_ascii=False),
                    json.dumps([], ensure_ascii=False),
                    json.dumps([], ensure_ascii=False),
                    dim_value_mm,
                    0.0 if dim_value_mm is not None else None,
                    dim_src,
                    cnt,
                    1 if cnt > 1 else 0,
                    comp.get("quantity"),
                    1 if dim_value_mm is not None else 0,
                    review_note.strip() or "工作台交互式框选补录",
                ),
            )
            db.append_review_decision(
                conn,
                batch_id=batch_id,
                target_type="opening",
                target_id=comp["component_no"],
                prev_status="自动归并",
                new_status=f"人工框选:{op_id}",
                reviewer=reviewer.strip() or "结算员",
                reason=f"[{shape_type}] {source_rel_path} bbox={clean_bbox} 尺寸={dim_value_mm} | {review_note.strip()}",
            )
            conn.commit()
            return {"ok": True, "opening_id": op_id, "bbox": clean_bbox}
        finally:
            conn.close()

    def open_original_cad(self, batch_key: str, abs_path: str) -> dict[str, Any]:
        """安全校验白名单后，调用系统默认关联程序打开只读原 DWG（绝不打开批次外路径）。"""
        _, data = self._load_batch_json(batch_key)
        allowed = {str(Path(f["abs_path"]).resolve()) for f in (data.get("files") or [])}
        req = str(Path(abs_path).resolve())
        if req not in allowed:
            raise PermissionError("拒绝打开非当前批次只读清单内的文件路径")
        if not Path(req).is_file():
            raise FileNotFoundError(f"原图文件不存在: {req}")
        if sys.platform == "win32":
            try:
                os.startfile(req)  # type: ignore[attr-defined]
                return {"ok": True, "message": f"已调用系统默认程序打开原图：{Path(req).name}"}
            except OSError as exc:
                return {
                    "ok": False,
                    "message": f"本机尚未为 .dwg 关联 CAD 查看器（{exc}）。原图只读路径：{req}",
                }
        return {"ok": False, "message": f"当前平台不支持直接调用 CAD，原图路径：{req}"}

    def export_reviewed_excel(self, batch_key: str) -> dict[str, Any]:
        """合并 SQLite 中最新人工结论、补录证据、B 版逐处开口终审与审核历史，导出 Excel 底稿。"""
        bdir, data = self._load_batch_json(batch_key)
        self._ensure_openings_populated(bdir, data)
        state = self._load_sqlite_state(bdir / "audit.sqlite")
        conclusions = state["conclusions"]

        merged = json.loads(json.dumps(data))
        for c in merged["components"]:
            cu = c["component_no"].upper()
            c["manual_conclusion"] = conclusions.get(cu, c.get("manual_conclusion") or "")
        merged["evidences"] = list(merged["evidences"]) + state["manual_evidences"]
        merged["stats"]["evidence_total"] = len(merged["evidences"])
        merged["openings"] = state["openings"]
        merged["stats"]["opening_total"] = sum(1 for o in state["openings"] if o.get("status", "ACTIVE") == "ACTIVE")

        # Append human review decisions to Sheet 5 (05_批次与审核)
        history_rows = list(merged.get("rule_change_diff") or [])
        for d in reversed(state["decisions"]):
            history_rows.append(
                {
                    "component_no": d["target_id"],
                    "prev_group": d["prev_status"],
                    "new_group": d["new_status"],
                    "reviewer": f"{d['reviewer']} ({d['decided_at'][:19]})",
                    "reason": d["reason"],
                }
            )
        merged["rule_change_diff"] = history_rows

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_xlsx = bdir / f"构件找图底稿_{merged['meta']['batch_id']}_复核版_{ts}.xlsx"
        link_info = export_audit_workbook(merged, out_xlsx)
        return {"ok": True, **link_info}


def create_workbench_server(
    outputs_dir: str | Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    cache_dir: str | Path | None = None,
) -> ThreadingHTTPServer:
    """创建仅监听本机回环地址的工作台 HTTP 服务。"""
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"安全限制：工作台仅允许监听本机地址（收到 {host}）")

    store = WorkbenchStore(outputs_dir=outputs_dir, cache_dir=cache_dir)
    html_path = Path(__file__).resolve().parent / "static" / "workbench.html"
    if not html_path.is_file():
        html_path = get_resource_root() / "src" / "steel_opening_audit" / "static" / "workbench.html"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep console clean during interactive/test runs

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_text(self, text: str, content_type: str, status: int = HTTPStatus.OK) -> None:
            raw = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(body.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path in ("/", "/index.html"):
                    self._send_text(html_path.read_text(encoding="utf-8"), "text/html; charset=utf-8")
                    return
                if path == "/api/app-info":
                    self._send_json(store.get_app_info())
                    return
                if path == "/api/rules":
                    self._send_json({"rules": store.list_rules()})
                    return
                if path == "/api/jobs":
                    self._send_json({"jobs": store.jobs.list_recent()})
                    return
                if path == "/api/jobs/status":
                    jid = (qs.get("id") or [""])[0]
                    job = store.jobs.get(jid)
                    if job is None:
                        self._send_json({"error": f"任务不存在: {jid}"}, status=HTTPStatus.NOT_FOUND)
                    else:
                        self._send_json(job)
                    return
                if path == "/api/batches":
                    self._send_json({"batches": discover_batches(store.outputs_dir)})
                    return
                if path == "/api/overview":
                    batch_key = (qs.get("batch") or [""])[0]
                    self._send_json(store.get_overview(batch_key))
                    return
                if path == "/api/component":
                    batch_key = (qs.get("batch") or [""])[0]
                    comp_no = (qs.get("component_no") or [""])[0]
                    self._send_json(store.get_component_detail(batch_key, comp_no))
                    return
                if path == "/api/svg":
                    batch_key = (qs.get("batch") or [""])[0]
                    rel_path = (qs.get("rel_path") or [""])[0]
                    svg_text = store.get_drawing_svg(batch_key, rel_path)
                    self._send_text(svg_text, "image/svg+xml; charset=utf-8")
                    return
                self._send_json({"error": "Not Found"}, status=HTTPStatus.NOT_FOUND)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            except PermissionError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except Exception as exc:
                self._send_json({"error": f"{type(exc).__name__}: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
                batch_key = str(body.get("batch") or "")
                if path == "/api/review":
                    res = store.submit_review(
                        batch_key=batch_key,
                        component_no=str(body.get("component_no") or ""),
                        new_status=str(body.get("new_status") or ""),
                        reviewer=str(body.get("reviewer") or "结算员"),
                        reason=str(body.get("reason") or ""),
                    )
                    self._send_json(res)
                    return
                if path == "/api/evidence/manual":
                    raw_dim = body.get("dim_value_mm")
                    dim_val = float(raw_dim) if raw_dim not in (None, "") else None
                    res = store.add_manual_evidence(
                        batch_key=batch_key,
                        component_no=str(body.get("component_no") or ""),
                        shape_type=str(body.get("shape_type") or "人工补录开口"),
                        description=str(body.get("description") or ""),
                        dim_value_mm=dim_val,
                        part_no=str(body.get("part_no") or ""),
                        reviewer=str(body.get("reviewer") or "结算员"),
                    )
                    self._send_json(res)
                    return
                if path == "/api/open-cad":
                    res = store.open_original_cad(batch_key=batch_key, abs_path=str(body.get("abs_path") or ""))
                    self._send_json(res)
                    return
                if path == "/api/opening/review":
                    raw_dim = body.get("dim_value_mm")
                    dim_val = float(raw_dim) if raw_dim not in (None, "") else None
                    raw_cnt = body.get("count_in_part")
                    cnt_val = int(raw_cnt) if raw_cnt not in (None, "") else None
                    res = store.update_opening_review(
                        batch_key=batch_key,
                        opening_id=str(body.get("opening_id") or ""),
                        location_verified=bool(body.get("location_verified")),
                        dim_verified=bool(body.get("dim_verified")),
                        qty_verified=bool(body.get("qty_verified")),
                        measurable_flag=bool(body.get("measurable_flag")),
                        dim_value_mm=dim_val,
                        count_in_part=cnt_val,
                        review_note=str(body.get("review_note") or ""),
                        reviewer=str(body.get("reviewer") or "结算员"),
                    )
                    self._send_json(res)
                    return
                if path == "/api/opening/split":
                    res = store.split_opening(
                        batch_key=batch_key,
                        opening_id=str(body.get("opening_id") or ""),
                        reviewer=str(body.get("reviewer") or "结算员"),
                        reason=str(body.get("reason") or ""),
                    )
                    self._send_json(res)
                    return
                if path == "/api/opening/manual-bbox":
                    raw_dim = body.get("dim_value_mm")
                    dim_val = float(raw_dim) if raw_dim not in (None, "") else None
                    res = store.add_manual_boxed_opening(
                        batch_key=batch_key,
                        component_no=str(body.get("component_no") or ""),
                        source_rel_path=str(body.get("source_rel_path") or ""),
                        bbox=body.get("bbox"),
                        shape_type=str(body.get("shape_type") or "人工框选开口"),
                        dim_value_mm=dim_val,
                        count_in_part=int(body.get("count_in_part") or 1),
                        part_no=str(body.get("part_no") or ""),
                        review_note=str(body.get("review_note") or ""),
                        reviewer=str(body.get("reviewer") or "结算员"),
                    )
                    self._send_json(res)
                    return
                if path == "/api/browse-folder":
                    chosen = _pick_native_folder(body.get("initial_dir"))
                    self._send_json({"ok": True, "path": chosen})
                    return
                if path == "/api/open-data-dir":
                    self._send_json(store.open_data_dir())
                    return
                if path == "/api/rules/save":
                    res = store.save_rule(
                        rule_name=str(body.get("rule_name") or ""),
                        rule_config=body.get("rule_config") or {},
                    )
                    self._send_json(res)
                    return
                if path == "/api/jobs/scan":
                    res = store.start_scan_job(
                        input_dir=str(body.get("input_dir") or ""),
                        project_name=str(body.get("project_name") or ""),
                        mode=str(body.get("mode") or "single"),
                        rule_path=str(body.get("rule_path") or "") or None,
                        render_svg=bool(body.get("render_svg", True)),
                    )
                    self._send_json(res)
                    return
                if path == "/api/jobs/rejudge":
                    res = store.start_rejudge_job(
                        batch_key=batch_key,
                        rule_path=str(body.get("rule_path") or ""),
                    )
                    self._send_json(res)
                    return
                if path == "/api/export-excel":
                    res = store.export_reviewed_excel(batch_key=batch_key)
                    self._send_json(res)
                    return
                if path == "/api/shutdown":
                    self._send_json({"ok": True, "message": "服务正在安全退出..."})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return
                self._send_json({"error": "Not Found"}, status=HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except PermissionError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": f"{type(exc).__name__}: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    server = ThreadingHTTPServer((host, port), Handler)
    return server
