"""SQLite 可追溯数据层（对应方案第 07/08/09 节与第一步架构设计文档）。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any
import uuid


SCHEMA_VERSION = "1.1.0"

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    raw_root_path TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rule_snapshots (
    rule_snapshot_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    version_tag TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('UNCONFIGURED', 'CONFIRMED')),
    clause_source TEXT,
    approved_by TEXT,
    rules_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    rule_snapshot_id TEXT REFERENCES rule_snapshots(rule_snapshot_id),
    parser_backend TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    layer_template_version TEXT,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    stats_json TEXT
);

CREATE TABLE IF NOT EXISTS source_files (
    file_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    rel_path TEXT NOT NULL,
    abs_path TEXT NOT NULL,
    file_ext TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    file_role TEXT NOT NULL,
    drawing_no TEXT,
    revision TEXT,
    parse_status TEXT NOT NULL,
    link_status TEXT NOT NULL DEFAULT '待核对',
    dedup_target_file_id TEXT REFERENCES source_files(file_id),
    effective_basis TEXT,
    probe_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_source_files_batch ON source_files(batch_id);
CREATE INDEX IF NOT EXISTS idx_source_files_sha256 ON source_files(batch_id, sha256);
CREATE INDEX IF NOT EXISTS idx_source_files_drawing_no ON source_files(batch_id, drawing_no);

CREATE TABLE IF NOT EXISTS components (
    component_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    building_no TEXT,
    component_no TEXT NOT NULL,
    revision TEXT,
    quantity REAL,
    system_group TEXT NOT NULL,
    manual_conclusion TEXT,
    has_unresolved_issues INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_components_batch_no ON components(batch_id, component_no);

CREATE TABLE IF NOT EXISTS parts (
    part_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    part_no TEXT NOT NULL,
    revision TEXT,
    spec TEXT,
    thickness_mm REAL,
    unit_weight_kg REAL,
    weight_basis TEXT
);

CREATE INDEX IF NOT EXISTS idx_parts_batch_no ON parts(batch_id, part_no);

CREATE TABLE IF NOT EXISTS bom_relations (
    relation_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    component_no TEXT,
    part_no TEXT,
    qty_per_component TEXT,
    total_qty TEXT,
    qty_meaning TEXT,
    source_file_id TEXT REFERENCES source_files(file_id),
    source_sheet TEXT,
    source_row INTEGER,
    confirmed INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_bom_relations_batch ON bom_relations(batch_id, component_no, part_no);

CREATE TABLE IF NOT EXISTS file_entity_links (
    link_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    file_id TEXT NOT NULL REFERENCES source_files(file_id),
    entity_type TEXT NOT NULL CHECK (entity_type IN ('component', 'part')),
    entity_no TEXT NOT NULL,
    revision TEXT,
    link_source TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS evidences (
    evidence_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    component_no TEXT,
    part_no TEXT,
    source_file_id TEXT NOT NULL REFERENCES source_files(file_id),
    layout_name TEXT,
    viewport_id TEXT,
    entity_handle TEXT,
    source_channel TEXT NOT NULL,
    raw_text TEXT,
    geometry_json TEXT,
    bbox_json TEXT,
    dim_value_mm REAL,
    dim_uncertainty_mm REAL,
    dim_source TEXT,
    rule_match_status TEXT NOT NULL,
    rule_reason TEXT
);

CREATE TABLE IF NOT EXISTS openings (
    opening_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    component_no TEXT,
    part_no TEXT,
    target_type TEXT NOT NULL CHECK (target_type IN ('component', 'part')),
    target_no TEXT NOT NULL,
    source_rel_path TEXT,
    shape_type TEXT NOT NULL,
    location_json TEXT,
    view_evidence_ids_json TEXT,
    cross_view_evidence_ids_json TEXT,
    dim_value_mm REAL,
    dim_uncertainty_mm REAL,
    dim_source TEXT,
    dim_conflict_json TEXT,
    metrics_json TEXT,
    count_in_part INTEGER,
    is_quantity_group INTEGER NOT NULL DEFAULT 0,
    parts_per_component REAL,
    batch_part_qty REAL,
    component_qty REAL,
    location_verified INTEGER NOT NULL DEFAULT 0,
    dim_verified INTEGER NOT NULL DEFAULT 0,
    qty_verified INTEGER NOT NULL DEFAULT 0,
    measurable_flag INTEGER NOT NULL DEFAULT 0,
    review_note TEXT,
    status TEXT NOT NULL DEFAULT 'ACTIVE'
);

CREATE INDEX IF NOT EXISTS idx_openings_batch_comp ON openings(batch_id, component_no);

CREATE TABLE IF NOT EXISTS review_decisions (
    decision_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    prev_status TEXT,
    new_status TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    reason TEXT NOT NULL,
    decided_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issues (
    issue_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    issue_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    scope_desc TEXT NOT NULL,
    file_id TEXT REFERENCES source_files(file_id),
    component_no TEXT,
    part_no TEXT,
    reason TEXT NOT NULL,
    suggested_action TEXT,
    status TEXT NOT NULL DEFAULT '未解决',
    handler TEXT,
    resolved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_issues_batch ON issues(batch_id, issue_type);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def connect_db(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


B_VERSION_OPENINGS_COLUMNS: tuple[tuple[str, str], ...] = (
    ("component_no", "TEXT"),
    ("part_no", "TEXT"),
    ("source_rel_path", "TEXT"),
    ("view_evidence_ids_json", "TEXT"),
    ("cross_view_evidence_ids_json", "TEXT"),
    ("dim_value_mm", "REAL"),
    ("dim_uncertainty_mm", "REAL"),
    ("dim_source", "TEXT"),
    ("dim_conflict_json", "TEXT"),
    ("metrics_json", "TEXT"),
    ("parts_per_component", "REAL"),
    ("batch_part_qty", "REAL"),
    ("component_qty", "REAL"),
    ("location_verified", "INTEGER NOT NULL DEFAULT 0"),
    ("review_note", "TEXT"),
    ("status", "TEXT NOT NULL DEFAULT 'ACTIVE'"),
)


def ensure_b_version_schema(conn: sqlite3.Connection) -> None:
    """平滑升级旧版 SQLite 数据库的 openings 表至 B 版字段（幂等，不丢历史数据）。"""
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(openings)").fetchall()}
    for col_name, col_def in B_VERSION_OPENINGS_COLUMNS:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE openings ADD COLUMN {col_name} {col_def}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_openings_batch_comp ON openings(batch_id, component_no)")
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
        ("schema_version", SCHEMA_VERSION),
    )


def init_db(db_path: str | Path) -> Path:
    path = Path(db_path)
    conn = connect_db(path)
    try:
        conn.executescript(SCHEMA_SQL)
        ensure_b_version_schema(conn)
        conn.commit()
    finally:
        conn.close()
    return path


def get_table_names(db_path: str | Path) -> list[str]:
    conn = connect_db(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return [r["name"] for r in rows]
    finally:
        conn.close()


def create_project(conn: sqlite3.Connection, name: str, raw_root_path: str | Path) -> str:
    project_id = new_id("prj")
    conn.execute(
        "INSERT INTO projects(project_id, name, raw_root_path, created_at) VALUES (?, ?, ?, ?)",
        (project_id, name, str(raw_root_path), utc_now_iso()),
    )
    return project_id


def create_rule_snapshot(
    conn: sqlite3.Connection,
    project_id: str,
    version_tag: str,
    status: str,
    rules_payload: dict[str, Any],
    clause_source: str | None = None,
    approved_by: str | None = None,
) -> str:
    snap_id = new_id("rule")
    conn.execute(
        """
        INSERT INTO rule_snapshots(
            rule_snapshot_id, project_id, version_tag, status,
            clause_source, approved_by, rules_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            snap_id,
            project_id,
            version_tag,
            status,
            clause_source,
            approved_by,
            json.dumps(rules_payload, ensure_ascii=False),
            utc_now_iso(),
        ),
    )
    return snap_id


