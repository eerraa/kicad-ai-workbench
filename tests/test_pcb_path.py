"""Routed paths on tiny synthetic boards; expected lengths are hand-derived."""
import json
import math
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import pcb_path
from kai.pcb_contract import ContractError
from kai.pcb_diff import track_length
from kai.pcb_path import Board, path, validate_spec
from kai.pcb_query import Budgets, Clock
from test_pcb_query import COMMON, R2, arc, footprint, pad, rect, ring, seg, uid, via, zone

U1, T1, T2, T3 = (uid(0x300 + i) for i in range(4))
TH = {"shape": "circle", "size": [0.4, 0.4], "rotation": 0}


def smd(n, owner, number, x, y, layers=("F.Cu",), half=0.5, net="N"):
    return pad(n, owner, number, net, (x, y), {l: [rect(x - half, y - half, x + half, y + half)] for l in layers})


def hole(n, owner, number, x, y, net="N"):
    copper = {l: [rect(x - .5, y - .5, x + .5, y + .5, holes=[ring(x - .2, y - .2, x + .2, y + .2)])]
              for l in ("F.Cu", "B.Cu")}
    return pad(n, owner, number, net, (x, y), copper, kind="thru_hole", drill={**TH, "pos": [x, y]})


def board(pads, tracks=(), vias=(), zones=(), graphics=(), digit="a"):
    """A two-layer board: U1 is the source component, T1..T3 the others; everything is on net N unless said."""
    return {
        "schema": "kai.pcb-geometry/1",
        "provenance": {"input_hashes": {"board": digit * 64, "project": None, "rules": None},
                       "kicad_version": "synthetic", "tolerance": 0.001, "fill_mode": "both",
                       "simulated_removals": []},
        "units": "mm", "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
        "layers": ["F.Cu", "B.Cu"], "nets": ["", "M", "N"], "outline": [rect(-50, -50, 150, 150)],
        "footprints": [footprint(f, ref, (0, 0), "F", rect(-1, -1, 1, 1))
                       for f, ref in ((U1, "U1"), (T1, "T1"), (T2, "T2"), (T3, "T3"))],
        "pads": list(pads), "non_copper_pads": [], "tracks": list(tracks), "vias": list(vias), "zones": list(zones),
        "copper_graphics": list(graphics), "unsupported": []}


def spec(*sources, targets="other_components", **extra):
    return {"schema": "kai.pcb-path/1", "sources": list(sources) or [{"ref": "U1", "pad": "1"}],
            "targets": targets, **extra}


def run(g, *args, fills="refilled", base=None, **kw):
    return path(g, spec(*args, **kw), fills=fills, base=base)


def tee():
    """U1.1 (0,0) -> (10,0), a tee at (4,0) down to T2.1 (4,3); T1.1 ends the straight."""
    return board([smd(1, U1, "1", 0, 0), smd(2, T1, "1", 10, 0), smd(3, T2, "1", 4, 3)],
                 [seg(10, (0, 0), (10, 0), "N"), seg(11, (4, 0), (4, 3), "N")])


class PathTest(unittest.TestCase):
    def entry(self, g, *args, **kw):
        result = run(g, *args, **kw)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(len(result["data"]["sources"]), 1)
        return result["data"]["sources"][0]

    def lengths(self, row, length, travel=0.0, off=0.0, places=6):
        for key, value in (("length_mm", length), ("travel_mm", travel), ("off_centre_mm", off),
                           ("total_mm", length + travel)):
            self.assertAlmostEqual(row[key], value, places, key)


