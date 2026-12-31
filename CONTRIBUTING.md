# Contributing to Steel Opening Audit

Thank you for your interest in contributing to **Steel Opening Audit** (`steel-opening-audit`)!

## Development Setup

### Prerequisites
- Python **3.11+**
- Node.js **18+** (only required for native `.dwg` extraction via `@mlightcad/libredwg-web`; `.dxf` parsing works with Python alone)

### Local Install
```bash
pip install -e .
cd tools/libredwg_probe && npm install
```

### Run the Test Suite
All 26 automated unit and integration tests run offline on synthetic CAD/BOM fixtures (no proprietary drawings required):
```bash
python -m unittest discover -s tests -v
```

### Regenerate Synthetic Fixtures
```bash
python scripts/generate_synthetic_fixtures.py --output data/fixtures
```

## Engineering Guidelines

1. **Zero-miss bias for settlement auditing**: Never silently drop unmeasured, multi-scale, or unconfigured-threshold candidates—surface them explicitly as review-required (`待核`).
2. **Never commit proprietary CAD drawings or client BOMs**: All tests and examples must use generated synthetic fixtures (`scripts/generate_synthetic_fixtures.py`).
3. **Never compare rounded measurements**: Always evaluate contract thresholds on unrounded lower/upper uncertainty bounds; round only for display/export.
4. **Tests for bug fixes**: Every detector, geometry, consolidation, or rule-engine fix must include a deterministic synthetic unit test under `tests/`.
5. **License compliance**: Contributions are accepted under **GPL-3.0-or-later** (see `LICENSE`), matching the bundled `@mlightcad/libredwg-web` DWG parser dependency.
