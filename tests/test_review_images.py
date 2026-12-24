"""Per-instance schematic image export on synthetic schematic copies."""
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from test_lifecycle import Base, kai
from kai import core, kicli, pcb_render


class ReviewImagesTest(Base):
    def setUp(self):
        super().setUp()
        self.folder = self.new_run()
        self.inputs = self.folder / "work/p"
        self.names = ["p.svg", "p-ChA.svg", "p-ChB.svg"]

    def export(self, run, args, **kwargs):
        dest = Path(args[args.index("--output") + 1])
        self.assertTrue(dest.is_relative_to(self.folder / "scratch"))
        if args[2] == "netlist":
            sheets = [("/", "/"), ("/ChA/", "/123/"), ("/ChB/", "/456/")]
            text = "".join(f'<sheet number="{i}" name="{name}" tstamps="{inst}"/>'
                           for i, (name, inst) in enumerate(sheets, 1))
            core.write_text(dest, f"<export><design>{text}</design></export>")
        else:
            self.assertEqual(args[2], "svg")
            self.assertNotIn("--pages", args)
            for name in self.names:
                core.write_text(dest / name, '<svg viewBox="0 0 2 1"><path d="M0 0 L2 1"/></svg>')
        return {"rc": 0}

    def read_manifest(self, out):
        path = self.folder / out["manifest"]["path"]
        self.assertEqual(core.sha256_file(path), out["manifest"]["sha256"])
        return core.read_json(path)

    def test_partial_and_extra_output_are_not_complete(self):
        self.names[-1] = "wrong.svg"
        with patch.object(kicli, "execute", side_effect=self.export):
            rc, out, err = kai("review", "images", self.folder, "--formats", "svg")
        self.assertEqual(rc, 1, err)
        self.assertEqual((out["instances"], out["rendered"]), (3, 2))
        self.assertEqual(out["error_count"], 2)
        manifest = self.read_manifest(out)
        self.assertEqual(manifest["sheets"][-1]["tstamps"], "/456/")
        self.assertFalse(manifest["sheets"][-1]["complete"])

    def test_no_cairo_preserves_svg_and_reports_missing_png(self):
        with patch.object(kicli, "execute", side_effect=self.export), \
                patch.object(pcb_render, "_load_cairosvg", side_effect=ImportError("missing")):
            rc, out, err = kai("review", "images", self.folder)
            self.assertEqual(rc, 1, err)
            self.assertIn("render-cairo", out["errors"][0])
            self.assertTrue(all("svg" in r["files"] for r in self.read_manifest(out)["sheets"]))
            rc, svg, err = kai("review", "images", self.folder, "--formats", "svg")
        self.assertEqual(rc, 0, err)
        self.assertNotEqual(svg["manifest"]["path"], out["manifest"]["path"])
        self.assertEqual(svg["rendered"], 3)

    @skipUnless((pcb_render.available_png_renderer() or "").startswith("cairosvg"), "CairoSVG is not installed")
    def test_an_embedded_bitmap_without_base64_padding_becomes_png(self):
        pixel = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg")

        def export(run, args, **kwargs):
            result = self.export(run, args, **kwargs)
            for name in self.names if args[2] == "svg" else ():
                core.write_text(Path(args[args.index("--output") + 1]) / name, (
                    '<svg xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 2 1"><image width="1" height="1" '
                    f'xlink:href="data:image/png;base64,{pixel}"/></svg>'))
            return result

        with patch.object(kicli, "execute", side_effect=export):
            rc, out, err = kai("review", "images", self.folder)
        self.assertEqual((rc, out["errors"], out["rendered"]), (0, [], 3), err)

    def test_refused_input_never_invokes_export(self):
        core.write_text(self.inputs / "p.kicad_sch", '(kicad_sch (sheet (property "Sheetfile" "missing.kicad_sch")))')
        with patch.object(kicli, "execute") as execute:
            rc, out, err = kai("review", "images", self.folder)
            self.assertEqual(rc, 1, err)
            self.assertIn("missing", out["errors"][0])
            execute.assert_not_called()

    def test_export_timeout_is_identified_in_recent_calls(self):
        with patch.object(kicli, "execute", return_value={"rc": 124, "stderr": "PRIVATE"}):
            rc, out, err = kai("review", "images", self.folder)
        self.assertEqual(rc, 1, err)
        self.assertFalse(out["complete"])
        rc, history, err = kai("status", self.folder, "--calls")
        self.assertEqual(rc, 0, err)
        self.assertEqual(history["calls"][0]["error_kind"], "timeout")
        self.assertNotIn("PRIVATE", str(history))

    def test_options_reach_only_the_svg_export(self):
        with patch.object(kicli, "execute", side_effect=self.export) as execute:
            rc, out, err = kai("review", "images", self.folder, "--formats", "svg",
                               "--theme", "KiCad Default", "--black-and-white")
        self.assertEqual(rc, 0, err)
        netlist, image = (c.args[1] for c in execute.call_args_list)
        self.assertNotIn("--theme", netlist)
        self.assertIn("--black-and-white", image)
        self.assertEqual(image[image.index("--theme") + 1], "KiCad Default")

    def test_board_snapshot_is_private_and_change_invalidates_it(self):
        board = self.inputs / "p.kicad_pcb"
        board.write_bytes((core.WORKBENCH / "examples/two-resistor/two_resistor.kicad_pcb").read_bytes())

        def change(run, args, **kwargs):
            src = Path(args[-1])
            self.assertTrue(src.is_relative_to(self.folder / "scratch"))
            self.assertEqual(src.read_bytes(), board.read_bytes())
            self.assertIn("B.Cu,Edge.Cuts,B.SilkS,B.Mask", args)
            core.write_text(Path(args[args.index("--output") + 1]), '<svg viewBox="0 0 4 3"/>')
            board.write_text("(kicad_pcb (changed))")
            return {"rc": 0}
        with patch.object(kicli, "execute", side_effect=change):
            rc, out, err = kai("review", "images", self.folder, "--board", "work",
                               "--layers", "back", "--formats", "svg")
        self.assertEqual(rc, 1, err)
        self.assertFalse(out["complete"])
        self.assertIn("changed", str(out["errors"]))

    def test_board_rejects_partly_unknown_or_disabled_layers_before_export(self):
        board = self.inputs / "p.kicad_pcb"
        board.write_bytes((core.WORKBENCH / "examples/two-resistor/two_resistor.kicad_pcb").read_bytes())

        def plot(run, args, **kwargs):
            core.write_text(Path(args[args.index("--output") + 1]), '<svg viewBox="0 0 4 3"/>')
            return {"rc": 0}

        with patch.object(kicli, "execute", side_effect=plot) as execute:
            for layers in ("F.Cu,Typo123", "F.Cu,In1.Cu", "F.SilkS,F.Silkscreen"):
                with self.subTest(layers=layers):
                    rc, out, err = kai("review", "images", self.folder, "--board", "work",
                                       "--layers", layers, "--formats", "svg")
                    self.assertEqual(rc, 1, err)
                    self.assertFalse(out["complete"])
                    self.assertIn(layers.split(",")[1], str(out["errors"]))
                    execute.assert_not_called()
            rc, out, err = kai("review", "images", self.folder, "--board", "work",
                               "--layers", "F.Cu,F.Silkscreen", "--formats", "svg")
            self.assertEqual(rc, 0, err)
            self.assertIn("F.Cu,F.SilkS", execute.call_args.args[1])
            self.assertEqual(self.read_manifest(out)["options"]["layers"], ["F.Cu", "F.SilkS"])

    def test_reject_bad_capture_settings_before_export(self):
        with patch.object(kicli, "execute") as execute:
            for opts in (["--layers", "front"], ["--max-size-px", "4097"], ["--max-size-px", "0"],
                         ["--theme", "../bad"], ["--board", "work", "--layers", "F.Cu,,B.Cu"]):
                self.assertEqual(kai("review", "images", self.folder, *opts)[0], 2)
            execute.assert_not_called()

    @skipUnless(core.KICAD_CLI.is_file(), "KiCad 10 CLI not installed")
    def test_live_repeated_instances_map_to_distinct_images(self):
        from test_phase2_sync_and_intent import uid, _sch_doc, _lib_sym_r, _sch_symbol
        root, a, b = uid(0x7001), uid(0x700A), uid(0x700B)
        sub = _sch_doc(uid(0x7002), [_lib_sym_r()], [
            _sch_symbol("Local:R", "R1", "10k", "TestLib:R_0402", uid(0x7101), 50, 50, pin_seed=0x7200,
                        instances=[(f"/{root}/{a}", "R101", 1), (f"/{root}/{b}", "R201", 1)])])
        top = _sch_doc(root, [], [
            f'(sheet (at {x} 20) (size 20 15) (uuid "{ident}") '
            f'(property "Sheetname" "{name}" (at 20 19 0) (effects (font (size 1.27 1.27)))) '
            '(property "Sheetfile" "ch.kicad_sch" (at 20 36 0) (effects (font (size 1.27 1.27)))))'
            for x, ident, name in [(20, a, "ChA"), (50, b, "ChB")]])
        core.write_text(self.inputs / "p.kicad_sch", top)
        core.write_text(self.inputs / "ch.kicad_sch", sub)
        png = (pcb_render.available_png_renderer() or "").startswith("cairosvg")
        rc, out, err = kai("review", "images", self.folder, "--formats", "svg,png" if png else "svg")
        self.assertEqual(rc, 0, (out, err))
        self.assertEqual(out["rendered"], 3)
        rows = {r["tstamps"]: r for r in self.read_manifest(out)["sheets"]}
        for path, ref in ((f"/{a}/", "R101"), (f"/{b}/", "R201")):
            images = rows[path]["files"]
            self.assertIn(ref, (self.folder / images["svg"]["path"]).read_text(encoding="utf-8"))
            if png:
                self.assertEqual(images["png"]["width_px"], 2400)
                self.assertTrue((self.folder / images["png"]["path"]).is_file())