class Lengths(PathTest):
    def test_straight_and_arc_along_the_centreline(self):
        g = board([smd(1, U1, "1", 0, 0), smd(2, T1, "1", 7, 6)],
                  [seg(10, (0, 0), (5, 0), "N"), arc(11, (5, 0), (5 + 2 * R2, 2 - 2 * R2), (7, 2), math.pi, net="N"),
                   seg(12, (7, 6), (7, 2), "N")])  # the last track is drawn backwards
        first = self.entry(g)["first_contact"]
        self.lengths(first, 5 + math.pi + 4)
        self.assertAlmostEqual(first["straight_mm"], math.hypot(7, 6))
        self.assertAlmostEqual(first["detour"], (9 + math.pi) / math.hypot(7, 6))
        self.assertEqual([s["id"] for s in first["steps"]], [uid(10), uid(11), uid(12)])
        self.assertEqual((first["polyline"][0], first["polyline"][-1]), ([0, 0], [7, 6]))
        for x, y in first["polyline"][2:-2]:
            self.assertAlmostEqual(math.dist((x, y), (5, 2)), 2)

    def test_tee_in_the_middle_of_a_segment_is_the_first_branch(self):
        entry = self.entry(tee())
        self.assertEqual([(r["pad"]["ref"], r["status"]) for r in entry["targets"]], [("T2", "routed"),
                                                                                    ("T1", "routed")])
        self.lengths(entry["first_contact"], 7)
        self.assertEqual(entry["trunk"]["branch"], {"pos": [4, 0], "layer": "F.Cu"})
        self.assertAlmostEqual(entry["trunk"]["total_mm"], 4)
        self.assertEqual((entry["loops"], entry["alternatives"], entry["stubs"]), (0, False, []))
        self.assertEqual(self.entry(tee(), targets=[{"ref": "T1", "pad": "1"}])["trunk"], None)

    def test_vias_and_plated_pads_change_layers_without_length(self):
        g = board([smd(1, U1, "1", 0, 0), hole(2, T1, "1", 8, 3), smd(3, T2, "1", 9, 9)],
                  [seg(10, (0, 0), (3, 0), "N"), seg(11, (3, 0), (3, 3), "N", "B.Cu"),
                   seg(12, (3, 3), (8, 3), "N", "B.Cu"), seg(13, (8, 3), (8, 9), "N"), seg(14, (8, 9), (9, 9), "N")],
                  [via(20, "N", (3, 0))])
        near, far = self.entry(g)["targets"]
        self.lengths(near, 11)
        self.assertEqual((near["transitions"], near["vias"]), (1, 1))
        self.lengths(far, 18)
        self.assertEqual((far["transitions"], far["vias"]), (2, 1))
        steps = [s for s in run(g, targets=[{"ref": "T2", "pad": "1"}])["data"]["sources"][0]["first_contact"]["steps"]
                 if s["kind"] == "transition"]
        self.assertEqual([(s["by"], s["from"], s["to"]) for s in steps],
                         [({"kind": "vias", "id": uid(20)}, "F.Cu", "B.Cu"),
                          ({"kind": "pads", "id": uid(2)}, "B.Cu", "F.Cu")])

    def test_travel_inside_copper_is_separate(self):
        # Ends 0.3 mm short of the source and 0.4 mm beside the target's position.
        g = board([smd(1, U1, "1", 0, 0), smd(2, T1, "1", 10, 0.4)], [seg(10, (0.3, 0), (10, 0), "N")])
        self.lengths(self.entry(g)["first_contact"], 9.7, 0.7)

    def test_pads_and_vias_touching_without_a_track(self):
        g = board([smd(1, U1, "1", 0, 0), smd(2, T1, "1", 0.8, 0), smd(3, T2, "1", 0, 0.7, ("B.Cu",))],
                  vias=[via(20, "N", (0, 0.7))])
        entry = self.entry(g)
        self.assertEqual([r["pad"]["ref"] for r in entry["targets"]], ["T2", "T1"])
        self.lengths(entry["targets"][0], 0, 0.7)
        self.lengths(entry["targets"][1], 0, 0.8)

    def test_stroke_contact_joins_only_what_the_centrelines_leave_apart(self):
        # Two parallel strokes 0.2 mm apart overlap; nothing else joins them.
        g = board([smd(1, U1, "1", 0, 0), smd(2, T1, "1", 10, 0.2, half=0.1)],
                  [seg(10, (0, 0), (5, 0), "N"), seg(11, (5, 0.2), (10, 0.2), "N")])
        self.lengths(self.entry(g)["first_contact"], 10, 0.2, 0.2)
        # A small rounded corner: its two straights overlap too, but the path follows the arc.
        r = 0.1
        g = board([smd(1, U1, "1", 0, 0), smd(2, T1, "1", 5, 5)],
                  [seg(10, (0, 0), (5 - r, 0), "N"),
                   arc(11, (5 - r, 0), (5 - r + r * R2, r - r * R2), (5, r), math.pi / 2 * r, net="N"),
                   seg(12, (5, r), (5, 5), "N")])
        entry = self.entry(g)
        self.lengths(entry["first_contact"], 2 * (5 - r) + math.pi / 2 * r)
        self.assertEqual(entry["loops"], 0)

    def test_centrelines_join_where_they_cross(self):
        pads = [smd(1, U1, "1", 0, 0), smd(2, T1, "1", 5, 3)]
        self.lengths(self.entry(board(pads, [seg(10, (0, 0), (10, 0), "N"), seg(11, (5, -3), (5, 3), "N")]))[
            "first_contact"], 8)
        bow = arc(11, (5, -3), (8, 0), (5, 3), 3 * math.pi, net="N")
        self.lengths(self.entry(board(pads, [seg(10, (0, 0), (10, 0), "N"), bow]))["first_contact"],
                     8 + 1.5 * math.pi)
        # Quarter circles of radius 5 about (0, 0) and (6, 0) cross at (3, 4).
        g = board([smd(1, U1, "1", 5, 0), smd(2, T1, "1", 1, 0)],
                  [arc(10, (5, 0), (5 * R2, 5 * R2), (0, 5), 2.5 * math.pi, net="N"),
                   arc(11, (1, 0), (6 - 5 * R2, 5 * R2), (6, 5), 2.5 * math.pi, net="N")])
        self.lengths(self.entry(g)["first_contact"], 10 * math.atan2(4, 3))

    def test_strokes_touching_away_from_every_end(self):
        # A half circle of radius 2 comes within 0.2 mm of the straight at its middle only.
        g = board([smd(1, U1, "1", 0, 0), smd(2, T1, "1", 7, 2.2)],
                  [seg(10, (0, 0), (10, 0), "N"), arc(11, (3, 2.2), (5, 0.2), (7, 2.2), 2 * math.pi, net="N")])
        self.lengths(self.entry(g)["first_contact"], 5 + math.pi, 0.2, 0.2, places=3)

    def test_track_enters_a_bent_pad_inside_its_copper(self):
        # The track's nearest point to the pad position, (3, 3), lies outside the L; its copper starts at (4, 3).
        g = board([pad(1, U1, "1", "N", (0, 0), {"F.Cu": [rect(-.5, -.5, 5, .5), rect(4, .5, 5, 4)]}),
                   smd(2, T1, "1", 10, 3)], [seg(10, (3, 3), (10, 3), "N")])
        self.lengths(self.entry(g)["first_contact"], 6, 5)

    def test_small_arcs_add_up_to_the_stored_total(self):
        # A staircase whose 400 corners are rounded at 0.05 mm. Stored lengths differ from the recomputed ones by
        # 7e-6 mm each, as rounded start/mid/end points give; the total must be the stored one.
        r, tracks, n, x, y = 0.05, [], 1000, 0.0, 0.0
        at = (0.0, 0.0)
        for i in range(200):
            for sx, sy in ((1, 0), (0, 1)):
                corner = (x + sx * 0.5, y + sy * 0.5)
                a = (corner[0] - sx * r, corner[1] - sy * r)
                b = (corner[0] + sy * r, corner[1] + sx * r)
                centre = (a[0] + sy * r, a[1] + sx * r)
                m = (centre[0] + (sx - sy) * r * R2, centre[1] + (sy - sx) * r * R2)
                a, b, m = ([round(v, 6) for v in p] for p in (a, b, m))
                tracks += [seg(n, at, a, "N", width=0.1), arc(n + 1, a, m, b, 0, net="N", width=0.1)]
                tracks[-1]["length"] = track_length(tracks[-1]) + 7e-6
                n, at, (x, y) = n + 2, b, corner
        end = [round(at[0] + 0.5, 6), at[1]]
        tracks.append(seg(n, at, end, "N", width=0.1))
        stored = math.fsum(t["length"] for t in tracks)
        self.assertGreater(stored - math.fsum(map(track_length, tracks)), 0.0027)
        g = board([smd(1, U1, "1", 0, 0, half=0.1), smd(2, T1, "1", *end, half=0.1)], tracks)
        result = run(g)
        entry, totals = result["data"]["sources"][0], result["data"]["nets"]["N"]
        self.assertAlmostEqual(totals["track_length_mm"], stored, 9)
        self.assertEqual((totals["tracks"], totals["arcs"], totals["vias"]), (801, 400, 0))
        self.lengths(entry["first_contact"], stored)
        self.assertEqual((entry["loops"], entry["stubs"]), (0, []))

    def test_split_tracks_keep_the_stored_total(self):
        g = tee()
        net = Board(g, "refilled", Clock(time.perf_counter(), Budgets()), Budgets()).net("N")
        self.assertAlmostEqual(math.fsum(e[2] for e in net.edges if e[4]["kind"] == "track"), 13, 12)
        self.assertGreater(len(net.edges), len(g["tracks"]))


