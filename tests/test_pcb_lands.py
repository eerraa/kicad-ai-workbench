"""kai pcb lands on synthetic boards; expected distances and areas are hand-derived, plotted openings KiCad's Gerbers."""
import json
import math
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import shapely
from shapely import affinity
from shapely.geometry import LineString, Point, Polygon, box

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import core, pcb_io, pcb_paste  # noqa: E402
from kai.kicad_backend import BackendResult  # noqa: E402
from kai.pcb_assembly import LISTS, assembly, validate_section  # noqa: E402
from kai.pcb_contract import ContractError  # noqa: E402
from kai.pcb_lands import lands  # noqa: E402
from kai.pcb_query import Budgets, polygons  # noqa: E402
from kai.pcb_render import check_highlight  # noqa: E402
from kai.pcb_snapshot import snapshot  # noqa: E402
from test_acceptance import FONT, kboard, kseg, kvia, kzone, uid  # noqa: E402
from test_pcb_assembly import C1, C2, H1, J1, KICAD, R1, AssemblyRun, drill  # noqa: E402
from test_pcb_cli import kai_pcb, write  # noqa: E402
from test_pcb_query import TOL, pad, rect, via, zone  # noqa: E402

PAD = rect(9, 9.5, 11, 10.5)  # C2.1, 2 x 1 mm around (10, 10)
OPEN = rect(8.95, 9.45, 11.05, 10.55)  # its opening with 0.05 mm expansion
NEXT = rect(11.5, 9.5, 12.5, 10.5)  # C2.2, 0.5 mm beside it
NEXT_OPEN = rect(11.45, 9.45, 12.55, 10.55)


def opening(n, *rings, side="F", kind="pad"):
    return {"id": uid(n), "footprint": None, "kind": kind, "side": side, "margin_mm": [0, 0], "polygons": list(rings),
            "tolerance_mm": 0.001}


def terminal(**change):
    """1.6 x 1 mm, for J1 at (25, 36): x 21.1..22.7, y 30..31 on the board."""
    return {"name": "leg", "ref": "J1", "pad": "MP", "side": "same", "basis": "part drawing",
            "polygon": [[-3.9, -6], [-2.3, -6], [-2.3, -5], [-3.9, -5]], **change}


class LandsRun(AssemblyRun):
    def board(self, pads=(), vias=(), zones=(), extra=None):
        g = super().board(extra)
        g.update(pads=list(pads), vias=list(vias), zones=list(zones))
        return g

    def lands(self, g, mask=(), paste=(), *, section=None, plot=None, blocked=(), blocked_paste=(), states=None,
              returncode=0, **kw):
        """plot: the regions KiCad plots, given only for a board with a minimum web."""
        plotted = {"kicad_version": "synthetic", "tolerance": 0.001, "openings": list(paste), "vias": states or {},
                   "unsupported": list(blocked_paste),
                   "mask": {"min_width_mm": 0.2 if plot else 0, "plot": plot, "openings": list(mask),
                            "unsupported": list(blocked)}}

        def extract(board, out, *, cwd, env, timeout):
            out.write_text(json.dumps(plotted), encoding="utf-8")
            return BackendResult(returncode, "", "no board", 0.1, None)
        with mock.patch.object(pcb_paste, "get_backend", return_value=mock.Mock(extract_paste=extract)):
            return lands(self.run, g, section, fills="saved", **kw)

    def data(self, *args, **kw):
        result = self.lands(*args, **kw)
        self.assertTrue(result["ok"], result["errors"])
        return result["data"]

    def one(self, *args, **kw):
        row, = self.data(*args, **{"pads": ["C2.1"], **kw})["lands"]
        return row


def c2(n=1, number="1", net="GND", ring=PAD, layer="F.Cu"):
    return pad(n, C2, number, net, (10, 10), {layer: [ring]})


