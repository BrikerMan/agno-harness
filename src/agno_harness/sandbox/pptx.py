"""Pure-Python OOXML helpers for native-editable PPTX gradients and editability QA.

Zero external runtime dependencies: uses only ``zipfile`` and
``xml.etree.ElementTree`` so host code, unit tests, and sandbox post-processing
can validate and patch ``.pptx`` archives without requiring ``openshell``,
``playwright``, or ``python-pptx``.
"""

from __future__ import annotations

import math
import os
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_C = "http://schemas.openxmlformats.org/drawingml/2006/chart"

for _prefix, _uri in (
    ("a", _NS_A),
    ("p", _NS_P),
    ("r", _NS_R),
    ("c", _NS_C),
):
    ET.register_namespace(_prefix, _uri)

_A_TAG = f"{{{_NS_A}}}"
_P_TAG = f"{{{_NS_P}}}"
_C_TAG = f"{{{_NS_C}}}"

# DrawingML CT_ShapeProperties child order: fill elements MUST appear after
# xfrm / geometry and BEFORE ln / effectLst / scene3d / sp3d / extLst.
_SPPR_BEFORE_FILL: frozenset[str] = frozenset(
    {
        f"{_A_TAG}xfrm",
        f"{_A_TAG}custGeom",
        f"{_A_TAG}prstGeom",
    }
)
_SPPR_FILL_TAGS: frozenset[str] = frozenset(
    {
        f"{_A_TAG}noFill",
        f"{_A_TAG}solidFill",
        f"{_A_TAG}gradFill",
        f"{_A_TAG}blipFill",
        f"{_A_TAG}pattFill",
        f"{_A_TAG}grpFill",
    }
)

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

_SLIDE_NUM_RE = re.compile(r"^ppt/slides/slide(\d+)\.xml$")


@dataclass(frozen=True)
class GradientStop:
    """One color stop inside a linear gradient."""

    position_pct: float
    hex_color: str
    alpha: float = 1.0


@dataclass(frozen=True)
class ParsedLinearGradient:
    """Normalized CSS ``linear-gradient(...)`` angle and stops."""

    angle_deg: float
    stops: tuple[GradientStop, ...]


@dataclass(frozen=True)
class SlideEditabilityStats:
    """Per-slide native editability metrics extracted from OOXML."""

    slide_index: int
    text_shapes: int
    vector_shapes: int
    gradient_shapes: int
    pictures: int
    full_canvas_pictures: int
    native_charts: int
    native_tables: int


@dataclass(frozen=True)
class PptxEditabilityReport:
    """Editability summary across an entire ``.pptx`` deck."""

    slides: int
    text_shapes: int
    vector_shapes: int
    gradient_shapes: int
    pictures: int
    native_charts: int
    native_tables: int
    is_flattened_image_deck: bool
    per_slide: tuple[SlideEditabilityStats, ...] = field(default_factory=tuple)


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _extract_linear_gradient_body(css: str) -> str:
    lower = css.lower()
    idx = lower.find("linear-gradient(")
    if idx < 0:
        raise ValueError(f"No linear-gradient(...) found in CSS value: {css!r}")
    start = idx + len("linear-gradient(")
    depth = 1
    pos = start
    while pos < len(css) and depth > 0:
        ch = css[pos]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return css[start:pos].strip()
        pos += 1
    raise ValueError(f"Unclosed linear-gradient(...) in CSS value: {css!r}")


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf.clear()
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_direction(token: str) -> float | None:
    cleaned = " ".join(token.strip().lower().split())
    if cleaned in _DIRECTION_TO_DEG:
        return _DIRECTION_TO_DEG[cleaned]
    m = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)(deg|rad|turn|grad)", cleaned)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2)
    if unit == "deg":
        return val % 360.0
    if unit == "turn":
        return (val * 360.0) % 360.0
    if unit == "rad":
        return math.degrees(val) % 360.0
    if unit == "grad":
        return (val * 0.9) % 360.0
    return None


