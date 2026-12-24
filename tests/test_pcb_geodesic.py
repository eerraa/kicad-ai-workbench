"""Synthetic graph invariants, hand-derived independently of the solver."""
import copy
from dataclasses import replace
import json
import math
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
import os
import subprocess
import threading

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai.pcb_geodesic import (
    BackendError, BudgetExceeded, Budgets, KernelRequest, KernelResult, MODELS,
    PythonBackend, geodesic, _validated_result, _trace, _execute,
)
from kai.pcb_contract import result_envelope
from kai.pcb_snapshot import Snapshot


def uid(n):
    return f"00000000-0000-0000-0000-{n:012x}"


def rect(x0, y0, x1, y1, holes=()):
    return {"outer": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]], "holes": list(holes)}


def geometry():
    return {
        "schema": "kai.pcb-geometry/1",
        "provenance": {"input_hashes": {"board": "a" * 64, "project": None, "rules": None},
                       "kicad_version": "synthetic", "tolerance": .001,
                       "fill_mode": "refill", "simulated_removals": []},
        "units": "mm", "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
        "layers": ["F.Cu", "B.Cu"], "nets": ["GND", "SIG"], "outline": [rect(0, 0, 5, 5)],
        "footprints": [], "pads": [], "tracks": [], "vias": [], "zones": [], "unsupported": [],
    }


def pad(g, number, pos, layers=("F.Cu",), *, plated=False, npth=False):
    n = len(g["pads"]) + 1
    common = {"locked": False, "group": None}
    g["footprints"].append({
        "id": uid(n * 10), "ref": "J" + str(n), "pos": list(pos), "rotation": 0, "side": "F",
        "courtyards": {}, "reference_text": {"pos": list(pos), "rotation": 0, "layer": "F.SilkS"},
        **common})
    x, y = pos
    p = {"id": uid(n * 10 + 1), "footprint": uid(n * 10), "number": str(number), "net": "GND",
         "pos": list(pos), "rotation": 0, "kind": "thru_hole" if plated else "np_thru_hole" if npth else "smd",
         "plated": plated, "layers": list(layers),
         "copper": {l: [rect(x - .2, y - .2, x + .2, y + .2)] for l in layers},
         "drill": {"shape": "circle", "pos": list(pos), "size": [.2, .2], "rotation": 0}
         if plated or npth else None, "clearance": {"pad": None, "footprint": None}, **common}
    g["pads"].append(p)
    return {"uuid": p["id"]}


def zone(g, polygons, layers=("F.Cu",), saved=None):
    g["zones"].append({
        "id": uid(1000 + len(g["zones"])), "footprint": None, "net": "GND", "layers": list(layers),
        "outline": [rect(0, 0, 5, 5)], "rule_area": False,
        "rules": dict.fromkeys(("tracks", "vias", "pads", "copperpour", "footprints"), False),
        "fills": {"saved": {l: polygons if saved is None else saved for l in layers},
                  "refilled": {l: polygons for l in layers}}, "locked": False, "group": None})


def spec(source, target, model=MODELS[0], **kwargs):
    return {"model": model, "resolution": 1., "window": [0, 0, 5, 5], "net": "GND",
            "layers": ["F.Cu", "B.Cu"], "fills": "refilled", "transition_cost": 1.6,
            "queries": [{"sources": [source], "targets": [target]}], **kwargs}


class CorruptBackend:
    name = "corrupt-test-backend"
    provenance = {}

    def solve(self, request):
        result = PythonBackend().solve(request)
        parent = result.predecessor.copy()
        parent.ravel()[-1] = parent.size - 1
        return KernelResult(result.distance_mm, parent)


class SlowPickleBackend(PythonBackend):
    reduced = False

    def __reduce__(self):
        self.reduced = True
        # PyDLL deliberately holds the GIL across this OS wait: moving pickle
        # to a Python thread cannot enforce a caller's deadline.
        import ctypes
        if os.name == "nt":
            ctypes.PyDLL("kernel32").Sleep(1500)
        else:
            ctypes.PyDLL(None).usleep(1_500_000)
        return PythonBackend, ()