class LandTest(LandsRun, unittest.TestCase):
    def test_the_distance_ends_at_copper_inside_the_mask_opening(self):
        g = self.board([c2()], [via(70, "GND", (11.5, 10))])  # 0.3 mm drill, covered by mask: no opening
        row = self.one(g, [opening(1, OPEN)], states={uid(70): {"filled": False, "capped": False}})
        found = row["hole_to_land"]
        self.assertAlmostEqual(found["mm"], 0.35)
        self.assertAlmostEqual(found["tolerance_mm"], 1.13 * TOL + 1e-5)
        self.assertEqual((found["state"], found["layer"], row["face"], row["own_hole"]), ("measured", "F.Cu", "F", None))
        self.assertEqual(found["between"], [
            {"kind": "via", "id": uid(70), "ref": None, "number": None, "net": "GND", "plated": True, "pos": [11.5, 10],
             "size_mm": [0.3, 0.3], "drilled_mm": None, "uncovered": False, "filled": False, "capped": False},
            {"kind": "pads", "id": uid(1), "ref": "C2", "number": "1", "net": "GND"}])
        for point, expected in zip(found["points"], ((11.35, 10), (11, 10))):
            self.assertLess(math.dist(point, expected), 1e-6)
        self.assertEqual((row["copper_mm2"], row["land_mm2"], row["land_with"]), (2, 2, []))
        # A fill of the net around the pad is solderable up to the edge of the opening.
        g["zones"] = [zone(80, "GND", ["F.Cu"], rect(5, 5, 15, 15), {"F.Cu": [rect(5, 5, 15, 15)]})]
        row = self.one(g, [opening(1, OPEN)])
        self.assertAlmostEqual(row["hole_to_land"]["mm"], 0.30)
        self.assertEqual((row["hole_to_land"]["between"][1]["id"], row["land_with"]), (uid(80), [uid(80)]))
        self.assertAlmostEqual(row["land_mm2"], 2.1 * 1.1)
        g["zones"] = []
        row = self.one(g, [opening(1, rect(8, 9, 10, 11))])  # mask over the right half of the pad
        self.assertAlmostEqual(row["hole_to_land"]["mm"], 1.35)
        self.assertAlmostEqual(row["land_mm2"], 1)
        over_edge = self.board([c2(ring=rect(-1, 19, 1, 21))])  # half of the 2 x 2 mm pad is beyond x = 0
        row = self.one(over_edge, [opening(1, rect(-1, 19, 1, 21))])
        self.assertEqual((row["copper_mm2"], row["land_mm2"]), (4, 2))
        row = self.one(g)
        self.assertEqual((row["land_mm2"], row["hole_to_land"]["state"], row["mask_web"]["state"]), (0, "none", "none"))
        self.assertIn("no mask opening", row["hole_to_land"]["reason"])

    def test_a_plated_pad_s_own_hole_is_named_apart_and_finished_size_is_not_drilled_size(self):
        copper = {layer: [rect(31.2, 35.2, 32.8, 36.8)] for layer in ("F.Cu", "B.Cu")}
        bare = pad(4, H1, "", "", (29.5, 36), {"F.Cu": [], "B.Cu": []}, kind="np_thru_hole", drill=drill(29.5, 36, 1))
        g = self.board([pad(3, C1, "1", "GND", (32, 36), copper, kind="thru_hole", drill=drill(32, 36, 0.8)), bare],
                       [via(70, "GND", (34, 36))])
        mask = [opening(3, rect(31.15, 35.15, 32.85, 36.85), side=side) for side in "FB"]
        rows = self.data(g, mask)["lands"]
        self.assertEqual([(r["pad"]["id"], r["layer"]) for r in rows], [(uid(3), "F.Cu"), (uid(3), "B.Cu")])
        for row in rows:
            own = row["own_hole"]
            self.assertEqual((own["id"], own["plated"], own["size_mm"], own["drilled_mm"]),
                             (uid(3), True, [0.8, 0.8], None))
            self.assertAlmostEqual(row["land_mm2"], 2.56 - math.pi * 0.16, delta=1e-4)
            self.assertEqual(row["hole_to_land"]["between"][0]["id"], uid(70))
            self.assertAlmostEqual(row["hole_to_land"]["mm"], 33.85 - 32.8)
        g["vias"] = []
        found = self.data(g, mask)["lands"][0]["hole_to_land"]
        self.assertEqual((found["between"][0]["id"], found["between"][0]["plated"], found["between"][0]["drilled_mm"]),
                         (uid(4), False, [1, 1]))
        self.assertAlmostEqual(found["mm"], 31.2 - 30)
        g["pads"].pop()
        found = self.data(g, mask)["lands"][0]["hole_to_land"]
        self.assertEqual((found["state"], "no other hole" in found["reason"]), ("none", True))

    def test_a_hole_in_the_land_is_zero_and_the_nearest_other_one_is_named_too(self):
        g = self.board([c2()], [via(70, "GND", (10, 10)), via(71, "GND", (11.5, 10))])
        hole, state = math.pi * 0.15 ** 2, {uid(70): {"filled": True, "capped": True}}
        for states, area in ((None, 2 - hole), (state, 2)):  # copper closes a capped via
            row = self.one(g, [opening(1, OPEN)], states=states)
            found = row["hole_to_land"]
            self.assertEqual((found["mm"], [h["id"] for h in found["inside"]]), (0, [uid(70)]))
            self.assertAlmostEqual(found["inside"][0]["mm2"], hole, delta=1e-4)
            self.assertEqual(found["outside"]["between"][0]["id"], uid(71))
            self.assertAlmostEqual(found["outside"]["mm"], 0.35)
            self.assertAlmostEqual(row["land_mm2"], area, delta=1e-4)

    def test_a_ring_in_the_opening_belongs_to_the_land_and_is_named_as_the_via_s_own(self):
        g = self.board([c2()], [via(70, "GND", (11.4, 10), diameter=1, drill=0.5)])  # ring from x 10.9, drill from 11.15
        row = self.one(g, [opening(1, OPEN)])
        self.assertEqual((row["land_with"], [o["id"] for o in row["hole_to_land"]["between"]]), ([uid(70)], [uid(70)] * 2))
        self.assertAlmostEqual(row["hole_to_land"]["mm"], 0.1)
        listing = self.data(g, [opening(1, OPEN)])["listing"][0]
        self.assertTrue(listing.endswith(f"via hole {uid(70)} to its own ring"), listing)

    def test_hole_to_paste_uses_the_plotted_paste_on_the_pad(self):
        g = self.board([c2()], [via(70, "GND", (10, 10))])
        row = self.one(g, [opening(1, OPEN)], [opening(1, rect(9.1, 9.6, 9.7, 10.4)), opening(9, rect(20, 9, 21, 10))])
        self.assertAlmostEqual(row["hole_to_paste"]["mm"], 0.15)
        self.assertEqual((row["hole_to_paste"]["between"][1]["kind"], row["hole_to_paste"]["between"][1]["ref"]),
                         ("paste pad", "C2"))
        row = self.one(g, [opening(1, OPEN)], [opening(1, rect(9.1, 9.6, 10, 10.4))])
        self.assertEqual(row["hole_to_paste"]["mm"], 0)
        self.assertAlmostEqual(row["hole_to_paste"]["inside"][0]["mm2"], math.pi * 0.15 ** 2 / 2, delta=1e-4)
        self.assertEqual(self.one(g, [opening(1, OPEN)])["hole_to_paste"]["reason"], "no paste opening on the pad")

    def test_the_mask_web_is_measured_between_openings_and_a_merged_opening_has_none(self):
        g = self.board([c2(), c2(2, "2", "SIG", NEXT)])
        both = [opening(1, OPEN), opening(2, NEXT_OPEN)]
        found = self.one(g, both)["mask_web"]
        self.assertAlmostEqual(found["mm"], 0.4)
        self.assertAlmostEqual(found["tolerance_mm"], 0.002)
        self.assertEqual([o["id"] for o in found["between"]], [uid(1), uid(2)])
        found = self.one(g, [*both, opening(9, rect(11.2, 9.5, 11.3, 10.5), kind="graphic")])["mask_web"]
        self.assertAlmostEqual(found["mm"], 0.15)
        self.assertEqual(found["between"][1], {"kind": "mask graphic", "id": uid(9)})
        corner = [opening(1, OPEN), opening(2, rect(11.05, 10.55, 12, 11)), opening(9, rect(9, 11, 10, 12))]
        found = self.one(g, corner)["mask_web"]
        self.assertEqual((found["mm"], found["between"][1]["id"]), (0, uid(2)))  # they meet in one point only
        one = [opening(9, rect(8, 9, 13, 11), kind="graphic")]
        found = self.one(g, one)["mask_web"]
        self.assertEqual((found["mm"], found["merged"], found["between"][1]["id"]), (0, True, uid(2)))
        self.assertAlmostEqual(found["apart_mm"], 0.5)
        g["pads"][1] = c2(2, "1", "GND", rect(10.5, 9.5, 12.5, 10.5))  # one land drawn with two pads
        self.assertEqual(self.one(g, one, pads=[uid(1)])["mask_web"]["state"], "none")

    def test_with_a_minimum_web_the_plotted_regions_count_and_the_items_name_them(self):
        def region(*rings):
            return [{**opening(0, ring, kind="plot"), "id": "F.Mask"} for ring in rings]
        g = self.board([c2(), c2(2, "2", "SIG", NEXT)])
        both = [opening(1, OPEN), opening(2, NEXT_OPEN)]
        found = self.one(g, both, plot=region(OPEN, rect(11.35, 9.45, 12.55, 10.55)))["mask_web"]
        self.assertAlmostEqual(found["mm"], 0.3)  # 0.4 between the items' own openings
        self.assertEqual(([o["id"] for o in found["between"]], "merged" in found), ([uid(1), uid(2)], False))
        found = self.one(g, both, plot=region(rect(8.95, 9.45, 12.55, 10.55)))["mask_web"]
        self.assertEqual((found["mm"], found["merged"], found["between"][1]["id"]), (0, True, uid(2)))
        found = self.one(g, both, plot=region(OPEN, rect(11.15, 9, 11.2, 10), NEXT_OPEN))["mask_web"]
        self.assertEqual((round(found["mm"], 6), found["between"][1]), (0.1, {"kind": "mask plot", "id": "F.Mask"}))
        # An item that cannot be reproduced leaves only its region without a name; a region that cannot is unknown.
        torn = {"outer": [[12, 9], [13, 9], [13, 10], [12, 10], [12, 9.5], [12.5, 9.8], [12, 9.5], [12, 9]], "holes": []}
        text = {"id": uid(90), "side": "F", "reason": "a mask opening drawn by a X", "box": [11.4, 9, 13, 11]}
        items = [opening(1, OPEN), opening(91, torn, kind="graphic")]
        found = self.one(g, items, plot=region(OPEN, NEXT_OPEN), blocked=[text])["mask_web"]
        self.assertEqual((round(found["mm"], 6), found["between"][1]["kind"]), (0.4, "mask plot"))
        row = self.lands(g, both, plot=region(OPEN, torn), pads=["C2.1"])["partial"]["lands"][0]
        self.assertEqual(row["mask_web"], {"state": "unknown", "reason": "F.Mask: invalid polygon topology; no silent "
                                                                         "geometry repair"})

    def test_a_limit_is_only_compared(self):
        g = self.board([c2()], [via(70, "GND", (11.5, 10))])
        for limit, expected in ((0.34, "not_below"), (0.35, "within_tolerance"), (0.36, "below")):
            data = self.data(g, [opening(1, OPEN)], below={"hole_to_land": limit})
            self.assertEqual(data["lands"][0]["hole_to_land"]["against"], {"limit": limit, "result": expected})
            self.assertEqual(data["summary"]["against"], {"hole_to_land": {expected: 1}})
        self.assertNotIn("against", self.one(g, [opening(1, OPEN)])["hole_to_land"])

    def test_the_summary_gives_the_smallest_value_and_the_smallest_above_zero(self):
        g = self.board([c2(), c2(2, "2", "SIG", NEXT), c2(3, "3", "SIG", layer="In1.Cu")],
                       [via(70, "GND", (10, 10)), via(71, "GND", (13, 10))])
        g["layers"] = ["F.Cu", "In1.Cu", "B.Cu"]
        g["vias"] = [{**v, "layers": g["layers"], "copper": {**v["copper"], "In1.Cu": []}, "copper_by_fill": {
            k: {**c, "In1.Cu": []} for k, c in v["copper_by_fill"].items()}} for v in g["vias"]]
        data = self.data(g, [opening(1, OPEN), opening(2, NEXT_OPEN)])
        found = data["summary"]["smallest"]["hole_to_land"]
        self.assertEqual((found["mm"], found["pad"], found["zero"], found["above_zero"]["pad"]), (0, "C2.1", 1, "C2.2"))
        self.assertAlmostEqual(found["above_zero"]["mm"], 0.35)
        self.assertEqual((data["summary"]["lands"], data["summary"]["without_outer_copper"]), (2, 1))
        self.assertTrue(data["listing"][1].startswith("smallest above 0: hole_to_land of C2.2: 0.3500 mm"))

    def test_a_shared_fill_does_not_hide_a_neighbour_in_the_same_opening(self):
        g = self.board([c2(), c2(2, "2", "GND", NEXT)], zones=[zone(80, "GND", ["F.Cu"], rect(5, 5, 15, 15), {"F.Cu": [
            rect(8, 9.9, 9, 10.1), rect(12.5, 9.9, 13, 10.1)]})])
        found = self.one(g, [opening(9, rect(8, 9, 13, 11), kind="graphic")])["mask_web"]
        self.assertEqual((found.get("merged"), found["between"][1]["id"]), (True, uid(2)))
        self.assertAlmostEqual(found["apart_mm"], 0.5)

    def test_what_cannot_be_reproduced_is_unknown_never_zero(self):
        g = self.board([c2()], [via(70, "GND", (11.5, 10))])
        on, near, far = ({"id": uid(90), "side": "F", "reason": "a mask opening drawn by a X", "box": b}
                         for b in ([10, 10, 20, 20], [11.2, 9, 12, 11], [14, 9, 15, 11]))
        mask = [opening(1, OPEN), opening(9, rect(12, 9, 13, 11), kind="graphic")]  # web 0.95
        result = self.lands(g, mask, blocked=[on])
        row, = result["partial"]["lands"]
        self.assertEqual((result["ok"], result["completeness"], result["data"], row["land_mm2"]),
                         (False, "incomplete", None, None))
        self.assertEqual([row[k]["state"] for k in ("hole_to_land", "mask_web", "hole_to_paste")],
                         ["unknown", "unknown", "none"])
        self.assertIn(uid(90), row["hole_to_land"]["reason"])
        self.assertEqual(result["partial"]["summary"]["unknown"], 2)
        row, = self.lands(g, mask, blocked=[near])["partial"]["lands"]
        self.assertEqual([row[k]["state"] for k in ("hole_to_land", "mask_web")], ["measured", "unknown"])
        self.assertTrue(self.lands(g, mask, blocked=[far, {**on, "side": "B"}])["ok"])
        row, = self.lands(g, mask, blocked_paste=[on])["partial"]["lands"]
        self.assertEqual([row[k]["state"] for k in ("hole_to_land", "hole_to_paste")], ["measured", "unknown"])
        self.assertEqual(self.lands(g, mask, returncode=2)["completeness"], "error")
        self.assertEqual(self.lands(g, mask, budgets=Budgets(max_pairs=1))["completeness"], "incomplete")

    def test_an_outline_that_touches_itself_is_unknown_only_near_it(self):
        g = self.board([c2(), c2(2, "2", "SIG", rect(30, 9, 31, 10))])
        ring = [[13, 9], [17, 9], [17, 13], [13, 13], [13, 11], [14, 12], [15, 11], [14, 10], [13, 11], [13, 9]]
        mask = [opening(1, OPEN), opening(2, rect(30, 9, 31, 10)), opening(9, rect(33, 9, 34, 10)),
                opening(90, {"outer": ring, "holes": []}, kind="graphic")]
        result = self.lands(g, mask, [opening(1, PAD), mask[3]])
        near, far = result["partial"]["lands"]
        self.assertEqual((near["hole_to_land"]["state"], near["mask_web"]["state"]), ("none", "unknown"))
        self.assertIn(f"{uid(90)}: invalid polygon topology", near["mask_web"]["reason"])
        self.assertEqual((far["mask_web"]["state"], far["mask_web"]["mm"]), ("measured", 2))
        self.assertEqual((result["completeness"], result["partial"]["summary"]["unknown"]), ("incomplete", 1))

    def test_a_pad_without_a_mask_opening_is_named_and_counted(self):
        g = self.board([c2(), c2(2, "2", "SIG", NEXT)])
        data = self.data(g, [opening(2, NEXT_OPEN)], pads=["C2.1"], below={"mask_web": 0.2})
        self.assertEqual((data["summary"]["without_solderable_land"], data["summary"]["against"]),
                         (1, {"mask_web": {}}))
        self.assertIn("C2.1 on F.Cu: no mask opening on the pad: no solderable land", data["listing"])
        data = self.data(g, [opening(1, OPEN), opening(2, NEXT_OPEN)])
        self.assertEqual(data["summary"]["without_solderable_land"], 0)
        self.assertNotIn("no solderable land", " ".join(data["listing"]))
        beyond = rect(-3, 19, -1, 21)  # the board begins at x = 0
        data = self.data(self.board([c2(ring=beyond)]), [opening(1, beyond)])
        self.assertEqual(data["summary"]["without_solderable_land"], 1)
        self.assertIn("C2.1 on F.Cu: the mask opening of the pad lies outside the board edge: no solderable land",
                      data["listing"])

    def test_a_wrong_choice_is_refused_before_kicad_starts(self):
        g = self.board([c2()])
        with mock.patch.object(pcb_paste, "extract", side_effect=AssertionError("KiCad started")):
            for choice in ({"refs": ["X9"]}, {"pads": ["C2.9"]}, {"pads": [uid(99)]}):
                result = lands(self.run, g, None, fills="saved", **choice)
                self.assertEqual((result["ok"], result["completeness"]), (False, "error"))
            for wrong in ({"fills": None}, {"fills": "saved", "below": {"mask": 1}},
                          {"fills": "saved", "below": {"mask_web": 0}}):
                with self.assertRaises(ContractError):
                    lands(self.run, g, None, **wrong)


