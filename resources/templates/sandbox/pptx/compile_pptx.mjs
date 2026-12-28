#!/usr/bin/env node
/**
 * Compile a DOM-extracted layout manifest into a 100% per-element native-editable PPTX.
 *
 * Usage:
 *   node compile_pptx.mjs <layout.json> <output.pptx>
 *
 * Every visual element becomes an independent native OOXML object:
 *   - bg_img / img  -> standalone cropped Picture (via sharp if not pre-cropped)
 *   - box           -> native vector shape (solid/alpha fill, border, shadow, named for <a:gradFill>)
 *   - chart         -> native editable PowerPoint chart (bar, column, line, pie, doughnut)
 *   - table         -> native editable PowerPoint table
 *   - text          -> native textbox (wrap: true always, CJK right-edge width buffer)
 */

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import PptxGenJS from "pptxgenjs";

const SLIDE_W_PX = 1280;
const SLIDE_H_PX = 720;
const PX_PER_IN = 96.0;
const SLIDE_W_IN = SLIDE_W_PX / PX_PER_IN;
const SLIDE_H_IN = SLIDE_H_PX / PX_PER_IN;

function pxToIn(px) {
  return Number((Number(px || 0) / PX_PER_IN).toFixed(4));
}

function pxToPt(px) {
  return Number((Number(px || 12) * 0.75).toFixed(2));
}

function clamp(val, lo, hi) {
  return Math.max(lo, Math.min(hi, val));
}

