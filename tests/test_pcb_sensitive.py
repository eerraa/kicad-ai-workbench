"""Proximity, crossings and rails on tiny synthetic geometries; expected values are hand-derived."""
import copy
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai.pcb_contract import ContractError, result_envelope
from kai.pcb_query import Budgets
from kai.pcb_sensitive import crossings, group_crossings, proximity, rails
from kai.pcb_snapshot import Snapshot
from test_pcb_query import rect, seg, uid, zone

DP, DM, RF = uid(0x41), uid(0x42), uid(0x43)
SIG5, PWRD, STUB, PWRB, GNDF, S1, S2, RAILT = (uid(n) for n in (0x51, 0x52, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58))
GZ, PZ = uid(0x61), uid(0x62)
# A declared example policy (no authority): B.Cu sensitive under F.Cu aggressors, copper overlap sites merged
# per aggressor track within 0.6 mm (Chebyshev) after rounding to 0.1 mm.
B_UNDER_F_06 = {"method": "overlap", "directions": [["B.Cu", "F.Cu"]], "scope": "aggressor_track",
                "distance_mm": 0.6, "metric": "chebyshev", "quantum_mm": 0.1}
SPEC = {"groups": [{"name": "USB", "nets": ["DP", "DM"]}, {"name": "RF", "nets": ["RF"]}],
        "layers": ["F.Cu", "B.Cu"], "exclude_nets": ["GND"]}
RAILS = {"fills": "refilled", "method": "overlap", "layers": ["B.Cu"], "reference_nets": ["GND"],
         "pairs": [["DP", "DM"]], "pair_probe_mm": 0.55, "pair_distance_mm": 0.2, "sample_spacing_mm": 0.2,
         "window_mm": 0.5, "gap_mm": 0.5, "min_width_mm": 0.25, "search_mm": 1.0}


def board():
    """USB pair on B.Cu: DP y=0, DM y=0.5 (x 0..20, width 0.2); RF on F.Cu x=30 (y 0..10). F.Cu aggressors:
    SIG x=5 (y -3..3), PWR diagonal (8,-3)-(14,3), SIG stub (18,-0.2)-(18,-2), GND x=16 (excluded); B.Cu
    aggressor PWR y=5 (x 25..35) under RF. GND fill on B.Cu: y -1..-0.4 (x 0..20) and y 0.9..1.2 (x 0..8),
    empty when saved."""
    gnd = zone(0x61, "GND", ["B.Cu"], rect(-1, -2, 21, 2),
               {"B.Cu": [rect(0, -1, 20, -0.4), rect(0, 0.9, 8, 1.2)]})
    gnd["fills"]["saved"] = {"B.Cu": []}
    return {
        "schema": "kai.pcb-geometry/1",
        "provenance": {"input_hashes": {"board": "e" * 64, "project": None, "rules": None},
                       "kicad_version": "synthetic", "tolerance": 0.001, "fill_mode": "both", "simulated_removals": []},
        "units": "mm", "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
        "layers": ["F.Cu", "B.Cu"], "nets": ["", "DM", "DP", "GND", "PWR", "RF", "SIG"],
        "outline": [rect(-5, -5, 40, 15)], "footprints": [], "pads": [], "non_copper_pads": [],
        "tracks": [seg(0x41, (0, 0), (20, 0), "DP", "B.Cu", 0.2), seg(0x42, (0, 0.5), (20, 0.5), "DM", "B.Cu", 0.2),
                   seg(0x43, (30, 0), (30, 10), "RF", "F.Cu", 0.3),
                   seg(0x51, (5, -3), (5, 3), "SIG"), seg(0x52, (8, -3), (14, 3), "PWR"),
                   seg(0x53, (18, -0.2), (18, -2), "SIG"), seg(0x54, (25, 5), (35, 5), "PWR", "B.Cu"),
                   seg(0x55, (16, -3), (16, 3), "GND")],
        "vias": [], "zones": [gnd], "copper_graphics": [], "unsupported": []}


def crossed(g=None, **kw):
    return crossings(board() if g is None else g, SPEC, **kw)


def refusal(result):
    return result["completeness"], (result["errors"][0]["path"] if result["errors"] else None)


