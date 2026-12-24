"""Exact window queries on a tiny synthetic geometry; expected values are hand-derived.

geometry() is also the base fixture of the P3/P5/P6 tests (test_pcb_render, test_pcb_connectivity, ...).
"""
import copy
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai.pcb_contract import ContractError, result_envelope
from kai.pcb_query import Budgets, query

TOL = 0.001
R2 = math.sqrt(2) / 2
COMMON = {"locked": False, "group": None}
U1, SW1, D1 = "00000000-0000-0000-0000-000000000101", "00000000-0000-0000-0000-000000000102", \
    "00000000-0000-0000-0000-000000000103"
ODD = 'A<&>"B'


def uid(n):
    return f"00000000-0000-0000-0000-{n:012x}"


def rect(x0, y0, x1, y1, holes=()):
    return {"outer": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]], "holes": [list(h) for h in holes]}


def ring(x0, y0, x1, y1):
    return rect(x0, y0, x1, y1)["outer"]


def states(copper):
    return {"saved": copy.deepcopy(copper), "refilled": copy.deepcopy(copper)}


def seg(n, start, end, net, layer="F.Cu", width=0.25):
    return {"id": uid(n), "kind": "segment", "net": net, "layer": layer, "start": list(start), "end": list(end),
            "width": width, "length": math.dist(start, end), **COMMON}


def arc(n, start, mid, end, length, net="SIG", layer="F.Cu", width=0.25):
    return {"id": uid(n), "kind": "arc", "net": net, "layer": layer, "start": list(start), "mid": list(mid),
            "end": list(end), "width": width, "length": length, **COMMON}


def pad(n, fp, number, net, pos, copper, *, kind="smd", drill=None):
    plated = kind == "thru_hole"
    return {"id": uid(n), "footprint": fp, "number": number, "net": net, "pos": list(pos), "rotation": 0,
            "kind": kind, "plated": plated, "layers": list(copper), "copper": copy.deepcopy(copper),
            "copper_by_fill": states(copper), "drill": drill, "clearance": {"pad": None, "footprint": None},
            **COMMON}


def via(n, net, pos, *, diameter=0.6, drill=0.3, layers=("F.Cu", "B.Cu")):
    x, y = pos
    r, h = diameter / 2, drill / 2
    copper = {l: [rect(x - r, y - r, x + r, y + r, holes=[ring(x - h, y - h, x + h, y + h)])] for l in layers}
    return {"id": uid(n), "net": net, "pos": list(pos), "kind": "through", "layers": list(layers),
            "diameter": diameter, "drill": drill, "copper": copy.deepcopy(copper), "copper_by_fill": states(copper),
            **COMMON}


def zone(n, net, layers, outline, fill, *, footprint=None, rule_area=False):
    return {"id": uid(n), "footprint": footprint, "net": net, "layers": list(layers), "outline": [outline],
            "rule_area": rule_area, "rules": dict.fromkeys(("tracks", "vias", "pads", "copperpour", "footprints"),
                                                           False),
            "fills": states(fill), **COMMON}


def footprint(fid, ref, pos, side, courtyard):
    layer = "F.CrtYd" if side == "F" else "B.CrtYd"
    return {"id": fid, "ref": ref, "pos": list(pos), "rotation": 0, "side": side,
            "courtyards": {layer: [courtyard]},
            "reference_text": {"pos": [pos[0], pos[1] - 2], "rotation": 0, "layer": "F.SilkS"}, **COMMON}


