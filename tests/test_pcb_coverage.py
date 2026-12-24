"""Reference coverage and layer transitions on a tiny synthetic geometry; expected values are hand-derived."""
import copy
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai.pcb_contract import ContractError
from kai.pcb_coverage import NOT_ASSESSED, coverage
from kai.pcb_query import Budgets
from test_pcb_query import R2, arc, footprint, pad, rect, ring, seg, uid, via, zone

J1 = uid(0x300)
LAYERS = ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")
S_VIA, GND_VIA = uid(400), uid(401)


def board():
    """In1.Cu GND: 0..40 x 0..20 with a slot x 10..12, y 3..7, and an island 42..50 x 0..20. In2.Cu GND: 0..50 x
    0..20. Both have a 1 mm square antipad at the via of S (30,5). Tracks 0.2 mm wide: S on F.Cu y 5 from x 2 to 11
    to 30, then B.Cu to x 35; E on F.Cu y 19.95, x 2..12; P on F.Cu y 10, x 38..46; A a quarter arc r 2 beyond the
    planes. GND via at (31,8), sqrt(10) from the via of S."""
    antipad = ring(29.5, 4.5, 30.5, 5.5)
    plane = {"In1.Cu": [rect(0, 0, 40, 20, holes=[ring(10, 3, 12, 7), antipad]), rect(42, 0, 50, 20)],
             "In2.Cu": [rect(0, 0, 50, 20, holes=[antipad])]}
    return {
        "schema": "kai.pcb-geometry/1",
        "provenance": {"input_hashes": {"board": "d" * 64, "project": None, "rules": None},
                       "kicad_version": "synthetic", "tolerance": 0.001, "fill_mode": "both",
                       "simulated_removals": []},
        "units": "mm", "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
        "layers": list(LAYERS), "nets": ["", "A", "E", "GND", "P", "S", "VCC"],
        "outline": [rect(0, 0, 50, 40)], "footprints": [footprint(J1, "J1", (0, 0), "F", rect(-1, -1, 1, 1))],
        "pads": [],
        "tracks": [seg(200, (2, 5), (11, 5), "S", width=0.2), seg(201, (30, 5), (11, 5), "S", width=0.2),
                   seg(202, (30, 5), (35, 5), "S", "B.Cu", width=0.2),
                   seg(203, (2, 19.95), (12, 19.95), "E", width=0.2),
                   seg(204, (38, 10), (46, 10), "P", width=0.2),
                   arc(205, (7, 25), (5 + 2 * R2, 25 + 2 * R2), (5, 27), math.pi, net="A", width=0.2)],
        "vias": [via(400, "S", (30, 5), layers=LAYERS), via(401, "GND", (31, 8), layers=LAYERS)],
        "zones": [zone(500, "GND", ["In1.Cu", "In2.Cu"], rect(0, 0, 50, 20), plane)],
        "unsupported": [],
    }


def item(net, layer="F.Cu", reference="In1.Cu"):
    return {"nets": [net], "layer": layer, "reference_layer": reference}


def spec(*items, launch=0.6, nets=("GND",), fills="refilled"):
    return {"schema": "kai.pcb-coverage/1", "fills": fills, "reference_nets": list(nets), "items": list(items),
            "launch_mm": launch}


S_ITEMS = (item("S"), item("S", "B.Cu", "In2.Cu"))


class CoverageTest(unittest.TestCase):
    def data(self, g, s):
        result = coverage(g, s)
        self.assertTrue(result["ok"], result["errors"])
        return result["data"]

    def row(self, g, s):
        return self.data(g, s)["rows"][0]

    def transition(self, g, s):
        entry, = self.data(g, s)["transitions"]
        return entry