class Crossings(unittest.TestCase):
    def test_raw_events_both_directions_and_methods(self):
        data = crossed()["data"]
        got = [(e["sensitive"]["id"], e["aggressor"]["id"], [s["pos"] for s in e["centreline"]],
                [round(s["angle_deg"], 6) for s in e["overlap"]]) for e in data["events"]]
        self.assertEqual(got, [(DP, SIG5, [[5.0, 0.0]], [90.0]), (DP, PWRD, [[11.0, 0.0]], [45.0]),
                               (DP, STUB, [], [90.0]),  # copper overlap without centreline intersection
                               (DM, SIG5, [[5.0, 0.5]], [90.0]), (DM, PWRD, [[11.5, 0.5]], [45.0]),
                               (RF, PWRB, [[30.0, 5.0]], [90.0])])
        self.assertEqual(data["counts"]["by_direction"], {"B.Cu/F.Cu": 5, "F.Cu/B.Cu": 1})
        self.assertEqual((data["counts"]["centreline"], data["counts"]["overlap"], data["grouping"]), (5, 6, None))
        self.assertEqual(data["events"][2]["overlap"][0]["pos"], [18.0, -0.2])

    def test_declared_grouping_policies(self):
        grouped = crossed(grouping=B_UNDER_F_06)["data"]["grouping"]
        self.assertEqual(grouped["counts"], {"USB": {"passes": 3, "aggressor_nets": ["PWR", "SIG"]}})
        self.assertEqual([(p["aggressor"], p["sites"]) for p in grouped["passes"]], [(SIG5, 2), (PWRD, 2), (STUB, 1)])
        both = dict(B_UNDER_F_06, directions=[["B.Cu", "F.Cu"], ["F.Cu", "B.Cu"]], metric="euclidean",
                    quantum_mm=None)
        counts = crossed(grouping=both)["data"]["grouping"]["counts"]
        # The diagonal's two sites lie sqrt(0.5) = 0.707 mm apart: two passes under the euclidean metric.
        self.assertEqual((counts["USB"]["passes"], counts["RF"]["passes"]), (4, 1))
        events = crossed()["data"]["events"]
        self.assertEqual(group_crossings(events, B_UNDER_F_06)["counts"]["USB"]["passes"], 3)
        for bad in (dict(B_UNDER_F_06, method="nearest"), dict(B_UNDER_F_06, extra=1),
                    {k: v for k, v in B_UNDER_F_06.items() if k != "quantum_mm"}):
            with self.assertRaises(ContractError):
                crossed(grouping=bad)

    def test_spec_refusals(self):
        for spec, path in ((dict(SPEC, exclude_nets=["NOPE"]), "/parameters/spec"),
                           (dict(SPEC, layers=["F.Cu"]), "/spec/layers"),
                           (dict(SPEC, extra=1), "/spec")):
            result = crossings(board(), spec)
            self.assertEqual((result["completeness"], result["errors"][0]["path"]), ("error", path))
        g = board()
        g["unsupported"].append({"id": None, "kind": "tracks", "reason": "unsupported KiCad track class"})
        self.assertEqual(crossed(g)["completeness"], "incomplete")
        self.assertEqual(crossed(budgets=Budgets(max_pairs=2))["completeness"], "incomplete")


