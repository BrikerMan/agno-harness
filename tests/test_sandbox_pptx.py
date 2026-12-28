"""Unit tests for pure-Python OOXML PPTX gradient patching and editability QA."""

from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from agno_harness.sandbox.pptx import (
    GradientStop,
    apply_native_gradients_to_pptx,
    build_ooxml_grad_fill_xml,
    css_angle_to_ooxml_ang,
    inspect_pptx_editability,
    parse_css_linear_gradient,
)

_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_C = "http://schemas.openxmlformats.org/drawingml/2006/chart"


def _write_minimal_pptx(path: Path, slides_xml: list[str]) -> Path:
    pres_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:presentation xmlns:p="{_NS_P}" xmlns:a="{_NS_A}" xmlns:r="{_NS_R}">'
        f'<p:sldSz cx="12192000" cy="6858000" type="screen16x9"/>'
        f"</p:presentation>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("ppt/presentation.xml", pres_xml)
        for idx, sxml in enumerate(slides_xml, start=1):
            zf.writestr(f"ppt/slides/slide{idx}.xml", sxml)
    return path


class TestCssLinearGradientParsing:
    def test_parses_angle_and_rgba_stops(self) -> None:
        parsed = parse_css_linear_gradient(
            "linear-gradient(180deg, rgba(15, 23, 42, 0.15) 0%, rgba(15, 23, 42, 0.9) 100%)"
        )
        assert parsed.angle_deg == 180.0
        assert len(parsed.stops) == 2
        assert parsed.stops[0] == GradientStop(position_pct=0.0, hex_color="0F172A", alpha=0.15)
        assert parsed.stops[1] == GradientStop(position_pct=100.0, hex_color="0F172A", alpha=0.9)

    def test_parses_directions_hex_transparent_and_interpolates_positions(self) -> None:
        parsed = parse_css_linear_gradient(
            "linear-gradient(to right, #0ea5e9, transparent, #1e293b80)"
        )
        assert parsed.angle_deg == 90.0
        assert [s.position_pct for s in parsed.stops] == [0.0, 50.0, 100.0]
        assert parsed.stops[0].hex_color == "0EA5E9"
        assert parsed.stops[0].alpha == 1.0
        assert parsed.stops[1].alpha == 0.0
        assert parsed.stops[2].hex_color == "1E293B"
        assert abs(parsed.stops[2].alpha - (0x80 / 255.0)) < 0.005

    def test_parses_modern_rgb_slash_and_turn_units(self) -> None:
        parsed = parse_css_linear_gradient("linear-gradient(0.25turn, rgb(255 0 128 / 50%), #fff)")
        assert parsed.angle_deg == 90.0
        assert parsed.stops[0].hex_color == "FF0080"
        assert parsed.stops[0].alpha == 0.5
        assert parsed.stops[1].hex_color == "FFFFFF"

    def test_angle_conversion_and_ooxml_xml(self) -> None:
        assert css_angle_to_ooxml_ang(90.0) == 0
        assert css_angle_to_ooxml_ang(180.0) == 5_400_000
        assert css_angle_to_ooxml_ang(270.0) == 10_800_000
        assert css_angle_to_ooxml_ang(0.0) == 16_200_000

        xml_str = build_ooxml_grad_fill_xml(
            180.0,
            [
                GradientStop(0.0, "0B1120", 0.2),
                GradientStop(100.0, "0B1120", 0.9),
            ],
        )
        el = ET.fromstring(xml_str)
        assert el.tag == f"{{{_NS_A}}}gradFill"
        gs_nodes = el.findall(f"{{{_NS_A}}}gsLst/{{{_NS_A}}}gs")
        assert [n.attrib["pos"] for n in gs_nodes] == ["0", "100000"]
        alphas = [
            n.find(f"{{{_NS_A}}}srgbClr/{{{_NS_A}}}alpha").attrib["val"]  # type: ignore[union-attr]
            for n in gs_nodes
        ]
        assert alphas == ["20000", "90000"]
        lin = el.find(f"{{{_NS_A}}}lin")
        assert lin is not None and lin.attrib["ang"] == "5400000"

    def test_invalid_gradients_raise(self) -> None:
        with pytest.raises(ValueError):
            parse_css_linear_gradient("none")
        with pytest.raises(ValueError):
            parse_css_linear_gradient("linear-gradient(180deg, #000)")
        with pytest.raises(ValueError):
            build_ooxml_grad_fill_xml(180.0, [GradientStop(0.0, "000000", 1.0)])