class Rows(CoverageTest):
    def test_slot_and_own_antipad_with_and_without_launch(self):
        row = self.row(board(), spec(item("S")))
        self.assertEqual((row["state"], row["unmeasured"]), ("computed", {"zones": [], "copper_graphics": []}))
        self.assertAlmostEqual(row["routed_mm"], 28)
        self.assertAlmostEqual(row["uncovered_mm"], 2.5)
        self.assertAlmostEqual(row["beyond_launch_mm"], 2.0)
        slot, antipad = row["spans"]
        self.assertEqual(sorted((slot["start"], slot["end"])), [[10, 5], [12, 5]])
        self.assertEqual(sorted(slot["tracks"]), [uid(200), uid(201)])  # one span across the joint at x 11
        self.assertAlmostEqual(slot["length_mm"], 2)
        self.assertEqual((antipad["tracks"], antipad["beyond_launch_mm"]), ([uid(201)], 0))
        self.assertAlmostEqual(antipad["length_mm"], 0.5)
        # 0.2 mm wide over the slot and half the antipad, plus the half round end at the via
        self.assertAlmostEqual(row["uncovered_copper_mm2"], 0.4 + 0.1 + math.pi * 0.005, places=3)
        inside = self.row(board(), spec(item("S"), launch=0.3))  # the antipad reaches past the declared launch
        self.assertAlmostEqual(inside["beyond_launch_mm"], 2.2, places=2)
        for unmasked in (inside, self.row(board(), spec(item("S"), launch=0))):
            self.assertAlmostEqual(unmasked["uncovered_mm"], 2.5)
        self.assertAlmostEqual(unmasked["beyond_launch_mm"], 2.5)

    def test_launch_masks_only_vias_through_both_layers(self):
        g = board()
        g["vias"][0] = {**via(400, "S", (30, 5), layers=("F.Cu", "In1.Cu")), "kind": "blind_buried"}
        row = self.row(g, spec(item("S", reference="In2.Cu")))
        self.assertAlmostEqual(row["uncovered_mm"], 0.5)
        self.assertAlmostEqual(row["beyond_launch_mm"], 0.5)

    def test_covered_centreline_with_the_edge_off_the_reference(self):
        row = self.row(board(), spec(item("E")))
        self.assertEqual((row["uncovered_mm"], row["spans"]), (0, []))
        segment = 0.01 * math.acos(0.5) - 0.05 * math.sqrt(0.01 - 0.0025)  # both round ends together
        self.assertAlmostEqual(row["uncovered_copper_mm2"], 0.5 + segment, places=3)

    def test_reference_pieces_under_the_route(self):
        row = self.row(board(), spec(item("P")))
        self.assertAlmostEqual(row["uncovered_mm"], 2)
        self.assertEqual([p["net"] for p in row["pieces"]], ["GND", "GND"])
        self.assertAlmostEqual(row["pieces"][0]["covered_mm"], 4)
        self.assertAlmostEqual(row["pieces"][0]["area_mm2"], 160)
        self.assertAlmostEqual(row["pieces"][1]["covered_mm"], 2)

    def test_arc_lengths_are_true_lengths(self):
        row = self.row(board(), spec(item("A")))
        self.assertAlmostEqual(row["routed_mm"], math.pi)
        self.assertAlmostEqual(row["uncovered_mm"], math.pi)

    def test_reference_layer_without_copper_is_said(self):
        g = board()
        share = self.row(g, spec(item("S")))["reference"]["board_share"]
        self.assertAlmostEqual(share, (800 - 8 - 1 + 160) / 2000)  # the via's ring lies inside the plane
        g["zones"][0]["fills"]["refilled"]["In1.Cu"] = []
        g["vias"].pop()
        data = self.data(g, spec(item("S")))
        row = data["rows"][0]
        self.assertEqual((row["state"], row["reference"]), ("no_reference_copper", {"copper_mm2": 0, "board_share": 0}))
        self.assertAlmostEqual(row["uncovered_mm"], 28)
        self.assertEqual(data["summary"]["rows"], {"no_reference_copper": 1})
        self.assertAlmostEqual(self.row(g, spec(item("S"), fills="saved"))["uncovered_mm"], 2.5)

    def test_a_net_without_tracks_is_never_clean(self):
        g = board()
        g["zones"].append(zone(501, "VCC", ["F.Cu"], rect(1, 1, 3, 3), {"F.Cu": [rect(1, 1, 3, 3)]}))
        result = coverage(g, spec(item("VCC")))
        row = result["data"]["rows"][0]
        self.assertEqual((row["state"], row["uncovered_mm"], row["spans"]), ("no_tracks", None, None))
        self.assertEqual(row["unmeasured"]["zones"], [uid(501)])
        self.assertEqual(len(result["warnings"]), 1)

    def test_unmeasured_copper_of_a_computed_row_is_said(self):
        g = board()
        g["zones"].append(zone(501, "E", ["F.Cu"], rect(4, 18, 8, 20), {"F.Cu": [rect(4, 18, 8, 20)]}))
        result = coverage(g, spec(item("E")))
        self.assertEqual(result["data"]["rows"][0]["unmeasured"]["zones"], [uid(501)])
        self.assertIn("1 zones not measured", result["data"]["listing"][0])
        self.assertEqual(result["warnings"], ["'E' has zone or graphic copper on F.Cu: not part of any figure"])