class TerminalTest(LandsRun, unittest.TestCase):
    def case(self, hole=False, extra=None, **change):
        """J1.MP is 2 x 1 mm at x 20..22, y 30..31; hole: a bare 1 mm hole around its corner (22, 31)."""
        pads = [pad(1, J1, "MP", "", (21, 30.5), {"F.Cu": [rect(20, 30, 22, 31)]})]
        if hole:
            pads.append(pad(2, H1, "", "", (22, 31), {"F.Cu": [], "B.Cu": []}, kind="np_thru_hole", drill=drill(22, 31, 1)))
        result = self.lands(self.board(pads, extra=extra), [opening(1, rect(19.95, 29.95, 22.05, 31.05))],
                            section={"terminals": [terminal(**change)]})
        row, = (result["data"] or result["partial"])["terminals"]
        return result, row

    def test_remaining_share_of_a_terminal_and_what_cuts_it(self):
        result, row = self.case()
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual((row["state"], row["layer"], row["pads"], row["cut_by"]), ("measured", "F.Cu", [uid(1)], []))
        self.assertAlmostEqual(row["terminal_mm2"], 1.6)
        self.assertAlmostEqual(row["pad_copper_mm2"], 0.9)
        self.assertAlmostEqual(row["remaining_pct"], 56.25)
        self.assertAlmostEqual(row["tolerance_pct"], 113 * TOL * 3.8 / 1.6)
        _, row = self.case(hole=True)  # a quarter of the 1 mm hole lies on the overlap
        self.assertAlmostEqual(row["overlap_mm2"], 0.9 - math.pi / 16, delta=1e-5)
        self.assertAlmostEqual(row["remaining_pct"], 43.978, delta=0.001)
        self.assertEqual([(h["id"], h["plated"]) for h in row["cut_by"]], [(uid(2), False)])
        self.assertAlmostEqual(row["cut_by"][0]["mm2"], math.pi / 16, delta=1e-5)

    def test_the_polygon_follows_a_turned_part_on_the_back(self):
        g = self.board([pad(1, R1, "1", "", (9.75, 30), {"B.Cu": [rect(9, 29, 10.5, 31)]})])
        next(fp for fp in g["footprints"] if fp["id"] == R1)["rotation"] = 90
        entry = terminal(ref="R1", pad="1", polygon=[[0, 0], [2, 0], [2, 1], [0, 1]])
        row, = self.data(g, [opening(1, rect(9, 29, 10.5, 31), side="B")], section={"terminals": [entry]})["terminals"]
        self.assertEqual((row["face"], shapely.Polygon(row["polygon"]).bounds), ("B", (9, 28, 10, 30)))
        self.assertAlmostEqual(row["remaining_pct"], 50)

    def test_missing_input_is_unknown_with_its_reason(self):
        for change, reason in (({"ref": "J9"}, "no footprint J9"), ({"pad": "X"}, "no pad 'X'"),
                               ({"side": "opposite"}, "with copper on B.Cu")):
            result, row = self.case(**change)
            self.assertEqual((result["completeness"], row["state"]), ("incomplete", "unknown"))
            self.assertIn(reason, row["reason"])
            self.assertNotIn("remaining_pct", row)
        result, row = self.case(extra={J1: "(attr smd dnp)"})
        self.assertEqual((result["ok"], row["state"]), (True, "not_fitted"))
        data = self.data(self.board([c2()]), [opening(1, OPEN)])
        self.assertEqual((data["terminals"], data["summary"]["terminals"]), ([], "unknown: none declared"))
        self.assertIn("terminal overlap unknown", data["listing"][-1])

    def test_a_footprint_name_applies_to_all_and_a_reference_wins(self):
        pads = [pad(n, owner, "1", "", (x, 20), {"F.Cu": [rect(x - 1, 19, x + 1, 21)]})
                for n, owner, x in ((1, C1, 32), (2, C2, 10))]
        mask = [opening(1, rect(31, 19, 33, 21)), opening(2, rect(9, 19, 11, 21))]
        square = [[-1, y] for y in (9, 11)] + [[1, y] for y in (11, 9)]  # C2 at (10, 10); off C1's pad
        by_name = terminal(footprint="L:C", pad="1", polygon=square)
        del by_name["ref"]
        g = self.board(pads)
        rows = self.data(g, mask, section={"terminals": [by_name]})["terminals"]
        self.assertEqual([(r["ref"], r["remaining_pct"]) for r in rows], [("C1", 0), ("C2", 100)])
        half = terminal(ref="C2", pad="1", polygon=[[-1, 9], [-1, 11], [3, 11], [3, 9]])
        rows = self.data(g, mask, section={"terminals": [half, by_name]})["terminals"]
        self.assertEqual([(r["ref"], r["remaining_pct"]) for r in rows], [("C1", 0), ("C2", 50)])
        rows = self.data(g, mask, section={"terminals": [half, by_name]}, refs=["C1"])["terminals"]
        self.assertEqual([r["ref"] for r in rows], ["C1"])

    def test_the_section_is_checked_and_assembly_accepts_it(self):
        validate_section({"terminals": [terminal(), terminal(name="other")]})
        no_pad = {k: v for k, v in terminal().items() if k != "pad"}
        for wrong in ([terminal(), terminal()], [terminal(side="F")], [terminal(basis="")], [terminal(name=[])], [no_pad],
                      [terminal(polygon=[[0, 0]])], [terminal(footprint="L:USB")]):
            with self.assertRaises(ContractError):
                validate_section({"terminals": wrong})
        result = assembly(self.run, self.board(), {**dict.fromkeys(LISTS, []), "terminals": [terminal()]}, fills="saved")
        self.assertTrue(result["ok"], result["errors"])