def geometry():
    """U1 (F, pads 1 SIG and 2 VCC through-hole), SW1 (B, pad 1 GND), D1 (F, no pads); tracks T1 SIG 3-4-5
    (10,10)-(13,14), A1 SIG quarter arc r=1 about (15,25) from (16,25) via 45 degrees to (15,26), T2 GND B.Cu
    (10,20)-(10,23); via V1 GND at (20,20); zone Z1 GND F.Cu 30..40 with a fill holed at 34..36; GND copper
    graphic 1..3 x 40..42; a paste-only pad of U1 at (9,9); board outline 0..50 with a cut-out 42..48 x 2..8."""
    fill = {"F.Cu": [rect(30.5, 30.5, 39.5, 39.5, holes=[ring(34, 34, 36, 36)])]}
    th = {l: [rect(6.6, 4.6, 7.4, 5.4, holes=[ring(6.8, 4.8, 7.2, 5.2)])] for l in ("F.Cu", "B.Cu")}
    return {
        "schema": "kai.pcb-geometry/1",
        "provenance": {"input_hashes": {"board": "a" * 64, "project": None, "rules": None},
                       "kicad_version": "synthetic", "tolerance": TOL, "fill_mode": "both",
                       "simulated_removals": []},
        "units": "mm", "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
        "layers": ["F.Cu", "B.Cu"], "nets": ["", "GND", "SIG", "VCC", ODD],
        "outline": [rect(0, 0, 50, 50, holes=[ring(42, 2, 48, 8)])],
        "footprints": [footprint(U1, "U1", (5, 5), "F", rect(3, 3, 8, 7)),
                       footprint(SW1, "SW1", (25, 5), "B", rect(24, 4, 26, 6)),
                       footprint(D1, "D1", (45, 20), "F", rect(44, 19, 46, 21))],
        "pads": [pad(2, U1, "1", "SIG", (5, 5), {"F.Cu": [rect(4.5, 4.5, 5.5, 5.5)]}),
                 pad(4, U1, "2", "VCC", (7, 5), th, kind="thru_hole",
                     drill={"shape": "circle", "pos": [7, 5], "size": [0.4, 0.4], "rotation": 0}),
                 pad(5, SW1, "1", "GND", (25, 5), {"B.Cu": [rect(24.5, 4.5, 25.5, 5.5)]})],
        "non_copper_pads": [{"id": uid(3), "footprint": U1, "number": "", "net": "", "pos": [9, 9], "rotation": 0,
                             "kind": "smd", "plated": False, "layers": [], "copper": {}, "drill": None,
                             "clearance": {"pad": None, "footprint": None}, "technical_layers": ["F.Paste"],
                             **COMMON}],
        "tracks": [seg(40, (10, 10), (13, 14), "SIG"),
                   arc(41, (16, 25), (15 + R2, 25 + R2), (15, 26), math.pi / 2),
                   seg(42, (10, 20), (10, 23), "GND", "B.Cu")],
        "vias": [via(10, "GND", (20, 20))],
        "zones": [zone(20, "GND", ["F.Cu"], rect(30, 30, 40, 40), fill)],
        "copper_graphics": [{"id": uid(30), "footprint": None, "kind": "shape", "layer": "F.Cu", "net": "GND",
                             "polygons": [rect(1, 40, 3, 42)], **COMMON}],
        "unsupported": [],
    }


def ids(result, kind=None):
    return [i["id"] for i in result["data"]["items"] if kind is None or i["kind"] == kind]


def q(g=None, **kw):
    kw.setdefault("fills", "refilled")
    return query(geometry() if g is None else g, **kw)


