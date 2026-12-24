"""Per-net connectivity on a tiny synthetic geometry; expected values are hand-derived."""
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai.pcb_connectivity import connectivity
from kai.pcb_contract import ContractError
from kai.pcb_query import Budgets
from test_pcb_query import COMMON, R2, arc, footprint, pad, rect, ring, seg, uid, via, zone

J1 = uid(0x300)


def smd(n, number, net, x, y, layers=("F.Cu",), half=0.5):
    return pad(n, J1, number, net, (x, y), {l: [rect(x - half, y - half, x + half, y + half)] for l in layers})


def board():
    """Nets: P plated TH pad joining F/B; Q the same with an SMD pad on F and B (no plating); V through via
    (B ring unflashed when saved); G zone fill with a hole holding a track, plus an island polygon (fill
    empty when saved); T joints; A arc reaching a pad only by its bulge; C copper graphic bridging two
    tracks; S slotted plated pad whose B ring is unflashed when saved."""
    ring_fb = {l: [rect(9.5, 9.5, 10.5, 10.5, holes=[ring(9.8, 9.8, 10.2, 10.2)])] for l in ("F.Cu", "B.Cu")}
    slot_ring = [rect(109.2, 9.6, 110.8, 10.4, holes=[ring(109.4, 9.8, 110.6, 10.2)])]
    s1 = pad(108, J1, "16", "S", (110, 10), {"F.Cu": slot_ring, "B.Cu": slot_ring}, kind="thru_hole",
             drill={"shape": "slot", "pos": [110, 10], "size": [1.2, 0.4], "rotation": 0})
    s1["copper_by_fill"]["saved"]["B.Cu"] = []
    v = via(400, "V", (45, 10))
    v["copper_by_fill"]["saved"]["B.Cu"] = []
    fill = {"F.Cu": [rect(50, 0, 60, 10, holes=[ring(54, 4, 56, 6)]), rect(62, 0, 64, 10)]}
    z = zone(500, "G", ["F.Cu"], rect(49, -1, 65, 11), fill)
    z["fills"]["saved"] = {"F.Cu": []}
    return {
        "schema": "kai.pcb-geometry/1",
        "provenance": {"input_hashes": {"board": "c" * 64, "project": None, "rules": None},
                       "kicad_version": "synthetic", "tolerance": 0.001, "fill_mode": "both",
                       "simulated_removals": []},
        "units": "mm", "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
        "layers": ["F.Cu", "B.Cu"], "nets": ["", "A", "C", "G", "P", "Q", "S", "T", "V"],
        "outline": [rect(0, -5, 130, 30)],
        "footprints": [footprint(J1, "J1", (0, 0), "F", rect(-1, -1, 1, 1))],
        "pads": [pad(100, J1, "1", "P", (10, 10), ring_fb, kind="thru_hole",
                     drill={"shape": "circle", "pos": [10, 10], "size": [0.4, 0.4], "rotation": 0}),
                 smd(101, "2", "P", 15, 10), smd(102, "3", "P", 10, 15, ("B.Cu",)),
                 smd(103, "4", "Q", 30, 10, ("F.Cu", "B.Cu")), smd(104, "5", "Q", 35, 10),
                 smd(105, "6", "Q", 30, 15, ("B.Cu",)), smd(106, "7", "V", 40, 10),
                 smd(107, "8", "V", 45, 15, ("B.Cu",)),
                 smd(109, "9", "G", 51, 1), smd(110, "10", "T", 70, 10), smd(111, "11", "T", 80.2, 15),
                 pad(112, J1, "12", "A", (91.414, 11.414), {"F.Cu": [rect(91.35, 11.35, 91.48, 11.48)]}),
                 smd(113, "13", "C", 100, 10), smd(114, "14", "C", 105, 10), s1,
                 smd(115, "17", "S", 110.5, 14, ("B.Cu",))],
        "non_copper_pads": [{"id": uid(116), "footprint": J1, "number": "", "net": "T", "pos": [72, 13],
                             "rotation": 0, "kind": "smd", "plated": False, "layers": [], "copper": {}, "drill": None,
                             "clearance": {"pad": None, "footprint": None}, "technical_layers": ["F.Paste"], **COMMON}],
        "tracks": [seg(200, (10, 10), (15, 10), "P"), seg(201, (10, 10), (10, 15), "P", "B.Cu"),
                   seg(202, (30, 10), (35, 10), "Q"), seg(203, (30, 10), (30, 15), "Q", "B.Cu"),
                   seg(204, (40, 10), (45, 10), "V"), seg(205, (45, 10), (45, 15), "V", "B.Cu"),
                   seg(206, (54.5, 5), (55.5, 5), "G", width=0.2),
                   seg(207, (70, 10), (75, 10), "T"), seg(208, (75, 10), (75, 15), "T"),
                   seg(209, (72, 10), (72, 13), "T"), seg(210, (75.1, 15), (80, 15), "T"),
                   arc(211, (92, 10), (90 + 2 * R2, 10 + 2 * R2), (90, 12), math.pi, net="A", width=0.2),
                   seg(212, (100, 10), (102, 10), "C"), seg(213, (103, 10), (105, 10), "C"),
                   seg(214, (110.5, 10), (110.5, 14), "S", "B.Cu", width=0.1)],
        "vias": [v], "zones": [z],
        "copper_graphics": [{"id": uid(600), "footprint": None, "kind": "shape", "layer": "F.Cu", "net": "C",
                             "polygons": [rect(101.9, 9.9, 103.1, 10.1)], **COMMON}],
        "unsupported": [],
    }


