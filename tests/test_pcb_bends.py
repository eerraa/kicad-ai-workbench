"""Bends on changed copper (P4 selection) in tiny synthetic geometries; expected values are hand-derived."""
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai.pcb_bends import bends
from kai.pcb_contract import ContractError
from test_pcb_query import R2, arc, rect, seg, uid

B = {i: uid(0x10 + i) for i in range(1, 8)}
N = {i: uid(0x20 + i) for i in range(1, 7)}
B3R = uid(0x30)


def base():
    tracks = [seg(0x11, (0, 0), (10, 0), "N"), seg(0x12, (22, 0), (30, 0), "N"), seg(0x13, (40, 0), (45, 0), "N"),
              seg(0x14, (42, 0), (47, 0), "N"), seg(0x15, (50, 0), (60, 0), "N"), seg(0x16, (70, 0), (75, 0), "N"),
              seg(0x17, (75, 3), (80, 3), "N")]
    return {
        "schema": "kai.pcb-geometry/1",
        "provenance": {"input_hashes": {"board": "d" * 64, "project": None, "rules": None},
                       "kicad_version": "synthetic", "tolerance": 0.001, "fill_mode": "both", "simulated_removals": []},
        "units": "mm", "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
        "layers": ["F.Cu", "B.Cu"], "nets": ["", "N"], "outline": [rect(-5, -5, 100, 20)],
        "footprints": [], "pads": [], "tracks": tracks, "vias": [], "zones": [], "copper_graphics": [],
        "non_copper_pads": [], "unsupported": []}


def new():
    """Adds N1 (10,0)-(10,5), N2 (10,5)-(15,10), N3 (15,10)-(5,10), N4 (5,10)-(12,10), N5 (20,0)-(25,0) and the
    quarter arc N6 from (60,0) about (60,1) to (61,1), tangent to B5; B6 now ends at (75,3) on B7; B3 is
    re-identified reversed as B3R (same copper)."""
    g = base()
    b6 = next(t for t in g["tracks"] if t["id"] == B[6])
    b6.update(end=[75, 3], length=math.sqrt(34))
    g["tracks"] = [t for t in g["tracks"] if t["id"] != B[3]] + [
        seg(0x30, (45, 0), (40, 0), "N"),
        seg(0x21, (10, 0), (10, 5), "N"), seg(0x22, (10, 5), (15, 10), "N"), seg(0x23, (15, 10), (5, 10), "N"),
        seg(0x24, (5, 10), (12, 10), "N"), seg(0x25, (20, 0), (25, 0), "N"),
        arc(0x26, (60, 0), (60 + R2, 1 - R2), (61, 1), math.pi / 2, net="N")]
    return g


def run(b=None, n=None, **kw):
    return bends(base() if b is None else b, new() if n is None else n, base_fills="refilled",
                 new_fills="refilled", **kw)


def pairs(entries):
    return [(sorted(e["tracks"]), round(e["turn_deg"], 4)) for e in entries]


class Classes(unittest.TestCase):
    def test_changed_tracks_come_from_p4(self):
        data = run()["data"]
        self.assertEqual(data["changed_tracks"], sorted([B[6]] + list(N.values())))  # B3R is reidentified

    def test_corners_fold_backs_and_reversals(self):
        data = run()["data"]
        # (10,0): 90 degrees; (10,5): 45 degrees; (75,3): atan(3/5) = 30.9638 degrees.
        self.assertEqual(pairs(data["corners"]), [(sorted([B[1], N[1]]), 90.0), (sorted([N[1], N[2]]), 45.0),
                                                  (sorted([B[6], B[7]]), 30.9638)])
        self.assertEqual(pairs(data["fold_backs"]), [(sorted([N[2], N[3]]), 135.0)])  # interior 45 degrees
        self.assertEqual(pairs(data["reversals"]), [(sorted([N[3], N[4]]), 180.0)])
        self.assertEqual(data["reversals"][0]["pos"], [5.0, 10.0])
        self.assertEqual(data["counts"], {"corners": 3, "reversals": 1, "fold_backs": 1, "collinear_overlaps": 2})

    def test_arc_continues_by_its_tangent(self):
        data = run()["data"]
        self.assertFalse(any(N[6] in e["tracks"] for k in ("corners", "fold_backs", "reversals") for e in data[k]))

    def test_collinear_overlaps_involve_changed_copper(self):
        data = run()["data"]
        self.assertEqual([(e["tracks"], e["overlap_mm"], e["direction"]) for e in data["collinear_overlaps"]],
                         [([B[2], N[5]], 3.0, "same"), ([N[3], N[4]], 7.0, "opposite")])
        widened = new()
        next(t for t in widened["tracks"] if t["id"] == B[4])["width"] = 0.3  # modified in place
        overlaps = run(n=widened)["data"]["collinear_overlaps"]
        self.assertEqual([(e["tracks"], e["changed"], e["overlap_mm"], e["direction"]) for e in overlaps][1],
                         ([B[4], B3R], [B[4]], 3.0, "opposite"))

    def test_jogs_and_style_reuse_style_py(self):
        data = run(style={"angle": 90})["data"]
        self.assertEqual(data["jogs"], {"N": {"base": 0, "new": 6}})  # five joints plus the arc
        self.assertEqual(data["style"]["by_kind"], {"arc_not_fillet": 1, "segment_off_angle": 2})
        self.assertEqual(sorted(v["id"] for v in data["style"]["violations"]), sorted([B[6], N[2], N[6]]))


class Envelope(unittest.TestCase):
    def test_envelope_and_refusals(self):
        result = run()
        self.assertTrue(result["ok"])
        self.assertEqual(result["schema_version"], "kai.pcb-bends/1")
        self.assertEqual((result["input_hashes"]["base/board"], result["data"]["tolerance"]), ("d" * 64, 0.001))
        n = new()
        n["unsupported"].append({"id": None, "kind": "tracks", "reason": "unsupported KiCad track class"})
        self.assertEqual((run(n=n)["completeness"], run(n=n)["data"]), ("incomplete", None))
        other = new()
        other["provenance"]["tolerance"] = 0.002
        self.assertEqual(run(n=other)["completeness"], "error")
        for kw in (dict(style={"angle": 30}), dict(base_fills="both")):
            with self.assertRaises(ContractError):
                bends(base(), new(), **{"base_fills": "saved", "new_fills": "saved", **kw})


if __name__ == "__main__":
    unittest.main()
