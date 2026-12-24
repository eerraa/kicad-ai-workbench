"""SVG/PNG rendering of tiny synthetic geometries; expected values are hand-derived (fixture: test_pcb_query)."""
import hashlib
import math
from pathlib import Path
import re
import struct
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zlib
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kai import pcb_render
from kai.pcb_contract import ContractError
from kai.pcb_diff import diff
from kai.pcb_render import available_png_renderer, render
from test_pcb_query import ODD, R2, SW1, geometry, uid

NS = "{http://www.w3.org/2000/svg}"
BACKGROUND = (16, 20, 24)
HAS_PNG_RENDERER = available_png_renderer() is not None


class _PngImage:
    """Minimal stdlib PNG reader (no AGPL PyMuPDF dependency required for test pixel inspection)."""

    def __init__(self, path: Path):
        data = path.read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n"
        pos, idat = 8, bytearray()
        self.width = self.height = self.color_type = 0
        while pos < len(data):
            length = struct.unpack(">I", data[pos:pos + 4])[0]
            ctype = data[pos + 4:pos + 8]
            chunk = data[pos + 8:pos + 8 + length]
            pos += 12 + length
            if ctype == b"IHDR":
                self.width, self.height, bit_depth, self.color_type = struct.unpack(">IIBB", chunk[:10])
                assert bit_depth == 8 and self.color_type in (2, 6)
            elif ctype == b"IDAT":
                idat.extend(chunk)
            elif ctype == b"IEND":
                break
        bpp = 3 if self.color_type == 2 else 4
        raw = zlib.decompress(bytes(idat))
        stride = self.width * bpp
        rows = []
        prev = bytearray(stride)
        i = 0
        for _ in range(self.height):
            flt = raw[i]
            i += 1
            cur = bytearray(raw[i:i + stride])
            i += stride
            for x in range(stride):
                a = cur[x - bpp] if x >= bpp else 0
                b = prev[x]
                c = prev[x - bpp] if x >= bpp else 0
                if flt == 1:
                    cur[x] = (cur[x] + a) & 0xFF
                elif flt == 2:
                    cur[x] = (cur[x] + b) & 0xFF
                elif flt == 3:
                    cur[x] = (cur[x] + ((a + b) >> 1)) & 0xFF
                elif flt == 4:
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    pr = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                    cur[x] = (cur[x] + pr) & 0xFF
            rows.append(bytes(cur))
            prev = cur
        self._rows, self._bpp = rows, bpp

    def pixel(self, x: int, y: int) -> tuple[int, int, int]:
        row = self._rows[y]
        off = x * self._bpp
        return (row[off], row[off + 1], row[off + 2])


def draw(g=None, **kw):
    """(result, svg text or None, PNG image or None) of one render into a fresh folder."""
    kw.setdefault("fills", "refilled")
    kw.setdefault("px_per_mm", 10)
    with tempfile.TemporaryDirectory() as folder:
        result = render(geometry() if g is None else g, out_dir=folder, **kw)
        svg = Path(folder, "render.svg")
        png = Path(folder, "render.png")
        files = sorted(p.name for p in Path(folder).iterdir())
        text = svg.read_text(encoding="utf-8") if svg.exists() else None
        pix = _PngImage(png) if png.exists() else None
        digests = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(folder).iterdir()}
    return result, text, pix, files, digests


def pixel(pix, window, ppm, x, y):
    return pix.pixel(int((x - window[0]) * ppm), int((y - window[1]) * ppm))


def group(text, name):
    return next(g for g in ET.fromstring(text).iter(NS + "g") if g.get("id") == name)