class Topology(PathTest):
    def test_parallel_route_is_a_loop_with_a_defined_trunk(self):
        # (0,0)-(2,0), a 2 x 2 mm ring to (4,0), on to T1 at (6,0) and a tee at (5,0) to T2.
        g = board([smd(1, U1, "1", 0, 0), smd(2, T1, "1", 7, 0), smd(3, T2, "1", 5, 3)],
                  [seg(10, (0, 0), (7, 0), "N"), seg(11, (2, 0), (2, 2), "N"), seg(12, (2, 2), (4, 2), "N"),
                   seg(13, (4, 2), (4, 0), "N"), seg(14, (5, 0), (5, 3), "N")])
        entry = self.entry(g)
        self.assertEqual((entry["loops"], entry["alternatives"]), (1, True))
        self.assertEqual(entry["trunk"]["branch"]["pos"], [5, 0])
        self.lengths(entry["first_contact"], 7)

    def test_layer_loop_through_two_vias(self):
        g = board([smd(1, U1, "1", 0, 0), smd(2, T1, "1", 9, 0)],
                  [seg(10, (0, 0), (9, 0), "N"), seg(11, (2, 0), (6, 0), "N", "B.Cu")],
                  [via(20, "N", (2, 0)), via(21, "N", (6, 0))])
        entry = self.entry(g)
        self.assertEqual((entry["loops"], entry["first_contact"]["vias"], entry["stubs"]), (1, 0, []))

    def test_collinear_overlap_is_no_loop_and_no_branch(self):
        g = board([smd(1, U1, "1", 0, 0), smd(2, T1, "1", 10, 0), smd(3, T2, "1", 12, 0)],
                  [seg(10, (0, 0), (8, 0), "N"), seg(11, (5, 0), (12, 0), "N"), seg(12, (6, 0), (7, 0), "N")])
        entry = self.entry(g)
        self.assertEqual((entry["loops"], entry["stubs"]), (0, []))
        self.assertEqual(entry["trunk"]["branch"]["pos"], [10, 0])
        g = board([smd(1, U1, "1", 0, 0), smd(2, T1, "1", 10, 0)],  # strokes within the contact distance: no slit
                  [seg(10, (0, 0), (10, 0), "N"), seg(11, (0, 0.2515), (10, 0.2515), "N")])
        self.assertEqual(self.entry(g)["loops"], 0)

    def test_dead_ends_are_stubs_with_their_vias(self):
        g = tee()
        g["tracks"] += [seg(12, (7, 0), (7, -2), "N"), seg(13, (7, -2), (9, -2), "N", "B.Cu"),
                        seg(14, (10, 0), (10.2, 0), "N")]  # 14 ends inside T1's pad
        g["vias"] = [via(20, "N", (7, -2))]
        stub, = self.entry(g)["stubs"]
        self.assertAlmostEqual(stub["length_mm"], 4)
        self.assertEqual((stub["from"], stub["ends"], stub["layers"]), ([7, 0], [[9, -2]], ["F.Cu", "B.Cu"]))
        self.assertEqual((stub["tracks"], stub["vias"]), ([uid(12), uid(13)], [uid(20)]))

    def test_via_inside_a_track_is_no_stub_wherever_its_centre_lies(self):
        for y in (0, 0.05):
            g = tee()
            g["vias"] = [via(20, "N", (7, y))]
            self.assertEqual(self.entry(g)["stubs"], [], y)

    def test_cut_track_is_unreached_without_a_length(self):
        g = tee()
        g["tracks"][0]["end"], g["tracks"][0]["length"] = [6, 0], 6
        near, cut = self.entry(g)["targets"]
        self.assertEqual((near["pad"]["ref"], cut["pad"]["ref"], cut["status"]), ("T2", "T1", "unreached"))
        self.assertIsNone(cut["total_mm"])
        self.assertNotIn("length_mm", cut)
        result = run(g)["data"]
        self.assertEqual((result["summary"]["unreached"], result["summary"]["first_contact"]["routed"]), (1, 1))

    def test_zone_and_graphic_copper_carry_no_length(self):
        fill = {"F.Cu": [rect(4, -2, 12, 2)]}
        z = zone(30, "N", ["F.Cu"], rect(3, -3, 13, 3), fill)
        z["fills"]["saved"] = {"F.Cu": []}
        g = board([smd(1, U1, "1", 0, 0), smd(2, T1, "1", 10, 0)], [seg(10, (0, 0), (5, 0), "N")], zones=[z])
        entry = self.entry(g)
        row, = entry["targets"]
        self.assertEqual((row["status"], row["total_mm"], entry["first_contact"]), ("area", None, None))
        self.assertEqual((entry["area_entry"]["id"], entry["area_entry"]["pos"]), (uid(30), [4, 0]))
        self.assertAlmostEqual(entry["area_entry"]["length_mm"], 4)
        self.assertEqual((entry["alternatives"], entry["stubs"]), (True, []))
        self.assertIsNone(run(g)["data"]["summary"]["first_contact"]["total_mm"])
        self.assertEqual(self.entry(g, fills="saved")["targets"][0]["status"], "unreached")
        g["zones"], g["copper_graphics"] = [], [{"id": uid(31), "footprint": None, "kind": "shape", "layer": "F.Cu",
                                                 "net": "N", "polygons": fill["F.Cu"], **COMMON}]
        self.assertEqual(self.entry(g)["targets"][0]["status"], "area")

    def test_components_must_equal_connectivity(self):
        with mock.patch.object(pcb_path._Net, "_link"):
            result = run(tee())
        self.assertEqual((result["ok"], result["completeness"], result["data"]), (False, "incomplete", None))
        self.assertIn("disagree", result["errors"][0]["reason"])