def create_batch(
    conn: sqlite3.Connection,
    project_id: str,
    parser_backend: str,
    parser_version: str,
    rule_snapshot_id: str | None = None,
    layer_template_version: str | None = None,
    status: str = "RUNNING",
) -> str:
    batch_id = new_id("bat")
    conn.execute(
        """
        INSERT INTO batches(
            batch_id, project_id, rule_snapshot_id, parser_backend,
            parser_version, layer_template_version, status, started_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            batch_id,
            project_id,
            rule_snapshot_id,
            parser_backend,
            parser_version,
            layer_template_version,
            status,
            utc_now_iso(),
        ),
    )
    return batch_id


def finish_batch(
    conn: sqlite3.Connection,
    batch_id: str,
    status: str,
    stats: dict[str, Any],
) -> None:
    conn.execute(
        "UPDATE batches SET status = ?, finished_at = ?, stats_json = ? WHERE batch_id = ?",
        (status, utc_now_iso(), json.dumps(stats, ensure_ascii=False), batch_id),
    )


def append_review_decision(
    conn: sqlite3.Connection,
    batch_id: str,
    target_type: str,
    target_id: str,
    prev_status: str | None,
    new_status: str,
    reviewer: str,
    reason: str,
) -> str:
    """只追加人工审核记录，保留前后状态与理由。"""
    decision_id = new_id("rev")
    conn.execute(
        """
        INSERT INTO review_decisions(
            decision_id, batch_id, target_type, target_id,
            prev_status, new_status, reviewer, reason, decided_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            decision_id,
            batch_id,
            target_type,
            target_id,
            prev_status,
            new_status,
            reviewer,
            reason,
            utc_now_iso(),
        ),
    )
    return decision_id