class TestOoxmlGradientPatchingAndInspection:
    def test_apply_native_gradients_preserves_sppr_schema_order_and_inspects(
        self, tmp_path: Path
    ) -> None:
        slide1 = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:p="{_NS_P}" xmlns:a="{_NS_A}" xmlns:r="{_NS_R}" xmlns:c="{_NS_C}">
  <p:cSld>
    <p:spTree>
      <p:pic>
        <p:nvPicPr><p:cNvPr id="2" name="hero_bg"/><p:cNvPicPr/><p:nvPr/></p:nvPicPr>
        <p:spPr>
          <a:xfrm><a:off x="0" y="0"/><a:ext cx="12192000" cy="6858000"/></a:xfrm>
        </p:spPr>
      </p:pic>
      <p:sp>
        <p:nvSpPr><p:cNvPr id="3" name="ah_grad_s1_1"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>
        <p:spPr>
          <a:xfrm><a:off x="0" y="0"/><a:ext cx="12192000" cy="6858000"/></a:xfrm>
          <a:prstGeom prst="rect"><a:avLst/></a:prstGeom>
          <a:solidFill><a:srgbClr val="000000"/></a:solidFill>
          <a:ln w="12700"><a:solidFill><a:srgbClr val="334155"/></a:solidFill></a:ln>
          <a:effectLst/>
        </p:spPr>
      </p:sp>
      <p:sp>
        <p:nvSpPr><p:cNvPr id="4" name="ah_box_s1_2"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>
        <p:spPr>
          <a:xfrm><a:off x="100" y="100"/><a:ext cx="2000000" cy="1000000"/></a:xfrm>
          <a:prstGeom prst="roundRect"><a:avLst/></a:prstGeom>
          <a:solidFill><a:srgbClr val="1E293B"/></a:solidFill>
        </p:spPr>
      </p:sp>
      <p:sp>
        <p:nvSpPr><p:cNvPr id="5" name="ah_txt_s1_3"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>
        <p:spPr><a:xfrm><a:off x="120" y="120"/><a:ext cx="1800000" cy="400000"/></a:xfrm></p:spPr>
        <p:txBody><a:bodyPr/><a:p><a:r><a:t>Quarterly Revenue</a:t></a:r></a:p></p:txBody>
      </p:sp>
      <p:graphicFrame>
        <p:nvGraphicFramePr><p:cNvPr id="6" name="chart1"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>
        <a:graphic><a:graphicData><c:chart r:id="rId2"/></a:graphicData></a:graphic>
      </p:graphicFrame>
      <p:graphicFrame>
        <p:nvGraphicFramePr><p:cNvPr id="7" name="table1"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>
        <a:graphic><a:graphicData><a:tbl/></a:graphicData></a:graphic>
      </p:graphicFrame>
    </p:spTree>
  </p:cSld>
</p:sld>"""

        pptx_path = _write_minimal_pptx(tmp_path / "deck.pptx", [slide1])
        patched = apply_native_gradients_to_pptx(
            pptx_path,
            {
                "ah_grad_s1_1": "linear-gradient(180deg, rgba(15, 23, 42, 0.1) 0%, rgba(15, 23, 42, 0.85) 100%)"
            },
        )
        assert patched == 1

        # Verify DrawingML child order inside <p:spPr>: prstGeom -> gradFill -> ln -> effectLst
        with zipfile.ZipFile(pptx_path, "r") as zf:
            root = ET.fromstring(zf.read("ppt/slides/slide1.xml"))
        sp_map = {
            sp.find(f"{{{_NS_P}}}nvSpPr/{{{_NS_P}}}cNvPr").attrib["name"]: sp  # type: ignore[union-attr]
            for sp in root.iter(f"{{{_NS_P}}}sp")
        }
        grad_sp_pr = sp_map["ah_grad_s1_1"].find(f"{{{_NS_P}}}spPr")
        assert grad_sp_pr is not None
        tags = [child.tag.split("}")[-1] for child in list(grad_sp_pr)]
        assert tags == ["xfrm", "prstGeom", "gradFill", "ln", "effectLst"]

        # Unpatched box keeps its solidFill untouched
        box_sp_pr = sp_map["ah_box_s1_2"].find(f"{{{_NS_P}}}spPr")
        assert box_sp_pr is not None
        assert box_sp_pr.find(f"{{{_NS_A}}}solidFill") is not None

        # Inspect editability across the deck
        report = inspect_pptx_editability(pptx_path)
        assert report.slides == 1
        assert report.pictures == 1
        assert report.vector_shapes == 2
        assert report.gradient_shapes == 1
        assert report.text_shapes == 1
        assert report.native_charts == 1
        assert report.native_tables == 1
        assert report.is_flattened_image_deck is False

    def test_detects_flattened_image_deck(self, tmp_path: Path) -> None:
        flat_slide = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:p="{_NS_P}" xmlns:a="{_NS_A}">
  <p:cSld>
    <p:spTree>
      <p:pic>
        <p:nvPicPr><p:cNvPr id="2" name="baked_slide"/><p:cNvPicPr/><p:nvPr/></p:nvPicPr>
        <p:spPr>
          <a:xfrm><a:off x="0" y="0"/><a:ext cx="12192000" cy="6858000"/></a:xfrm>
        </p:spPr>
      </p:pic>
    </p:spTree>
  </p:cSld>
</p:sld>"""
        pptx_path = _write_minimal_pptx(tmp_path / "flat.pptx", [flat_slide])
        report = inspect_pptx_editability(pptx_path)
        assert report.slides == 1
        assert report.pictures == 1
        assert report.vector_shapes == 0
        assert report.native_charts == 0
        assert report.is_flattened_image_deck is True