def _parse_alpha(raw: str) -> float:
    text = raw.strip()
    if text.endswith("%"):
        return _clamp(float(text[:-1]) / 100.0, 0.0, 1.0)
    return _clamp(float(text), 0.0, 1.0)


def _parse_rgb_channel(raw: str) -> int:
    text = raw.strip()
    if text.endswith("%"):
        return int(round(_clamp(float(text[:-1]) * 2.55, 0.0, 255.0)))
    return int(round(_clamp(float(text), 0.0, 255.0)))


def _parse_color_and_pos(raw_stop: str) -> tuple[str, float, float | None]:
    text = raw_stop.strip()
    if not text:
        raise ValueError("Empty gradient stop.")

    # Separate trailing percentage position (e.g. "rgba(0, 0, 0, 0.8) 45%")
    pos_pct: float | None = None
    pos_match = re.search(r"\s+([+-]?\d+(?:\.\d+)?)%\s*$", text)
    if pos_match:
        pos_pct = _clamp(float(pos_match.group(1)), 0.0, 100.0)
        color_part = text[: pos_match.start()].strip()
    else:
        color_part = text

    color_lower = color_part.lower()
    if color_lower in _NAMED_COLORS:
        hex_c, alpha = _NAMED_COLORS[color_lower]
        return hex_c, alpha, pos_pct

    if color_lower.startswith("#"):
        digits = color_lower[1:]
        if len(digits) == 3 and re.fullmatch(r"[0-9a-f]{3}", digits):
            hex_c = "".join(ch * 2 for ch in digits).upper()
            return hex_c, 1.0, pos_pct
        if len(digits) == 4 and re.fullmatch(r"[0-9a-f]{4}", digits):
            hex_c = "".join(ch * 2 for ch in digits[:3]).upper()
            alpha = int(digits[3] * 2, 16) / 255.0
            return hex_c, alpha, pos_pct
        if len(digits) == 6 and re.fullmatch(r"[0-9a-f]{6}", digits):
            return digits.upper(), 1.0, pos_pct
        if len(digits) == 8 and re.fullmatch(r"[0-9a-f]{8}", digits):
            hex_c = digits[:6].upper()
            alpha = int(digits[6:8], 16) / 255.0
            return hex_c, alpha, pos_pct
        raise ValueError(f"Unsupported hex color in gradient stop: {raw_stop!r}")

    rgb_match = re.fullmatch(r"rgba?\(([^)]+)\)", color_lower)
    if rgb_match:
        inner = rgb_match.group(1).strip()
        alpha = 1.0
        if "/" in inner:
            rgb_side, alpha_side = inner.split("/", 1)
            alpha = _parse_alpha(alpha_side)
            channels = [p for p in re.split(r"[\s,]+", rgb_side.strip()) if p]
        else:
            channels = [p for p in re.split(r"[\s,]+", inner) if p]
            if len(channels) == 4:
                alpha = _parse_alpha(channels[3])
                channels = channels[:3]
        if len(channels) != 3:
            raise ValueError(f"Invalid rgb/rgba gradient stop: {raw_stop!r}")
        r, g, b = (_parse_rgb_channel(c) for c in channels)
        return f"{r:02X}{g:02X}{b:02X}", alpha, pos_pct

    raise ValueError(f"Unsupported color syntax in gradient stop: {raw_stop!r}")


