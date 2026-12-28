#!/usr/bin/env python3
"""Extract DOM layout from a 1280x720 HTML slide deck and compile a native-editable PPTX.

Usage:
    python /usr/local/share/agno-sandbox/pptx/extract_and_build.py \
        <deck.html> <output.pptx> [--render-dir <preview_dir>]

Pipeline:
    1. Playwright Chromium renders <deck.html> at 1280x720 and extracts every
       element in paint order ([data-bg-img], [data-box], img[data-img],
       [data-chart], [data-table], [data-text]).
    2. Pillow crops every foreground/background image to its exact rendered box
       aspect ratio (object-fit: cover/contain + border-radius alpha mask).
    3. Node.js + PptxGenJS (compile_pptx.mjs) generates the .pptx with
       independent native OOXML objects per element (no flattened slide images).
    4. Any [data-box] using CSS linear-gradient(...) is upgraded in-place to a
       native DrawingML <a:gradFill> with <a:alpha> stops.
    5. Optionally converts the .pptx via LibreOffice Impress + pdftoppm into
       per-slide PNG previews and prints a structured JSON QA report.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PIL import Image as PILImage

_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_C = "http://schemas.openxmlformats.org/drawingml/2006/chart"

for _prefix, _uri in (("a", _NS_A), ("p", _NS_P), ("r", _NS_R), ("c", _NS_C)):
    ET.register_namespace(_prefix, _uri)

_A_TAG = f"{{{_NS_A}}}"
_P_TAG = f"{{{_NS_P}}}"
_C_TAG = f"{{{_NS_C}}}"

_SPPR_BEFORE_FILL = frozenset({f"{_A_TAG}xfrm", f"{_A_TAG}custGeom", f"{_A_TAG}prstGeom"})
_SPPR_FILL_TAGS = frozenset(
    {
        f"{_A_TAG}noFill",
        f"{_A_TAG}solidFill",
        f"{_A_TAG}gradFill",
        f"{_A_TAG}blipFill",
        f"{_A_TAG}pattFill",
        f"{_A_TAG}grpFill",
    }
)
_SLIDE_NUM_RE = re.compile(r"^ppt/slides/slide(\d+)\.xml$")

_DIRECTION_TO_DEG: dict[str, float] = {
    "to top": 0.0,
    "to top right": 45.0,
    "to right top": 45.0,
    "to right": 90.0,
    "to bottom right": 135.0,
    "to right bottom": 135.0,
    "to bottom": 180.0,
    "to bottom left": 225.0,
    "to left bottom": 225.0,
    "to left": 270.0,
    "to top left": 315.0,
    "to left top": 315.0,
}

_NAMED_COLORS: dict[str, tuple[str, float]] = {
    "transparent": ("000000", 0.0),
    "black": ("000000", 1.0),
    "white": ("FFFFFF", 1.0),
}

_CHROMIUM_ARGS: list[str] = [
    "--no-sandbox",
    "--no-zygote",
    "--single-process",
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--disable-setuid-sandbox",
]

_DOM_EXTRACT_JS = r"""
() => {
  const parseRgba = (str) => {
    if (!str || str === "transparent" || str === "none") return null;
    const m = str.match(/rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)/i);
    if (!m) return null;
    const r = Math.min(255, Math.max(0, Math.round(Number(m[1]))));
    const g = Math.min(255, Math.max(0, Math.round(Number(m[2]))));
    const b = Math.min(255, Math.max(0, Math.round(Number(m[3]))));
    const a = m[4] === undefined ? 1 : Math.min(1, Math.max(0, Number(m[4])));
    const hex = [r, g, b].map((v) => v.toString(16).padStart(2, "0")).join("").toUpperCase();
    return { hex, alpha: a };
  };

  const parseShadow = (str) => {
    if (!str || str === "none") return null;
    const colorMatch = str.match(/rgba?\([^)]+\)/i);
    const col = colorMatch ? parseRgba(colorMatch[0]) : { hex: "000000", alpha: 0.25 };
    const rest = str.replace(/rgba?\([^)]+\)/gi, "").trim();
    const nums = rest.match(/-?[\d.]+px/g) || [];
    const ox = nums[0] ? parseFloat(nums[0]) : 0;
    const oy = nums[1] ? parseFloat(nums[1]) : 4;
    const blur = nums[2] ? parseFloat(nums[2]) : 8;
    const offsetPx = Math.hypot(ox, oy);
    const angleDeg = ((Math.atan2(oy, ox) * 180) / Math.PI + 360) % 360;
    return {
      hex: col ? col.hex : "000000",
      opacity: col ? col.alpha : 0.25,
      blurPt: Number((blur * 0.75).toFixed(2)),
      offsetPt: Number((offsetPx * 0.75).toFixed(2)),
      angle: Math.round(angleDeg),
    };
  };

  const parseJsonAttr = (el, attrName) => {
    const raw = el.getAttribute(attrName);
    if (raw && raw.trim().startsWith("{")) {
      try { return JSON.parse(raw); } catch (_) {}
    }
    const script = el.querySelector('script[type="application/json"]');
    if (script && script.textContent) {
      try { return JSON.parse(script.textContent); } catch (_) {}
    }
    return null;
  };

  const extractHtmlTable = (el) => {
    const table = el.tagName === "TABLE" ? el : el.querySelector("table");
    if (!table) return null;
    const headers = Array.from(table.querySelectorAll("thead th, thead td")).map((c) => (c.innerText || "").trim());
    const rows = Array.from(table.querySelectorAll("tbody tr")).map((tr) =>
      Array.from(tr.querySelectorAll("td, th")).map((c) => (c.innerText || "").trim())
    );
    if (!headers.length && !rows.length) {
      const allRows = Array.from(table.querySelectorAll("tr")).map((tr) =>
        Array.from(tr.querySelectorAll("th, td")).map((c) => (c.innerText || "").trim())
      );
      if (allRows.length) return { headers: allRows[0], rows: allRows.slice(1) };
    }
    return { headers, rows };
  };

  let slideNodes = Array.from(document.querySelectorAll("section.slide"));
  if (!slideNodes.length) {
    slideNodes = Array.from(document.querySelectorAll("[data-slide]"));
  }
  if (!slideNodes.length) {
    slideNodes = [document.body];
  }

  const slides = [];
  slideNodes.forEach((slideEl, sIdx) => {
    const sRect = slideEl.getBoundingClientRect();
    const sStyle = getComputedStyle(slideEl);
    const bgCol = parseRgba(sStyle.backgroundColor);

    const collected = [];
    const selector = "[data-bg-img], [data-box], img[data-img], [data-chart], [data-table], [data-text]";
    const nodes = Array.from(slideEl.querySelectorAll(selector));

    nodes.forEach((node, domIdx) => {
      const st = getComputedStyle(node);
      if (st.display === "none" || st.visibility === "hidden" || Number(st.opacity) === 0) return;
      const r = node.getBoundingClientRect();
      if (r.width <= 0.5 || r.height <= 0.5) return;

      const x = r.left - sRect.left;
      const y = r.top - sRect.top;
      const w = r.width;
      const h = r.height;
      const zRaw = parseInt(st.zIndex, 10);
      const zIndex = Number.isFinite(zRaw) ? zRaw : 0;

      if (node.hasAttribute("data-bg-img")) {
        collected.push({
          kind: "bg_img",
          layerOrder: -1000,
          zIndex,
          domIdx,
          x, y, w, h,
          src: node.getAttribute("src") || "",
          objectFit: st.objectFit || "cover",
          objectPosition: st.objectPosition || "50% 50%",
          borderRadius: parseFloat(st.borderTopLeftRadius) || 0,
          objectName: `ah_bg_s${sIdx + 1}_${domIdx}`,
        });
      }

      if (node.hasAttribute("data-box")) {
        const fill = parseRgba(st.backgroundColor);
        const border = parseRgba(st.borderTopColor);
        const borderWidthPx = parseFloat(st.borderTopWidth) || 0;
        const bgImage = st.backgroundImage || "";
        const gradientCss = bgImage.toLowerCase().includes("linear-gradient(") ? bgImage : null;
        const objectName = gradientCss ? `ah_grad_s${sIdx + 1}_${domIdx}` : `ah_box_s${sIdx + 1}_${domIdx}`;
        collected.push({
          kind: "box",
          layerOrder: 0,
          zIndex,
          domIdx,
          x, y, w, h,
          objectName,
          fillHex: fill ? fill.hex : null,
          fillAlpha: fill ? fill.alpha : 0,
          gradientCss,
          borderHex: border ? border.hex : null,
          borderAlpha: border ? border.alpha : 0,
          borderWidthPx,
          borderRadius: parseFloat(st.borderTopLeftRadius) || 0,
          shadow: parseShadow(st.boxShadow),
        });
      }

      if (node.tagName === "IMG" && node.hasAttribute("data-img")) {
        collected.push({
          kind: "img",
          layerOrder: 1,
          zIndex,
          domIdx,
          x, y, w, h,
          src: node.getAttribute("src") || "",
          objectFit: st.objectFit || "cover",
          objectPosition: st.objectPosition || "50% 50%",
          borderRadius: parseFloat(st.borderTopLeftRadius) || 0,
          objectName: `ah_img_s${sIdx + 1}_${domIdx}`,
        });
      }

      if (node.hasAttribute("data-chart")) {
        const chartSpec = parseJsonAttr(node, "data-chart");
        if (chartSpec) {
          collected.push({
            kind: "chart",
            layerOrder: 2,
            zIndex,
            domIdx,
            x, y, w, h,
            chartSpec,
          });
        }
      }

      if (node.hasAttribute("data-table")) {
        const tableSpec = parseJsonAttr(node, "data-table") || extractHtmlTable(node);
        if (tableSpec) {
          collected.push({
            kind: "table",
            layerOrder: 2,
            zIndex,
            domIdx,
            x, y, w, h,
            tableSpec,
          });
        }
      }

      if (node.hasAttribute("data-text")) {
        const text = (node.innerText || "").replace(/\r\n/g, "\n").trim();
        if (text) {
          const color = parseRgba(st.color);
          const fontSizePx = parseFloat(st.fontSize) || 16;
          const lineHeightPx = parseFloat(st.lineHeight);
          const lineSpacingMultiple = Number.isFinite(lineHeightPx) && fontSizePx > 0
            ? Number((lineHeightPx / fontSizePx).toFixed(2))
            : null;
          const fw = st.fontWeight || "400";
          const bold = fw === "bold" || fw === "bolder" || parseInt(fw, 10) >= 600;
          const italic = st.fontStyle === "italic" || st.fontStyle === "oblique";
          const singleLine = !text.includes("\n") && h <= (Number.isFinite(lineHeightPx) ? lineHeightPx : fontSizePx * 1.4) * 1.55;
          let valign = "top";
          if (st.display.includes("flex") && st.alignItems === "center") valign = "middle";
          else if (st.display.includes("flex") && st.alignItems === "flex-end") valign = "bottom";
          collected.push({
            kind: "text",
            layerOrder: 3,
            zIndex,
            domIdx,
            x, y, w, h,
            text,
            fontSizePx,
            bold,
            italic,
            colorHex: color ? color.hex : "0F172A",
            align: st.textAlign || "left",
            valign,
            lineSpacingMultiple,
            singleLine,
            fontFamily: "Noto Sans CJK SC",
            objectName: `ah_txt_s${sIdx + 1}_${domIdx}`,
          });
        }
      }
    });

    // Preserve paint order: bg_img first, then zIndex ascending, then DOM order.
    collected.sort((a, b) => {
      const aBg = a.kind === "bg_img" ? 0 : 1;
      const bBg = b.kind === "bg_img" ? 0 : 1;
      if (aBg !== bBg) return aBg - bBg;
      if (a.zIndex !== b.zIndex) return a.zIndex - b.zIndex;
      if (a.domIdx !== b.domIdx) return a.domIdx - b.domIdx;
      return a.layerOrder - b.layerOrder;
    });

    slides.push({
      index: sIdx + 1,
      backgroundHex: bgCol && bgCol.alpha > 0 ? bgCol.hex : "FFFFFF",
      elements: collected,
    });
  });

  return { title: document.title || "Presentation", slides };
}
"""


@dataclass(frozen=True)
class _GradStop:
    position_pct: float
    hex_color: str
    alpha: float


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _parse_css_gradient(css: str) -> tuple[float, list[_GradStop]]:
    lower = css.lower()
    idx = lower.find("linear-gradient(")
    if idx < 0:
        raise ValueError(f"No linear-gradient found in {css!r}")
    start = idx + len("linear-gradient(")
    depth = 1
    pos = start
    body = ""
    while pos < len(css) and depth > 0:
        ch = css[pos]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                body = css[start:pos].strip()
                break
        pos += 1

    tokens: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in body:
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            tok = "".join(buf).strip()
            if tok:
                tokens.append(tok)
            buf.clear()
        else:
            buf.append(ch)
    if buf:
        tok = "".join(buf).strip()
        if tok:
            tokens.append(tok)

    angle_deg = 180.0
    first_clean = " ".join(tokens[0].lower().split()) if tokens else ""
    dir_match = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)(deg|rad|turn|grad)", first_clean)
    if first_clean in _DIRECTION_TO_DEG:
        angle_deg = _DIRECTION_TO_DEG[first_clean]
        stop_tokens = tokens[1:]
    elif dir_match:
        val, unit = float(dir_match.group(1)), dir_match.group(2)
        if unit == "deg":
            angle_deg = val % 360.0
        elif unit == "turn":
            angle_deg = (val * 360.0) % 360.0
        elif unit == "rad":
            angle_deg = math.degrees(val) % 360.0
        else:
            angle_deg = (val * 0.9) % 360.0
        stop_tokens = tokens[1:]
    else:
        stop_tokens = tokens

    parsed_raw: list[tuple[str, float, float | None]] = []
    for raw in stop_tokens:
        pos_pct: float | None = None
        pm = re.search(r"\s+([+-]?\d+(?:\.\d+)?)%\s*$", raw)
        if pm:
            pos_pct = _clamp(float(pm.group(1)), 0.0, 100.0)
            col_s = raw[: pm.start()].strip().lower()
        else:
            col_s = raw.strip().lower()
        if col_s in _NAMED_COLORS:
            hx, al = _NAMED_COLORS[col_s]
            parsed_raw.append((hx, al, pos_pct))
        elif col_s.startswith("#"):
            d = col_s[1:]
            if len(d) == 3:
                parsed_raw.append(("".join(c * 2 for c in d).upper(), 1.0, pos_pct))
            elif len(d) == 6:
                parsed_raw.append((d.upper(), 1.0, pos_pct))
            elif len(d) == 8:
                parsed_raw.append((d[:6].upper(), int(d[6:8], 16) / 255.0, pos_pct))
            else:
                raise ValueError(f"Unsupported hex stop: {raw!r}")
        else:
            rm = re.fullmatch(r"rgba?\(([^)]+)\)", col_s)
            if not rm:
                raise ValueError(f"Unsupported stop: {raw!r}")
            inner = rm.group(1).strip()
            al = 1.0
            if "/" in inner:
                left, right = inner.split("/", 1)
                al = (
                    float(right.strip()[:-1]) / 100.0
                    if right.strip().endswith("%")
                    else float(right.strip())
                )
                chans = [p for p in re.split(r"[\s,]+", left.strip()) if p]
            else:
                chans = [p for p in re.split(r"[\s,]+", inner) if p]
                if len(chans) == 4:
                    al = float(chans[3][:-1]) / 100.0 if chans[3].endswith("%") else float(chans[3])
                    chans = chans[:3]
            r, g, b = (int(round(_clamp(float(c), 0, 255))) for c in chans[:3])
            parsed_raw.append((f"{r:02X}{g:02X}{b:02X}", _clamp(al, 0.0, 1.0), pos_pct))

    positions: list[float | None] = [p[2] for p in parsed_raw]
    if positions and positions[0] is None:
        positions[0] = 0.0
    if positions and positions[-1] is None:
        positions[-1] = 100.0
    i = 0
    while i < len(positions):
        if positions[i] is None:
            s_i = i - 1
            e_i = i
            while e_i < len(positions) and positions[e_i] is None:
                e_i += 1
            s_v = positions[s_i]
            e_v = positions[e_i]
            assert s_v is not None and e_v is not None
            span = e_i - s_i
            for k in range(1, span):
                positions[s_i + k] = s_v + (e_v - s_v) * (k / span)
            i = e_i
        else:
            i += 1

    stops = [
        _GradStop(
            position_pct=float(positions[idx] if positions[idx] is not None else 0.0),
            hex_color=parsed_raw[idx][0],
            alpha=parsed_raw[idx][1],
        )
        for idx in range(len(parsed_raw))
    ]
    return angle_deg, stops


def _build_grad_fill_element(css: str) -> ET.Element:
    angle_deg, stops = _parse_css_gradient(css)
    grad_el = ET.Element(f"{_A_TAG}gradFill", {"rotWithShape": "1"})
    gs_lst = ET.SubElement(grad_el, f"{_A_TAG}gsLst")
    for stop in stops:
        gs = ET.SubElement(
            gs_lst,
            f"{_A_TAG}gs",
            {"pos": str(int(round(_clamp(stop.position_pct, 0, 100) * 1000)))},
        )
        clr = ET.SubElement(gs, f"{_A_TAG}srgbClr", {"val": stop.hex_color})
        ET.SubElement(
            clr, f"{_A_TAG}alpha", {"val": str(int(round(_clamp(stop.alpha, 0, 1) * 100000)))}
        )
    ooxml_ang = int(round(((angle_deg - 90.0) % 360.0) * 60000))
    ET.SubElement(grad_el, f"{_A_TAG}lin", {"ang": str(ooxml_ang), "scaled": "1"})
    return grad_el


def _apply_native_gradients(pptx_path: Path, patches: dict[str, str]) -> int:
    if not patches:
        return 0
    compiled = {k: _build_grad_fill_element(v) for k, v in patches.items()}
    patched = 0
    fd, tmp_name = tempfile.mkstemp(prefix=".pptx-grad-", suffix=".pptx", dir=str(pptx_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with (
            zipfile.ZipFile(pptx_path, "r") as zin,
            zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zout,
        ):
            for info in zin.infolist():
                raw = zin.read(info.filename)
                if _SLIDE_NUM_RE.match(info.filename):
                    root = ET.fromstring(raw)
                    changed = False
                    for sp in root.iter(f"{_P_TAG}sp"):
                        nv = sp.find(f"{_P_TAG}nvSpPr")
                        cnv = nv.find(f"{_P_TAG}cNvPr") if nv is not None else None
                        name = cnv.attrib.get("name") if cnv is not None else None
                        if name and name in compiled:
                            sp_pr = sp.find(f"{_P_TAG}spPr")
                            if sp_pr is None:
                                sp_pr = ET.SubElement(sp, f"{_P_TAG}spPr")
                            for child in list(sp_pr):
                                if child.tag in _SPPR_FILL_TAGS:
                                    sp_pr.remove(child)
                            ins_idx = 0
                            for idx, child in enumerate(list(sp_pr)):
                                if child.tag in _SPPR_BEFORE_FILL:
                                    ins_idx = idx + 1
                            sp_pr.insert(
                                ins_idx,
                                ET.fromstring(ET.tostring(compiled[name], encoding="unicode")),
                            )
                            patched += 1
                            changed = True
                    if changed:
                        raw = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                zout.writestr(info, raw)
        os.replace(tmp_path, pptx_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return patched


def _load_pil_image(src: str, html_dir: Path) -> PILImage.Image | None:
    from PIL import Image

    if not src:
        return None
    if src.startswith("data:image/"):
        _header, b64_data = src.split(",", 1)
        return Image.open(io.BytesIO(base64.b64decode(b64_data)))
    if src.startswith("file://"):
        parsed = urllib.parse.urlparse(src)
        img_path = Path(urllib.parse.unquote(parsed.path))
    else:
        raw_path = Path(src)
        img_path = raw_path if raw_path.is_absolute() else (html_dir / raw_path)
    if not img_path.is_file():
        return None
    return Image.open(img_path)


def _object_position_centering(pos_str: str) -> tuple[float, float]:
    parts = pos_str.lower().split()
    x_c, y_c = 0.5, 0.5
    if parts:
        p0 = parts[0]
        if p0 == "left":
            x_c = 0.0
        elif p0 == "right":
            x_c = 1.0
        elif p0.endswith("%"):
            x_c = _clamp(float(p0[:-1]) / 100.0, 0.0, 1.0)
    if len(parts) > 1:
        p1 = parts[1]
        if p1 == "top":
            y_c = 0.0
        elif p1 == "bottom":
            y_c = 1.0
        elif p1.endswith("%"):
            y_c = _clamp(float(p1[:-1]) / 100.0, 0.0, 1.0)
    return x_c, y_c


_MAX_IMAGE_LONG_EDGE_PX = 1920


def _compute_crop_size(
    raw_w: float,
    raw_h: float,
    *,
    max_long_edge: int = _MAX_IMAGE_LONG_EDGE_PX,
) -> tuple[int, int, float]:
    w = max(1.0, float(raw_w))
    h = max(1.0, float(raw_h))
    scale = 2.0
    if max(w, h) * scale > max_long_edge:
        scale = max_long_edge / max(w, h)
    return max(1, int(round(w * scale))), max(1, int(round(h * scale))), scale


def _is_opaque_image(img: Any) -> bool:
    if getattr(img, "mode", None) not in ("RGBA", "LA"):
        return True
    extrema = img.getchannel("A").getextrema()
    return isinstance(extrema, tuple) and int(extrema[0]) >= 255


def _crop_images(layout: dict[str, Any], html_dir: Path, work_dir: Path) -> None:
    from PIL import Image, ImageDraw, ImageOps

    counter = 0
    for slide in layout.get("slides", []):
        for el in slide.get("elements", []):
            if el.get("kind") not in ("img", "bg_img"):
                continue
            img = _load_pil_image(str(el.get("src", "")), html_dir)
            if img is None:
                continue
            img = img.convert("RGBA")
            target_w, target_h, scale = _compute_crop_size(
                float(el.get("w", 100)),
                float(el.get("h", 100)),
            )
            fit = str(el.get("objectFit", "cover")).lower()
            centering = _object_position_centering(str(el.get("objectPosition", "50% 50%")))

            if fit == "contain":
                fitted = ImageOps.contain(img, (target_w, target_h), Image.Resampling.LANCZOS)
                canvas = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
                off_x = int((target_w - fitted.width) * centering[0])
                off_y = int((target_h - fitted.height) * centering[1])
                canvas.paste(fitted, (off_x, off_y), fitted)
                out_img = canvas
            else:
                out_img = ImageOps.fit(
                    img, (target_w, target_h), Image.Resampling.LANCZOS, centering=centering
                )

            radius_px = float(el.get("borderRadius", 0) or 0)
            if radius_px > 0:
                r = min(int(round(radius_px * scale)), min(target_w, target_h) // 2)
                mask = Image.new("L", (target_w, target_h), 0)
                draw = ImageDraw.Draw(mask)
                draw.rounded_rectangle([(0, 0), (target_w - 1, target_h - 1)], radius=r, fill=255)
                alpha = out_img.getchannel("A")
                combined = Image.composite(alpha, Image.new("L", (target_w, target_h), 0), mask)
                out_img.putalpha(combined)

            if radius_px <= 0 and _is_opaque_image(out_img):
                out_file = work_dir / f"cropped_{counter}.jpg"
                out_img.convert("RGB").save(out_file, format="JPEG", quality=88, optimize=True)
            else:
                out_file = work_dir / f"cropped_{counter}.png"
                out_img.save(out_file, format="PNG", optimize=True)
            counter += 1
            el["croppedPath"] = str(out_file)


def _inspect_editability(pptx_path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(pptx_path, "r") as zf:
        slide_cx, slide_cy = 12_192_000, 6_858_000
        if "ppt/presentation.xml" in zf.namelist():
            pres_root = ET.fromstring(zf.read("ppt/presentation.xml"))
            sld_sz = pres_root.find(f".//{_P_TAG}sldSz")
            if sld_sz is not None:
                slide_cx = int(sld_sz.attrib.get("cx", slide_cx))
                slide_cy = int(sld_sz.attrib.get("cy", slide_cy))

        entries = sorted(
            ((int(m.group(1)), name) for name in zf.namelist() if (m := _SLIDE_NUM_RE.match(name))),
            key=lambda p: p[0],
        )
        totals = {
            "slides": len(entries),
            "text_shapes": 0,
            "vector_shapes": 0,
            "gradient_shapes": 0,
            "pictures": 0,
            "native_charts": 0,
            "native_tables": 0,
            "is_flattened_image_deck": False,
        }
        for _idx, name in entries:
            root = ET.fromstring(zf.read(name))
            s_vec = 0
            s_pic = 0
            s_full_pic = 0
            s_chart = 0
            for sp in root.iter(f"{_P_TAG}sp"):
                tx = sp.find(f"{_P_TAG}txBody")
                if tx is not None and any(
                    (t.text and t.text.strip()) for t in tx.iter(f"{_A_TAG}t")
                ):
                    totals["text_shapes"] += 1
                sp_pr = sp.find(f"{_P_TAG}spPr")
                if sp_pr is not None:
                    has_grad = sp_pr.find(f"{_A_TAG}gradFill") is not None
                    if has_grad:
                        totals["gradient_shapes"] += 1
                    if (
                        has_grad
                        or sp_pr.find(f"{_A_TAG}solidFill") is not None
                        or sp_pr.find(f"{_A_TAG}ln") is not None
                    ):
                        s_vec += 1
                        totals["vector_shapes"] += 1
            for pic in root.iter(f"{_P_TAG}pic"):
                s_pic += 1
                totals["pictures"] += 1
                sp_pr = pic.find(f"{_P_TAG}spPr")
                xfrm = sp_pr.find(f"{_A_TAG}xfrm") if sp_pr is not None else None
                ext = xfrm.find(f"{_A_TAG}ext") if xfrm is not None else None
                if ext is not None:
                    cx = int(ext.attrib.get("cx", "0"))
                    cy = int(ext.attrib.get("cy", "0"))
                    if cx >= slide_cx * 0.9 and cy >= slide_cy * 0.9:
                        s_full_pic += 1
            for gf in root.iter(f"{_P_TAG}graphicFrame"):
                if gf.find(f".//{_C_TAG}chart") is not None:
                    s_chart += 1
                    totals["native_charts"] += 1
                if gf.find(f".//{_A_TAG}tbl") is not None:
                    totals["native_tables"] += 1
            if s_full_pic == 1 and s_pic == 1 and s_vec == 0 and s_chart == 0:
                totals["is_flattened_image_deck"] = True
        return totals


def _render_previews(pptx_path: Path, render_dir: Path) -> list[str]:
    render_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "soffice",
            "--headless",
            "--norestore",
            "-env:UserInstallation=file:///tmp/lo_qa",
            "--convert-to",
            "pdf",
            "--outdir",
            str(render_dir),
            str(pptx_path),
        ],
        check=True,
        capture_output=True,
    )
    pdf_path = render_dir / f"{pptx_path.stem}.pdf"
    if not pdf_path.is_file():
        raise RuntimeError(f"LibreOffice did not produce expected PDF: {pdf_path}")

    prefix = render_dir / "slide"
    subprocess.run(
        ["pdftoppm", "-png", "-r", "150", str(pdf_path), str(prefix)],
        check=True,
        capture_output=True,
    )
    return [str(p) for p in sorted(render_dir.glob("slide-*.png"))]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract 1280x720 HTML slide layout via Playwright and compile a native-editable PPTX."
    )
    parser.add_argument("deck_html", help="Path to the input 1280x720 HTML slide deck")
    parser.add_argument("output_pptx", help="Destination .pptx path")
    parser.add_argument(
        "--render-dir",
        default=None,
        help="Optional directory to render LibreOffice PDF + PNG visual QA previews",
    )
    args = parser.parse_args()

    html_path = Path(args.deck_html).expanduser().resolve()
    output_path = Path(args.output_pptx).expanduser().resolve()
    if not html_path.is_file():
        print(f"Input HTML deck not found: {html_path}", file=sys.stderr)
        return 2

    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/usr/local/share/pw-browsers")
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(prefix="ah-pptx-build-") as tmp_str:
        work_dir = Path(tmp_str)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=_CHROMIUM_ARGS)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 720})
                page.goto(html_path.as_uri(), wait_until="load")
                page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")
                layout = page.evaluate(_DOM_EXTRACT_JS)
            finally:
                browser.close()

        _crop_images(layout, html_path.parent, work_dir)

        gradient_patches: dict[str, str] = {}
        for slide in layout.get("slides", []):
            for el in slide.get("elements", []):
                if el.get("kind") == "box" and el.get("gradientCss") and el.get("objectName"):
                    gradient_patches[str(el["objectName"])] = str(el["gradientCss"])

        layout_json = work_dir / "layout.json"
        layout_json.write_text(json.dumps(layout, ensure_ascii=False), encoding="utf-8")

        compiler_mjs = Path(__file__).resolve().parent / "compile_pptx.mjs"
        node_bin = "/usr/bin/node" if Path("/usr/bin/node").exists() else "node"
        subprocess.run(
            [node_bin, str(compiler_mjs), str(layout_json), str(output_path)],
            check=True,
        )

        patched_gradients = _apply_native_gradients(output_path, gradient_patches)
        qa = _inspect_editability(output_path)
        qa["output_pptx"] = str(output_path)
        qa["patched_gradients"] = patched_gradients

        if args.render_dir:
            qa["preview_pngs"] = _render_previews(
                output_path, Path(args.render_dir).expanduser().resolve()
            )
        else:
            qa["preview_pngs"] = []

        print(json.dumps(qa, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