class Picture(unittest.TestCase):
    @unittest.skipUnless(HAS_PNG_RENDERER, "no PNG renderer installed (cairosvg/pymupdf)")
    def test_default_window_size_files_and_envelope(self):
        result, text, pix, files, digests = draw()
        self.assertTrue(result["ok"])
        data = result["data"]
        self.assertEqual((data["window"], data["width_px"], data["height_px"]), ([0, 0, 50, 50], 500, 500))
        self.assertEqual((pix.width, pix.height), (500, 500))
        self.assertEqual(files, ["render.png", "render.svg"])
        self.assertEqual({f["name"]: f["sha256"] for f in data["files"]}, digests)
        self.assertEqual(result["schema_version"], "kai.pcb-render/1")
        self.assertEqual(result["input_hashes"]["geometry/board"], "a" * 64)

    def test_image_size_is_bounded_before_drawing(self):
        for kw in (dict(max_side=499), dict(max_pixels=249_999)):
            result, text, pix, files, _ = draw(formats=["svg"], **kw)
            self.assertEqual((result["ok"], result["completeness"], files), (False, "incomplete", []))
        self.assertTrue(draw(formats=["svg"], max_side=500, max_pixels=250_000)[0]["ok"])
        with self.assertRaises(ContractError):
            draw(formats=["svg"], px_per_mm=0)

    @unittest.skipUnless(HAS_PNG_RENDERER, "no PNG renderer installed (cairosvg/pymupdf)")
    def test_polygon_hole_and_clipping(self):
        window = [33, 33, 38, 38]
        result, text, pix, _, _ = draw(window=window, kinds=["zones"])
        self.assertEqual(pixel(pix, window, 10, 35, 35), BACKGROUND)  # inside the fill's hole
        self.assertNotEqual(pixel(pix, window, 10, 33.5, 33.5), BACKGROUND)
        fills = list(group(text, "copper F.Cu").iter(NS + "path"))
        self.assertEqual(len(fills), 1)
        rings = [sorted({tuple(map(float, p.split())) for p in re.findall(r"[-\d.]+ [-\d.]+", r)})
                 for r in fills[0].get("d").split("Z") if r.strip()]
        self.assertEqual(rings, [[(33, 33), (33, 38), (38, 33), (38, 38)], [(34, 34), (34, 36), (36, 34), (36, 36)]])

    @unittest.skipUnless(HAS_PNG_RENDERER, "no PNG renderer installed (cairosvg/pymupdf)")
    def test_arc_is_a_true_arc(self):
        window = [14, 24, 17, 27]
        result, text, pix, _, _ = draw(window=window, px_per_mm=20, kinds=["tracks"])
        self.assertIn("M 16 25 A 1 1 0 0 1 15 26", text)
        red, green, blue = pixel(pix, window, 20, 15 + R2, 25 + R2)  # on the arc: #c83434 at 0.8 over the background
        self.assertTrue(abs(red - 163) <= 2 and abs(green - 46) <= 2 and abs(blue - 46) <= 2, (red, green, blue))
        self.assertEqual(pixel(pix, window, 20, 15.5, 25.5), BACKGROUND)  # the chord midpoint, 0.29 mm off the arc

    def test_xml_escaping(self):
        g = geometry()
        g["tracks"][0]["net"] = ODD
        g["footprints"][2]["ref"] = "D<1>&"
        result, text, _, _, _ = draw(g, formats=["svg"], highlight_refs=["D<1>&"])
        titles = [t.text for t in ET.fromstring(text).iter(NS + "title")]
        self.assertIn('net="A<&>\\"B"', " ".join(titles))
        self.assertIn("highlight " + g["footprints"][2]["id"] + " D<1>&", titles)

    def test_same_filters_highlight_and_fill_state(self):
        result = draw(nets=["GND"], formats=["svg"])[0]
        self.assertEqual(result["data"]["counts"], {"footprints": 1, "pads": 1, "non_copper_pads": 0, "tracks": 1,
                                                    "vias": 1, "zones": 1, "copper_graphics": 1, "outline": 1})
        result, text, _, _, _ = draw(formats=["svg"], highlight_refs=["SW1"])
        self.assertEqual(result["data"]["highlighted"], [{"id": SW1, "ref": "SW1"}])
        self.assertEqual(len(list(group(text, "highlight").iter(NS + "path"))), 2)  # courtyard and pad
        self.assertEqual(draw(highlight_refs=["U9"])[0]["errors"][0]["path"], "/parameters/highlight_refs")
        g = geometry()
        g["pads"][2]["copper_by_fill"]["saved"]["B.Cu"] = []  # SW1's pad unflashed in the saved state
        saved = draw(g, fills="saved", formats=["svg"], layers=["B.Cu"], kinds=["pads"])[1]
        self.assertNotIn(uid(5), saved)

    def test_overlay_of_a_p4_diff(self):
        new = geometry()
        new["tracks"][0].update(end=[13, 15], length=math.sqrt(34))
        result = diff(geometry(), new, base_fills="refilled", new_fills="refilled")
        rendered = draw(new, overlay=result, formats=["svg"])[0]["data"]["overlay"]
        self.assertEqual((rendered["geometry_side"], rendered["entries"]["modified"], rendered["drawn"]),
                         ("new", 1, {"new": 1, "old": 1}))
        other = geometry()
        other["provenance"]["input_hashes"]["board"] = "b" * 64
        refused = draw(other, overlay=result, formats=["svg"])[0]
        self.assertEqual((refused["completeness"], refused["errors"][0]["path"]), ("error", "/overlay/input_hashes"))

    def test_highlight_ids_and_polylines(self):
        value = {"ids": [uid(40), uid(10), uid(42), SW1], "polylines": [[[1, 1], [2, 1], [2, 3]]]}
        result, text, _, _, _ = draw(formats=["svg"], highlight=value, layers=["F.Cu"])
        self.assertEqual(result["data"]["highlight"], {"ids": sorted([uid(40), uid(10)]),
                                                       "not_drawn": sorted([uid(42), SW1]), "polylines": 1})
        paths = list(group(text, "highlight items").iter(NS + "path"))
        self.assertEqual(len(paths), 3)  # the via's F.Cu ring, the track's outline and the line
        self.assertEqual(paths[-1].get("d"), "M 1 1 L 2 1 L 2 3")
        self.assertEqual(paths[-1].findtext(NS + "title"), "highlight path")
        labelled = {"polylines": [[[1, 1], [2, 1]], [[1, 2], [2, 2]]], "labels": ["A <1>", "B"]}
        _, text, _, _, _ = draw(formats=["svg"], highlight=labelled)
        self.assertEqual([p.findtext(NS + "title") for p in group(text, "highlight items").iter(NS + "path")],
                         ["A <1>", "B"])
        self.assertIsNone(draw(formats=["svg"])[0]["data"]["highlight"])
        self.assertEqual(draw(highlight={"ids": [uid(999)]})[0]["errors"][0]["path"], "/highlight/ids")
        for bad in ([], {"ids": ["x"]}, {"polylines": [[[0, 0]]]}, {"polylines": [[[0, 0], [1, None]]]}, {"net": "A"},
                    {"polylines": [[[0, 0], [1, 1]]], "labels": []}, {"labels": ["A"]},
                    {"polylines": [[[0, 0], [1, 1]]], "labels": [1]}):
            with self.assertRaises(ContractError):
                draw(highlight=bad)

    def test_overlay_and_highlights_obey_filters(self):
        # Regression: the changed SIG track is outlined only where the filters keep it; highlights outline
        # only the selected courtyards and pads.
        new = geometry()
        new["tracks"][0].update(end=[13, 15], length=math.sqrt(34))
        result = diff(geometry(), new, base_fills="refilled", new_fills="refilled")
        for kw in (dict(nets=["GND"]), dict(exclude_nets=["SIG"]), dict(refs=["U1"]), dict(kinds=["zones"])):
            self.assertEqual(draw(new, overlay=result, formats=["svg"], **kw)[0]["data"]["overlay"]["drawn"],
                             {"new": 0, "old": 0}, kw)
        result, text, _, _, _ = draw(formats=["svg"], highlight_refs=["SW1"], kinds=["footprints"])
        self.assertEqual(len(list(group(text, "highlight").iter(NS + "path"))), 1)  # the courtyard, not the pad
        result, text, _, _, _ = draw(formats=["svg"], highlight_refs=["SW1"], layers=["F.Cu"])
        self.assertEqual((result["data"]["highlighted"], len(list(group(text, "highlight").iter(NS + "path")))),
                         ([], 0))

    def test_unsupported_input_refused_where_consumed(self):
        # Regression: the automatic window consumes the outline, footprints drawn in a window their pads.
        g = geometry()
        g["unsupported"].append({"id": None, "kind": "outline", "reason": "board outline is missing or invalid"})
        self.assertEqual(draw(g)[0]["completeness"], "incomplete")
        self.assertEqual(draw(g, kinds=["tracks"], formats=["svg"])[0]["completeness"], "incomplete")
        self.assertTrue(draw(g, kinds=["tracks"], window=[0, 0, 50, 50], formats=["svg"])[0]["ok"])
        g = geometry()
        g["unsupported"].append({"id": None, "kind": "pads", "reason": "unsupported physical pad type"})
        self.assertEqual(draw(g, kinds=["footprints"], formats=["svg"])[0]["completeness"], "incomplete")

    def test_svg_works_without_any_png_renderer_and_png_fails_clearly(self):
        with mock.patch.object(pcb_render, "_load_cairosvg", side_effect=ImportError("no cairosvg")), \
                mock.patch.dict(sys.modules, {"pymupdf": None}):
            res_svg, text, pix, files, _ = draw(formats=["svg"])
            self.assertTrue(res_svg["ok"])
            self.assertIsNotNone(text)
            self.assertIsNone(pix)
            self.assertEqual(files, ["render.svg"])
            res_png = draw(formats=["png"])[0]
            self.assertFalse(res_png["ok"])
            self.assertEqual(res_png["errors"][0]["path"], "/png")


if __name__ == "__main__":
    unittest.main()