function stripHash(hex, fallback = "000000") {
  if (!hex || typeof hex !== "string") return fallback;
  const cleaned = hex.trim().replace(/^#/, "").toUpperCase();
  if (/^[0-9A-F]{6}$/.test(cleaned)) return cleaned;
  if (/^[0-9A-F]{3}$/.test(cleaned)) {
    return cleaned
      .split("")
      .map((c) => c + c)
      .join("");
  }
  return fallback;
}

function alphaToTransparency(alpha) {
  const a = clamp(alpha === undefined || alpha === null ? 1 : Number(alpha), 0, 1);
  return Math.round((1 - a) * 100);
}

function mapObjectPosition(posStr) {
  const s = String(posStr || "center center").toLowerCase();
  if (s.includes("top") || s.includes("0%")) return "top";
  if (s.includes("bottom") || s.includes("100%")) return "bottom";
  if (s.includes("left")) return "left";
  if (s.includes("right")) return "right";
  return "centre";
}

async function prepareImageWithSharp(el, tempDir, idx) {
  if (el.croppedPath && fs.existsSync(el.croppedPath)) {
    return el.croppedPath;
  }
  const src = el.srcPath || el.src;
  if (!src || !fs.existsSync(src)) {
    return null;
  }

  const { default: sharp } = await import("sharp");
  const targetW = Math.max(1, Math.round((el.w || 100) * 2));
  const targetH = Math.max(1, Math.round((el.h || 100) * 2));
  const fitMode = el.objectFit === "contain" ? "contain" : "cover";
  const outPath = path.join(tempDir, `img_${idx}.png`);

  let pipeline = sharp(src).resize(targetW, targetH, {
    fit: fitMode,
    position: mapObjectPosition(el.objectPosition),
    background: { r: 0, g: 0, b: 0, alpha: 0 },
  });

  const radiusPx = Number(el.borderRadius || 0);
  if (radiusPx > 0) {
    const r = Math.min(Math.round(radiusPx * 2), Math.floor(Math.min(targetW, targetH) / 2));
    const maskSvg = Buffer.from(
      `<svg width="${targetW}" height="${targetH}" xmlns="http://www.w3.org/2000/svg">` +
        `<rect x="0" y="0" width="${targetW}" height="${targetH}" rx="${r}" ry="${r}" fill="#ffffff"/>` +
        `</svg>`
    );
    pipeline = pipeline.ensureAlpha().composite([{ input: maskSvg, blend: "dest-in" }]);
  }

  await pipeline.png().toFile(outPath);
  return outPath;
}

function addBoxShape(pres, slide, el) {
  const x = pxToIn(el.x);
  const y = pxToIn(el.y);
  const w = Math.max(0.02, pxToIn(el.w));
  const h = Math.max(0.02, pxToIn(el.h));
  const radiusPx = Number(el.borderRadius || 0);
  const isRounded = radiusPx >= 3;
  const shapeType = isRounded ? pres.ShapeType.roundRect : pres.ShapeType.rect;

  // Fresh options object per shape to avoid PptxGenJS in-place EMU mutation across shapes.
  const opts = { x, y, w, h };

  if (el.objectName) {
    opts.objectName = String(el.objectName);
  }

  if (isRounded) {
    const minSide = Math.max(1, Math.min(Number(el.w || 1), Number(el.h || 1)));
    opts.rectRadius = Number(clamp(radiusPx / minSide, 0, 0.5).toFixed(4));
  }

  if (el.gradientCss) {
    // Seed a valid solidFill placeholder; extract_and_build.py upgrades this named shape to native <a:gradFill>.
    opts.fill = {
      color: stripHash(el.fillHex, "000000"),
      transparency: alphaToTransparency(el.fillAlpha ?? 0.5),
    };
  } else if (el.fillHex && (el.fillAlpha === undefined || Number(el.fillAlpha) > 0)) {
    opts.fill = {
      color: stripHash(el.fillHex),
      transparency: alphaToTransparency(el.fillAlpha ?? 1),
    };
  }

  const borderW = Number(el.borderWidthPx || 0);
  if (borderW > 0 && el.borderHex && (el.borderAlpha === undefined || Number(el.borderAlpha) > 0)) {
    opts.line = {
      color: stripHash(el.borderHex),
      pt: Math.max(0.5, pxToPt(borderW)),
      transparency: alphaToTransparency(el.borderAlpha ?? 1),
    };
  } else {
    opts.line = { type: "none" };
  }

  if (el.shadow && typeof el.shadow === "object") {
    opts.shadow = {
      type: "outer",
      color: stripHash(el.shadow.hex, "000000"),
      blur: Number(el.shadow.blurPt ?? 6),
      offset: Number(el.shadow.offsetPt ?? 3),
      angle: Number(el.shadow.angle ?? 90),
      opacity: clamp(Number(el.shadow.opacity ?? 0.25), 0.05, 1),
    };
  }

  slide.addShape(shapeType, opts);
}

function addNativeChart(pres, slide, el) {
  const spec = el.chartSpec || {};
  const rawType = String(spec.type || "column").toLowerCase();
  const categories = Array.isArray(spec.categories) ? spec.categories.map(String) : [];
  const seriesList = Array.isArray(spec.series) ? spec.series : [];
  if (!seriesList.length) return;

  let chartType = pres.ChartType.bar;
  let barDir = "col";
  if (rawType === "bar") {
    chartType = pres.ChartType.bar;
    barDir = "bar";
  } else if (rawType === "column") {
    chartType = pres.ChartType.bar;
    barDir = "col";
  } else if (rawType === "line") {
    chartType = pres.ChartType.line;
  } else if (rawType === "pie") {
    chartType = pres.ChartType.pie;
  } else if (rawType === "doughnut" || rawType === "donut") {
    chartType = pres.ChartType.doughnut;
  }

  const chartData = seriesList.map((s, i) => ({
    name: String(s.name || `Series ${i + 1}`),
    labels: categories,
    values: Array.isArray(s.values) ? s.values.map((v) => Number(v || 0)) : [],
  }));

  const userOpts = spec.options || {};
  const isDark = Boolean(userOpts.dark);
  const fgColor = isDark ? "E2E8F0" : "1E293B";
  const gridColor = isDark ? "334155" : "CBD5E1";

  const chartOpts = {
    x: pxToIn(el.x),
    y: pxToIn(el.y),
    w: Math.max(0.5, pxToIn(el.w)),
    h: Math.max(0.5, pxToIn(el.h)),
    showLegend: userOpts.showLegend !== undefined ? Boolean(userOpts.showLegend) : seriesList.length > 1 || rawType === "pie" || rawType === "doughnut",
    legendPos: userOpts.legendPos || "b",
    legendColor: fgColor,
    legendFontSize: Number(userOpts.legendFontSize || 10),
    showValue: userOpts.showValue !== undefined ? Boolean(userOpts.showValue) : true,
    dataLabelColor: fgColor,
    dataLabelFontSize: Number(userOpts.dataLabelFontSize || 9),
    showTitle: Boolean(spec.title),
    title: spec.title ? String(spec.title) : undefined,
    titleColor: fgColor,
    titleFontSize: Number(userOpts.titleFontSize || 12),
  };

  if (rawType === "bar" || rawType === "column") {
    chartOpts.barDir = userOpts.barDir || barDir;
    chartOpts.barGrouping = userOpts.barGrouping || "clustered";
    chartOpts.catAxisLabelColor = fgColor;
    chartOpts.valAxisLabelColor = fgColor;
    chartOpts.catAxisLabelFontSize = Number(userOpts.axisFontSize || 10);
    chartOpts.valAxisLabelFontSize = Number(userOpts.axisFontSize || 10);
    chartOpts.valGridLine = { color: gridColor, style: "dash", size: 0.5 };
    chartOpts.catGridLine = { style: "none" };
  } else if (rawType === "line") {
    chartOpts.lineSmooth = Boolean(userOpts.smooth);
    chartOpts.catAxisLabelColor = fgColor;
    chartOpts.valAxisLabelColor = fgColor;
    chartOpts.valGridLine = { color: gridColor, style: "dash", size: 0.5 };
  } else if (rawType === "pie" || rawType === "doughnut") {
    chartOpts.showPercent = userOpts.showPercent !== undefined ? Boolean(userOpts.showPercent) : true;
    if (rawType === "doughnut") {
      chartOpts.holeSize = Number(userOpts.holeSize || 50);
    }
  }

  const seriesColors = seriesList
    .map((s) => (s.color ? stripHash(s.color) : null))
    .filter(Boolean);
  if (Array.isArray(spec.colors) && spec.colors.length) {
    chartOpts.chartColors = spec.colors.map((c) => stripHash(c));
  } else if (seriesColors.length === seriesList.length) {
    chartOpts.chartColors = seriesColors;
  }

  slide.addChart(chartType, chartData, chartOpts);
}

function addNativeTable(slide, el) {
  const spec = el.tableSpec || {};
  const headers = Array.isArray(spec.headers) ? spec.headers : [];
  const bodyRows = Array.isArray(spec.rows) ? spec.rows : [];
  if (!headers.length && !bodyRows.length) return;

  const isDark = Boolean(spec.dark);
  const headerFill = stripHash(spec.headerFill, isDark ? "1E293B" : "0F172A");
  const headerColor = stripHash(spec.headerColor, "FFFFFF");
  const rowFillA = stripHash(spec.rowFill, isDark ? "0F172A" : "FFFFFF");
  const rowFillB = stripHash(spec.altRowFill, isDark ? "1E293B" : "F8FAFC");
  const textColor = stripHash(spec.textColor, isDark ? "E2E8F0" : "0F172A");
  const borderColor = stripHash(spec.borderColor, isDark ? "334155" : "CBD5E1");
  const fontSize = Number(spec.fontSize || 10);

  const tableRows = [];
  if (headers.length) {
    tableRows.push(
      headers.map((cell) => ({
        text: String(cell),
        options: {
          bold: true,
          color: headerColor,
          fill: { color: headerFill },
          fontFace: "Noto Sans CJK SC",
          fontSize,
          align: "left",
          valign: "middle",
        },
      }))
    );
  }
  bodyRows.forEach((row, rIdx) => {
    const fillHex = rIdx % 2 === 0 ? rowFillA : rowFillB;
    tableRows.push(
      (Array.isArray(row) ? row : [row]).map((cell) => ({
        text: String(cell),
        options: {
          color: textColor,
          fill: { color: fillHex },
          fontFace: "Noto Sans CJK SC",
          fontSize,
          align: "left",
          valign: "middle",
        },
      }))
    );
  });

  const tableOpts = {
    x: pxToIn(el.x),
    y: pxToIn(el.y),
    w: Math.max(0.5, pxToIn(el.w)),
    h: Math.max(0.4, pxToIn(el.h)),
    border: { type: "solid", pt: 0.5, color: borderColor },
    margin: [3, 5, 3, 5],
  };

  slide.addTable(tableRows, tableOpts);
}

function addNativeText(slide, el) {
  const text = String(el.text || "");
  if (!text.trim()) return;

  const fontSizePx = Number(el.fontSizePx || 16);
  const fontSizePt = Math.max(6, pxToPt(fontSizePx));
  const hasCjk = /[\u3000-\u9fff\uf900-\ufaff\uff00-\uffef]/.test(text);
  const isSingleLine = Boolean(el.singleLine) || Number(el.h || 0) <= fontSizePx * 2.1;

  // Add right-edge CJK width buffer so LibreOffice Impress never orphan-wraps the last glyph.
  let padPx = isSingleLine ? 8 : 4;
  if (hasCjk) {
    padPx = isSingleLine ? Math.max(16, Math.round(fontSizePx * 0.95)) : Math.max(10, Math.round(fontSizePx * 0.45));
  }

  let xPx = Number(el.x || 0);
  let wPx = Number(el.w || 40) + padPx;
  const align = ["left", "center", "right", "justify"].includes(el.align) ? el.align : "left";

  if (align === "center") {
    xPx = Math.max(0, xPx - padPx / 2);
  } else if (align === "right") {
    xPx = Math.max(0, xPx - padPx);
  }
  wPx = Math.min(wPx, SLIDE_W_PX - xPx);

  const textOpts = {
    x: pxToIn(xPx),
    y: pxToIn(el.y),
    w: Math.max(0.15, pxToIn(wPx)),
    h: Math.max(0.15, pxToIn(Number(el.h || fontSizePx * 1.4) + 4)),
    fontFace: el.fontFamily || "Noto Sans CJK SC",
    fontSize: fontSizePt,
    bold: Boolean(el.bold),
    italic: Boolean(el.italic),
    color: stripHash(el.colorHex, "0F172A"),
    align,
    valign: ["top", "middle", "bottom"].includes(el.valign) ? el.valign : "top",
    wrap: true, // Always true: wrap=false drifts horizontal alignment in LibreOffice Impress.
    margin: 0,
  };

  if (el.lineSpacingMultiple && Number(el.lineSpacingMultiple) > 0.8) {
    textOpts.lineSpacingMultiple = Number(Number(el.lineSpacingMultiple).toFixed(2));
  }
  if (el.objectName) {
    textOpts.objectName = String(el.objectName);
  }

  slide.addText(text, textOpts);
}

async function compileDeck(layoutPath, outputPath) {
  const raw = fs.readFileSync(layoutPath, "utf-8");
  const layout = JSON.parse(raw);
  const slides = Array.isArray(layout.slides) ? layout.slides : [];

  const pres = new PptxGenJS();
  pres.defineLayout({ name: "AGNO_WIDE_16_9", width: SLIDE_W_IN, height: SLIDE_H_IN });
  pres.layout = "AGNO_WIDE_16_9";
  if (layout.title) pres.title = String(layout.title);

  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "ah-pptx-sharp-"));
  let imgCounter = 0;

  try {
    for (const slideSpec of slides) {
      const slide = pres.addSlide();
      if (slideSpec.backgroundHex) {
        slide.background = { color: stripHash(slideSpec.backgroundHex, "FFFFFF") };
      }

      const elements = Array.isArray(slideSpec.elements) ? slideSpec.elements : [];
      for (const el of elements) {
        if (el.kind === "bg_img" || el.kind === "img") {
          const imgPath = await prepareImageWithSharp(el, tempDir, imgCounter++);
          if (imgPath) {
            const imgOpts = {
              path: imgPath,
              x: pxToIn(el.x),
              y: pxToIn(el.y),
              w: Math.max(0.05, pxToIn(el.w)),
              h: Math.max(0.05, pxToIn(el.h)),
            };
            if (el.objectName) imgOpts.objectName = String(el.objectName);
            slide.addImage(imgOpts);
          }
        } else if (el.kind === "box") {
          addBoxShape(pres, slide, el);
        } else if (el.kind === "chart") {
          addNativeChart(pres, slide, el);
        } else if (el.kind === "table") {
          addNativeTable(slide, el);
        } else if (el.kind === "text") {
          addNativeText(slide, el);
        }
      }
    }

    fs.mkdirSync(path.dirname(path.resolve(outputPath)), { recursive: true });
    await pres.writeFile({ fileName: outputPath });
  } finally {
    fs.rmSync(tempDir, { recursive: true, force: true });
  }
}

async function main() {
  const args = process.argv.slice(2);
  if (args.length < 2) {
    console.error("Usage: node compile_pptx.mjs <layout.json> <output.pptx>");
    process.exit(2);
  }
  const [layoutPath, outputPath] = args;
  await compileDeck(layoutPath, outputPath);
}

main().catch((err) => {
  console.error(err?.stack || String(err));
  process.exit(1);
});