class Rails(unittest.TestCase):
    def test_rails_per_side_after_refill(self):
        data = rails(board(), crossed(), RAILS)["data"]
        sites = {(s["event"], s["site"]): s for s in data["sites"]}
        self.assertEqual(sorted(sites), [(0, 0), (1, 0), (2, 0), (3, 0), (4, 0)])  # RF (F.Cu) not listed
        dp, dm = (m["sides"] for m in sites[(0, 0)]["members"])  # SIG at x = 5: DP sensitive, DM partner
        self.assertEqual((dp["+"]["status"], dp["-"]["status"], dp["-"]["judged"]), ("inner", "rail", 5))
        self.assertAlmostEqual(dp["-"]["min_gap_mm"], 0.3)
        self.assertAlmostEqual(dp["-"]["min_width_mm"], 0.6)
        self.assertEqual(dp["-"]["copper"], [{"kind": "zones", "id": GZ, "layer": "B.Cu", "polygon": 0}])
        self.assertEqual((dm["+"]["status"], dm["+"]["present_at_every_sample"], dm["+"]["meets_min_width"],
                          dm["+"]["copper"][0]["polygon"]), ("rail", True, True, 1))
        self.assertAlmostEqual(dm["+"]["min_width_mm"], 0.3)
        self.assertEqual(sites[(4, 0)]["members"][0]["sides"]["+"]["status"], "none")  # no GND by DM at x = 11.5
        narrow = rails(board(), crossed(), dict(RAILS, min_width_mm=0.4))["data"]["summary"]
        self.assertEqual(narrow["exterior_ok"], 0)  # DM's 0.3 mm rail at x = 5 is judged at both SIG sites
        saved = rails(board(), crossed(), dict(RAILS, fills="saved"))["data"]["summary"]
        self.assertEqual(saved["exterior_ok"], 0)

    def test_track_rail_identity(self):
        g = board()
        g["tracks"].append(seg(0x58, (10, 1.0), (13, 1.0), "GND", "B.Cu", 0.4))
        sites = {(s["event"], s["site"]): s for s in rails(g, crossed(g), RAILS)["data"]["sites"]}
        side = sites[(4, 0)]["members"][0]["sides"]["+"]
        self.assertEqual((side["status"], side["copper"]), ("rail", [{"kind": "tracks", "id": RAILT, "layer": "B.Cu",
                                                                      "polygon": None}]))
        self.assertAlmostEqual(side["min_gap_mm"], 0.2)
        self.assertAlmostEqual(side["min_width_mm"], 0.4)

    def test_rails_refusals(self):
        other = board()
        other["provenance"]["input_hashes"]["board"] = "f" * 64
        result = rails(other, crossed(), RAILS)
        self.assertEqual(result["errors"][0]["path"], "/crossings/input_hashes")
        for spec, path in ((dict(RAILS, search_mm=0.7), "/spec/search_mm"),
                           (dict(RAILS, pairs=[["DP", "DP"]]), "/spec/pairs"),
                           ({k: v for k, v in RAILS.items() if k != "gap_mm"}, "/spec")):
            self.assertEqual(rails(board(), crossed(), spec)["errors"][0]["path"], path)
        refused = crossed(budgets=Budgets(max_pairs=2))
        self.assertEqual(rails(board(), refused, RAILS)["errors"][0]["path"], "/crossings")

    def test_partner_exterior_at_single_member_crossing(self):
        # Regression: the stub overlaps DP only (event 2, x = 18), yet DM's exterior (+, y > 0.5) is judged
        # too: no GND there (the fill beside DM ends at x = 8), as at the diagonal's sites (x = 11, 11.5).
        data = rails(board(), crossed(), RAILS)["data"]
        self.assertEqual([s["exterior_ok"] for s in data["sites"]], [True, False, False, True, False])
        stub = data["sites"][2]
        self.assertEqual([(m["net"], m["role"], m["anchor"]) for m in stub["members"]],
                         [("DP", "sensitive", [18.0, 0.0]), ("DM", "partner", [18.0, 0.5])])
        dm = stub["members"][1]["sides"]
        self.assertEqual((dm["+"]["status"], dm["+"]["judged"], dm["-"]["status"]), ("none", 5, "inner"))
        self.assertEqual(data["summary"], {"sites": 5, "exterior_ok": 2, "failing": [[1, 0], [2, 0], [4, 0]]})

    def test_rails_bound_to_the_crossings_geometry(self):
        # Regression: the same board hash and tolerance in another geometry state (the GND fill beside DM
        # gone after refill) is refused, and so is an event whose track reference differs from the geometry.
        state = board()
        state["zones"][0]["fills"]["refilled"]["B.Cu"].pop()
        self.assertEqual(refusal(rails(state, crossed(), RAILS)), ("error", "/crossings/data/geometry_sha256"))
        self.assertTrue(rails(state, crossed(state), RAILS)["ok"])
        for role, index in (("aggressor", 2), ("sensitive", 0)):
            tampered = crossed()
            tampered["data"]["events"][index][role]["width"] = 0.3
            self.assertEqual(refusal(rails(board(), tampered, RAILS)),
                             ("error", f"/crossings/data/events/{index}/{role}"))