class Transitions(CoverageTest):
    def test_nearest_barrel_joining_both_references(self):
        t = self.transition(board(), spec(*S_ITEMS))
        self.assertEqual((t["id"], t["state"], t["layers"], t["reference_layers"], t["reference_nets"]),
                         (S_VIA, "joined", ["F.Cu", "B.Cu"], ["In1.Cu", "In2.Cu"], [["GND"], ["GND"]]))
        self.assertEqual(t["barrel"], {"kind": "vias", "id": GND_VIA})
        self.assertAlmostEqual(t["distance_mm"], math.sqrt(10))

    def test_plated_pads_are_barrels(self):
        g = board()
        copper = {l: [rect(31.5, 4.5, 32.5, 5.5, holes=[ring(31.8, 4.8, 32.2, 5.2)])] for l in LAYERS}
        g["pads"] = [pad(100, J1, "1", "GND", (32, 5), copper, kind="thru_hole",
                         drill={"shape": "circle", "pos": [32, 5], "size": [0.4, 0.4], "rotation": 0})]
        t = self.transition(g, spec(*S_ITEMS))
        self.assertEqual((t["barrel"], t["distance_mm"]), ({"kind": "pads", "id": uid(100)}, 2))

    def test_a_barrel_must_reach_the_references_under_the_route(self):
        for name, vias in (("none", []), ("island", [via(401, "GND", (45, 5), layers=LAYERS)]),
                           ("blind", [{**via(401, "GND", (31, 8), layers=LAYERS[:2]), "kind": "blind_buried"}])):
            with self.subTest(name):
                g = board()
                g["vias"][1:] = vias
                t = self.transition(g, spec(*S_ITEMS))
                self.assertEqual((t["state"], t["distance_mm"], t["barrel"]), ("no_joining_barrel", None, None))

    def test_reference_net_changes(self):
        g = board()
        fills = g["zones"][0]["fills"]
        power = {"In2.Cu": fills["refilled"]["In2.Cu"]}
        fills["refilled"] = {"In1.Cu": fills["refilled"]["In1.Cu"], "In2.Cu": []}
        g["zones"].append(zone(501, "VCC", ["In2.Cu"], rect(0, 0, 50, 20), power))
        t = self.transition(g, spec(*S_ITEMS, nets=("GND", "VCC")))
        self.assertEqual((t["state"], t["reference_nets"], t["distance_mm"]),
                         ("reference_net_changes", [["GND"], ["VCC"]], None))

    def test_same_reference_undeclared_and_single_layer(self):
        t = self.transition(board(), spec(item("S"), item("S", "B.Cu", "In1.Cu")))
        self.assertEqual((t["state"], t["distance_mm"]), ("same_reference", None))
        result = coverage(board(), spec(item("S")))
        t, = result["data"]["transitions"]
        self.assertEqual((t["state"], t["undeclared_layers"], t["distance_mm"]), ("needs_input", ["B.Cu"], None))
        self.assertEqual(len(result["warnings"]), 1)
        g = board()
        g["tracks"].pop(2)
        t = self.transition(g, spec(item("S")))
        self.assertEqual((t["state"], t["layers"]), ("single_layer", ["F.Cu"]))

    def test_another_branch_of_the_net_says_nothing_about_a_barrel(self):
        g = board()
        for layer in ("In1.Cu", "In2.Cu"):  # the plane ends before the tracks at the via of S; a remote branch has it
            g["zones"][0]["fills"]["refilled"][layer] = [rect(0, 0, 12, 20)]
        g["tracks"] = [seg(200, (20, 5), (30, 5), "S", width=0.2), seg(202, (30, 5), (35, 5), "S", "B.Cu", width=0.2),
                       seg(206, (2, 15), (8, 15), "S", width=0.2), seg(207, (2, 15), (8, 15), "S", "B.Cu", width=0.2)]
        g["vias"][1] = via(401, "GND", (3, 8), layers=LAYERS)
        t = self.transition(g, spec(*S_ITEMS))
        self.assertEqual((t["state"], t["distance_mm"], t["reference_nets"]), ("no_reference", None, [[], []]))
        link = rect(7, 4, 21, 16)  # copper of S on both layers joins the branches: the plane is on its route again
        g["zones"].append(zone(501, "S", ["F.Cu", "B.Cu"], link, {"F.Cu": [link], "B.Cu": [rect(7, 4, 32, 16)]}))
        t = self.transition(g, spec(*S_ITEMS))
        self.assertEqual(t["state"], "joined")
        self.assertAlmostEqual(t["distance_mm"], math.sqrt(27 ** 2 + 3 ** 2))

    def test_copper_without_a_track_at_a_barrel_is_not_compared(self):
        patch = rect(28, 3, 38, 7)
        g = board()
        g["zones"].append(zone(501, "S", ["In2.Cu", "B.Cu"], patch, {"B.Cu": [patch], "In2.Cu": [patch]}))
        t = self.transition(g, spec(item("S"), item("S", "B.Cu", "In1.Cu")))
        self.assertEqual((t["state"], t["unmeasured_layers"]), ("same_reference", ["In2.Cu"]))
        g["tracks"].pop(2)
        result = coverage(g, spec(item("S")))
        t, = result["data"]["transitions"]
        self.assertEqual((t["state"], t["layers"], t["unmeasured_layers"]),
                         ("unmeasured", ["F.Cu"], ["In2.Cu", "B.Cu"]))
        self.assertIn("copper without a track on In2.Cu, B.Cu not compared", result["data"]["listing"][1])
        self.assertEqual(len(result["warnings"]), 1)

    def test_no_reference_on_one_side(self):
        g = board()
        g["zones"][0]["fills"]["refilled"]["In2.Cu"] = [rect(0, 0, 20, 20)]
        self.assertEqual(self.transition(g, spec(*S_ITEMS))["state"], "no_reference")