class Window(unittest.TestCase):
    def test_courtyard_layers_filter_window_and_return_polygons(self):
        g = geometry()
        g["footprints"][0]["courtyards"]["B.CrtYd"] = [rect(40, 40, 41, 41)]
        result = query(g, fills="saved", layers=["F.CrtYd"], window=[3, 3, 4, 4])
        self.assertTrue(result["ok"], result["errors"])
        item, = result["data"]["items"]
        self.assertEqual(item["id"], U1)
        self.assertEqual(item["layers"], ["F.CrtYd"])
        self.assertEqual(item["courtyards"], {"F.CrtYd": [rect(3, 3, 8, 7)]})
        result = query(g, fills="saved", layers=["F.CrtYd"], window=[40, 40, 41, 41])
        self.assertEqual(result["data"]["items"], [])
        result = query(g, fills="saved", layers=["F.CrtYd"], kinds=["tracks", "pads", "vias", "zones"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["items"], [])

    def test_segment_between_its_ends_is_found_without_sampling(self):
        # T1 passes (11.65, 12.2) at t=0.55; the nearest 11-point samples (t=0.5, 0.6) are 0.18 mm from
        # this 0.1 mm window, more than half the 0.25 mm width.
        self.assertEqual(ids(q(window=[11.6, 12.15, 11.7, 12.25])), [uid(40)])

    def test_segment_boundary_is_width_over_two(self):
        # The window corner lies 0.13 (miss) or 0.12 mm (hit) off T1's centreline along its normal (4,-3)/5.
        for offset, expected in ((0.13, []), (0.12, [uid(40)])):
            x, y = 11.65 + 0.8 * offset, 12.2 - 0.6 * offset
            self.assertEqual(ids(q(window=[x, 11.0, 12.5, y])), expected, offset)

    def test_arc_by_true_geometry(self):
        # The arc bulges to (15.7071, 25.7071), 0.354 mm off its chord x + y = 41; a corner at radius
        # 1.124 on 45 degrees is 0.124 mm from it (hit), at radius 1.126 0.126 mm (miss).
        for radius, expected in ((1.124, [uid(41)]), (1.126, [])):
            c = radius * R2
            self.assertEqual(ids(q(window=[15 + c, 25 + c, 16.5, 26.5])), expected, radius)
        # The arc's own circle passes (14.29, 24.29) at 225 degrees, outside the arc's 0..90 degrees.
        self.assertEqual(ids(q(window=[14.2, 24.2, 14.4, 24.4])), [])

    def test_polygon_hole_and_fill_layers(self):
        inside_hole = q(window=[34.5, 34.5, 35.5, 35.5])["data"]["items"]
        self.assertEqual([(i["id"], i["layers"], i["fill_layers"]) for i in inside_hole], [(uid(20), ["F.Cu"], [])])
        on_fill = q(window=[33, 33, 33.5, 33.5])["data"]["items"]
        self.assertEqual([(i["id"], i["fill_layers"]) for i in on_fill], [(uid(20), ["F.Cu"])])

    def test_via_ring_and_touching_counts(self):
        # The via ring spans 19.7..20.3; a window touching its edge at x = 20.3 meets it (closed box).
        self.assertEqual(ids(q(window=[20.3, 19, 21, 21])), [uid(10)])
        self.assertEqual(ids(q(window=[20.31, 19, 21, 21])), [])

    def test_footprints_and_non_copper_pads(self):
        # U1 by its courtyard only (window clear of its anchor and pads), the paste pad by its anchor.
        self.assertEqual(ids(q(window=[3, 6.5, 3.5, 7])), [U1])
        result = q(window=[8.9, 8.9, 9.1, 9.1])
        self.assertEqual([(i["kind"], i["layers"]) for i in result["data"]["items"]], [("non_copper_pads", [])])
        self.assertEqual(ids(q(window=[8.9, 8.9, 9.1, 9.1], layers=["F.Cu"])), [])  # never copper


class Filters(unittest.TestCase):
    def test_no_hidden_reference_filter(self):
        self.assertEqual(ids(q(kinds=["footprints"])), sorted([U1, SW1, D1]))

    def test_nets_exclude_refs_kinds_layers(self):
        self.assertEqual(ids(q(nets=["GND"])), [SW1, uid(5), uid(42), uid(10), uid(20), uid(30)])
        self.assertNotIn(uid(42), ids(q(exclude_nets=["GND"])))
        self.assertIn(U1, ids(q(exclude_nets=["GND"])))  # net filters do not apply to footprints
        self.assertEqual(ids(q(refs=["SW1"])), [SW1, uid(5)])
        self.assertEqual(ids(q(refs=["U1"], kinds=["pads", "non_copper_pads"])), [uid(2), uid(4), uid(3)])
        self.assertEqual(ids(q(layers=["B.Cu"])), [SW1, uid(4), uid(5), uid(42), uid(10)])

    def test_fill_state_selects_pad_copper(self):
        g = geometry()
        g["pads"][1]["copper_by_fill"]["saved"]["B.Cu"] = []  # unflashed in the saved state
        self.assertEqual(q(g, fills="saved", layers=["B.Cu"], kinds=["pads"])["data"]["items"][0]["id"], uid(5))
        refilled = q(g, fills="refilled", layers=["B.Cu"], kinds=["pads"])
        self.assertEqual(ids(refilled), [uid(4), uid(5)])
        g["pads"][1]["copper_by_fill"]["saved"] = None
        g["provenance"]["fill_mode"] = "refill"
        for z in g["zones"]:
            z["fills"]["saved"] = None
        self.assertEqual(q(g, fills="saved")["errors"][0]["path"], "/geometry/pads/1/copper_by_fill/saved")

    def test_unknown_filter_values_refused(self):
        for kw, path in ((dict(nets=["NOPE"]), "/parameters/nets"), (dict(refs=["U9"]), "/parameters/refs"),
                         (dict(layers=["In1.Cu"]), "/parameters/layers")):
            result = q(**kw)
            self.assertEqual((result["ok"], result["completeness"], result["errors"][0]["path"]),
                             (False, "error", path))


class Envelope(unittest.TestCase):
    def test_envelope_fields_and_listing(self):
        result = q(window=[9.5, 9.5, 14, 15])
        self.assertTrue(result["ok"])
        self.assertEqual(result["schema_version"], "kai.pcb-query/1")
        self.assertEqual(result["input_hashes"]["geometry/board"], "a" * 64)
        self.assertEqual(set(result["parameters"]), {"fills", "window", "layers", "nets", "exclude_nets", "refs",
                                                     "kinds", "budgets"})
        data = result["data"]
        self.assertEqual((data["tolerance"], data["counts"]["tracks"], len(data["listing"])), (TOL, 1, 1))
        self.assertIn("len=5.0000", data["listing"][0])
        self.assertAlmostEqual(q(kinds=["tracks"])["data"]["items"][1]["length"], math.pi / 2)

    def test_unsupported_used_kind_and_incomplete_envelope_refused(self):
        g = geometry()
        g["unsupported"].append({"id": None, "kind": "pads", "reason": "custom primitive"})
        self.assertTrue(q(g, kinds=["tracks"])["ok"])
        result = q(g)
        self.assertEqual((result["ok"], result["completeness"], result["data"]), (False, "incomplete", None))
        partial = result_envelope(schema_version="kai.pcb-geometry/1", model_version="m", tool_version="t",
                                  input_hashes={"board": "a" * 64}, parameters={}, elapsed_s=0, data=geometry(),
                                  completeness="incomplete")
        self.assertEqual(q(partial)["completeness"], "incomplete")

    def test_footprint_selection_through_pads_requires_pads(self):
        # Regression: footprints matched by a window or by nets consume their pads' copper and nets.
        g = geometry()
        g["unsupported"].append({"id": None, "kind": "pads", "reason": "unsupported physical pad type"})
        for kw in (dict(window=[3, 6.5, 3.5, 7]), dict(nets=["GND"])):
            self.assertEqual(q(g, kinds=["footprints"], **kw)["completeness"], "incomplete", kw)
        self.assertTrue(q(g, kinds=["footprints"])["ok"])

    def test_invalid_parameters_raise_and_budget_refuses(self):
        for kw in (dict(fills="both"), dict(window=[1, 1, 1, 2]), dict(nets="GND"), dict(kinds=["outline"]),
                   dict(nets=["GND"], exclude_nets=["GND"]), dict(budgets=Budgets(timeout_s=0))):
            with self.assertRaises(ContractError, msg=kw):
                q(**kw)
        result = q(budgets=Budgets(timeout_s=1e-9))
        self.assertEqual((result["ok"], result["completeness"], result["data"]), (False, "timed_out", None))


if __name__ == "__main__":
    unittest.main()