class Selection(PathTest):
    def test_same_number_pads_form_one_land_only_when_they_touch(self):
        g = tee()
        g["pads"].append(smd(4, U1, "1", -0.9, 0))
        self.assertEqual([p["id"] for p in self.entry(g)["source"]], [uid(1), uid(4)])
        self.lengths(self.entry(g)["first_contact"], 7)
        # One land named in two ways would count twice in the sums.
        self.assertEqual(run(g, {"ref": "U1", "pad": "1"}, {"uuid": uid(4)})["errors"][0]["path"], "/spec/sources")
        g["pads"][-1] = smd(4, U1, "1", -5, 0)
        result = run(g)
        self.assertEqual((result["ok"], result["errors"][0]["path"]), (False, "/spec/sources/0"))
        entry = self.entry(g, {"uuid": uid(1)})
        self.assertEqual([p["id"] for p in entry["same_component_pads"]], [uid(4)])
        self.assertNotIn(uid(4), [r["pad"]["id"] for r in entry["targets"]])

    def test_own_component_pads_are_never_the_first_contact(self):
        g = tee()
        g["pads"].append(smd(4, U1, "2", 2, 0))
        self.assertEqual(self.entry(g)["first_contact"]["pad"]["ref"], "T2")
        self.lengths(self.entry(g, targets=[{"ref": "U1", "pad": "2"}])["first_contact"], 2)

    def test_groups_sum_only_complete_sets(self):
        g = tee()
        g["pads"] += [smd(5, U1, "3", 0, 20, net="M"), smd(6, T3, "1", 6, 20, net="M")]
        g["tracks"].append(seg(15, (0, 20), (6, 20), "M"))
        groups = [{"name": "bus", "sources": [{"ref": "U1", "pad": "1"}, {"ref": "U1", "pad": "3"}]}]
        value = {"schema": "kai.pcb-path/1", "targets": "other_components", "groups": groups}
        total = path(g, value, fills="saved")["data"]["groups"][0]["first_contact"]
        self.assertEqual((total["sources"], total["routed"]), (2, 2))
        self.assertAlmostEqual(total["total_mm"], 13)
        g["tracks"].pop()
        total = path(g, value, fills="saved")["data"]["groups"][0]["first_contact"]
        self.assertEqual((total["routed"], total["total_mm"], total["vias"]), (1, None, None))

    def test_refusals(self):
        for bad in ({}, spec(targets=[]), spec({"ref": "U1"}), spec({"uuid": "x"}), {**spec(), "limit": 3},
                    {"schema": "kai.pcb-path/1", "targets": "other_components"},
                    spec(groups=[{"name": "a", "sources": [{"ref": "U1", "pad": "1"}]}] * 2)):
            with self.assertRaises(ContractError):
                validate_spec(bad)
        with self.assertRaises(ContractError):
            run(tee(), fills="both")
        for args, kw in ((({"ref": "U9", "pad": "1"},), {}), (({"ref": "U1", "pad": "1"}, {"uuid": uid(1)}), {}),
                         ((), {"targets": [{"uuid": uid(99)}]})):
            self.assertEqual(run(tee(), *args, **kw)["completeness"], "error")
        g = tee()
        g["pads"].append(smd(6, T3, "1", 6, 20, net="M"))
        self.assertEqual(run(g, targets=[{"ref": "T3", "pad": "1"}])["errors"][0]["path"], "/spec/targets/0")
        g["unsupported"].append({"id": None, "kind": "tracks", "reason": "unsupported KiCad track class"})
        self.assertEqual(run(g)["completeness"], "incomplete")
        self.assertEqual(path(tee(), spec(), fills="saved", budgets=Budgets(max_pairs=1))["completeness"],
                         "incomplete")