def run(g=None, fills="refilled", zone_fills=True, **kw):
    result = connectivity(board() if g is None else g, fills=fills, zone_fills=zone_fills, **kw)
    return result


def pads_of(component):
    return [(p["number"], p["layers"]) for p in component["pads"]]


class Transitions(unittest.TestCase):
    def test_plated_pad_joins_layers(self):
        net = run()["data"]["nets"]["P"]
        self.assertEqual([pads_of(c) for c in net["components"]],
                         [[("1", ["F.Cu", "B.Cu"]), ("2", ["F.Cu"]), ("3", ["B.Cu"])]])
        self.assertEqual(net["components"][0]["transitions"], [{"kind": "pads", "id": uid(100),
                                                               "layers": ["F.Cu", "B.Cu"]}])
        self.assertEqual((net["dangling"], net["off_centre"], net["non_plated_multilayer"]), ([], [], []))

    def test_copper_on_two_layers_is_not_plating(self):
        net = run()["data"]["nets"]["Q"]
        self.assertEqual([pads_of(c) for c in net["components"]], [[("4", ["F.Cu"]), ("5", ["F.Cu"])],
                                                                   [("4", ["B.Cu"]), ("6", ["B.Cu"])]])
        self.assertEqual([(e["id"], e["components"]) for e in net["non_plated_multilayer"]], [(uid(103), [0, 1])])
        self.assertEqual(run()["data"]["summary"]["split_nets"], ["Q"])

    def test_via_barrel_joins_unflashed_layer(self):
        for fills in ("refilled", "saved"):
            net = run(fills=fills)["data"]["nets"]["V"]
            self.assertEqual([c["transitions"] for c in net["components"]],
                             [[{"kind": "vias", "id": uid(400), "layers": ["F.Cu", "B.Cu"]}]], fills)

    def test_pad_polygons_and_barrel_join_by_contact(self):
        # Regression: pad 20 has two separate F.Cu polygons, only the second reaching track 220 and pad 21;
        # plated pad 22's B.Cu polygon lies clear of its barrel and reaches pad 23 by track 221.
        g = board()
        g["nets"] += ["X", "Y"]
        split = {"F.Cu": [rect(129.5, 9.5, 130.5, 10.5), rect(132.5, 9.5, 133.5, 10.5)]}
        offset = {"F.Cu": [rect(139.5, 9.5, 140.5, 10.5, holes=[ring(139.8, 9.8, 140.2, 10.2)])],
                  "B.Cu": [rect(142.5, 9.5, 143.5, 10.5)]}
        g["pads"] += [
            pad(120, J1, "20", "X", (130, 10), split), smd(121, "21", "X", 136, 10),
            pad(122, J1, "22", "Y", (140, 10), offset, kind="thru_hole",
                drill={"shape": "circle", "pos": [140, 10], "size": [0.4, 0.4], "rotation": 0}),
            smd(123, "23", "Y", 143, 15, ("B.Cu",))]
        g["tracks"] += [seg(220, (133, 10), (136, 10), "X"), seg(221, (143, 10), (143, 15), "Y", "B.Cu")]
        nets = run(g, nets=["X", "Y"])["data"]["nets"]
        self.assertEqual([pads_of(c) for c in nets["X"]["components"]],
                         [[("20", ["F.Cu"])], [("20", ["F.Cu"]), ("21", ["F.Cu"])]])
        self.assertEqual([(pads_of(c), c["transitions"]) for c in nets["Y"]["components"]],
                         [([("22", ["F.Cu", "B.Cu"])], [{"kind": "pads", "id": uid(122), "layers": ["F.Cu", "B.Cu"]}]),
                          ([("22", ["B.Cu"]), ("23", ["B.Cu"])], [])])

    def test_slot_shape_and_rotation(self):
        net = run(fills="saved")["data"]["nets"]["S"]  # B ring unflashed: only the slot barrel reaches the track
        self.assertEqual([pads_of(c) for c in net["components"]], [[("16", ["F.Cu", "B.Cu"]), ("17", ["B.Cu"])]])
        g = board()
        g["pads"][14]["drill"]["rotation"] = 90
        net = run(g, fills="saved")["data"]["nets"]["S"]
        self.assertEqual([pads_of(c) for c in net["components"]], [[("16", ["F.Cu", "B.Cu"])], [("17", ["B.Cu"])]])