class CommandTest(LandsRun, unittest.TestCase):
    def test_the_command_names_the_limiting_pair_and_draws_it(self):
        g = self.board([c2(), c2(2, "2", "SIG", NEXT)], [via(70, "GND", (8, 10))])
        write(self.run, "scratch/g.json", g)
        self.run.meta["profile"] = {"assembly": {"terminals": [terminal(ref="C2", pad="1", polygon=[
            [0, -0.5], [2, -0.5], [2, 0.5], [0, 0.5]])]}}
        self.run.save()
        before = core.sha256_file(self.work["pcb"])
        plotted = {"tolerance": 0.001, "openings": [opening(1, PAD)], "unsupported": [], "vias": {}, "mask": {
            "min_width_mm": 0, "plot": None, "openings": [opening(1, OPEN), opening(2, NEXT_OPEN)],
            "unsupported": []}}
        backend = mock.Mock(extract_paste=lambda board, out, **_: (
            out.write_text(json.dumps(plotted), encoding="utf-8"), BackendResult(0, "", "", 0.1, None))[1])
        with mock.patch.object(pcb_paste, "get_backend", return_value=backend):
            code, out, err = kai_pcb("lands", self.run.path, "--geometry", "scratch/g.json", "--fills", "saved",
                                     "--refs", "C2", "--below", "hole_to_land=0.9", "--below", "terminal=60")
        self.assertEqual(code, 0, err)  # a value below the caller's limit is no failure
        summary = json.loads(out)
        smallest = summary["summary"]["smallest"]
        self.assertEqual({k: (v["pad"], round(v.get("mm", v.get("remaining_pct")), 4)) for k, v in smallest.items()}, {
            "hole_to_land": ("C2.1", 0.85), "hole_to_paste": ("C2.1", 0.85), "mask_web": ("C2.1", 0.4),
            "terminal": ("C2.1", 50)})
        self.assertEqual(summary["summary"]["against"], {"hole_to_land": {"below": 1, "not_below": 1},
                                                         "terminal": {"below": 1}})
        text = "\n".join(summary["listing"])
        for part in ("smallest hole_to_land of C2.1: 0.8500 mm on F.Cu at (8.1500, 10.0000)", uid(70), "below 0.9: ",
                     "50.00 % (tolerance 0.23) of 2.0000 mm2"):
            self.assertIn(part, text)
        self.assertIn("fabrication tolerance", " ".join(summary["not_assessed"]))
        drawn = check_highlight(json.loads(Path(summary["files"][0]).read_text(encoding="utf-8")))
        self.assertEqual(drawn["ids"], [uid(1), uid(2), uid(70)])
        self.assertIn("mask_web 0.4000 mm", drawn["labels"])
        code, _, err = kai_pcb("render", self.run.path, "--geometry", "scratch/g.json", "--formats", "svg", "--highlight",
                               summary["files"][0], "--window", ",".join(map(str, smallest["mask_web"]["window"])))
        self.assertEqual((code, core.sha256_file(self.work["pcb"])), (0, before), err)
        for wrong in ("web=1", "mask_web", "mask_web=x"):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                kai_pcb("lands", self.run.path, "--geometry", "g.json", "--fills", "saved", "--below", wrong)


