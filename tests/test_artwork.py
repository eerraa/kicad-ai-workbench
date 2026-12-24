"""Tests for kai.artwork: what changed in the apertures of pads and the drawings of footprints between two boards.

The KiCad-backed tests (skipped without KiCad 10) read synthetic boards with kicad_ops and run kai edit --check.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent / "src")]
from kai import acceptance, artwork, core  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.board import board_facts  # noqa: E402
from test_acceptance import FONT, KICAD, edit_copy_check, edit_pro, kboard, kicad_run, uid  # noqa: E402

SQUARE = "0,0 1000,0 1000,1000 0,1000"


def art(*items, id_="f1"):
    return {"artwork": [{"id": id_, "items": list(items)}]}


class ArtworkChangesTest(unittest.TestCase):
    def changes(self, before, after):
        return artwork.artwork_changes(art(*before), art(*after))

    def test_a_drawing_and_its_footprint_change_together(self):
        self.assertEqual(self.changes(["a F.SilkS 1 line 0,0 9,0"], ["a F.SilkS 1 line 0,0 900,0"]),
                         {"f1": ["silkscreen"], "a": ["silkscreen"]})
        self.assertEqual(self.changes(["a F.SilkS 1 line 0,0"], ["a F.Fab 1 line 0,0"]),
                         {"f1": ["silkscreen", "fabrication"], "a": ["silkscreen", "fabrication"]})
        self.assertEqual(self.changes(["a pad 1 line 0,0"], ["a pad 1 line 0,0", "b User.1 1 line 0,0"]),
                         {"f1": ["other graphics"]})  # b has no counterpart of its own

    def test_a_turned_part_keeps_its_drawings_to_the_rounding(self):
        self.assertEqual(self.changes(["a F.SilkS 1 line 0,0 5000,-7000"], ["a F.SilkS 1 line 1,-1 4998,-7001"]), {})
        self.assertEqual(self.changes(["a F.SilkS 1 line 0,0 5000,-7000"], ["a F.SilkS 1 line 0,0 5050,-7000"]),
                         {"f1": ["silkscreen"], "a": ["silkscreen"]})

    def test_a_ring_has_no_first_point_or_direction_and_a_line_does(self):
        for name, points in (("shifted", "1000,1000 0,1000 0,0 1000,1"), ("reversed", "0,0 0,1000 1001,1000 1000,0")):
            with self.subTest(name):
                self.assertEqual(self.changes([f"a F.CrtYd 1 ring {SQUARE}"], [f"a F.CrtYd 1 ring {points}"]), {})
                self.assertIn("a", self.changes([f"a F.CrtYd 1 line {SQUARE}"], [f"a F.CrtYd 1 line {points}"]))
        self.assertIn("a", self.changes([f"a F.CrtYd 1 ring {SQUARE}"], ["a F.CrtYd 1 ring 0,0 1000,1000 1000,0 0,1000"]))
        hole = f"{SQUARE} / 200,200 300,200 300,300"
        self.assertEqual(self.changes([f"a F.Mask 1 ring {hole}"], [f"a F.Mask 1 ring {hole}"[:-7] + "300,301"]), {})
        self.assertIn("a", self.changes([f"a F.Mask 1 ring {hole}"], [f"a F.Mask 1 ring {SQUARE}"]))

    def test_the_same_drawing_under_a_new_kiid_is_no_change_of_the_footprint(self):
        old = ["a F.SilkS 1 line 0,0", "b F.SilkS 2 line 0,0", "p pad 1 line 0,0", "q pad 2 line 9,0"]
        self.assertEqual(self.changes(old, [f"n{line}" for line in reversed(old)]), {})
        self.assertEqual(self.changes(old, old[:2] + ["p pad 2 line 0,0", "q pad 1 line 9,0"]),  # apertures exchanged
                         {"f1": ["paste/mask"], "p": ["paste/mask"], "q": ["paste/mask"]})

    def test_shared_missing_and_nil_kiids(self):
        twice = ["a F.SilkS 1 line 0,0", "a F.SilkS 2 line 0,0"]
        self.assertEqual(self.changes(twice, twice[::-1]), {})
        self.assertEqual(self.changes(twice, [twice[0], "a F.SilkS 3 line 0,0"]), {"f1": ["silkscreen"], "a": ["silkscreen"]})
        nil = "00000000-0000-0000-0000-000000000000"
        two = {"artwork": art("a pad 1 line 0,0", id_=nil)["artwork"] * 2}
        self.assertEqual(artwork.artwork_changes(two, art("b pad 2 line 0,0", id_=nil)), {})
        self.assertEqual(artwork.artwork_changes(art(id_="f1"), art("a pad 1 line 0,0", id_="f2")), {})

    def test_facts_without_artwork_are_unknown(self):
        for before, after in (({}, art()), (art(), {}), ({}, {})):
            self.assertIsNone(artwork.artwork_changes(before, after))


STROKE = "(stroke (width {w}) (type solid))"
DIMENSION = (f'(dimension (type aligned) (layer "F.Fab") (uuid "{uid(0x90000)}") (pts (xy 0 0) (xy 2 0)) (height 1) '
             '(format (prefix "") (suffix "") (units 2) (units_format 1) (precision 4)) (style (thickness 0.1) '
             '(arrow_length 1) (text_position_mode 0) (arrow_direction outward) (extension_height 0.5) '
             f'(extension_offset 0) (keep_text_aligned yes)) (gr_text "2" (at 1 1 0) (layer "F.Fab") '
             f'(uuid "{uid(0x90000)}") {FONT}))')


def part(n, ref, x, y, *, ratio=0.25, chamfer=0.2, primitive=0.4, courtyard=2.5, silk=0.12, fab="note", mask="",
         paste="", hidden="one", opening=0.6, note="box", vias="allowed", attr="(attr smd)", more="") -> str:
    """A part with a copper pad, three pads of paste or mask alone, a rule area, a mask zone and every kind of drawing.
    more: items with the KIID uid(0x90000)."""
    ids = iter(range(0x20000 + n * 64, 0x20000 + n * 64 + 64))

    def u():
        return f'(uuid "{uid(next(ids))}")'

    def shape(name, points, layer, width=0.1, fill="no"):
        return f'({name} {points} {STROKE.format(w=width)} (fill {fill}) (layer "{layer}") {u()})'
    fid = u()
    return "".join([
        f'(footprint "A:ART" (layer "F.Cu") {fid} (at {x} {y}) {paste} {attr}',
        f'(property "Reference" "{ref}" (at 0.3 -3 90) (layer "F.SilkS") {u()} {FONT})',
        f'(property "Value" "10k" (at 0 3 0) (layer "F.Fab") {u()} {FONT})',
        f'(property "MPN" "{hidden}" (at 0 4 0) (layer "F.Fab") (hide yes) {u()} {FONT})',
        f'(fp_line (start -2 -2) (end 2.123457 -2.1) {STROKE.format(w=silk)} (layer "F.SilkS") {u()})',
        f'(fp_arc (start 1 0) (mid 0.707107 0.707107) (end 0 1) {STROKE.format(w=0.1)} (layer "F.SilkS") {u()})',
        shape("fp_rect", f"(start -2.5 -2.5) (end {courtyard} 2.4)", "F.CrtYd", 0.05),
        shape("fp_circle", "(center 0.5 0.1) (end 0.9 0.2)", "F.Fab"),
        shape("fp_poly", "(pts (xy 0 1) (xy 1.234567 1.1) (xy 1 2) (xy 0.1 1.9))", "F.Mask", 0, "yes"),
        f'(fp_curve (pts (xy 0 0) (xy 1 0.5) (xy 1.5 -0.5) (xy 2 0)) {STROKE.format(w=0.1)} (layer "F.Fab") {u()})',
        *(f'(fp_text user "{text}" (at {tx} 1.5 {rot}{up}) (layer "{layer}") {u()} '
          f'(effects (font (size 0.8 0.7) (thickness 0.1)) (justify {justify})))'
          for text, tx, rot, up, layer, justify in ((fab, 1, 30, "", "F.Fab", "left bottom"),
                                                    ("${REFERENCE}", -1, 200, " unlocked", "F.SilkS", "right top"))),
        f'(fp_text_box "{note}" (start -2 1) (end 0 2) (margins 0.1 0.1 0.1 0.1) (layer "F.SilkS") {u()} '
        f'(effects (font (size 0.5 0.5)) (justify left)) (border yes) {STROKE.format(w=0.1)})',
        f'(barcode (at 0 -1.2 0) (layer "F.SilkS") (size 1 1) (text "123") (text_height 1) (type qr) (ecc_level L) '
        f'(hide no) (knockout no) {u()})',
        f'(zone (net 0) (net_name "") (layer "F.Mask") {u()} (hatch edge 0.5) (connect_pads (clearance 0)) '
        f'(min_thickness 0.1) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts '
        f'(xy {x} {y}) (xy {x + opening} {y}) (xy {x + 0.5} {y + 0.7}))))',
        f'(zone (net 0) (net_name "") (layers "F.Cu" "B.Cu") {u()} (hatch edge 0.5) (connect_pads (clearance 0)) '
        f'(min_thickness 0.1) (keepout (tracks not_allowed) (vias {vias}) (pads allowed) (copperpour allowed) '
        f'(footprints allowed)) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts '
        f'(xy {x - 1} {y - 1}) (xy {x + 0.3} {y - 1}) (xy {x} {y + 0.7}))))', more,
        f'(pad "1" smd roundrect (at 0.5 0 15) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
        f'(roundrect_rratio 0.25) (net 1 "A") {mask} {u()})',
        f'(pad "" smd roundrect (at -0.5 0) (size 0.6 0.5) (layers "F.Paste") (roundrect_rratio {ratio}) {u()})',
        f'(pad "" smd roundrect (at -1.5 0.4 90) (size 0.6 0.5) (drill (offset 0.1 0.05)) (layers "F.Mask") '
        f'(roundrect_rratio 0) (chamfer_ratio {chamfer}) (chamfer top_left bottom_right) {u()})',
        f'(pad "" smd custom (at 1.5 -0.4) (size 0.2 0.2) (layers "F.Paste") (options (clearance outline) (anchor rect)) '
        f'(primitives (gr_poly (pts (xy 0 0) (xy {primitive} 0.1) (xy 0.3 0.5)) (width 0) (fill yes))) {u()})',
        ")"])


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadArtworkFactsTest(unittest.TestCase):
    """The artwork kicad_ops facts records for real footprints."""

    def facts(self, folder, name, *parts):
        pcb = Path(folder, f"{name}.kicad_pcb")
        pcb.write_text(kboard(*parts, cutout=False), encoding="utf-8")
        return board_facts(pcb, Path(folder, f"{name}.json"))

    def test_moving_turning_and_flipping_a_part_changes_nothing(self):
        poses = {"U1": [25.4001, 7.777777, 0, "F"], "U2": [20, 20, 90, "F"], "U3": [20, 20, 37.3, "F"],
                 "U4": [11, 12.345679, 180, "F"], "U5": [15, 15, 0, "B"], "U6": [30, 9, 211.7, "B"]}
        with tempfile.TemporaryDirectory() as t:
            base = self.facts(t, "base", *(part(i, ref, 5 * i, 10, more=DIMENSION if ref == "U3" else "")
                                           .replace('"F.Cu" "B.Cu"', '"*.Cu"')  # a save names the board's own layers
                                           for i, ref in enumerate(poses, 1)))
            self.assertEqual([len(a["items"]) for a in base["artwork"]], [18, 18, 19, 18, 18, 18])
            pcb = Path(t, "base.kicad_pcb")
            for step in (poses, {ref: [x + 1, y, rot + 101.23, side] for ref, (x, y, rot, side) in poses.items()}):
                spec, out = Path(t, "spec.json"), Path(t, f"placed-{pcb.stem}.kicad_pcb")
                spec.write_text(json.dumps(step))
                rc, _, err, _ = core.run_cmd([core.KICAD_PY, core.OPS, "place", "--board", pcb, "--spec", spec,
                                              "--out", out], timeout=300)
                self.assertEqual(rc, 0, err)
                pcb = out
                placed = board_facts(pcb, Path(t, "placed.json"))
                self.assertEqual({f["ref"]: [round(f["rot"] % 360, 2), f["layer"][0]] for f in placed["footprints"]},
                                 {ref: [round(rot % 360, 2), side] for ref, (_, _, rot, side) in step.items()})
                self.assertEqual(artwork.artwork_changes(base, placed), {})
                ch = acceptance.copper_changes(base, placed)
                self.assertNotIn("attributes", {kind for kinds in ch["how"].values() for kind in kinds})
                self.assertLessEqual({kind for uid in ch["moves"] for kind in ch["how"][uid]},
                                     {"moved", "turned", "flipped"})  # whatever the gate takes for a move

    def test_every_kind_of_change_is_seen_at_its_part_alone(self):
        cases = {"U1": ({"ratio": 0.1}, "paste/mask"), "U2": ({"courtyard": 2.6}, "courtyard"),
                 "U3": ({"silk": 0.15}, "silkscreen"), "U4": ({"fab": "other"}, "fabrication"),
                 "U5": ({"mask": "(solder_mask_margin 0.05)"}, "paste/mask"),
                 "U6": ({"paste": "(solder_paste_margin_ratio -0.1)"}, "paste/mask"),
                 "U7": ({"chamfer": 0.3}, "paste/mask"), "U8": ({"primitive": 0.45}, "paste/mask"),
                 "U9": ({"hidden": "two"}, None), "U10": ({"opening": 0.61}, "zone/rule area"),
                 "U11": ({"note": "bix"}, "silkscreen"), "U12": ({"vias": "not_allowed"}, "zone/rule area"),
                 "U13": ({"attr": "(attr smd board_only allow_soldermask_bridges)"}, None),
                 "U14": ({"attr": '(attr smd) (net_tie_pad_groups "1")'}, None)}
        with tempfile.TemporaryDirectory() as t:
            before, after = (self.facts(t, name, *(part(i, ref, 3 * i, 10, **(change if edited else {}))
                                                   for i, (ref, (change, _)) in enumerate(cases.items(), 1)))
                             for name, edited in (("before", False), ("after", True)))
        refs = {f["id"]: f["ref"] for f in before["footprints"]}
        found = artwork.artwork_changes(before, after)
        self.assertEqual({refs[k]: kinds for k, kinds in found.items() if k in refs},
                         {ref: [kind] for ref, (_, kind) in cases.items() if kind})
        self.assertEqual(sorted(kinds for k, kinds in found.items() if k not in refs),  # one item of each part
                         sorted([kind] for _, kind in cases.values() if kind))
        attributes = {f["ref"]: f["attributes"] for f in after["footprints"] if f["attributes"] != ["smd"]}
        self.assertEqual(attributes, {"U13": ["smd", "board_only", "allow_soldermask_bridges"],
                                      "U14": ["smd", "net_tie 1"]})
        self.assertEqual({refs[k]: kinds for k, kinds in acceptance.copper_changes(before, after)["how"].items()},
                         dict.fromkeys(attributes, ["attributes"]))

        def rest(facts):
            return {**facts, "artwork": None, "board": None,
                    "footprints": [{**f, "zones": None, "attributes": None} for f in facts["footprints"]]}
        self.assertEqual(rest(before), rest(after))  # nothing else shows it, but the outline and rules of a zone


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadArtworkGateTest(unittest.TestCase):
    """kai edit --check of a copy that differs only in artwork, beside a known courtyard overlap."""
    COPIES = {"paste": {"ratio": 0.1}, "silk": {"silk": 0.2}, "none": {},
              "area": {"vias": "not_allowed", "attr": "(attr smd exclude_from_bom)"}}

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.addClassCleanup(core.set_active_run, None)

        def board(**change):
            return kboard(part(1, "U1", 10, 10, **change), part(2, "ANT1", 14, 10), cutout=False)
        runs, files = Path(cls.tmp.name), {"p.kicad_pcb": board(),
                                           "p.kicad_pro": edit_pro(severities={"courtyards_overlap": "ignore"})}
        with mock.patch.object(runmod, "RUNS", runs):
            run_dir = kicad_run(runs, "20260101-000000-artwork", files, files)
            cls.checks = {label: edit_copy_check(run_dir, label, {"p.kicad_pcb": board(**change)})
                          for label, change in cls.COPIES.items()}
        cls.part, cls.neighbour = (uid(0x20000 + n * 64) for n in (1, 2))

    def test_the_known_overlap_is_to_recheck_and_nothing_is_new_or_blocked(self):
        for label, changed in (("paste", ["paste/mask only"]), ("silk", ["silkscreen"]),
                               ("area", ["attributes", "zone/rule area"])):
            with self.subTest(label):
                gate = self.checks[label]["acceptance"]
                strict = gate["diagnostics"]["strict_drc"]
                self.assertEqual((gate["blocking"], strict["new_by_type"], strict["breakdown"]["new"]), ([], {}, []))
                row, = [r for r in strict["breakdown"]["recheck"] if r["check"] == "courtyards_overlap"]
                self.assertEqual({i["uuid"] for i in row["items"]}, {self.part, self.neighbour})
                self.assertEqual((row["changed"], row["effect"]), ({self.part: changed}, "uncertain"))
                self.assertEqual(gate["diagnostics"]["changed_copper"],
                                 {"tracks": 0, "vias": 0, "pads": 0, "zone_fills": 0})

    def test_a_copy_with_the_same_artwork_has_nothing_to_recheck(self):
        classes = self.checks["none"]["acceptance"]["diagnostics"]["strict_drc"]["breakdown"]["by_type"]
        self.assertEqual((classes["new"], classes["recheck"], classes["unchanged"]["courtyards_overlap"]), ({}, {}, 1))


if __name__ == "__main__":
    unittest.main()