def parse_css_linear_gradient(css: str) -> ParsedLinearGradient:
    """Parse a CSS ``linear-gradient(...)`` expression into angle and normalized stops."""
    body = _extract_linear_gradient_body(css)
    tokens = _split_top_level_commas(body)
    if len(tokens) < 2:
        raise ValueError(f"CSS linear-gradient requires at least 2 stops: {css!r}")

    angle_deg = 180.0
    parsed_dir = _parse_direction(tokens[0])
    if parsed_dir is not None:
        angle_deg = parsed_dir
        stop_tokens = tokens[1:]
    else:
        stop_tokens = tokens

    if len(stop_tokens) < 2:
        raise ValueError(f"CSS linear-gradient requires at least 2 color stops: {css!r}")

    raw_stops: list[tuple[str, float, float | None]] = [
        _parse_color_and_pos(tok) for tok in stop_tokens
    ]

    # Fill missing positions per CSS linear-gradient specification
    positions: list[float | None] = [s[2] for s in raw_stops]
    if positions[0] is None:
        positions[0] = 0.0
    if positions[-1] is None:
        positions[-1] = 100.0

    idx = 0
    while idx < len(positions):
        if positions[idx] is None:
            start_idx = idx - 1
            end_idx = idx
            while end_idx < len(positions) and positions[end_idx] is None:
                end_idx += 1
            start_pos = positions[start_idx]
            end_pos = positions[end_idx]
            assert start_pos is not None and end_pos is not None
            span = end_idx - start_idx
            for step in range(1, span):
                positions[start_idx + step] = start_pos + (end_pos - start_pos) * (step / span)
            idx = end_idx
        else:
            idx += 1

    stops = tuple(
        GradientStop(
            position_pct=round(0.0 if (pos := positions[i]) is None else float(pos), 3),
            hex_color=raw_stops[i][0],
            alpha=round(raw_stops[i][1], 4),
        )
        for i in range(len(raw_stops))
    )
    return ParsedLinearGradient(angle_deg=angle_deg, stops=stops)


def css_angle_to_ooxml_ang(angle_deg: float) -> int:
    """Convert CSS gradient angle (0=up, 90=right, 180=down) to DrawingML 1/60000th-degree units."""
    ooxml_deg = (angle_deg - 90.0) % 360.0
    return int(round(ooxml_deg * 60000))


def build_ooxml_grad_fill_xml(angle_deg: float, stops: Sequence[GradientStop]) -> str:
    """Build valid DrawingML ``<a:gradFill>`` XML with ``<a:alpha>`` color stops."""
    if len(stops) < 2:
        raise ValueError("OOXML gradient fill requires at least 2 GradientStop entries.")

    grad_el = ET.Element(f"{_A_TAG}gradFill", {"rotWithShape": "1"})
    gs_lst = ET.SubElement(grad_el, f"{_A_TAG}gsLst")
    for stop in stops:
        pos_val = int(round(_clamp(stop.position_pct, 0.0, 100.0) * 1000))
        hex_clean = stop.hex_color.strip().lstrip("#").upper()
        if not re.fullmatch(r"[0-9A-F]{6}", hex_clean):
            raise ValueError(f"Invalid 6-digit hex color: {stop.hex_color!r}")
        gs = ET.SubElement(gs_lst, f"{_A_TAG}gs", {"pos": str(pos_val)})
        clr = ET.SubElement(gs, f"{_A_TAG}srgbClr", {"val": hex_clean})
        alpha_val = int(round(_clamp(stop.alpha, 0.0, 1.0) * 100000))
        ET.SubElement(clr, f"{_A_TAG}alpha", {"val": str(alpha_val)})

    ET.SubElement(
        grad_el,
        f"{_A_TAG}lin",
        {"ang": str(css_angle_to_ooxml_ang(angle_deg)), "scaled": "1"},
    )
    return ET.tostring(grad_el, encoding="unicode")


def _to_grad_fill_element(spec: str) -> ET.Element:
    stripped = spec.strip()
    if stripped.startswith("<"):
        elem = ET.fromstring(stripped)
        if not elem.tag.endswith("gradFill"):
            raise ValueError(f"Expected <a:gradFill> XML element, got {elem.tag!r}")
        return elem
    parsed = parse_css_linear_gradient(stripped)
    xml_str = build_ooxml_grad_fill_xml(parsed.angle_deg, parsed.stops)
    return ET.fromstring(xml_str)