class BudgetsBeforeAllocation(unittest.TestCase):
    def test_budgets_charged_before_allocation(self):
        # Regression: a sample spacing below the extraction tolerance (0.001) or wider than the window's span
        # (2 * window_mm = 1.0) is refused before any sample exists.
        for spacing in (0.0005, 1.01):
            self.assertEqual(refusal(rails(board(), crossed(), dict(RAILS, sample_spacing_mm=spacing))),
                             ("error", "/spec/sample_spacing_mm"))
        # The crossing search charges 4 + 3 (DP, DM: candidates + 1) + 2 (RF) = 9 pairs; grouping compares the
        # second site of SIG and of the diagonal PWR with their first pass: 2 more.
        self.assertTrue(crossed(budgets=Budgets(max_pairs=9))["ok"])
        self.assertEqual(refusal(crossed(grouping=B_UNDER_F_06, budgets=Budgets(max_pairs=10))),
                         ("incomplete", "/budgets"))
        self.assertTrue(crossed(grouping=B_UNDER_F_06, budgets=Budgets(max_pairs=11))["ok"])
        # Input sizes are checked before P4's diff or the loader reads them: proximity's base path, a Snapshot.
        groups = {"groups": [{"name": "USB", "nets": ["DP", "DM"], "layers": ["B.Cu"], "exposure_mm": 1.0}]}
        small = Budgets(max_input_bytes=1000)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "geometry.json")
            path.write_text(json.dumps(board()), encoding="utf-8")
            self.assertEqual(refusal(proximity(path, board(), groups, base_fills="refilled", new_fills="refilled",
                                               budgets=small)), ("incomplete", "/budgets"))
            envelope = result_envelope(schema_version="kai.pcb-geometry/1", model_version="m", tool_version="t",
                                       input_hashes=board()["provenance"]["input_hashes"], parameters={},
                                       elapsed_s=0, data=board())
            snapshot = Snapshot(Path(folder), envelope, path)
            self.assertTrue(crossings(snapshot, SPEC)["ok"])
            self.assertEqual(refusal(crossings(snapshot, SPEC, budgets=small)), ("incomplete", "/budgets"))


class Proximity(unittest.TestCase):
    def test_added_modified_and_fill_only_copper(self):
        base = board()
        base["tracks"].append(seg(0x56, (0, 3), (20, 3), "SIG", "B.Cu"))
        base["zones"].append(zone(0x62, "PWR", ["B.Cu"], rect(-1, 1.8, 21, 6), {"B.Cu": [rect(0, 2, 20, 5)]}))
        base["zones"][1]["fills"]["saved"] = {"B.Cu": [rect(0, 3.5, 20, 5)]}
        new = copy.deepcopy(base)
        new["tracks"][-1].update(start=[10, 1.5], end=[30, 1.5], length=20)  # moved closer, same UUID
        new["tracks"].append(seg(0x57, (0, -1), (5, -1), "SIG", "B.Cu"))
        groups = {"groups": [{"name": "USB", "nets": ["DP", "DM"], "layers": ["B.Cu"], "exposure_mm": 1.0}]}
        result = proximity(base, new, groups, base_fills="saved", new_fills="refilled")
        self.assertTrue(result["ok"])
        got = [(e["class"], e["id"], round(e["gap_mm"], 9)) for e in result["data"]["entries"]]
        # The GND fill is refilled too (empty when saved): 0.3 mm from DP's edge.
        self.assertEqual(got, [("added", S2, 0.775), ("modified", S1, 0.775), ("fill_only", GZ, 0.3),
                               ("fill_only", PZ, 1.4)])
        entries = result["data"]["entries"]
        self.assertAlmostEqual(entries[0]["exposure_mm"], 5.0, delta=0.005)
        # S1 runs 0.9 mm from DM's copper to x = 20, then within 1.125 of DM's round end to 20 + sqrt(1.225^2 - 1).
        self.assertAlmostEqual(entries[1]["exposure_mm"], 10 + math.sqrt(1.225 ** 2 - 1), delta=0.005)
        self.assertEqual(entries[3]["exposure_mm"], None)
        self.assertEqual(result["data"]["summary"][0]["within"], 3)
        bad = {"groups": [{"name": "USB", "nets": ["NOPE"], "layers": ["B.Cu"], "exposure_mm": 1.0}]}
        self.assertEqual(proximity(base, new, bad, base_fills="saved", new_fills="refilled")["completeness"], "error")


if __name__ == "__main__":
    unittest.main()
