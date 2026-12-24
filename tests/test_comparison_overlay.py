"""Registered comparison overlays from isolated synthetic geometry and official DRC records."""
import xml.etree.ElementTree as ET
from unittest import mock

from test_lifecycle import Base
from test_pcb_diff import geometry, mutated, uid
from test_pcb_drc_diff import report, entry, drc_diff
from kai import comparison_overlay as overlay, core, pcb_render
from kai.run import Run


class OverlayTest(Base):
    def setUp(self):
        super().setUp()
        self.run = Run(self.new_run())
        self.base = self.run.project_files()["pcb"]
        self.copy = self.run.path / "scratch/test.kicad_pcb"
        self.copy.write_text("(kicad_pcb (version 20260101))")
        self.out = self.run.reports / "compare-a/1"
        self.out.mkdir(parents=True)
        self.before, self.after = geometry(), mutated()
        self.normal = drc_diff(report([entry("removed", "warning", [2], pos=(-4, 1.5))]),
                               report([entry("added&<unsafe>", "error", [20], pos=(100, 105))]))
        self.strict = drc_diff(report(), report([entry("strict", "error", [2], pos=(20, 20))]))

    def extract(self, run, board, hashes, folder, timeout, *, fills):
        self.assertEqual(fills, "refill")
        data = self.before if board == self.base else self.after
        data["provenance"]["input_hashes"] = hashes
        return None, None, data

    def render(self, pair=None):
        with mock.patch("kai.pcb_build.extract_source", side_effect=self.extract):
            return overlay.render_overlay(self.run, self.out, self.base, self.copy, self.normal, pair,
                                          strict_diff=self.strict)

    def read(self, info):
        return core.read_json(self.run.path / next(f["path"] for f in info["files"] if f["format"] == "json"))

    def test_views_are_registered_hashed_and_show_exact_drc_and_changed_uuid(self):
        before_hash = core.sha256_file(self.base)
        info = self.render(["U1.1", "U1.2"])
        self.assertTrue(info["complete"], info["errors"])
        self.assertEqual(info["fills"], "refilled")
        self.assertEqual(info["layers"], ["F.Cu", "B.Cu"])
        self.assertEqual(info["dimensions_px"], [1440, 984])
        self.assertEqual(info["drc_markers"], 3)
        self.assertEqual(before_hash, core.sha256_file(self.base))
        self.assertEqual(info["inputs"]["before"]["board"], before_hash)
        index = self.read(info)
        self.assertEqual(index["geometry_hashes"]["new/board"], core.sha256_file(self.copy))
        self.assertEqual(index["drc_hashes"]["ordinary"], self.normal["input_hashes"])
        self.assertEqual(index["drc_hashes"]["strict"], self.strict["input_hashes"])
        self.assertEqual({tuple(m["pos_mm"]) for m in index["drc"]}, {(-4, 1.5), (100, 105), (20, 20)})
        self.assertIn(uid(40), [m["uuid"] for m in index["objects"]])
        seen = {}
        for f in info["files"]:
            path = self.run.path / f["path"]
            self.assertEqual(f["sha256"], core.sha256_file(path))
            self.assertEqual(f["bytes"], path.stat().st_size)
            if f["format"] == "svg":
                data = path.read_text(encoding="utf8")
                node = ET.fromstring(data)
                self.assertIn(uid(40), data)
                self.assertNotIn("<unsafe>", data)
                seen[f["view"]] = node.find("{*}svg").get("viewBox")
                self.assertEqual("added&amp;&lt;unsafe&gt;" in data, f["view"] != "before")
                self.assertEqual('id="overlay"' in data, f["view"] == "overlay")
            elif f["format"] == "png":
                self.assertEqual(list(pcb_render._png_dimensions(path.read_bytes())), info["dimensions_px"])
        self.assertEqual(set(seen), {"before", "after", "overlay"})
        self.assertEqual(len(set(seen.values())), 1)
        x0, y0, x1, y1 = info["window_mm"]
        self.assertTrue(x0 < -4 and y0 < 1.5 and x1 > 100 and y1 > 105)
        self.assertFalse(list((self.run.path / "tmp").glob("comparison-*")))

    def test_unknown_drc_location_never_becomes_the_origin(self):
        self.normal["data"]["added"][0]["items"][0]["pos"] = None
        self.strict = None
        with mock.patch("kai.pcb_render.available_png_renderer", return_value=None):
            info = self.render(["U1.1", "U9.2"])
        self.assertFalse(info["complete"])
        self.assertIn("strict DRC", str(info["errors"]))
        self.assertIn("DRC item locations", str(info["errors"]))
        self.assertIn("pad pair", str(info["errors"]))
        self.assertNotIn("png", [f["format"] for f in info["files"]])
        self.assertTrue(info["warnings"])
        self.assertIsNone(self.read(info)["drc"][1]["pos_mm"])

    def test_reidentified_pad_cannot_claim_distance_improvement(self):
        self.after["pads"][0]["id"] = uid(99)
        with mock.patch("kai.pcb_render.available_png_renderer", return_value=None):
            info = self.render(["U1.1", "U1.2"])
        self.assertEqual(info["status"], "incomplete")
        self.assertIn("pad identities changed", str(info["errors"]))
        self.assertFalse(self.read(info)["measurements"])

    def test_incompatible_layers_or_unsupported_geometry_publish_nothing(self):
        self.after["layers"] = ["F.Cu", "In1.Cu", "B.Cu"]
        result = self.render()
        self.assertFalse(result["complete"])
        self.assertIn("layer stacks", str(result["errors"]))
        self.assertFalse(result["files"])
        self.after = geometry()
        self.after["unsupported"].append({"kind": "pads", "id": None, "reason": "unknown geometry"})
        self.assertFalse(self.render()["complete"])
        self.assertFalse((self.out / "overlay").exists())

    def test_stale_board_during_render_does_not_publish(self):
        def replace_input():
            self.copy.write_text("changed")
            return None
        with mock.patch("kai.pcb_render.available_png_renderer", side_effect=replace_input):
            info = self.render()
        self.assertFalse(info["complete"])
        self.assertIn("stale input hash", str(info["errors"]))
        self.assertFalse((self.out / "overlay").exists())

    def test_no_overwrite_out_of_scope_or_unbounded_output(self):
        old = self.out
        self.out = self.run.tree()
        self.assertFalse(self.render()["complete"])
        self.assertFalse((self.out / "overlay").exists())
        self.out = old
        with mock.patch.object(overlay, "MAX_MARKS", 1):
            self.assertFalse(self.render()["complete"])
        (self.out / "overlay").mkdir()
        existing = self.out / "overlay/before.svg"
        existing.write_bytes(b"preserve")
        with mock.patch("kai.pcb_render.available_png_renderer", return_value=None):
            self.assertFalse(self.render()["complete"])
        self.assertEqual(existing.read_bytes(), b"preserve")

    def test_png_failure_preserves_svg_coverage_and_reports_incomplete(self):
        with mock.patch("kai.pcb_render.available_png_renderer", return_value="broken"), \
                mock.patch("kai.pcb_render._rasterize_svg_to_png", side_effect=OSError("failed")):
            info = self.render()
        self.assertFalse(info["complete"])
        self.assertIn("PNG generation failed", str(info["errors"]))
        self.assertEqual(len([f for f in info["files"] if f["format"] == "svg"]), 3)