def _insert_grad_fill_in_sppr(sp_pr: ET.Element, grad_el: ET.Element) -> None:
    for child in list(sp_pr):
        if child.tag in _SPPR_FILL_TAGS:
            sp_pr.remove(child)

    insert_idx = 0
    for idx, child in enumerate(list(sp_pr)):
        if child.tag in _SPPR_BEFORE_FILL:
            insert_idx = idx + 1
    sp_pr.insert(insert_idx, grad_el)


def apply_native_gradients_to_pptx(
    pptx_path: Path | str,
    gradient_patches: Mapping[str, str],
) -> int:
    """Replace fills on named shapes inside ``pptx_path`` with native OOXML ``<a:gradFill>``.

    ``gradient_patches`` maps each shape's ``<p:cNvPr name="...">`` value to either
    a CSS ``linear-gradient(...)`` string or a raw ``<a:gradFill>...</a:gradFill>``
    XML snippet. Returns the number of patched shapes.
    """
    path = Path(pptx_path)
    if not gradient_patches:
        return 0
    if not path.is_file():
        raise FileNotFoundError(f"PPTX archive not found: {path}")

    compiled_elements: dict[str, ET.Element] = {
        shape_name: _to_grad_fill_element(spec) for shape_name, spec in gradient_patches.items()
    }

    patched_count = 0
    fd, tmp_name = tempfile.mkstemp(
        prefix=".ah-pptx-grad-",
        suffix=".pptx",
        dir=str(path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        with (
            zipfile.ZipFile(path, "r") as zin,
            zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zout,
        ):
            for info in zin.infolist():
                raw_bytes = zin.read(info.filename)
                if _SLIDE_NUM_RE.match(info.filename):
                    root = ET.fromstring(raw_bytes)
                    slide_modified = False
                    for sp in root.iter(f"{_P_TAG}sp"):
                        nv_sp_pr = sp.find(f"{_P_TAG}nvSpPr")
                        c_nv_pr = nv_sp_pr.find(f"{_P_TAG}cNvPr") if nv_sp_pr is not None else None
                        shape_name = c_nv_pr.attrib.get("name") if c_nv_pr is not None else None
                        if shape_name and shape_name in compiled_elements:
                            sp_pr = sp.find(f"{_P_TAG}spPr")
                            if sp_pr is None:
                                sp_pr = ET.SubElement(sp, f"{_P_TAG}spPr")
                            # Deep-copy element so multiple slides never share mutable nodes
                            cloned = ET.fromstring(
                                ET.tostring(compiled_elements[shape_name], encoding="unicode")
                            )
                            _insert_grad_fill_in_sppr(sp_pr, cloned)
                            patched_count += 1
                            slide_modified = True
                    if slide_modified:
                        raw_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                zout.writestr(info, raw_bytes)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return patched_count


def _slide_dimensions_emu(zf: zipfile.ZipFile) -> tuple[int, int]:
    """Read presentation slide width & height in EMU (default 16:9 widescreen)."""
    default_cx, default_cy = 12_192_000, 6_858_000  # 13.333" x 7.5"
    try:
        pres_xml = zf.read("ppt/presentation.xml")
    except KeyError:
        return default_cx, default_cy
    root = ET.fromstring(pres_xml)
    sld_sz = root.find(f".//{_P_TAG}sldSz")
    if sld_sz is None:
        return default_cx, default_cy
    try:
        cx = int(sld_sz.attrib.get("cx", default_cx))
        cy = int(sld_sz.attrib.get("cy", default_cy))
        return cx, cy
    except (TypeError, ValueError):
        return default_cx, default_cy


def _is_full_canvas_picture(pic: ET.Element, slide_cx: int, slide_cy: int) -> bool:
    sp_pr = pic.find(f"{_P_TAG}spPr")
    if sp_pr is None:
        return False
    xfrm = sp_pr.find(f"{_A_TAG}xfrm")
    if xfrm is None:
        return False
    ext = xfrm.find(f"{_A_TAG}ext")
    if ext is None:
        return False
    try:
        cx = int(ext.attrib.get("cx", "0"))
        cy = int(ext.attrib.get("cy", "0"))
    except ValueError:
        return False
    return cx >= slide_cx * 0.9 and cy >= slide_cy * 0.9


def inspect_pptx_editability(pptx_path: Path | str) -> PptxEditabilityReport:
    """Inspect a ``.pptx`` archive and count native editable OOXML elements per slide."""
    path = Path(pptx_path)
    if not path.is_file():
        raise FileNotFoundError(f"PPTX archive not found: {path}")

    with zipfile.ZipFile(path, "r") as zf:
        slide_cx, slide_cy = _slide_dimensions_emu(zf)
        slide_entries: list[tuple[int, str]] = []
        for name in zf.namelist():
            match = _SLIDE_NUM_RE.match(name)
            if match:
                slide_entries.append((int(match.group(1)), name))
        slide_entries.sort(key=lambda pair: pair[0])

        per_slide: list[SlideEditabilityStats] = []
        for slide_idx, entry_name in slide_entries:
            root = ET.fromstring(zf.read(entry_name))
            text_shapes = 0
            vector_shapes = 0
            gradient_shapes = 0
            pictures = 0
            full_canvas_pictures = 0
            native_charts = 0
            native_tables = 0

            for sp in root.iter(f"{_P_TAG}sp"):
                tx_body = sp.find(f"{_P_TAG}txBody")
                has_text = False
                if tx_body is not None:
                    for t_el in tx_body.iter(f"{_A_TAG}t"):
                        if t_el.text and t_el.text.strip():
                            has_text = True
                            break
                if has_text:
                    text_shapes += 1

                sp_pr = sp.find(f"{_P_TAG}spPr")
                if sp_pr is not None:
                    has_grad = sp_pr.find(f"{_A_TAG}gradFill") is not None
                    has_solid = sp_pr.find(f"{_A_TAG}solidFill") is not None
                    has_line = sp_pr.find(f"{_A_TAG}ln") is not None
                    if has_grad:
                        gradient_shapes += 1
                    if has_grad or has_solid or has_line:
                        vector_shapes += 1

            for pic in root.iter(f"{_P_TAG}pic"):
                pictures += 1
                if _is_full_canvas_picture(pic, slide_cx, slide_cy):
                    full_canvas_pictures += 1

            for gf in root.iter(f"{_P_TAG}graphicFrame"):
                if gf.find(f".//{_C_TAG}chart") is not None:
                    native_charts += 1
                if gf.find(f".//{_A_TAG}tbl") is not None:
                    native_tables += 1

            per_slide.append(
                SlideEditabilityStats(
                    slide_index=slide_idx,
                    text_shapes=text_shapes,
                    vector_shapes=vector_shapes,
                    gradient_shapes=gradient_shapes,
                    pictures=pictures,
                    full_canvas_pictures=full_canvas_pictures,
                    native_charts=native_charts,
                    native_tables=native_tables,
                )
            )

    is_flattened = any(
        s.full_canvas_pictures == 1
        and s.pictures == 1
        and s.vector_shapes == 0
        and s.native_charts == 0
        for s in per_slide
    )

    return PptxEditabilityReport(
        slides=len(per_slide),
        text_shapes=sum(s.text_shapes for s in per_slide),
        vector_shapes=sum(s.vector_shapes for s in per_slide),
        gradient_shapes=sum(s.gradient_shapes for s in per_slide),
        pictures=sum(s.pictures for s in per_slide),
        native_charts=sum(s.native_charts for s in per_slide),
        native_tables=sum(s.native_tables for s in per_slide),
        is_flattened_image_deck=is_flattened,
        per_slide=tuple(per_slide),
    )


__all__ = [
    "GradientStop",
    "ParsedLinearGradient",
    "PptxEditabilityReport",
    "SlideEditabilityStats",
    "apply_native_gradients_to_pptx",
    "build_ooxml_grad_fill_xml",
    "css_angle_to_ooxml_ang",
    "inspect_pptx_editability",
    "parse_css_linear_gradient",
]