def gerber(path):
    """The dark area of a KiCad Gerber written with --disable-aperture-macros, in the board's y-down frame."""
    apertures, shapes, aperture, pos, ring, region, mode = {}, [], None, (0.0, 0.0), [], False, 1
    for definition, number, kind, sizes, word in re.findall(
            r"%(ADD(\d+)([CRO]),([\d.X]+))\*%|%[^%]*%|([^*%\s]+)\*", path.read_text(encoding="utf-8")):
        if definition:
            apertures[number] = kind, [float(v) for v in sizes.split("X")]
        elif word in ("G36", "G37"):
            shapes += [Polygon(ring)] if len(ring) > 2 else []
            region, ring = word == "G36", []
        elif found := re.fullmatch(r"D(\d\d+)", word):
            aperture = apertures[found[1]]
        elif found := re.fullmatch(r"G0([123])", word):
            mode = int(found[1])
        elif found := re.fullmatch(r"X(-?\d+)Y(-?\d+)(?:I(-?\d+)J(-?\d+))?D0([123])", word):
            x, y, i, j = (int(v or 0) / 1e6 for v in found.groups()[:4])
            line = [pos, (x, y)]
            if mode > 1 and found[5] == "1":
                centre = pos[0] + i, pos[1] + j
                a, b = (math.atan2(p[1] - centre[1], p[0] - centre[0]) for p in line)
                turn = (b - a) % math.tau or math.tau if mode == 3 else -((a - b) % math.tau or math.tau)
                line = [(centre[0] + math.hypot(i, j) * math.cos(a + turn * k / 256),
                         centre[1] + math.hypot(i, j) * math.sin(a + turn * k / 256)) for k in range(257)]
            if region:
                shapes += [Polygon(ring)] if found[5] == "2" and len(ring) > 2 else []
                ring = [(x, y)] if found[5] == "2" else ring + line[1:]
            elif found[5] == "1":
                shapes.append(LineString(line).buffer(aperture[1][0] / 2, quad_segs=64))
            elif found[5] == "3":
                kind, size = aperture
                w, h = size * 2 if len(size) == 1 else size
                r = min(w, h) / 2
                shapes.append(affinity.translate(box(-w / 2, -h / 2, w / 2, h / 2) if kind == "R" else LineString(
                    [(r - w / 2, r - h / 2), (w / 2 - r, h / 2 - r)]).buffer(r, quad_segs=64) if w != h else
                    Point(0, 0).buffer(r, quad_segs=64), x, y))
            pos = x, y
    return affinity.scale(shapely.union_all(shapes), 1, -1, origin=(0, 0))


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadLandsTest(LandsRun, unittest.TestCase):
    def test_openings_are_the_plotted_ones_and_distances_hold_for_turned_and_flipped_parts(self):
        """J1 (30 deg) and J2 (flipped, 70 deg): pad 1 of 2 x 1 mm with its centre at (0, 0.2), a bare 0.6 x 1.6 mm slot
        2 mm beside it and round and chamfered pads. J3: an L-shaped pad with an open via in the notch. J4: 1 x 1 mm
        pads 1 to 4 beside an exposed track, two copper shapes with a mask opening and a filled mask zone, and two
        round pads whose openings are 0.14 mm apart. Pads 7 and 8 have round corners, 8
        a chamfer too. Mask + 0.05."""
        layers = '"F.Cu" "F.Mask" "F.Paste"'

        def part(n, ref, x, y, pads):
            return (f'(footprint "L:{ref}" (layer "F.Cu") (uuid "{uid(n)}") (at {x} {y}) '
                    f'(property "Reference" "{ref}" (at 0 -4 0) (layer "F.SilkS") (uuid "{uid(n + 1)}") {FONT}) '
                    f'(property "Value" "v" (at 0 4 0) (layer "F.Fab") (uuid "{uid(n + 2)}") {FONT}) {pads})')

        def body(n):
            return (f'(pad "1" smd rect (at 0 0.2) (size 2 1) (layers {layers}) (uuid "{uid(n)}")) '
                    f'(pad "" np_thru_hole oval (at 2 0.2) (size 0.6 1.6) (drill oval 0.6 1.6) (layers "*.Cu" "*.Mask") '
                    f'(uuid "{uid(n + 1)}")) '
                    f'(pad "2" smd roundrect (at 0 3) (size 2 1) (layers {layers}) (roundrect_rratio 0) (chamfer_ratio 0.2) '
                    f'(chamfer top_left) (solder_mask_margin -0.1) (uuid "{uid(n + 2)}")) '
                    f'(pad "3" smd oval (at 3 3) (size 2 1) (layers {layers}) (solder_mask_margin 0.1) '
                    f'(uuid "{uid(n + 3)}"))')
        notch = (f'(pad "1" smd custom (at 0 0) (size 0.3 0.3) (layers {layers}) (options (clearance outline) '
                 '(anchor circle)) (primitives (gr_poly (pts (xy 0 -0.5) (xy 1 -0.5) (xy 1 0.5) (xy 0.5 0.5) (xy 0.5 0) '
                 f'(xy 0 0)) (width 0) (fill yes))) (uuid "{uid(0x530)}"))')
        beside = "".join(f'(pad "{n}" smd rect (at 0 {4 * n}) (size 1 1) (layers {layers}) (uuid "{uid(0x550 + n)}"))'
                         for n in range(1, 5)) + "".join(
            f'(pad "{n}" smd circle (at {x} 20) (size 0.7 0.7) (layers {layers}) (uuid "{uid(0x550 + n)}"))'
            for n, x in ((5, 0), (6, 0.94))) + (
            f'(pad "7" smd roundrect (at 0 23.5 30) (size 1.625 0.65) (layers {layers}) (roundrect_rratio 0.25) '
            f'(uuid "{uid(0x557)}")) (pad "8" smd roundrect (at -15 0) (size 2 1) (layers {layers}) '
            f'(roundrect_rratio 0.3) (chamfer_ratio 0.2) (chamfer top_left) (solder_mask_margin 0) '
            f'(uuid "{uid(0x558)}"))')

        def shape(n, x0, x1, y, margin="", stroke="0) (type solid"):
            return (f'(gr_rect (start {x0} {y - 1}) (end {x1} {y + 1}) (stroke (width {stroke})) (fill solid) '
                    f'(layers "F.Cu" "F.Mask") {margin} (uuid "{uid(n)}"))')
        text = kboard(part(0x100, "J1", 10, 10, body(0x510)), part(0x110, "J2", 25, 10, body(0x520)),
                      part(0x120, "J3", 10, 22, notch), kvia(0x541, "GND", 10, 22.65), kvia(0x540, "GND", 20, 22),
                      part(0x130, "J4", 35, 2, beside),
                      kseg(0x561, "GND", 36, 5, 36, 7).replace('(layer "F.Cu")', '(layers "F.Cu" "F.Mask")'),
                      shape(0x562, 35.75, 37, 10), shape(0x563, 35.75, 37, 14, "(solder_mask_margin -0.1)"),
                      kzone(0x564, "GND", "F.Mask", [(35.8, 17, 37, 19)]),
                      kzone(0x565, "GND", "F.SilkS", [(1, 1, 2, 2)]),
                      shape(0x566, 2, 4, 26, "", "0.2) (type dash"),
                      kzone(0x567, "GND", "F.Paste", [(2, 8, 3, 9)]),
                      f'(gr_rect (start 2 12) (end 4 14) (stroke (width 0.1) (type solid)) (fill hatch) '
                      f'(layer "F.Paste") (uuid "{uid(0x568)}"))', cutout=False
                      ).replace("pad_to_mask_clearance 0)", "pad_to_mask_clearance 0.05)")
        script = """if 1:
            import pcbnew, sys
            b = pcbnew.LoadBoard(sys.argv[1])
            f = {x.GetReference(): x for x in b.GetFootprints()}
            f["J1"].SetOrientationDegrees(30)
            f["J2"].SetOrientationDegrees(70)
            f["J2"].Flip(f["J2"].GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            for via in (t for t in b.GetTracks() if t.GetClass() == "PCB_VIA"):
                tented = via.GetPosition().x != pcbnew.FromMM(10)
                mode = pcbnew.TENTING_MODE_TENTED if tented else pcbnew.TENTING_MODE_NOT_TENTED
                via.SetFrontTentingMode(mode)
                via.SetBackTentingMode(mode)
            b.GetDesignSettings().m_SolderMaskMinWidth = pcbnew.FromMM(float(sys.argv[2]))
            pcbnew.SaveBoard(sys.argv[1], b, True)"""
        leg = [[0.1, -0.3], [1.7, -0.3], [1.7, 0.7], [0.1, 0.7]]  # 0.9 of its 1.6 mm on pad 1
        section = {"terminals": [terminal(ref=ref, pad="1", polygon=leg) for ref in ("J1", "J2")]}
        for min_width in (0, 0.15):
            self.work["pcb"].write_text(text, encoding="utf-8")
            subprocess.run([core.KICAD_PY, "-c", script, self.work["pcb"], str(min_width)], check=True,
                           capture_output=True, timeout=60)
            before = core.sha256_file(self.work["pcb"])
            snap = snapshot(self.run)
            self.assertTrue(snap.result["ok"], snap.result["errors"])
            result = lands(self.run, snap.result["data"], section, fills="saved", refs=["J4"],
                           pads=["J1.1", "J2.1", "J3.1"])
            self.assertTrue(result["ok"], result["errors"])
            rows = {r["pad"]["ref"]: r for r in result["data"]["lands"]}
            webs = {int(r["pad"]["number"]): r["mask_web"] for r in result["data"]["lands"] if r["pad"]["ref"] == "J4"}
            for ref, face, slot in (("J1", "F", 0x511), ("J2", "B", 0x521)):
                row = rows[ref]
                self.assertEqual((row["face"], row["hole_to_land"]["between"][0]["id"]), (face, uid(slot)))
                self.assertAlmostEqual(row["hole_to_land"]["mm"], 0.7, places=5)
                self.assertAlmostEqual(row["hole_to_paste"]["mm"], 0.7, places=5)
                self.assertAlmostEqual(row["mask_web"]["mm"], 0.6, places=5)
                self.assertAlmostEqual(row["land_mm2"], 2, places=5)
            for row, face in zip(result["data"]["terminals"], "FB"):
                self.assertEqual(row["face"], face)
                self.assertAlmostEqual(row["remaining_pct"], 56.25, places=3)
            notched = rows["J3"]  # the via's drill edge is 0.35 mm from the round anchor of the pad
            self.assertAlmostEqual(notched["hole_to_land"]["mm"], 0.35, delta=notched["hole_to_land"]["tolerance_mm"])
            plots = self.outside / f"plots-{min_width}"
            subprocess.run([core.KICAD_CLI, "pcb", "export", "gerbers", "--layers", "F.Mask,B.Mask,F.Paste,B.Paste",
                            "--no-protel-ext", "--disable-aperture-macros", "-o", f"{plots}/", self.work["pcb"]],
                           check=True, capture_output=True, timeout=60)
            plotted = {p.stem.rpartition("-")[2]: gerber(p) for p in plots.glob("*.gbr")}
            parts = shapely.get_parts(plotted["F_Mask"])
            pair = [p for p in parts if p.intersects(Point(10, 22.65))]
            web = notched["mask_web"]
            self.assertEqual(web["between"][1]["id"], uid(0x541))
            if min_width:  # 0.5 to the anchor, less 0.35 of the via's opening and 0.05 of the pad's: a web of 0.1
                self.assertEqual((web["mm"], web["merged"], pair[0].intersects(Point(10.7, 22))), (0, True, True))
                self.assertAlmostEqual(web["apart_mm"], 0.2, delta=2 * result["data"]["tolerance"])
            else:
                self.assertAlmostEqual(web["mm"], 0.1, delta=web["tolerance_mm"])
                self.assertFalse(pair[0].intersects(Point(10.7, 22)))
            # Gaps of 0.4, 0.25, 0.25 and 0.3 from the copper: with a minimum web a track grows twice and a shape not at all.
            for n, other, mm in zip((1, 2, 3, 4), (0x561, 0x562, 0x563, 0x564),
                                    (0.25, 0.2, 0.2, 0.25) if min_width else (0.3, 0.15, 0.4, 0.25)):
                self.assertAlmostEqual(webs[n]["mm"], mm, delta=webs[n]["tolerance_mm"])
                self.assertEqual([o["id"] for o in webs[n]["between"]], [uid(0x550 + n), uid(other)])
            for n, found in webs.items():  # what the plot leaves, also between round openings closer than the minimum
                centre = {6: (35.94, 22), 7: (35, 25.5), 8: (20, 2)}.get(n, (35, 2 + 4 * n))
                here = next(p for p in parts if p.intersects(Point(centre)))
                left = min(p.distance(here) for p in parts if p is not here)
                self.assertAlmostEqual(found["mm"], left, delta=1e-6 if min_width else found["tolerance_mm"])
                self.assertNotIn("merged", found)
            extracted = pcb_paste.extract(self.run, self.work["pcb"], pcb_io.input_hashes(self.run, self.work["pcb"]), 120)
            mask = extracted["mask"]
            blocked = {"Paste": extracted["unsupported"], "Mask": mask["unsupported"]}
            self.assertEqual({k: [u["id"] for u in v] for k, v in blocked.items()}, {
                "Paste": [uid(0x568)], "Mask": [] if min_width else [uid(0x566)]})  # with a web KiCad draws dashes solid
            for source, name in ((extracted, "F_Paste"), *(() if min_width else ((mask, "F_Mask"),))):
                for o in (o for o in source["openings"] if o["id"] in (uid(0x557), uid(0x558))):
                    mine, = polygons(o["polygons"])
                    here = next(p for p in shapely.get_parts(plotted[name]) if p.intersects(mine))
                    self.assertLess(here.hausdorff_distance(mine), o["tolerance_mm"])
                    self.assertEqual(o["tolerance_mm"], 0.001 if o["id"] == uid(0x557) else 0.006)
            self.assertEqual(len(plotted), 4)
            for name, shape_ in plotted.items():
                source = extracted["openings"] if name.endswith("Paste") else mask["plot"] or mask["openings"]
                mine = shapely.union_all([p for o in source if o["side"] == name[0] for p in polygons(o["polygons"])])
                self.assertGreater(shape_.area, 1)
                left = shape_.symmetric_difference(mine).difference(shapely.union_all(
                    [box(*u["box"]) for u in blocked[name[2:]] if u["side"] == name[0]]))
                self.assertTrue(left.buffer(-0.004).is_empty, name)
                if mask["plot"] and name.endswith("Mask"):
                    self.assertLess(left.area, 1e-9)
            self.assertEqual(core.sha256_file(self.work["pcb"]), before)

    def test_shrunk_shapes_and_arcs_in_a_saved_zone_fill(self):
        """Copper shapes with a mask opening and a negative margin, one below the other from y = 2, and a mask zone whose
        saved fill has an arc. A negative margin uses up the first three; the notched polygon has rounded corners."""
        def shape(n, kind, stroke, margin, fill="(fill solid)"):
            return (f'(gr_{kind} (stroke (width {stroke}) (type solid)) {fill} (layers "F.Cu" "F.Mask") '
                    f'(solder_mask_margin {margin}) (uuid "{uid(n)}"))')
        half_disc = "(pts (xy {0} {1}) (arc (start {2} {1}) (mid {3} {4}) (end {2} {5})) (xy {0} {5}))"
        filled = f'(filled_polygon (layer "F.Mask") {half_disc.format(20, 20, 24, 26, 22, 24)})'
        text = kboard(
            shape(0x571, "circle (center 3 3) (end 4 3)", 0.1, -0.05, "(fill none)"),
            shape(0x572, "arc (start 2 6) (mid 3 5) (end 4 6)", 0.1, -0.06, ""),
            shape(0x573, "circle (center 3 9) (end 3.1 9)", 0, -0.2),
            shape(0x574, "poly (pts (xy 2 12) (xy 4 12) (xy 4 14) (xy 3.2 14) (xy 3 12.8) (xy 2.8 14) (xy 2 14))", 0, -0.1),
            shape(0x575, f"poly {half_disc.format(2, 16, 3, 4, 17, 18)}", 0, -0.1),
            kzone(0x576, "GND", "F.Mask", []).replace(" )", f" {filled})"), cutout=False)
        true = shapely.union(box(20, 20, 24, 24), Point(24, 22).buffer(2, quad_segs=512))
        pcb = self.work["pcb"]
        for min_width in (0.1, 0):
            pcb.write_text(text.replace("(setup ", f"(setup (solder_mask_min_width {min_width}) "), encoding="utf-8")
            mask = pcb_paste.extract(self.run, pcb, pcb_io.input_hashes(self.run, pcb), 120)["mask"]
            self.assertEqual(mask["min_width_mm"], min_width)
            mine = [p for o in mask["plot"] or mask["openings"] for p in polygons(o["polygons"])]
            zone_, = (p for p in mine if p.intersects(Point(22, 22)))
            self.assertLess(zone_.hausdorff_distance(true), 0.001)
        self.assertEqual([(u["id"], "polygon with arcs" in u["reason"]) for u in mask["unsupported"]],
                         [(uid(0x575), True)])
        subprocess.run([core.KICAD_CLI, "pcb", "export", "gerbers", "--layers", "F.Mask", "--no-protel-ext",
                        "--disable-aperture-macros", "-o", f"{self.outside}/shrunk/", pcb], check=True,
                       capture_output=True, timeout=60)
        plotted = gerber(next((self.outside / "shrunk").glob("*.gbr")))
        self.assertTrue(plotted.intersection(box(0, 0, 10, 11)).is_empty)
        self.assertEqual({o["id"]: o["tolerance_mm"] for o in mask["openings"] if o["polygons"]},
                         {uid(0x574): 0.001, uid(0x576): 0.001})
        notched, = (p for p in mine if p.intersects(Point(2.5, 13)))
        apart = notched.hausdorff_distance(plotted.intersection(box(0, 11, 10, 15)))
        self.assertLess(apart, 0.001)


if __name__ == "__main__":
    unittest.main()