class IncompleteBackend(PythonBackend):
    def __init__(self, fault):
        self.fault = fault

    def solve(self, request):
        result = super().solve(request)
        d, p = result.distance_mm, result.predecessor
        if self.fault == "source_only":
            d.fill(np.inf)
            p.fill(-1)
            d.ravel()[request.sources] = 0
            p.ravel()[request.sources] = request.sources
        elif self.fault == "off_target_predecessor":
            p.ravel()[4] = 4
        elif self.fault == "zero_cycle":
            # A separate two-layer island: locally consistent at zero cost,
            # but no chain to any source (even the queried target is the source).
            d[:, 4, 4] = 0
            p[0, 4, 4], p[1, 4, 4] = 49, 24
        return result


class MetadataBackend(PythonBackend):
    def __init__(self, value):
        self.provenance = value


class GeodesicTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.run = SimpleNamespace(path=Path(folder.name).resolve(), kind="project")

    def geodesic(self, g, q, **kwargs):
        return geodesic(g, q, run=self.run, **kwargs)

    def result(self, g, q, **kwargs):
        result = self.geodesic(g, q, **kwargs)
        self.assertTrue(result["ok"], result["errors"])
        json.dumps(result, allow_nan=False)
        return result["data"]

    def target(self, data):
        return data["queries"][0]["targets"][0]

    def test_refined_deadline_refuses_custom_pickle_and_bounds_raster(self):
        g = geometry()
        a = pad(g, 1, (.5, .5))
        backend = SlowPickleBackend()
        started = time.monotonic()
        result = self.geodesic(g, spec(a, a), backend=backend, budgets=Budgets(timeout_s=.2))
        self.assertLess(time.monotonic() - started, .2)
        self.assertFalse(backend.reduced)
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["path"], "/backend")
        # Four million occupied cells cannot complete Python Dijkstra within
        # this budget; the parent must remain responsive while raster/solve run.
        zone(g, [rect(0, 0, 2000, 1000)], ("F.Cu", "B.Cu"))
        started = time.monotonic()
        result = self.geodesic(g, spec(a, a, window=[0, 0, 2000, 1000]),
                          budgets=Budgets(timeout_s=.4))
        self.assertLess(time.monotonic() - started, 1.15)
        self.assertEqual(result["completeness"], "timed_out")
        self.assertIsNone(result["data"])

    def test_backend_is_a_validated_spec_never_an_instance(self):
        g = geometry()
        a = pad(g, 1, (.5, .5))
        # An exact built-in instance with a replaced solve and changed metadata
        # was formerly swapped for a fresh default backend, discarding both.
        tampered = PythonBackend()
        tampered.solve, tampered.provenance = None, {"changed": True}
        refused = (tampered, {"name": "python", "threads": 4}, {"name": "native"}, {"name": "gpu"},
                   {"name": "native", "build_record": "provenance.json", "build_record_sha256": "0" * 64})
        for value in refused:
            with self.subTest(backend=repr(value)):
                result = self.geodesic(g, spec(a, a), backend=value)
                self.assertFalse(result["ok"])
                self.assertIsNone(result["data"])
                self.assertTrue(result["errors"][0]["path"].startswith("/backend"))
        result = self.geodesic(g, spec(a, a), backend={"name": "python"})
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["parameters"]["backend"], {"name": "python"})
        self.assertEqual(result["data"]["backend"]["name"], "python-numpy")

    def test_missing_fill_specific_copper_refuses_both_fallback(self):
        g = geometry()
        g["provenance"]["fill_mode"] = "both"
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (4.5, .5), ("B.Cu",))
        for p in g["pads"]:
            p["copper_by_fill"] = {"saved": copy.deepcopy(p["copper"]),
                                    "refilled": copy.deepcopy(p["copper"])}
        zone(g, [rect(0, 0, 5, 1)], ("F.Cu", "B.Cu"))
        via = {"id": uid(900), "net": "GND", "pos": [2.5, .5], "kind": "through",
               "layers": ["F.Cu", "B.Cu"], "diameter": .8, "drill": .2,
               "copper": {l: [rect(2.1, .1, 2.9, .9)] for l in g["layers"]},
               "locked": False, "group": None}
        g["vias"] = [via]
        # Missing saved via state in a both snapshot formerly invented a
        # reachable 4 horizontal moves + 1.6 transition = 5.6 mm.
        result = self.geodesic(g, spec(a, b, fills="saved"))
        self.assertFalse(result["ok"])
        self.assertIsNone(result["data"])
        for mode, selected in (("saved", "saved"), ("refill", "refilled")):
            g["provenance"]["fill_mode"] = mode
            self.assertAlmostEqual(self.target(self.result(g, spec(a, b, fills=selected)))["distance_mm"], 5.6)
        g["provenance"]["fill_mode"] = "both"
        via["copper_by_fill"] = {"saved": {"F.Cu": [], "B.Cu": []},
                                "refilled": copy.deepcopy(via["copper"])}
        self.assertTrue(self.geodesic(g, spec(a, b, fills="saved"))["ok"])
        via["copper_by_fill"]["saved"] = None
        self.assertFalse(self.geodesic(g, spec(a, b, fills="saved"))["ok"])

    def test_review_backend_completeness_and_all_predecessors(self):
        g = geometry()
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (3.5, .5))
        zone(g, [rect(0, 0, 5, 1)])
        # Four straight occupied cells give 3 mm. Missing propagation is NOT
        # disconnected; corruption beyond the requested target is also invalid.
        for model in MODELS:
            for fault in ("source_only", "off_target_predecessor"):
                with self.subTest(model=model, fault=fault):
                    r = _execute(g, spec(a, b, model), False, IncompleteBackend(fault),
                                 Budgets(), time.monotonic())
                    self.assertFalse(r["ok"])
                    self.assertIsNone(r["data"])
        g = geometry()
        a = pad(g, 1, (.5, .5))
        pad(g, 2, (4.5, 4.5), ("F.Cu", "B.Cu"), plated=True)
        r = _execute(g, spec(a, a, transition_cost=0), False, IncompleteBackend("zero_cycle"),
                     Budgets(), time.monotonic())
        self.assertFalse(r["ok"])

    def test_directed_asymmetric_predecessor_costs(self):
        # Three cells: right costs 1, left costs 4. From the left, costs
        # are [0,1,2]; from the right, [8,4,0]. Backtracking must charge
        # the forward edge from predecessor to current, not its reverse.
        steps = ((0, 1, 1.), (0, -1, 4.))
        cases = (
            (steps, 0, [0., 1., 2.], [0, 0, 1], [2, 1, 0]),
            (steps, 2, [8., 4., 0.], [1, 2, 2], [0, 1, 2]),
            (steps[:1], 0, [0., 1., 2.], [0, 0, 1], [2, 1, 0]),
        )
        for moves, source, distances, predecessors, chain in cases:
            with self.subTest(moves=moves, source=source):
                mask = np.ones((1, 1, 3), dtype=np.bool_)
                links = np.zeros((1, 3), dtype=np.bool_)
                sources = np.array([source], dtype=np.int64)
                for array in (mask, links, sources):
                    array.flags.writeable = False
                request = KernelRequest(mask, links, sources, moves, 1.6,
                                        time.monotonic() + 30, 100)
                expected = KernelResult(
                    np.array(distances, dtype=np.float64).reshape(mask.shape),
                    np.array(predecessors, dtype=np.int64).reshape(mask.shape))
                actual = PythonBackend().solve(request)
                np.testing.assert_array_equal(actual.distance_mm, expected.distance_mm)
                np.testing.assert_array_equal(actual.predecessor, expected.predecessor)
                d, p = _validated_result(expected, request)
                self.assertEqual(_trace(chain[0], d, p, request), chain)

    def test_review_complete_envelope_snapshot_and_geometry_path(self):
        g = geometry()
        a = pad(g, 1, (.5, .5))
        envelope = result_envelope(
            schema_version=g["schema"], model_version="synthetic", tool_version="test",
            input_hashes=g["provenance"]["input_hashes"], parameters={}, elapsed_s=0, data=g)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gp, rp = root / "geometry.json", root / "result.json"
            gp.write_text(json.dumps(g))
            rp.write_text(json.dumps(envelope))
            for value in (envelope, rp, Snapshot(root, envelope, gp), gp):
                with self.subTest(input=type(value).__name__):
                    self.assertEqual(self.target(self.result(value, spec(a, a)))["distance_mm"], 0)
            bad = copy.deepcopy(envelope)
            bad.update(ok=False, completeness="incomplete", data=None, partial=g)
            for value in (bad, Snapshot(root, bad, gp)):
                self.assertFalse(self.geodesic(value, spec(a, a))["ok"])
            bad = copy.deepcopy(envelope)
            bad["input_hashes"] = {**bad["input_hashes"], "board": "b" * 64}
            self.assertFalse(self.geodesic(bad, spec(a, a))["ok"])
            altered = copy.deepcopy(g)
            altered["provenance"]["input_hashes"]["board"] = "b" * 64
            gp.write_text(json.dumps(altered))
            self.assertFalse(self.geodesic(Snapshot(root, envelope, gp), spec(a, a))["ok"])

    def test_review_invalid_backend_metadata_stays_in_error_envelope(self):
        g = geometry()
        a = pad(g, 1, (.5, .5))
        for value in ({"value": math.nan}, {"value": object()}, ["not-an-object"]):
            with self.subTest(metadata=repr(value)):
                r = _execute(g, spec(a, a), False, MetadataBackend(value), Budgets(), time.monotonic())
                self.assertFalse(r["ok"])
                self.assertIsNone(r["data"])
                json.dumps(r, allow_nan=False)

    def test_review_in_window_pad_without_copper_is_empty(self):
        g = geometry()
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (3.5, .5))
        g["pads"][1]["copper"]["F.Cu"] = []
        target = self.target(self.result(g, spec(a, b), paths=True))
        self.assertEqual(target["status"], "empty")
        self.assertIsNone(target["distance_mm"])
        self.assertIsNone(target["path"])

    def test_fill_specific_copper_graphics_and_non_copper_pad(self):
        g = geometry()
        g["provenance"]["fill_mode"] = "both"
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (3.5, .5))
        for p in g["pads"]:
            p["copper_by_fill"] = {"saved": {"F.Cu": []}, "refilled": copy.deepcopy(p["copper"])}
        g["copper_graphics"] = [{"id": uid(900), "footprint": None, "kind": "shape",
                                 "layer": "F.Cu", "net": "GND", "polygons": [rect(0, 0, 4, 1)],
                                 "locked": False, "group": None}]
        paste = copy.deepcopy(g["pads"][1])
        paste.pop("copper_by_fill")
        paste.update(id=uid(901), layers=[], copper={}, technical_layers=["F.Paste"])
        g["non_copper_pads"] = [paste]
        self.assertEqual(self.target(self.result(g, spec(a, b)))["distance_mm"], 3)
        self.assertIsNone(self.target(self.result(g, spec(a, b, fills="saved")))["distance_mm"])
        self.assertFalse(self.geodesic(g, spec(a, {"uuid": paste["id"]}))["ok"])
        g["copper_graphics"][0]["net"] = "SIG"
        self.assertIsNone(self.target(self.result(g, spec(a, b)))["distance_mm"])

    def test_hand_derived_motion_and_paths_end_at_source(self):
        # dx=3,dy=2: Manhattan 3+2=5; octile 2*1.5+1=4.
        g = geometry()
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (3.5, 2.5))
        zone(g, [rect(0, 0, 5, 5)])
        for model, expected in zip(MODELS, (5., 4.)):
            with self.subTest(model=model):
                data = self.result(g, spec(a, b, model), paths=True)
                target = self.target(data)
                self.assertEqual(target["distance_mm"], expected)
                self.assertEqual(target["path"][0], ["F.Cu", 3.5, 2.5])
                self.assertEqual(target["path"][-1], ["F.Cu", .5, .5])

    def test_legacy_diagonal_checks_destination_only(self):
        # Only two diagonally adjacent occupied cells: 4-neighbour disconnected,
        # 8-neighbour cost 1.5 even with BOTH orthogonal neighbours absent.
        g = geometry()
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (1.5, 1.5))
        for model, expected in zip(MODELS, (None, 1.5)):
            self.assertEqual(self.target(self.result(g, spec(a, b, model)))["distance_mm"], expected)

    def test_hand_derived_transition_cost_and_quantization(self):
        # A and B at same XY, different layers; one plated pad. retm=1.6;
        # gndgeo half-cell rounding: round(3.2)/2=1.5. Zero-cost links must
        # still trace to an actual source, not stop at an arbitrary zero.
        for cost, expected in ((1.6, (1.6, 1.5)), (0., (0., 0.))):
            g = geometry()
            p = pad(g, 1, (.5, .5), ("F.Cu", "B.Cu"), plated=True)
            a, b = {**p, "layers": ["F.Cu"]}, {**p, "layers": ["B.Cu"]}
            for model, value in zip(MODELS, expected):
                data = self.result(g, spec(a, b, model, transition_cost=cost), paths=True)
                self.assertEqual(self.target(data)["distance_mm"], value)
                self.assertEqual(self.target(data)["path"][-1], ["F.Cu", .5, .5])

    def test_transition_cell_selection_is_not_mixed(self):
        # Via at x=1.0 ties between x=.5 and 1.5. retm picks .5 (row major)
        # while gndgeo floor picks 1.5. Source/target at .5 => retm 1.6,
        # gndgeo travels right and back, 1+1.5+1=3.5.
        g = geometry()
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (.5, .5), ("B.Cu",))
        zone(g, [rect(0, 0, 2, 1)], ("F.Cu", "B.Cu"))
        g["vias"].append({"id": uid(900), "net": "GND", "pos": [1., .5],
                          "kind": "through", "layers": ["F.Cu", "B.Cu"],
                          "diameter": 1.2, "drill": .2,
                          "copper": {l: [rect(.4, .3, 1.6, .7)] for l in g["layers"]},
                          "locked": False, "group": None})
        for model, expected in zip(MODELS, (1.6, 3.5)):
            self.assertAlmostEqual(self.target(self.result(g, spec(a, b, model)))["distance_mm"], expected)

    def test_hole_forces_hand_derived_detour_and_fill_choice(self):
        # One-row obstruction at x=2.5,y=2.5. From .5,2.5 to 4.5,2.5:
        # 4-neighbour 4+2=6; octile two diagonals plus two straight=5.
        g = geometry()
        a, b = pad(g, 1, (.5, 2.5)), pad(g, 2, (4.5, 2.5))
        g["provenance"]["fill_mode"] = "both"
        for p in g["pads"]:
            p["copper_by_fill"] = {"saved": copy.deepcopy(p["copper"]),
                                    "refilled": copy.deepcopy(p["copper"])}
        hole = rect(2, 2, 3, 3)["outer"]
        zone(g, [rect(0, 0, 5, 5, [hole])], saved=[])
        for model, expected in zip(MODELS, (6., 5.)):
            data = self.result(g, spec(a, b, model))
            self.assertEqual(self.target(data)["distance_mm"], expected)
            self.assertEqual(data["fill_provenance"]["selected"], "refilled")
        saved = self.result(g, spec(a, b, fills="saved"))
        self.assertIsNone(self.target(saved)["distance_mm"])

    def test_empty_outside_and_disconnected_are_null(self):
        g = geometry()
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (4.5, 4.5))
        self.assertEqual(self.target(self.result(g, spec(a, b)))["status"], "disconnected")
        g["pads"][1]["copper"]["F.Cu"] = [rect(1.01, 1.01, 1.1, 1.1)]
        self.assertEqual(self.target(self.result(g, spec(a, b)))["status"], "empty")
        g["pads"][1]["copper"]["F.Cu"] = [rect(8, 8, 9, 9)]
        data = self.result(g, spec(a, b), paths=True)
        self.assertEqual(self.target(data)["status"], "out_of_window")
        self.assertIsNone(self.target(data)["path"])
        g["pads"][0]["copper"]["F.Cu"] = []
        self.assertEqual(self.target(self.result(g, spec(a, b)))["status"], "empty_sources")

    def test_npth_does_not_create_layer_transition(self):
        g = geometry()
        p = pad(g, 1, (.5, .5), ("F.Cu", "B.Cu"), npth=True)
        a, b = {**p, "layers": ["F.Cu"]}, {**p, "layers": ["B.Cu"]}
        for model in MODELS:
            data = self.result(g, spec(a, b, model))
            self.assertIsNone(self.target(data)["distance_mm"])
            self.assertEqual(data["transition_rules"]["link_count"], 0)

    def test_physical_drill_projection_preserves_intrinsic_holes(self):
        g = geometry()
        p = pad(g, 1, (.5, .5), ("F.Cu", "B.Cu"), plated=True)
        for layer in g["layers"]:
            g["pads"][0]["copper"][layer] = [rect(.3, .3, .7, .7, [rect(.45, .45, .55, .55)["outer"]])]
        a, b = {**p, "layers": ["F.Cu"]}, {**p, "layers": ["B.Cu"]}
        data = self.result(g, spec(a, b))
        self.assertEqual(self.target(data)["distance_mm"], 1.6)
        self.assertIn("restore physical plated", data["transition_rules"]["barrel_projection"])

    def test_multiple_queries_and_ref_or_uuid_selectors(self):
        g = geometry()
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (2.5, .5))
        zone(g, [rect(0, 0, 5, 5)])
        q = spec({"ref": "J1", "pad": "1"}, b)
        q["queries"].append({"sources": [b], "targets": [a]})
        data = self.result(g, q)
        self.assertEqual([x["targets"][0]["distance_mm"] for x in data["queries"]], [2., 2.])
        duplicate = copy.deepcopy(g["pads"][0])
        duplicate["id"] = uid(222)
        g["pads"].append(duplicate)
        bad = self.geodesic(g, q)
        self.assertFalse(bad["ok"])
        self.assertIn("exactly one pad", bad["errors"][0]["reason"])

    def test_cells_bytes_and_queue_limits_are_incomplete(self):
        g = geometry()
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (4.5, 4.5))
        zone(g, [rect(0, 0, 5, 5)])
        for budget in (Budgets(max_cells=1), Budgets(max_bytes=1), Budgets(max_queue=1)):
            result = self.geodesic(g, spec(a, b), budgets=budget)
            self.assertFalse(result["ok"])
            self.assertEqual(result["completeness"], "incomplete")
            self.assertIsNone(result["data"])
        result = self.geodesic(g, spec(a, b, resolution=1e-300))
        self.assertEqual(result["completeness"], "incomplete")

    def test_parent_preparation_overrun_is_incomplete(self):
        g = geometry()
        a = pad(g, 1, (.5, .5))
        result = self.geodesic(g, spec(a, a), budgets=Budgets(timeout_s=1e-9))
        self.assertFalse(result["ok"])
        self.assertEqual(result["completeness"], "timed_out")
        self.assertIsNone(result["data"])
        result = self.geodesic(g, spec(a, a), budgets=Budgets(max_input_bytes=64))
        self.assertFalse(result["ok"])
        self.assertEqual(result["completeness"], "incomplete")

    def test_backend_corrupt_chain_cannot_report_finite_success(self):
        g = geometry()
        a, b = pad(g, 1, (.5, .5), ("B.Cu",)), pad(g, 2, (4.5, 4.5), ("B.Cu",))
        zone(g, [rect(0, 0, 5, 5)], ("B.Cu",))
        result = _execute(g, spec(a, b), True, CorruptBackend(), Budgets(), time.monotonic())
        self.assertFalse(result["ok"])
        self.assertIsNone(result["data"])
        self.assertEqual(result["completeness"], "error")
        self.assertIn("predecessor", result["errors"][0]["reason"])

    def test_json_paths_hashes_and_unsupported_rejection(self):
        g = geometry()
        a = pad(g, 1, (.5, .5))
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "geometry.json"
            file.write_text(json.dumps(g), encoding="utf8")
            data = self.result(file, spec(a, a))
            self.assertEqual(self.target(data)["distance_mm"], 0.)
        g["unsupported"].append({"id": None, "kind": "copper_graphics", "reason": "synthetic unknown copper"})
        result = self.geodesic(g, spec(a, a))
        self.assertFalse(result["ok"])
        self.assertIn("unsupported required geometry", result["errors"][0]["reason"])

    def test_spec_rejects_implicit_models_and_unavailable_fills(self):
        g = geometry()
        a = pad(g, 1, (.5, .5))
        for changes in ({"model": "mixed"}, {"resolution": 0}, {"window": [5, 0, 0, 5]},
                        {"transition_cost": -1}, {"layers": ["In1.Cu"]}, {"net": "missing"},
                        {"surprise": True}):
            self.assertFalse(self.geodesic(g, spec(a, a, **changes))["ok"])
        g["provenance"]["fill_mode"] = "saved"
        self.assertFalse(self.geodesic(g, spec(a, a))["ok"])

    def test_arc_is_not_replaced_by_its_chord(self):
        # Radius-2 semicircle centered (2.5,2.5), from .5,2.5 through 2.5,.5
        # to 4.5,2.5. A .8-wide arc reaches the apex cell; its chord cannot.
        g = geometry()
        a, b = pad(g, 1, (.5, 2.5)), pad(g, 2, (2.5, .5))
        g["tracks"].append({"id": uid(800), "net": "GND", "layer": "F.Cu", "kind": "arc",
                            "start": [.5, 2.5], "mid": [2.5, .5], "end": [4.5, 2.5],
                            "width": 1.1, "length": 2 * math.pi, "locked": False, "group": None})
        target = self.target(self.result(g, spec(a, b, MODELS[1])))
        self.assertEqual(target["distance_mm"], 3.5)  # two orthogonal + one diagonal


if __name__ == "__main__":
    unittest.main()
