/**
 * A 版找图原型：Node.js LibreDWG 统一中间表示（CAD IR）批量抽取器。
 * - 单进程复用 WASM 实例，严格只读输入 DWG。
 * - 自动过滤 OtherObjectType 的企业 LOGO/二维码密集线段（仅保留计数与文字），
 *   保留 Part/Bolt/BoltMark/PartMark/Z-DIMENSIONS/Section 等全部业务图元与坐标。
 *
 * 用法：
 *   node tools/libredwg_probe/extract_dwg.mjs --manifest <in.json> --out-dir <cache_dir>
 *   manifest JSON: [{"abs_path": "...", "rel_path": "...", "cache_file": "..."}]
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Dwg_File_Type, LibreDwg } from "@mlightcad/libredwg-web";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WASM_DIR = path.join(__dirname, "node_modules", "@mlightcad", "libredwg-web", "wasm") + path.sep;
const EXTRACTOR_VERSION = "cad_ir_v1_libredwg_0.10.4";

const DWG_VERSION_MAP = {
  AC1009: "R11/R12",
  AC1012: "R13",
  AC1014: "R14",
  AC1015: "AutoCAD 2000/2002",
  AC1018: "AutoCAD 2004/2005/2006",
  AC1021: "AutoCAD 2007/2008/2009",
  AC1024: "AutoCAD 2010/2011/2012",
  AC1027: "AutoCAD 2013-2017",
  AC1032: "AutoCAD 2018-2026",
};

const SCALE_RE = /^1\s*[:：]\s*(\d+(?:\.\d+)?)$/;
const REV_LABEL_RE = /^(?:R?\d+|[A-Z])$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const GARBLED_RE = /(\ufffd|\\M\+\d[0-9A-Fa-f]{4}|\\U\+[0-9A-Fa-f]{4})/;

function r4(v) {
  const n = Number(v);
  return Number.isFinite(n) ? Math.round(n * 10000) / 10000 : 0;
}

function readHeaderVersion(buf) {
  const code = buf.subarray(0, 6).toString("ascii").trim();
  if (code.startsWith("AC10")) {
    const label = DWG_VERSION_MAP[code];
    return label ? `${code} (${label})` : code;
  }
  return `UNKNOWN(${buf.subarray(0, 6).toString("hex")})`;
}

function radToDeg(rad) {
  let d = ((Number(rad || 0) * 180) / Math.PI) % 360;
  if (d < 0) d += 360;
  return Math.round(d * 1000) / 1000;
}

function updateBBox(bbox, x, y) {
  if (!Number.isFinite(x) || !Number.isFinite(y)) return;
  if (x < bbox[0]) bbox[0] = x;
  if (y < bbox[1]) bbox[1] = y;
  if (x > bbox[2]) bbox[2] = x;
  if (y > bbox[3]) bbox[3] = y;
}

function extractOne(libredwg, absPath, relPath) {
  const t0 = performance.now();
  const buf = fs.readFileSync(absPath);
  const sha256 = crypto.createHash("sha256").update(buf).digest("hex");
  const dwgHeaderVersion = readHeaderVersion(buf);

  let dwg = null;
  let db = null;
  try {
    const ab = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
    dwg = libredwg.dwg_read_data(ab, Dwg_File_Type.DWG);
    if (!dwg) throw new Error("dwg_read_data returned null");
    db = libredwg.convert(dwg);
  } catch (err) {
    return {
      extractor_version: EXTRACTOR_VERSION,
      backend: "libredwg_node",
      rel_path: relPath,
      abs_path: absPath,
      file_ext: ".dwg",
      file_size: buf.length,
      sha256,
      dwg_header_version: dwgHeaderVersion,
      dxf_version: null,
      parse_status: "解析失败",
      elapsed_ms: Number((performance.now() - t0).toFixed(2)),
      error: String(err?.message || err),
      issues: [{ issue_type: "图纸解析失败", detail: String(err?.message || err) }],
      layers: [],
      viewports: [],
      xrefs: [],
      proxy_entity_count: 0,
      hand_edited_dims: [],
      sheet_bbox: null,
      titleblock: {},
      texts: [],
      circles: [],
      arcs: [],
      lines: [],
      polylines: [],
      entity_counts: {},
      skipped_titleblock_geom_count: 0,
    };
  } finally {
    if (dwg) {
      try {
        libredwg.dwg_free(dwg);
      } catch {
        // ignore
      }
    }
  }

  const layers = (db.tables?.LAYER?.entries || []).map((l) => l.name).filter(Boolean);
  const blockRecords = db.tables?.BLOCK_RECORD?.entries || [];
  const xrefs = blockRecords.filter((b) => b.isXref || b.xrefPath).map((b) => b.name);

  const entityCounts = {};
  const texts = [];
  const circles = [];
  const arcs = [];
  const lines = [];
  const polylines = [];
  const handEditedDims = [];
  const viewports = [];
  const sheetBBox = [Infinity, Infinity, -Infinity, -Infinity];
  const overallBBox = [Infinity, Infinity, -Infinity, -Infinity];

  const titleScales = [];
  const specialNotes = [];
  let drawingType = null;
  let drawingNoLabel = null;
  let issueDate = null;
  let revisionCandidate = null;
  let proxyCount = 0;
  let skippedTitleGeom = 0;
  let garbledCount = 0;

  const entities = db.entities || [];
  const rawTitleTexts = [];

  for (let i = 0; i < entities.length; i++) {
    const e = entities[i];
    const etype = e.type || "UNKNOWN";
    entityCounts[etype] = (entityCounts[etype] || 0) + 1;
    const layer = e.layer || "0";
    const ltype = e.lineType || "BYLAYER";
    const handle = String(e.handle ?? "");
    const isTitleGeomLayer = layer === "OtherObjectType";

    if (etype.includes("PROXY")) {
      proxyCount++;
      continue;
    }

    if (etype === "LINE") {
      const x1 = r4(e.startPoint?.x);
      const y1 = r4(e.startPoint?.y);
      const x2 = r4(e.endPoint?.x);
      const y2 = r4(e.endPoint?.y);
      updateBBox(overallBBox, x1, y1);
      updateBBox(overallBBox, x2, y2);
      if (layer === "DrawingSheet") {
        updateBBox(sheetBBox, x1, y1);
        updateBBox(sheetBBox, x2, y2);
      }
      if (isTitleGeomLayer) {
        skippedTitleGeom++;
      } else {
        lines.push({ layer, x1, y1, x2, y2, linetype: ltype, handle });
      }
    } else if (etype === "CIRCLE") {
      const cx = r4(e.center?.x);
      const cy = r4(e.center?.y);
      const r = r4(e.radius);
      updateBBox(overallBBox, cx - r, cy - r);
      updateBBox(overallBBox, cx + r, cy + r);
      if (isTitleGeomLayer) {
        skippedTitleGeom++;
      } else if (r > 0) {
        circles.push({ layer, cx, cy, r, linetype: ltype, handle, from_block: false });
      }
    } else if (etype === "ARC") {
      const cx = r4(e.center?.x);
      const cy = r4(e.center?.y);
      const r = r4(e.radius);
      updateBBox(overallBBox, cx - r, cy - r);
      updateBBox(overallBBox, cx + r, cy + r);
      if (isTitleGeomLayer) {
        skippedTitleGeom++;
      } else if (r > 0) {
        arcs.push({
          layer,
          cx,
          cy,
          r,
          start_deg: radToDeg(e.startAngle),
          end_deg: radToDeg(e.endAngle),
          linetype: ltype,
          handle,
        });
      }
    } else if (etype === "LWPOLYLINE" || etype === "POLYLINE") {
      if (isTitleGeomLayer) {
        skippedTitleGeom++;
      } else if (Array.isArray(e.vertices) && e.vertices.length >= 2) {
        const pts = e.vertices.map((v) => [r4(v.x), r4(v.y)]);
        const bulges = e.vertices.map((v) => r4(v.bulge || 0));
        for (const [px, py] of pts) updateBBox(overallBBox, px, py);
        const closed = Boolean(e.closed || ((e.flag || 0) & 1));
        polylines.push({
          layer,
          points: pts,
          closed,
          has_arc: bulges.some((b) => Math.abs(b) > 1e-5),
          bulges,
          linetype: ltype,
          handle,
        });
      }
    } else if (etype === "HATCH") {
      if (isTitleGeomLayer) skippedTitleGeom++;
    } else if (etype === "VIEWPORT") {
      viewports.push({
        layout: "Model",
        handle,
        width: r4(e.width),
        height: r4(e.height),
        view_height: r4(e.viewHeight),
      });
    } else if (etype === "TEXT" || etype === "MTEXT") {
      const raw = String(e.text ?? "").trim();
      if (!raw) continue;
      if (GARBLED_RE.test(raw)) garbledCount++;
      const pos = e.startPoint || e.insertionPoint || e.position || {};
      const x = r4(pos.x);
      const y = r4(pos.y);
      const h = r4(e.textHeight ?? e.height ?? 0);
      texts.push({ layer, text: raw, x, y, height: h, entity_type: etype, handle });

      const sm = SCALE_RE.exec(raw);
      if (sm) titleScales.push({ text: raw, denom: Number(sm[1]), layer, x, y });
      if (layer === "OtherObjectType") {
        rawTitleTexts.push({ text: raw, x, y });
        if (raw === "构件图" || raw === "零件图") drawingType = raw;
        if (raw.startsWith("[") && raw.endsWith("]")) drawingNoLabel = raw;
        if (DATE_RE.test(raw)) issueDate = raw;
        if (raw.includes("特殊说明") && raw.length > 5) specialNotes.push(raw.slice(0, 200));
      }
    } else if (etype.startsWith("DIMENSION")) {
      const raw = String(e.text ?? "").trim();
      if (raw && raw !== "<>") {
        handEditedDims.push({
          layout: "Model",
          handle,
          layer,
          override_text: raw.slice(0, 120),
          actual_measurement: e.measurement ?? null,
        });
        texts.push({ layer, text: raw, x: 0, y: 0, height: 0, entity_type: etype, handle });
      }
    }
  }

  // Locate revision value near "版 次" label in titleblock texts if present
  const revLabel = rawTitleTexts.find((t) => /^版\s*次$/.test(t.text));
  if (revLabel) {
    let best = null;
    let bestDist = Infinity;
    for (const cand of rawTitleTexts) {
      if (cand === revLabel) continue;
      if (!REV_LABEL_RE.test(cand.text)) continue;
      const d = Math.hypot(cand.x - revLabel.x, cand.y - revLabel.y);
      if (d < 35 && d < bestDist) {
        bestDist = d;
        best = cand.text;
      }
    }
    revisionCandidate = best;
  }

  const finalSheetBBox = Number.isFinite(sheetBBox[0])
    ? sheetBBox
    : Number.isFinite(overallBBox[0])
      ? overallBBox
      : null;

  const issues = [];
  if (entities.length === 0) issues.push({ issue_type: "空图", detail: "模型空间无图元" });
  if (xrefs.length > 0) issues.push({ issue_type: "图纸存在外部参照", detail: xrefs.join(", ") });
  if (proxyCount > 0) issues.push({ issue_type: "图纸存在代理实体", detail: `代理实体 ${proxyCount} 个` });
  if (handEditedDims.length > 0) issues.push({ issue_type: "图纸存在手改尺寸标注", detail: `手改标注 ${handEditedDims.length} 处` });
  if (garbledCount > 0) issues.push({ issue_type: "图纸存在疑似乱码", detail: `疑似乱码 ${garbledCount} 条` });

  const parseStatus = entities.length === 0 || xrefs.length > 0 || proxyCount > 0 ? "解析不完整" : "解析成功";

  return {
    extractor_version: EXTRACTOR_VERSION,
    backend: "libredwg_node",
    rel_path: relPath,
    abs_path: absPath,
    file_ext: ".dwg",
    file_size: buf.length,
    sha256,
    dwg_header_version: dwgHeaderVersion,
    dxf_version: null,
    parse_status: parseStatus,
    elapsed_ms: Number((performance.now() - t0).toFixed(2)),
    error: null,
    issues,
    layers: [...new Set(layers)].sort(),
    viewports,
    xrefs,
    proxy_entity_count: proxyCount,
    hand_edited_dims: handEditedDims,
    sheet_bbox: finalSheetBBox,
    has_drawing_sheet_frame: Number.isFinite(sheetBBox[0]),
    titleblock: {
      drawing_type: drawingType,
      drawing_no_label: drawingNoLabel,
      title_scales: titleScales,
      revision: revisionCandidate,
      issue_date: issueDate,
      special_notes: specialNotes,
    },
    texts,
    circles,
    arcs,
    lines,
    polylines,
    entity_counts: entityCounts,
    skipped_titleblock_geom_count: skippedTitleGeom,
  };
}

async function main() {
  const args = process.argv.slice(2);
  let manifestPath = null;
  for (let i = 0; i < args.length; i++) {
    if (args[i] === "--manifest" && args[i + 1]) {
      manifestPath = args[++i];
    }
  }
  if (!manifestPath) {
    console.error("Usage: node extract_dwg.mjs --manifest <manifest.json>");
    process.exit(2);
  }
  const items = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
  const libredwg = await LibreDwg.create(WASM_DIR);
  const summary = [];
  for (const it of items) {
    const ir = extractOne(libredwg, it.abs_path, it.rel_path);
    fs.mkdirSync(path.dirname(it.cache_file), { recursive: true });
    fs.writeFileSync(it.cache_file, JSON.stringify(ir), "utf8");
    summary.push({
      rel_path: it.rel_path,
      cache_file: it.cache_file,
      parse_status: ir.parse_status,
      elapsed_ms: ir.elapsed_ms,
    });
  }
  process.stdout.write(JSON.stringify(summary));
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