class FillsIslandsHoles(unittest.TestCase):
    def test_hole_island_and_fill_states(self):
        net = run()["data"]["nets"]["G"]
        self.assertEqual([(pads_of(c), c["island"], c["tracks"], [z["polygon"] for z in c["zones"]], c["holes"])
                          for c in net["components"]],
                         [([("9", ["F.Cu"])], False, [], [0], {"F.Cu": 1}),
                          ([], True, [uid(206)], [], {}), ([], True, [], [1], {})])
        self.assertEqual(sorted(e["end"] for e in net["dangling"]), ["end", "start"])
        for kw in (dict(zone_fills=False), dict(fills="saved")):
            net = run(**kw)["data"]["nets"]["G"]
            self.assertEqual([(pads_of(c), c["tracks"]) for c in net["components"]],
                             [([("9", ["F.Cu"])], []), ([], [uid(206)])], kw)
        self.assertEqual(run(zone_fills=False)["warnings"],
                         ["zone fills excluded on request (zone_fills=false): zone copper joins nothing"])

    def test_copper_graphics_are_copper_of_their_net(self):
        self.assertEqual(len(run()["data"]["nets"]["C"]["components"]), 1)
        g = board()
        g["copper_graphics"][0]["net"] = ""
        self.assertEqual(len(run(g)["data"]["nets"]["C"]["components"]), 2)

    def test_non_copper_pads_never_copper(self):
        net = run()["data"]["nets"]["T"]
        self.assertNotIn(uid(116), str(net))
        self.assertIn({"track": uid(209), "end": "end", "layer": "F.Cu", "pos": [72, 13]}, net["dangling"])


class Joints(unittest.TestCase):
    def test_t_joint_dangling_and_off_centre(self):
        net = run()["data"]["nets"]["T"]
        self.assertEqual(len(net["components"]), 1)
        self.assertEqual([(e["track"], e["end"], e["on"]) for e in net["t_joints"]], [(uid(209), "start", uid(207))])
        self.assertEqual([(e["track"], e["end"]) for e in net["dangling"]], [(uid(209), "end")])
        got = sorted((e["track"], e["end"], e["to"]["id"], round(e["offset_mm"], 9)) for e in net["off_centre"])
        self.assertEqual(got, [(uid(208), "end", uid(210), 0.1), (uid(210), "end", uid(111), 0.2),
                               (uid(210), "start", uid(208), 0.1)])

    def test_arc_reaches_pad_by_its_true_bulge(self):
        net = run()["data"]["nets"]["A"]
        self.assertEqual([(pads_of(c), c["tracks"]) for c in net["components"]], [([("12", ["F.Cu"])], [uid(211)])])
        self.assertEqual(sorted(e["end"] for e in net["dangling"]), ["end", "start"])


class Envelope(unittest.TestCase):
    def test_envelope_tolerance_and_filters(self):
        result = run(nets=["P", "Q"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["schema_version"], "kai.pcb-connectivity/1")
        self.assertEqual((result["data"]["tolerance"], result["data"]["join_distance_mm"]), (0.001, 0.002))
        self.assertEqual(sorted(result["data"]["nets"]), ["P", "Q"])
        self.assertEqual(result["input_hashes"]["geometry/board"], "c" * 64)
        self.assertEqual(run(nets=["NOPE"])["errors"][0]["path"], "/parameters/nets")

    def test_refusals_and_budget(self):
        g = board()
        g["unsupported"].append({"id": None, "kind": "tracks", "reason": "unsupported KiCad track class"})
        self.assertEqual((run(g)["ok"], run(g)["completeness"], run(g)["data"]), (False, "incomplete", None))
        result = run(budgets=Budgets(max_pairs=1))
        self.assertEqual((result["ok"], result["completeness"]), (False, "incomplete"))
        for kw in (dict(fills="both"), dict(zone_fills=None), dict(nets="P")):
            with self.assertRaises(ContractError):
                run(**kw)

    def test_arc_point_budget_counts_allocated_points(self):
        # Regression: the r = 2 quarter arc needs ceil((pi/2) / (2 acos(1 - 0.001/2))) = ceil(24.84) = 25
        # chords, i.e. 26 polyline points; max_arc_points bounds the points allocated, not the chords.
        self.assertEqual(run(nets=["A"], budgets=Budgets(max_arc_points=25))["completeness"], "incomplete")
        self.assertTrue(run(nets=["A"], budgets=Budgets(max_arc_points=26))["ok"])


if __name__ == "__main__":
    unittest.main()