class BeforeAfter(PathTest):
    def test_moved_source_and_changed_contact_are_separate(self):
        base, new = tee(), tee()
        new["provenance"]["input_hashes"]["board"] = "b" * 64
        # The source moves to (8, 2): T1 is now nearer than T2.
        new["pads"][0] = smd(1, U1, "1", 8, 2)
        new["tracks"].append(seg(12, (8, 2), (8, 0), "N"))
        entry = self.entry(new, base=base)
        old = entry["base"]
        self.assertEqual((entry["first_contact"]["pad"]["ref"], old["first_contact"]["pad"]["ref"]), ("T1", "T2"))
        self.lengths(entry["first_contact"], 4)
        self.lengths(old["first_contact"], 7)
        self.lengths(old["same_contact"], 9)
        self.assertTrue(old["first_contact_changed"])
        self.assertAlmostEqual(old["source_moved"]["distance_mm"], math.hypot(8, 2))
        self.assertEqual(old["contact_moved"]["distance_mm"], 0)
        data = run(new, base=base)["data"]
        self.assertEqual([round(data["summary"][k]["total_mm"], 6) for k in
                          ("first_contact", "base_first_contact", "same_contact")], [4, 7, 9])
        self.assertEqual((data["nets"]["N"]["track_length_mm"], data["base_nets"]["N"]["track_length_mm"]), (15, 13))
        self.assertEqual(data["window"], [-1, -1, 11, 4])
        board = data["summary"]["board"]
        self.assertEqual(board["difference"], {"track_length_mm": 2, "vias": 0})
        self.assertEqual(board["geometry"], {"track_length_mm": sum(t["length"] for t in new["tracks"]), "vias": 0})
        self.assertEqual(set(run(new)["data"]["summary"]["board"]), {"geometry"})

    def test_missing_pads_and_unequal_terms(self):
        base, new = tee(), tee()
        base["pads"][0]["id"] = uid(77)
        self.assertEqual(self.entry(new, base=base)["base"]["status"], "source_absent")
        self.assertIsNone(run(new, base=base)["data"]["summary"]["base_first_contact"]["total_mm"])
        base, new = tee(), tee()
        del new["pads"][2]
        self.assertEqual(self.entry(new, base=base)["base"]["same_contact"]["status"], "absent")
        # A listed target the base lacks is reported there, not dropped.
        rows = self.entry(base, base=new, targets=[{"ref": r, "pad": "1"} for r in ("T1", "T2")])["base"]["targets"]
        self.assertEqual([(r["pad"]["ref"], r["status"], r["total_mm"]) for r in rows],
                         [("T1", "routed", 10), ("T2", "absent", None)])
        base["provenance"]["tolerance"] = 0.002
        self.assertEqual(run(new, base=base)["errors"][0]["path"], "/base/tolerance")


class Library(unittest.TestCase):
    def test_leg_between_two_pads(self):
        g = tee()
        g["pads"].append(smd(6, T3, "1", 6, 20, net="M"))
        measured = Board(g, "saved", Clock(time.perf_counter(), Budgets()), Budgets())
        leg = measured.leg(uid(2), uid(3))
        self.assertEqual((leg["status"], round(leg["total_mm"], 9), leg["loops"], leg["alternatives"]),
                         ("routed", 9, 0, False))
        with self.assertRaises(ContractError):
            measured.leg(uid(1), uid(6))

    def test_highlight_files(self):
        from kai.pcb_render import check_highlight
        with tempfile.TemporaryDirectory() as folder:
            result = path(tee(), spec(), fills="saved", base=tee(), out_dir=folder)
            self.assertEqual([f["name"] for f in result["data"]["files"]], ["highlight.json", "base-highlight.json"])
            value = check_highlight(json.loads(Path(folder, "highlight.json").read_text(encoding="utf-8")))
        self.assertEqual(value, {"ids": [uid(3)], "polylines": [[[0, 0], [4, 0], [4, 3]]],
                                 "labels": ["N U1.1 to T2.1"]})


if __name__ == "__main__":
    unittest.main()