class Envelope(CoverageTest):
    def test_fixed_not_assessed_lines_and_listing(self):
        result = coverage(board(), spec(*S_ITEMS))
        data = result["data"]
        self.assertEqual(result["schema_version"], "kai.pcb-coverage-result/1")
        self.assertEqual(data["not_assessed"], list(NOT_ASSESSED))
        for topic in ("RF performance", "charging safety", "solder joint strength", "real return-current"):
            self.assertEqual(sum(line.startswith(topic) for line in data["not_assessed"]), 1)
        self.assertEqual(len(data["listing"]), 3)
        self.assertIn("uncovered 2.5000 mm in 2 spans, 2.0000 mm beyond 0.6 mm", data["listing"][0])

    def test_invalid_specs_are_refused(self):
        good = spec(*S_ITEMS)
        for path, change in (("/spec", {"extra": 1}), ("/spec/schema", {"schema": "x"}),
                             ("/spec/fills", {"fills": "refill"}),
                             ("/spec/launch_mm", {"launch_mm": -1}), ("/spec/launch_mm", {"launch_mm": None}),
                             ("/spec/launch_mm", {"launch_mm": 10 ** 400}),
                             ("/spec/items", {"items": []}), ("/spec/items/0/nets", {"items": [item("GND")]}),
                             ("/spec/items/0", {"items": [item("S", "F.Cu", "F.Cu")]}),
                             ("/spec/items/0", {"items": [{"nets": ["S"], "layer": "F.Cu"}]}),
                             ("/spec/items/1", {"items": [item("S"), item("S")]})):
            with self.subTest(path=path, change=change), self.assertRaises(ContractError) as caught:
                coverage(board(), {**copy.deepcopy(good), **change})
            self.assertEqual(caught.exception.path, path)
        for missing in good:
            with self.subTest(missing=missing), self.assertRaises(ContractError):
                coverage(board(), {k: v for k, v in good.items() if k != missing})

    def test_unknown_unsupported_and_unavailable_inputs_give_no_data(self):
        def completeness(g, s, **kw):
            result = coverage(g, s, **kw)
            self.assertEqual((result["ok"], result["data"]), (False, None))
            return result["completeness"]
        for bad in (item("NOPE"), item("S", reference="In9.Cu")):
            self.assertEqual(completeness(board(), spec(bad)), "error")
        for kind in ("tracks", "vias", "zones", "pads", "outline"):
            g = board()
            g["unsupported"] = [{"id": None, "kind": kind, "reason": "synthetic"}]
            self.assertEqual(completeness(g, spec(item("S"))), "incomplete", kind)
        g = board()
        g["outline"] = []
        self.assertEqual(completeness(g, spec(item("S"))), "error")
        self.assertEqual(completeness(board(), spec(item("S"), launch=1e300)), "error")
        g = board()
        g["provenance"]["fill_mode"] = "saved"
        for entry in g["vias"]:
            entry["copper_by_fill"]["refilled"] = None
        g["zones"][0]["fills"]["refilled"] = None
        self.assertEqual(completeness(g, spec(item("S"))), "error")
        self.assertEqual(completeness(board(), spec(item("S")), budgets=Budgets(max_pairs=1)), "incomplete")


if __name__ == "__main__":
    unittest.main()
