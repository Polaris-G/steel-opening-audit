# Steel Opening Audit (`steel-opening-audit`)

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![CI](https://github.com/Polaris-G/steel-opening-audit/actions/workflows/ci.yml/badge.svg)](https://github.com/Polaris-G/steel-opening-audit/actions/workflows/ci.yml)

**English** | **[简体中文](README.zh-CN.md)**

An **offline-first desktop & CLI CAD auditing tool** for structural steel fabrication and settlement drawing reviews. It scans AutoCAD DWG/DXF shop drawings (assemblies + individual parts) alongside Excel BOMs to surface member openings—circular holes, slotted holes, rectangular/irregular internal cutouts, and edge notches/copes—for fast, auditable human sign-off.

---

## Why This Tool Exists

In structural steel settlement and quantity surveying, reviewers routinely inspect hundreds or thousands of 2D Tekla/AutoCAD shop drawings to verify which members contain openings exceeding contract deduction thresholds. Manual review and naive CAD scripts fail in predictable ways:

- **Silent misses from layer filtering**: Large pipe sleeves and slotted holes frequently live on `Bolt` / `BoltMark` layers alongside standard bolt holes.
- **50% area underestimate on edge notches**: Taking `convex_hull(plate) - plate` cuts a triangular chord across a rectangular corner notch (`200×120` plate with `60×40` corner cope yields `1,200 mm²` instead of the true `2,400 mm²`).
- **Rounding before comparison**: Rounding `50.04 mm` to `50 mm` before evaluating `> 50` silently drops borderline openings.
- **Multi-scale sheet traps & BOM quantity double-counting**: Multi-section drawings mix local view scales without per-view labels, and ERP BOMs often list batch totals rather than per-assembly counts.

`steel-opening-audit` addresses these engineering failure modes with a **zero-miss-biased detection pipeline**, **unrounded interval rule evaluation**, **multi-evidence opening consolidation**, and a **local three-column review workbench**.

---

## Key Capabilities

### 1. Inventory & BOM Reconciliation (`inventory.py`)
- Strictly read-only scanning of drawing folders with SHA-256 deduplication and DWG version probing (`AC1015`, etc.).
- Reconciles flat drawing directories against Excel BOMs (`构件清单` / `零件清单` / `零件所属清单`), handling ERP-prefixed assembly IDs, shared part drawings, and batch-total vs per-assembly quantity semantics.
- Automatically flags canceled/owner-fabricated batches (`取消加工` / `甲方制作`) and change-order folders (`变更联系单`) with an audit trail.

### 2. Unified Cached CAD IR & Multi-Channel Detection (`cad_extract.py`, `detector.py`)
- **Native `.dxf`** via `ezdxf` and **native `.dwg`** via an isolated Node.js + `@mlightcad/libredwg-web` (WASM) extractor (with optional ODA File Converter fallback).
- Content-addressed JSON IR cache (`outputs/cache/cad_ir/`) so changing contract rules triggers **sub-second cache-only re-judging** without re-parsing CAD files.
- **Multi-channel opening detector**:
  - Compact & standard text callouts (`8Φ22`, `1Φ50`, `2-Φ60`, slotted `4*D30(36x30)` / `1*D14(104x14)`).
  - Geometric circles & concentric arc deduplication (filtering small projected corner fillets).
  - Visible solid-line (`Part`) internal hole extraction and **original-edge OBB notch reconstruction** (avoiding the convex-hull 50% area loss and preventing interior-vs-notch double counting).
  - Multi-section scale cross-checking against text callouts so uncertain scale regions conservatively route to review (`待核`).

### 3. Contract Rule Engine & Interval Comparison (`rules.py`)
- Never hardcodes or pre-fills contract thresholds (`contract_rule_template.json` ships strictly `UNCONFIGURED` with `null` thresholds).
- Evaluates `>` / `>=` and `ANY` / `ALL` multi-condition rules directly on unrounded `[low, high]` measurement uncertainty intervals; borderline intervals never get silently dropped.

### 4. Multi-Evidence Consolidation (B-Version) (`openings.py`)
- Merges co-located text + geometry evidences into single consolidated opening records while preserving distinct locations and explicit quantity groups (without fabricating coordinates).
- Preserves side-by-side `dim_conflict` warnings whenever text callouts and measured geometry disagree.
- Supports manual split of over-merged openings and interactive SVG drag-to-box manual opening entry.

### 5. Offline Three-Column Desktop Workbench & Reports (`workbench.py`, `desktop_app.py`, `exporter.py`)
- Pure-stdlib loopback-only (`127.0.0.1`) HTTP workbench wrapped in a borderless Chromium/Edge `--app` desktop window with clean auto-shutdown on close.
- **Zero-CDN offline UI**: component queue, focus-highlighted SVG drawing viewer (single-box focus dims clutter on dense drawings), keyboard shortcuts (`1`/`2`/`3`/`Space`/`↑`/`↓`), server-enforced guard against confirming incomplete components, SQLite resumability, visual scan launcher, and visual contract rule editor.
- Exports multi-sheet **Excel audit workbooks** (5 A-version sheets + Sheet 6 consolidated openings) with validated relative hyperlinks to SVG overlays, plus a blind-test 5-metric acceptance evaluator (`acceptance.py`).

---

## Architecture

```mermaid
flowchart LR
    RAW["Read-Only Input\n(DWG / DXF + Excel BOM)"] --> INV["Inventory & BOM\nReconciler"]
    INV --> EXT["Unified CAD Extractor\nezDXF / LibreDWG WASM"]
    EXT --> CACHE[("Content-Addressed\nCAD IR JSON Cache")]
    CACHE --> DET["Multi-Channel Detector\nText + Circles/Arcs +\nOBB Notch & Holes"]
    DET --> RULE["Interval Rule Engine\n(Unrounded > / >=)"]
    RULE --> CONS["Multi-Evidence\nOpening Consolidator"]
    CONS --> DB[("SQLite Audit DB\n+ SVG Overlays")]
    DB --> WB["Offline Desktop Workbench\n(127.0.0.1 Three-Column UI)"]
    DB --> XLS["6-Sheet Excel Report\n+ Acceptance Evaluator"]
    RULE -. "Instant Cache-Only Rejudge" .-> CACHE
```

---

## Quick Start

### Option 1: Standalone Windows Installer (Zero Dependencies)
Download **`SteelOpeningAudit_Setup_v1.0.0.exe`** from [GitHub Releases](https://github.com/Polaris-G/steel-opening-audit/releases).
- Bundles Python, all geometry dependencies (`shapely`, `numpy`, `ezdxf`, `openpyxl`), standalone `node.exe`, and LibreDWG WASM.
- Installs per-user without admin privileges; user audit data is stored separately in `%USERPROFILE%\Documents\钢结构开口审查数据` so future upgrades never overwrite review history.

### Option 2: Run from Source (Python 3.11+ & Node.js 18+)

```bash
git clone https://github.com/Polaris-G/steel-opening-audit.git
cd steel-opening-audit

# Install Python package
pip install -e .

# Install LibreDWG WASM extractor (required only for .dwg files; .dxf works without Node)
cd tools/libredwg_probe && npm install && cd ../..

# Verify environment
python scripts/audit_cli.py env-check
```

### Run the Synthetic Fixture Demo

The repository includes synthetic DXF + Excel BOM fixtures (`data/fixtures/`) so you can test the full pipeline end to end without proprietary drawings:

```bash
# 1. Run an audit batch on the included synthetic fixtures
python scripts/audit_cli.py audit-scan \
  --input data/fixtures \
  --output outputs/demo_batch \
  --rules data/templates/sample_contract_rule_v1.json \
  --render-svg

# 2. Launch the offline desktop workbench (opens local Edge/Chrome app window)
python scripts/launch_desktop.py --data-dir outputs
```

Or run the headless loopback server directly:

```bash
python scripts/audit_cli.py workbench --outputs-dir outputs --port 8765
```

---

## Running Tests

All 26 automated unit & integration tests run completely offline on generated synthetic CAD and BOM fixtures:

```bash
python -m unittest discover -s tests -v
```

Test coverage includes:
- SQLite schema idempotency & B-version migration (`tests/test_db_schema.py`)
- Unrounded interval boundary rules & original-edge notch vs convex-hull math (`tests/test_templates_and_rules.py`)
- Flat-folder BOM reconciliation & batch-total quantity semantics (`tests/test_inventory.py`)
- DWG probing, compact diameter syntax, and arc deduplication (`tests/test_dwg_probe.py`)
- Multi-channel detection, cache-only rejudge, and SVG/Excel export (`tests/test_a_version_prototype.py`)
- Loopback security, incomplete-component review guard, and 5-metric acceptance evaluation (`tests/test_workbench_and_acceptance.py`)
- B-version consolidation, dim-conflict preservation, manual split, and drag-to-box APIs (`tests/test_b_version_openings.py`)
- Multi-batch canceled-folder exclusion & ground-truth CSV roundtrip (`tests/test_batch_and_rejudge.py`)
- Desktop launcher isolation, async GUI scan jobs, and rule editor (`tests/test_desktop_app.py`)

---

## Building the Windows Installer from Source

Requires Windows x64, `pyinstaller`, Node.js, and [Inno Setup 6](https://jrsoftware.org/isinfo.php):

```powershell
pip install pyinstaller
powershell -NoProfile -ExecutionPolicy Bypass -File packaging/build_release.ps1
```

Outputs `release/SteelOpeningAudit_Setup_v1.0.0.exe`.

---

## License & Third-Party Notices

This project is licensed under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)** — see [LICENSE](LICENSE).

- Native DWG extraction under `tools/libredwg_probe/` uses [`@mlightcad/libredwg-web`](https://github.com/mlightcad/libredwg-web) (GPL-3.0), based on GNU LibreDWG.
- Native DXF parsing uses [`ezdxf`](https://github.com/mozman/ezdxf) (MIT).
- Computational geometry uses [`shapely`](https://github.com/shapely/shapely) (BSD-3-Clause) and [`numpy`](https://numpy.org/) (BSD-3-Clause).
