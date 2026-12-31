/**
 * Step 1 DWG 解析探针（基于 @mlightcad/libredwg-web@0.10.4，GPL-3.0 评估用）。
 * 仅只读输入文件，单进程复用 WASM 实例，输出 JSON 报告到 stdout。
 *
 * 用法：
 *   node tools/libredwg_probe/probe_dwg.mjs --file <dwg_path>
 *   node tools/libredwg_probe/probe_dwg.mjs --list <json_file_of_paths>
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Dwg_File_Type, LibreDwg } from "@mlightcad/libredwg-web";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WASM_DIR = path.join(__dirname, "node_modules", "@mlightcad", "libredwg-web", "wasm") + path.sep;

const CHINESE_RE = /[\u4e00-\u9fff]/;
const GARBLED_RE = /(\ufffd|\\M\+\d[0-9A-Fa-f]{4}|\\U\+[0-9A-Fa-f]{4})/;
const HOLE_DIA_RE = /(?:(\d+)\s*(?:[-xX×*]\s*)?)?[ΦφØø]\s*(\d+(?:\.\d+)?)/g;
const HOLE_KW_RE = /(开槽|割孔|切角|穿管|长圆孔|过焊孔|套管孔|方孔|圆孔|螺栓孔|开口|预留孔|穿线孔|排水孔|工艺孔)/;
const SCALE_RE = /^1\s*[:：]\s*(\d+(?:\.\d+)?)$/;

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

function normalizeCadText(raw) {
  return String(raw ?? "")
    .replace(/%%[cC]/g, "Φ")
    .replace(/\\[uU]\+2205/g, "Φ")
    .replace(/[φØø]/g, "Φ")
    .replace(/\s+/g, " ")
    .trim();
}

function readHeaderVersion(buf) {
  const code = buf.subarray(0, 6).toString("ascii").trim();
  if (code.startsWith("AC10")) {
    const label = DWG_VERSION_MAP[code];
    return label ? `${code} (${label})` : code;
  }
  return `UNKNOWN(${buf.subarray(0, 6).toString("hex")})`;
}

function angularSpanDeg(startRad, endRad) {
  let s = ((startRad * 180) / Math.PI) % 360;
  let e = ((endRad * 180) / Math.PI) % 360;
  if (s < 0) s += 360;
  if (e < 0) e += 360;
  let span = (e - s + 360) % 360;
  if (span === 0) span = 360;
  return { s, e, span };
}

function anglesOverlap(s1, span1, s2, span2, tol = 0.5) {
  const strictlyInside = (start, span, angle) => {
    const delta = ((angle - start) % 360 + 360) % 360;
    return delta > tol && delta < span - tol;
  };
  const end1 = (s1 + span1) % 360;
  const end2 = (s2 + span2) % 360;
  const mid1 = (s1 + span1 / 2) % 360;
  const mid2 = (s2 + span2 / 2) % 360;
  for (const pt of [s2, mid2, end2]) {
    if (strictlyInside(s1, span1, pt)) return true;
  }
  for (const pt of [s1, mid1, end1]) {
    if (strictlyInside(s2, span2, pt)) return true;
  }
  const diff = Math.min(((s1 - s2) % 360 + 360) % 360, ((s2 - s1) % 360 + 360) % 360);
  return diff <= tol && Math.abs(span1 - span2) <= tol;
}

function analyzeArcs(arcs) {
  const clusters = [];
  for (const arc of arcs) {
    let placed = false;
    for (const c of clusters) {
      const a0 = c[0];
      if (Math.hypot(arc.cx - a0.cx, arc.cy - a0.cy) <= 0.2 && Math.abs(arc.r - a0.r) <= 0.2) {
        c.push(arc);
        placed = true;
        break;
      }
    }
    if (!placed) clusters.push([arc]);
  }
  let overlappingPairs = 0;
  let segmentedCircles = 0;
  for (const cluster of clusters) {
    if (cluster.length < 2) continue;
    let hasOverlap = false;
    for (let i = 0; i < cluster.length; i++) {
      for (let j = i + 1; j < cluster.length; j++) {
        if (anglesOverlap(cluster[i].s, cluster[i].span, cluster[j].s, cluster[j].span)) {
          overlappingPairs++;
          hasOverlap = true;
        }
      }
    }
    const covered = new Uint8Array(720);
    for (const a of cluster) {
      const steps = Math.max(1, Math.ceil(a.span * 2));
      for (let k = 0; k < steps; k++) {
        const idx = Math.floor((((a.s + (k * a.span) / steps) % 360) * 2)) % 720;
        covered[idx] = 1;
      }
    }
    let covCount = 0;
    for (let i = 0; i < 720; i++) covCount += covered[i];
    if (covCount * 0.5 >= 270 && !hasOverlap) segmentedCircles++;
  }
  return {
    arc_entity_count: arcs.length,
    concentric_arc_clusters: clusters.filter((c) => c.length >= 2).length,
    overlapping_arc_pairs: overlappingPairs,
    segmented_circle_candidates_ge_270deg: segmentedCircles,
  };
}

function probeSingleFile(libredwg, absPath, relPath) {
  const t0 = performance.now();
  const buf = fs.readFileSync(absPath);
  const sha256 = crypto.createHash("sha256").update(buf).digest("hex");
  const dwgHeaderVersion = readHeaderVersion(buf);
  const fileSize = buf.length;

  let dwg = null;
  let db = null;
  try {
    const ab = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
    dwg = libredwg.dwg_read_data(ab, Dwg_File_Type.DWG);
    if (!dwg) {
      throw new Error("dwg_read_data returned null");
    }
    db = libredwg.convert(dwg);
  } catch (err) {
    return {
      rel_path: relPath,
      abs_path: absPath,
      file_ext: ".dwg",
      file_size: fileSize,
      sha256,
      backend: "libredwg_node",
      parse_status: "解析失败",
      elapsed_ms: Number((performance.now() - t0).toFixed(2)),
      dwg_header_version: dwgHeaderVersion,
      issues: [{ issue_type: "图纸解析失败", detail: String(err?.message || err) }],
      error: String(err?.message || err),
    };
  } finally {
    if (dwg) {
      try {
        libredwg.dwg_free(dwg);
      } catch {
        // ignore free error
      }
    }
  }

  const entityCounts = {};
  const layersUsed = new Set();
  const tableLayers = (db.tables?.LAYER?.entries || []).map((l) => l.name).filter(Boolean);
  const blockRecords = db.tables?.BLOCK_RECORD?.entries || [];
  const layouts = blockRecords
    .map((b) => b.name)
    .filter((n) => n && (n.startsWith("*Model_Space") || n.startsWith("*Paper_Space")));
  const xrefs = blockRecords.filter((b) => b.isXref || b.xrefPath).map((b) => b.name);

  let proxyCount = 0;
  let insertTotal = 0;
  let insertRotated = 0;
  let insertMirrored = 0;
  let insertNonUniform = 0;
  let textTotal = 0;
  let chineseTexts = 0;
  let garbledTexts = 0;
  let bulgedPolys = 0;

  const viewports = [];
  const handEditedDims = [];
  const holeCallouts = [];
  const arcsCollected = [];
  const circles = [];
  const scalesFound = [];
  const specialNotes = [];
  const titleMeta = {};

  const entities = db.entities || [];
  for (let i = 0; i < entities.length; i++) {
    const e = entities[i];
    const etype = e.type || "UNKNOWN";
    entityCounts[etype] = (entityCounts[etype] || 0) + 1;
    const layer = e.layer || "0";
    layersUsed.add(layer);

    if (etype.includes("PROXY")) {
      proxyCount++;
    } else if (etype === "VIEWPORT") {
      viewports.push({
        layout: "Model",
        handle: String(e.handle ?? ""),
        width: e.width ?? null,
        height: e.height ?? null,
        view_height: e.viewHeight ?? null,
      });
    } else if (etype === "INSERT") {
      insertTotal++;
      const rot = Number(e.rotation || 0);
      const xs = Number(e.xScale ?? 1);
      const ys = Number(e.yScale ?? 1);
      if (Math.abs(rot) > 1e-6) insertRotated++;
      if (xs < 0 || ys < 0) insertMirrored++;
      if (Math.abs(Math.abs(xs) - Math.abs(ys)) > 1e-6) insertNonUniform++;
    } else if (etype === "CIRCLE") {
      const r = Number(e.radius);
      if (Number.isFinite(r)) {
        circles.push({
          layer,
          radius_dwg: Number(r.toFixed(4)),
          diameter_dwg: Number((r * 2).toFixed(4)),
          cx: Number((e.center?.x ?? 0).toFixed(2)),
          cy: Number((e.center?.y ?? 0).toFixed(2)),
        });
      }
    } else if (etype === "ARC") {
      const r = Number(e.radius);
      if (Number.isFinite(r)) {
        const { s, span } = angularSpanDeg(Number(e.startAngle || 0), Number(e.endAngle || 0));
        arcsCollected.push({
          cx: Number(e.center?.x ?? 0),
          cy: Number(e.center?.y ?? 0),
          r,
          s,
          span,
        });
      }
    } else if (etype === "LWPOLYLINE" || etype === "POLYLINE") {
      if (Array.isArray(e.vertices) && e.vertices.some((v) => v.bulge && Math.abs(v.bulge) > 1e-6)) {
        bulgedPolys++;
      }
    } else if (etype.startsWith("DIMENSION")) {
      const rawText = String(e.text ?? "").trim();
      if (rawText && rawText !== "<>") {
        handEditedDims.push({
          layout: "Model",
          handle: String(e.handle ?? ""),
          layer,
          override_text: rawText.slice(0, 120),
          actual_measurement: e.measurement ?? null,
        });
      }
    }

    if (etype === "TEXT" || etype === "MTEXT" || etype.startsWith("DIMENSION")) {
      const raw = String(e.text ?? "");
      if (raw.trim()) {
        textTotal++;
        if (CHINESE_RE.test(raw)) chineseTexts++;
        if (GARBLED_RE.test(raw)) garbledTexts++;
        const norm = normalizeCadText(raw);

        const scaleMatch = SCALE_RE.exec(norm);
        if (scaleMatch) {
          scalesFound.push({ text: norm, denom: Number(scaleMatch[1]), layer });
        }
        if (norm.includes("构件图") || norm.includes("零件图")) {
          titleMeta.drawing_type = norm;
        }
        if (norm.startsWith("[") && norm.endsWith("]")) {
          titleMeta.drawing_no_label = norm;
        }
        if (norm.includes("特殊说明") && norm.length > 5) {
          specialNotes.push(norm.slice(0, 160));
        }

        const hits = [];
        HOLE_DIA_RE.lastIndex = 0;
        let m;
        while ((m = HOLE_DIA_RE.exec(norm)) !== null) {
          hits.push({ qty: m[1] ? Number(m[1]) : 1, diameter_mm: Number(m[2]) });
        }
        const kwHit = HOLE_KW_RE.test(norm);
        if (hits.length > 0 || kwHit) {
          holeCallouts.push({
            layout: "Model",
            handle: String(e.handle ?? ""),
            layer,
            entity_type: etype,
            raw_text: raw.slice(0, 120),
            normalized_text: norm.slice(0, 120),
            diameter_hits: hits,
          });
        }
      }
    }
  }

  const totalEntities = entities.length;
  const arcDiag = analyzeArcs(arcsCollected);
  arcDiag.circle_entity_count = entityCounts.CIRCLE || 0;
  arcDiag.bulged_lwpolyline_count = bulgedPolys;

  // Estimate scaled circle diameters if a unique drawing scale 1:N is found in titleblock
  const distinctScaleDenoms = [...new Set(scalesFound.map((s) => s.denom))];
  const uniqueScale = distinctScaleDenoms.length === 1 ? distinctScaleDenoms[0] : null;
  if (uniqueScale && circles.length > 0) {
    arcDiag.circle_scaled_diameters_mm = [
      ...new Set(circles.map((c) => Number((c.diameter_dwg * uniqueScale).toFixed(1)))),
    ].sort((a, b) => a - b);
  }
  arcDiag.circle_raw_diameters_dwg = [
    ...new Set(circles.map((c) => Number(c.diameter_dwg.toFixed(3)))),
  ].sort((a, b) => a - b);

  const issues = [];
  if (totalEntities === 0) issues.push({ issue_type: "空图", detail: "模型空间未读取到任何图元" });
  if (xrefs.length > 0) issues.push({ issue_type: "图纸存在外部参照", detail: `外部参照: ${xrefs.join(", ")}` });
  if (proxyCount > 0) issues.push({ issue_type: "图纸存在代理实体", detail: `代理实体数: ${proxyCount}` });
  if (handEditedDims.length > 0) issues.push({ issue_type: "图纸存在手改尺寸标注", detail: `手改标注数: ${handEditedDims.length}` });
  if (garbledTexts > 0) issues.push({ issue_type: "图纸存在疑似乱码", detail: `疑似乱码文字数: ${garbledTexts}` });

  const parseStatus = totalEntities === 0 || xrefs.length > 0 || proxyCount > 0 ? "解析不完整" : "解析成功";

  return {
    rel_path: relPath,
    abs_path: absPath,
    file_ext: ".dwg",
    file_size: fileSize,
    sha256,
    backend: "libredwg_node",
    parse_status: parseStatus,
    elapsed_ms: Number((performance.now() - t0).toFixed(2)),
    dwg_header_version: dwgHeaderVersion,
    dxf_version: null,
    encoding: db.header?.DWGCODEPAGE || "auto(libredwg)",
    recovered: false,
    audit_error_count: 0,
    layouts,
    viewport_count: viewports.length,
    viewports,
    entity_counts: entityCounts,
    total_entities: totalEntities,
    layers_used: [...new Set([...tableLayers, ...layersUsed])].sort(),
    block_stats: {
      insert_total: insertTotal,
      max_nesting_depth: insertTotal > 0 ? 1 : 0,
      rotated_count: insertRotated,
      non_uniform_scale_count: insertNonUniform,
      mirrored_count: insertMirrored,
      virtual_circles_resolved: 0,
      title_scales: scalesFound,
      title_meta: titleMeta,
      special_notes: specialNotes,
    },
    xrefs,
    proxy_entity_count: proxyCount,
    hand_edited_dimensions: handEditedDims,
    text_stats: {
      text_entity_total: textTotal,
      chinese_text_entities: chineseTexts,
      garbled_text_entities: garbledTexts,
      hole_callout_count: holeCallouts.length,
    },
    hole_callouts: holeCallouts,
    arc_diagnostics: arcDiag,
    issues,
    error: null,
  };
}

async function main() {
  const args = process.argv.slice(2);
  let items = [];
  if (args[0] === "--file" && args[1]) {
    const abs = path.resolve(args[1]);
    items = [{ abs_path: abs, rel_path: args[2] || path.basename(abs) }];
  } else if (args[0] === "--list" && args[1]) {
    items = JSON.parse(fs.readFileSync(args[1], "utf8"));
  } else {
    console.error("Usage: node probe_dwg.mjs --file <path> [rel] | --list <manifest.json>");
    process.exit(2);
  }

  const libredwg = await LibreDwg.create(WASM_DIR);
  const results = items.map((it) => probeSingleFile(libredwg, it.abs_path, it.rel_path));
  process.stdout.write(JSON.stringify(results));
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
