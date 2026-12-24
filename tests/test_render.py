"""Optional AGPL PyMuPDF SVG-to-PNG rasterizer check (skipped unless `-WithPyMuPDF` / `render-pymupdf` is installed)."""
import importlib.util
import struct
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(importlib.util.find_spec("pymupdf") is not None, "optional AGPL pymupdf not installed")
class SvgRasterizationTest(unittest.TestCase):
    def test_svg_rasterizes_to_png(self):
        import pymupdf

        svg = (b'<svg xmlns="http://www.w3.org/2000/svg" width="30" height="23">'
               b'<rect width="30" height="23" fill="#ff0000"/></svg>')
        with tempfile.TemporaryDirectory() as t:
            png = Path(t) / "region.png"
            with pymupdf.open(stream=svg, filetype="svg") as doc:
                doc[0].get_pixmap().save(png)
            data = png.read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(struct.unpack(">II", data[16:24]), (30, 23))
            pix = pymupdf.Pixmap(data)
            self.assertEqual(pix.pixel(15, 11), (255, 0, 0))


if __name__ == "__main__":
    unittest.main()
