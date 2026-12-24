"""P1 JSON contracts: tiny invented geometry, with hand-derived invariants."""
import copy
import json
import math
import random
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import pcb_contract
from kai.pcb_contract import (ContractError, validate_geometry, validate_delta,
                                 result_envelope, validate_result, validate_delta_result)


HASHES = {"board": "a" * 64, "project": "b" * 64, "rules": None}


def uid(n):
    return f"00000000-0000-0000-0000-{n:012x}"


def polygon():
    return {"outer": [[0, 0], [10, 0], [10, 10], [0, 10]],
            "holes": [[[2, 2], [2, 3], [3, 3], [3, 2]]]}


def geometry():
    layers = ["F.Cu", "In1.Cu", "B.Cu"]
    common = {"locked": False, "group": None}
    pad = {"id": uid(2), "footprint": uid(1), "number": "1", "net": "GND",
           "pos": [1, 1], "rotation": 0, "kind": "thru_hole", "plated": True,
           "layers": layers, "copper": {x: [polygon()] for x in layers},
           "drill": {"shape": "circle", "pos": [1, 1], "size": [0.5, 0.5], "rotation": 0},
           "clearance": {"pad": None, "footprint": 0.2}, **common}
    slot = copy.deepcopy(pad)
    slot.update(id=uid(3), plated=False, kind="np_thru_hole")
    slot["drill"] = {"shape": "slot", "pos": [4, 4], "size": [0.5, 1.5], "rotation": 45}
    via = {"id": uid(6), "net": "GND", "pos": [5, 5], "kind": "through",
           "layers": layers, "diameter": 1, "drill": 0.5,
           "copper": {x: [polygon()] for x in layers}, **common}
    zone = {"id": uid(7), "footprint": None, "net": "GND", "layers": ["F.Cu"],
            "outline": [polygon()], "rule_area": False,
            "rules": dict.fromkeys(("tracks", "vias", "pads", "copperpour", "footprints"), False),
            "fills": {"saved": {"F.Cu": [polygon()]}, "refilled": {"F.Cu": []}}, **common}
    rule = copy.deepcopy(zone)
    rule.update(id=uid(8), footprint=uid(1), rule_area=True)
    rule["fills"] = {"saved": {}, "refilled": {}}
    return {
        "schema": "kai.pcb-geometry/1",
        "provenance": {"input_hashes": dict(HASHES), "kicad_version": "10.0",
                       "tolerance": 0.001, "fill_mode": "both", "simulated_removals": []},
        "units": "mm", "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
        "layers": layers, "nets": ["", "GND", "SIG"], "outline": [polygon()],
        "footprints": [{"id": uid(1), "ref": "J1", "pos": [1, 1], "rotation": 0, "side": "F",
                        "courtyards": {"F.CrtYd": [polygon()]},
                        "reference_text": {"pos": [1, 0], "rotation": 0, "layer": "F.SilkS"},
                        **common}],
        "pads": [pad, slot],
        "tracks": [
            {"id": uid(4), "net": "SIG", "layer": "F.Cu", "kind": "segment",
             "start": [0, 0], "end": [3, 4], "width": 0.2, "length": 5, **common},
            {"id": uid(5), "net": "SIG", "layer": "B.Cu", "kind": "arc",
             "start": [0, 0], "mid": [1, -1], "end": [2, 0], "width": 0.2,
             "length": math.pi, **common}],
        "vias": [via], "zones": [zone, rule], "unsupported": [],
    }


def delta(operations=None):
    return {"schema": "kai.pcb-delta/1", "input_hashes": dict(HASHES),
            "new_nets": [], "operations": operations or []}


class GeometryContractTest(unittest.TestCase):
    def assert_bad(self, data, path, **kwargs):
        with self.assertRaises(ContractError) as raised:
            validate_geometry(data, **kwargs)
        self.assertEqual(raised.exception.path, path)
        self.assertEqual(raised.exception.errors[0]["path"], path)
        self.assertTrue(raised.exception.errors[0]["reason"])

    def test_preserves_holes_arcs_slots_and_duplicate_pad_numbers(self):
        data = geometry()
        before = copy.deepcopy(data)
        self.assertIs(validate_geometry(data), data)
        self.assertEqual(data, before)
        self.assertEqual(len(data["pads"]), 2)  # same number is not an identity collision
        self.assertEqual(data["tracks"][0]["length"], 5)  # 3-4-5 triangle
        self.assertAlmostEqual(data["tracks"][1]["length"], math.pi)  # radius-one semicircle
        self.assertEqual(data["outline"][0]["holes"][0][2], [3, 3])

    def test_missing_and_unknown_fields_have_precise_paths(self):
        data = geometry()
        del data["pads"][0]["clearance"]["pad"]
        self.assert_bad(data, "/pads/0/clearance/pad")
        data = geometry()
        data["tracks"][0]["guess"] = True
        self.assert_bad(data, "/tracks/0/guess")

    def test_rejects_partial_and_duplicate_ids_not_pad_numbers(self):
        for replacement in ("00000000", uid(2)):
            with self.subTest(id=replacement):
                data = geometry()
                data["tracks"][0]["id"] = replacement
                self.assert_bad(data, "/tracks/0/id")

    def test_nonfinite_coordinates_and_invalid_dimensions(self):
        for value in (math.nan, math.inf, -math.inf, True):
            with self.subTest(value=value):
                data = geometry()
                data["pads"][0]["pos"][0] = value
                self.assert_bad(data, "/pads/0/pos/0")
        data = geometry()
        data["tracks"][0]["width"] = 0
        self.assert_bad(data, "/tracks/0/width")

    def test_arc_midpoint_and_true_length_are_required(self):
        for key in ("mid", "length"):
            data = geometry()
            del data["tracks"][1][key]
            self.assert_bad(data, "/tracks/1/" + key)
        data = geometry()
        data["tracks"][1]["length"] = 1
        self.assert_bad(data, "/tracks/1/length")

    def test_pad_type_and_drill_do_not_imply_plating_from_layers(self):
        data = geometry()
        data["pads"][1]["plated"] = True
        self.assert_bad(data, "/pads/1/plated")
        data = geometry()
        data["pads"][0]["drill"] = None
        self.assert_bad(data, "/pads/0/drill")

    def test_actual_layer_span_and_per_layer_via_geometry(self):
        data = geometry()
        data["vias"][0].update(kind="blind_buried", layers=["F.Cu", "In1.Cu"])
        del data["vias"][0]["copper"]["B.Cu"]
        validate_geometry(data)
        data["vias"][0]["kind"] = "through"
        self.assert_bad(data, "/vias/0/layers")
        data = geometry()
        del data["vias"][0]["copper"]["In1.Cu"]
        self.assert_bad(data, "/vias/0/copper")

    def test_fill_provenance_is_not_interchangeable(self):
        data = geometry()
        data["zones"][0]["fills"]["refilled"] = None
        self.assert_bad(data, "/zones/0/fills/refilled")
        data["provenance"]["fill_mode"] = "saved"
        validate_geometry(data)

    def test_zone_and_pad_owners_are_exact(self):
        data = geometry()
        data["zones"][1]["footprint"] = uid(99)
        self.assert_bad(data, "/zones/1/footprint")

    def test_unsupported_geometry_is_retained_but_consumers_fail_closed(self):
        data = geometry()
        data["unsupported"] = [{"id": uid(99), "kind": "bezier", "reason": "not tessellated"}]
        validate_geometry(data, required_kinds=())
        validate_geometry(data, required_kinds=("pads",))
        self.assert_bad(data, "/unsupported/0")
        self.assert_bad(data, "/unsupported/0", required_kinds=("bezier",))

    def test_counterfactual_removals_are_full_ids_and_absent(self):
        data = geometry()
        data["provenance"]["simulated_removals"] = [uid(99)]
        validate_geometry(data)
        data["provenance"]["simulated_removals"] = [uid(4)]
        self.assert_bad(data, "/tracks/0/id")

    def test_complete_geometry_cannot_silently_omit_pad_layer_copper(self):
        for copper in ({}, {"F.Cu": [polygon()]}):
            with self.subTest(layers=list(copper)):
                data = geometry()
                data["pads"][0]["copper"] = copper
                with self.assertRaises(ContractError) as raised:
                    result_envelope(schema_version="kai.pcb-geometry/1", model_version="exact/1",
                                    tool_version="test/1", input_hashes=dict(HASHES),
                                    parameters={}, elapsed_s=0, data=data)
                self.assertEqual(raised.exception.path, "/pads/0/copper")

    def test_explicitly_unsupported_pad_copper_is_optional_only_for_its_kind_and_id(self):
        data = geometry()
        data["pads"][0]["copper"] = {}
        data["unsupported"] = [{"id": uid(2), "kind": "pads", "reason": "copper unavailable"}]
        for required in ((), ("tracks",)):
            with self.subTest(required=required):
                self.assertIs(validate_geometry(data, required_kinds=required), data)
        self.assert_bad(data, "/unsupported/0")
        self.assert_bad(data, "/unsupported/0", required_kinds=("pads",))
        result = result_envelope(schema_version="kai.pcb-geometry/1", model_version="exact/1",
                                 tool_version="test/1", input_hashes=dict(HASHES),
                                 parameters={}, elapsed_s=0, completeness="incomplete", data=data)
        self.assertFalse(result["ok"])
        self.assertEqual(result["partial"]["unsupported"], data["unsupported"])
        data["unsupported"][0]["id"] = uid(3)
        self.assert_bad(data, "/pads/0/copper", required_kinds=())

    def test_saved_and_refilled_copper_are_bound_to_selected_state(self):
        data = geometry()
        for item in data["pads"] + data["vias"]:
            item["copper_by_fill"] = {"saved": {l: [] for l in item["layers"]},
                                      "refilled": copy.deepcopy(item["copper"])}
        validate_geometry(data)
        bad = copy.deepcopy(data)
        bad["pads"][0]["copper"] = bad["pads"][0]["copper_by_fill"]["saved"]
        self.assert_bad(bad, "/pads/0/copper")
        bad = copy.deepcopy(data)
        del bad["vias"][0]["copper_by_fill"]["refilled"]["B.Cu"]
        self.assert_bad(bad, "/vias/0/copper_by_fill/refilled")
        bad = copy.deepcopy(data)
        bad["pads"][0]["copper_by_fill"]["saved"] = None
        self.assert_bad(bad, "/pads/0/copper_by_fill/saved")

    def test_non_copper_pad_metadata_cannot_hide_copper_or_physical_holes(self):
        data = geometry()
        pad = copy.deepcopy(data["pads"][0])
        pad.update(id=uid(20), kind="smd", layers=[], copper={}, drill=None, plated=False,
                   technical_layers=["F.Paste"])
        data["non_copper_pads"] = [pad]
        validate_geometry(data)
        bad = copy.deepcopy(data)
        bad["non_copper_pads"][0]["technical_layers"] = ["F.Cu"]
        self.assert_bad(bad, "/non_copper_pads/0/technical_layers")
        bad = copy.deepcopy(data)
        bad["non_copper_pads"][0]["kind"] = "thru_hole"
        self.assert_bad(bad, "/non_copper_pads/0/plated")
        bad = copy.deepcopy(data)
        bad["non_copper_pads"][0]["footprint"] = uid(99)
        self.assert_bad(bad, "/non_copper_pads/0/footprint")

    def test_copper_graphics_validate_owners_layers_ids_and_holes(self):
        data = geometry()
        graphic = {"id": uid(21), "footprint": uid(1), "kind": "shape", "layer": "F.Cu",
                   "net": "GND", "polygons": [polygon()], "locked": False, "group": None}
        data["copper_graphics"] = [graphic]
        validate_geometry(data)
        self.assertEqual(data["copper_graphics"][0]["polygons"][0]["holes"], polygon()["holes"])
        for field, value in (("footprint", uid(99)), ("id", uid(2)), ("layer", "Top"), ("net", "unknown")):
            bad = copy.deepcopy(data)
            bad["copper_graphics"][0][field] = value
            self.assert_bad(bad, "/copper_graphics/0/" + field)
        bad = copy.deepcopy(data)
        bad["copper_graphics"][0]["polygons"][0]["outer"] = [[0, 0], [3, 2], [0, 2], [2, 0]]
        self.assert_bad(bad, "/copper_graphics/0/polygons/0/outer")


class DeltaContractTest(unittest.TestCase):
    def assert_bad(self, data, path, geom=None, **kwargs):
        with self.assertRaises(ContractError) as raised:
            validate_delta(data, geometry() if geom is None else geom, **kwargs)
        self.assertEqual(raised.exception.path, path)

    def test_all_operations_validate_without_mutating_geometry(self):
        geom = geometry()
        before = copy.deepcopy(geom)
        segment = {k: v for k, v in geom["tracks"][0].items()
                   if k not in ("id", "length", "locked", "group")}
        via = {k: v for k, v in geom["vias"][0].items() if k not in ("id", "locked", "group")}
        spec = delta([
            {"op": "remove", "id": uid(4)},
            {"op": "placement", "id": uid(1), "value": [3, 4, 90, "B"]},
            {"op": "reference_text", "id": uid(1), "pos": [1, 2], "rotation": 0},
            {"op": "rule_area_translate", "id": uid(8), "offset": [1, -1]},
            {"op": "pad_net", "id": uid(2), "net": "NEW"},
            {"op": "track_net", "id": uid(5), "net": "GND"},
            {"op": "add_segment", "item": segment}, {"op": "add_via", "item": via},
            {"op": "refill"}])
        spec["new_nets"] = ["NEW"]
        self.assertIs(validate_delta(spec, geom), spec)
        self.assertEqual(geom, before)  # arc untouched; no implicit net creation

    def test_rule_area_replacement(self):
        validate_delta(delta([{"op": "rule_area_replace", "id": uid(8), "outline": [polygon()]}]), geometry())

    def test_all_state_hashes_are_bound_even_if_snapshot_is_stale(self):
        for key in HASHES:
            with self.subTest(key=key):
                spec = delta()
                spec["input_hashes"][key] = "c" * 64
                self.assert_bad(spec, "/input_hashes/" + key)
        actual = dict(HASHES, project="c" * 64)
        self.assert_bad(delta(), "/input_hashes/project", input_hashes=actual)

    def test_unknown_fields_ops_and_selectors_fail_before_mutation(self):
        self.assert_bad(delta([{"op": "remove", "id": uid(4), "ref": "J1"}]), "/operations/0/ref")
        self.assert_bad(delta([{"op": "fillet", "id": uid(4)}]), "/operations/0/op")
        self.assert_bad(delta([{"op": "pad_net", "id": "J1.1", "net": "GND"}]), "/operations/0/id")
        self.assert_bad(delta([{"op": "remove", "id": uid(99)}]), "/operations/0/id")

    def test_unknown_nets_and_duplicate_declarations_fail(self):
        self.assert_bad(delta([{"op": "pad_net", "id": uid(2), "net": "TYPO"}]), "/operations/0/net")
        spec = delta()
        spec["new_nets"] = ["NEW", "NEW"]
        self.assert_bad(spec, "/new_nets/1")

    def test_remove_and_repeated_property_changes_conflict_in_both_orders(self):
        net = {"op": "track_net", "id": uid(4), "net": "GND"}
        remove = {"op": "remove", "id": uid(4)}
        for ops in ([net, remove], [remove, net], [net, net], [remove, remove]):
            with self.subTest(ops=ops):
                self.assert_bad(delta(ops), "/operations/1/id")
        self.assert_bad(delta([
            {"op": "rule_area_translate", "id": uid(8), "offset": [1, 1]},
            {"op": "rule_area_replace", "id": uid(8), "outline": [polygon()]}]), "/operations/1/id")

    def test_cannot_rewrite_a_copper_zone_as_rule_area(self):
        self.assert_bad(delta([{"op": "rule_area_translate", "id": uid(7), "offset": [1, 1]}]),
                        "/operations/0/id")
        self.assert_bad(delta([{"op": "remove", "id": uid(8)}]), "/operations/0/id")

    def test_placement_is_existing_representation_but_finite(self):
        self.assert_bad(delta([{"op": "placement", "id": uid(1), "value": [1, 2, math.nan, "F"]}]),
                        "/operations/0/value/2")
        self.assert_bad(delta([{"op": "placement", "id": uid(1), "value": [1, 2, 0, "X"]}]),
                        "/operations/0/value/3")

    def test_refill_is_unique_and_last(self):
        self.assert_bad(delta([{"op": "refill"}, {"op": "refill"}]), "/operations/1")

    def test_replacement_rings_must_be_simple_including_holes(self):
        simple = [[0, 0], [4, 0], [4, 4], [2, 2], [0, 4]]
        for ring in (simple, simple + [simple[0]]):
            validate_delta(delta([{"op": "rule_area_replace", "id": uid(8),
                                   "outline": [{"outer": ring, "holes": []}]}]), geometry())
        invalid = (
            [[0, 0], [4, 4], [0, 4], [3, 0]],  # crossing, nonzero signed area
            [[0, 0], [4, 0], [4, 4], [2, 0], [0, 4]],  # non-adjacent touch
            [[0, 0], [4, 0], [2, 0], [4, 4], [0, 4]],  # adjacent overlap
        )
        for ring in invalid:
            for key in ("outer", "holes"):
                shape = polygon()
                shape[key] = ring if key == "outer" else [ring]
                path = "/operations/0/outline/0/" + ("outer" if key == "outer" else "holes/0")
                with self.subTest(key=key, ring=ring):
                    self.assert_bad(delta([{"op": "rule_area_replace", "id": uid(8), "outline": [shape]}]), path)

    def test_oversized_json_placement_number_has_structured_field_error(self):
        spec = json.loads(json.dumps(delta([
            {"op": "placement", "id": uid(1), "value": [10**400, 2, 0, "F"]}])))
        self.assert_bad(spec, "/operations/0/value/0")


def spiral(n, gap, width):
    """A band of `width` wound with a pitch of about 6.3 * gap: valid until the band is wider than its pitch."""
    turns = [(k * 0.35, 2 + gap * k * 0.35) for k in range(n)]
    return [[r * math.cos(t), r * math.sin(t)]
            for t, r in turns + [(t, r + width) for t, r in reversed(turns)]]


class RingTest(unittest.TestCase):
    """The ring check compares only some pairs of edges; its verdict is that of comparing every pair."""

    @staticmethod
    def refused(ring):
        try:
            pcb_contract._ring(ring, "")
        except ContractError:
            return True
        return False

    @staticmethod
    def refused_by_all_pairs(ring):
        ring = ring[:-1] if ring[0] == ring[-1] else ring
        if len({tuple(p) for p in ring}) < 3:
            return True
        edges = list(zip(ring, ring[1:] + ring[:1]))
        for i, (a, b) in enumerate(edges):
            c = ring[(i + 2) % len(ring)]
            if a == b or (pcb_contract._cross(a, b, c) == 0
                          and (a[0] - b[0]) * (c[0] - b[0]) + (a[1] - b[1]) * (c[1] - b[1]) > 0):
                return True
            for j in range(i + 2, len(edges)):
                if (i, j) != (0, len(edges) - 1) and pcb_contract._segments_intersect(a, b, *edges[j]):
                    return True
        return sum(a[0] * b[1] - b[0] * a[1] for a, b in edges) == 0

    def test_verdict_equals_the_comparison_of_every_pair(self):
        rnd = random.Random(1)

        def star():
            n = rnd.randrange(3, 25)
            return [[r * math.cos(math.tau * k / n), r * math.sin(math.tau * k / n)]
                    for k in range(n) for r in [rnd.uniform(3, 9)]]

        def changed(ring):
            """One defect or harmless change at a random corner k."""
            k, j = rnd.randrange(len(ring)), rnd.randrange(len(ring))
            (ax, ay), (bx, by) = ring[k - 1], ring[k]
            return rnd.choice((
                lambda: ring[:k] + [list(ring[j])] + ring[k + 1:],                      # touches or repeats a corner
                lambda: ring[:k] + [[(ring[j - 1][0] + ring[j][0]) / 2, (ring[j - 1][1] + ring[j][1]) / 2]]
                + ring[k + 1:],                                                         # corner on another edge
                lambda: ring[:k] + [[(ax + bx) / 2, (ay + by) / 2]] + ring[k:],         # collinear point
                lambda: ring[:k] + [[2 * bx - ax, 2 * by - ay]] + ring[k:],             # overshoot and return
                lambda: ring[:k] + [[bx, by]] + ring[k:],                               # duplicate point
                lambda: ring[:k] + [[bx + rnd.uniform(-3, 3), by + rnd.uniform(-3, 3)]] + ring[k + 1:],
                lambda: ring + [list(ring[0])]))()                                      # closed explicitly

        shapes = {"grid": lambda: [[rnd.randrange(5), rnd.randrange(5)] for _ in range(rnd.randrange(3, 9))],
                  "collinear": lambda: [[rnd.randrange(6), rnd.choice((0, 0, 1))] for _ in range(rnd.randrange(3, 7))],
                  "star": star,
                  "spiral": lambda: spiral(rnd.randrange(4, 40), rnd.uniform(.1, .6), rnd.uniform(.05, 2.5))}
        for name, shape in shapes.items():
            seen = {True: 0, False: 0}
            for turn in range(1000):
                ring = changed(shape()) if turn % 2 else shape()
                expected = self.refused_by_all_pairs(ring)
                self.assertEqual(self.refused(ring), expected, (name, ring))
                seen[expected] += 1
            self.assertGreater(min(seen.values()), 50, (name, seen))

    def test_a_large_ring_needs_few_comparisons(self):
        n = 20000
        ring = [[r * math.cos(math.tau * k / n), r * math.sin(math.tau * k / n)]
                for k in range(n) for r in [50 + math.sin(math.tau * 40 * k / n)]]
        with mock.patch.object(pcb_contract, "_segments_intersect", wraps=pcb_contract._segments_intersect) as exact:
            self.assertFalse(self.refused(ring))
            self.assertLess(exact.call_count, 10 * n)  # every pair would be 2 * 10**8
            ring[7] = list(ring[n // 2])
            self.assertTrue(self.refused(ring))


class ResultContractTest(unittest.TestCase):
    def make(self, **kwargs):
        return result_envelope(schema_version="kai.pcb-query/1", model_version="exact/1",
                               tool_version="test/1", input_hashes=dict(HASHES),
                               parameters={"fills": "both"}, elapsed_s=0.25, **kwargs)

    def test_complete_result_records_metadata(self):
        result = self.make(data={"count": 2}, warnings=["synthetic"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"], {"count": 2})
        self.assertEqual(result["input_hashes"]["board"], "a" * 64)
        self.assertEqual(result["elapsed_s"], 0.25)

    def test_incomplete_timeout_and_error_can_never_be_success_shaped(self):
        for status in ("incomplete", "timed_out", "error"):
            with self.subTest(status=status):
                result = self.make(completeness=status, data={"count": 1})
                self.assertFalse(result["ok"])
                self.assertIsNone(result["data"])
                self.assertEqual(result["partial"], {"count": 1})
                result["ok"] = True
                with self.assertRaises(ContractError):
                    validate_result(result)

    def test_errors_prevent_success_and_metadata_is_finite_json(self):
        with self.assertRaises(ContractError):
            self.make(errors=[{"path": "/tracks", "reason": "unsupported"}])
        result = self.make()
        result["parameters"]["resolution"] = math.inf
        with self.assertRaises(ContractError) as raised:
            validate_result(result)
        self.assertEqual(raised.exception.path, "/parameters/resolution")

    def test_comparisons_can_record_every_input_hash(self):
        result = self.make()
        result["input_hashes"].update(base_board="c" * 64, new_board="d" * 64, spec="e" * 64)
        validate_result(result)
        result["input_hashes"]["spec"] = "bad"
        with self.assertRaises(ContractError) as raised:
            validate_result(result)
        self.assertEqual(raised.exception.path, "/input_hashes/spec")

    def test_unsupported_geometry_cannot_be_wrapped_as_success(self):
        geom = geometry()
        geom["unsupported"] = [{"id": None, "kind": "bezier", "reason": "not implemented"}]
        with self.assertRaises(ContractError):
            result_envelope(schema_version="kai.pcb-geometry/1", model_version="exact/1",
                            tool_version="test/1", input_hashes=dict(HASHES),
                            parameters={}, elapsed_s=0, data=geom)

    def test_edit_results_preserve_exact_snapshots_and_generated_ids(self):
        geom = geometry()
        payload = {"provenance": copy.deepcopy(geom["provenance"]),
                   "changes": [{"id": uid(4), "before": None, "after": copy.deepcopy(geom["tracks"][0])}],
                   "generated_ids": [uid(4)], "locked_changes": [], "critical_net_changes": [uid(4)]}
        self.assertIs(validate_delta_result(payload, geom), payload)
        payload["generated_ids"] = []
        with self.assertRaises(ContractError) as raised:
            validate_delta_result(payload, geom)
        self.assertEqual(raised.exception.path, "/generated_ids")

    def test_complete_geometry_envelope_must_match_all_provenance_hashes(self):
        result_envelope(schema_version="kai.pcb-geometry/1", model_version="exact/1",
                        tool_version="test/1",
                        input_hashes={**HASHES, "board": HASHES["board"].upper(), "spec": "d" * 64},
                        parameters={}, elapsed_s=0, data=geometry())
        for key in HASHES:
            with self.subTest(key=key):
                hashes = dict(HASHES, **{key: "c" * 64})
                with self.assertRaises(ContractError) as raised:
                    result_envelope(schema_version="kai.pcb-geometry/1", model_version="exact/1",
                                    tool_version="test/1", input_hashes=hashes,
                                    parameters={}, elapsed_s=0, data=geometry())
                self.assertEqual(raised.exception.path, "/input_hashes/" + key)

    def test_delta_snapshots_require_complete_item_schema_not_just_id(self):
        geom = geometry()
        payload = {"provenance": copy.deepcopy(geom["provenance"]),
                   "changes": [{"id": uid(4), "before": None, "after": {"id": uid(4)}}],
                   "generated_ids": [uid(4)], "locked_changes": [], "critical_net_changes": []}
        with self.assertRaises(ContractError) as raised:
            validate_delta_result(payload, geom)
        self.assertEqual(raised.exception.path, "/changes/0/after")
        with self.assertRaises(ContractError):
            result_envelope(schema_version="kai.pcb-delta/1", model_version="edit/1",
                            tool_version="test/1", input_hashes=dict(HASHES),
                            parameters={}, elapsed_s=0, data=payload, delta_source=geom)
        for kind, required in (("footprints", "reference_text"), ("pads", "clearance"),
                               ("tracks", "width"), ("vias", "diameter"), ("zones", "rules")):
            for item in geom[kind]:
                snapshot = copy.deepcopy(item)
                payload = {"provenance": copy.deepcopy(geom["provenance"]),
                           "changes": [{"id": item["id"], "before": None, "after": snapshot}],
                           "generated_ids": [item["id"]], "locked_changes": [], "critical_net_changes": []}
                with self.subTest(kind=kind, id=item["id"]):
                    result_envelope(schema_version="kai.pcb-delta/1", model_version="edit/1",
                                    tool_version="test/1", input_hashes=dict(HASHES),
                                    parameters={}, elapsed_s=0, data=payload, delta_source=geom)
                    del snapshot[required]
                    with self.assertRaises(ContractError) as raised:
                        validate_delta_result(payload, geom)
                    self.assertEqual(raised.exception.path, "/changes/0/after/" + required)

    def test_delta_snapshots_preserve_source_geometry_extraction_tolerance(self):
        geom = geometry()
        geom["tracks"][0]["length"] = 5.0001
        validate_geometry(geom)
        track = copy.deepcopy(geom["tracks"][0])
        payload = {"provenance": copy.deepcopy(geom["provenance"]),
                   "changes": [{"id": uid(4), "before": track, "after": copy.deepcopy(track)}],
                   "generated_ids": [], "locked_changes": [], "critical_net_changes": []}
        self.assertIs(validate_delta_result(payload, geom), payload)
        result_envelope(schema_version="kai.pcb-delta/1", model_version="edit/1",
                        tool_version="test/1", input_hashes=dict(HASHES),
                        parameters={}, elapsed_s=0, data=payload, delta_source=geom)
        track["length"] = 5.01
        with self.assertRaises(ContractError) as raised:
            validate_delta_result(payload, geom)
        self.assertEqual(raised.exception.path, "/changes/0/before/length")

    def test_delta_result_provenance_is_bound_to_the_callers_source_geometry(self):
        # P1 review probe: the source was extracted at 0.001 mm; a result declaring 0.1 mm with the same
        # hashes passed 5.01 mm snapshots of the 5 mm segment as complete.
        geom = geometry()
        geom["provenance"]["tolerance"] = 0.001
        validate_geometry(geom)
        track = copy.deepcopy(geom["tracks"][0])
        track["length"] = 5.01
        forged = {"provenance": dict(copy.deepcopy(geom["provenance"]), tolerance=0.1),
                  "changes": [{"id": uid(4), "before": track, "after": copy.deepcopy(track)}],
                  "generated_ids": [], "locked_changes": [], "critical_net_changes": []}
        with self.assertRaises(ContractError):  # never a success-shaped envelope without the source
            result_envelope(schema_version="kai.pcb-delta/1", model_version="edit/1", tool_version="test/1",
                            input_hashes=dict(HASHES), parameters={}, elapsed_s=0, data=forged)
        for source in (geom, geom["provenance"]):
            with self.subTest(source=sorted(source)), self.assertRaises(ContractError) as raised:
                validate_delta_result(forged, source)
            self.assertEqual(raised.exception.path, "/provenance/tolerance")
        honest = dict(forged, provenance=copy.deepcopy(geom["provenance"]))
        with self.assertRaises(ContractError) as raised:
            validate_delta_result(honest, geom)
        self.assertEqual(raised.exception.path, "/changes/0/before/length")
        for snapshot in honest["changes"][0].values():
            if isinstance(snapshot, dict):
                snapshot["length"] = 5
        for key in HASHES:
            other = copy.deepcopy(geom)
            other["provenance"]["input_hashes"][key] = "c" * 64
            with self.subTest(key=key), self.assertRaises(ContractError) as raised:
                validate_delta_result(honest, other)
            self.assertEqual(raised.exception.path, "/provenance/input_hashes/" + key)
        self.assertIs(validate_delta_result(honest, geom), honest)
        with self.assertRaises(ContractError) as raised:
            validate_delta_result({k: v for k, v in honest.items() if k != "provenance"}, geom)
        self.assertEqual(raised.exception.path, "/provenance")

    def test_delta_snapshots_accept_every_geometry_item_kind(self):
        geom = geometry()
        technical = copy.deepcopy(geom["pads"][0])
        technical.update(id=uid(20), kind="smd", layers=[], copper={}, drill=None, plated=False,
                         technical_layers=["F.Paste"])
        geom["non_copper_pads"] = [technical]
        geom["copper_graphics"] = [
            {"id": uid(n), "footprint": uid(1), "kind": kind, "layer": "F.Cu", "net": "",
             "polygons": [polygon()], "locked": False, "group": None}
            for n, kind in ((21, "shape"), (22, "text"))]
        validate_geometry(geom)
        for kind in ("footprints", "pads", "tracks", "vias", "zones", "non_copper_pads", "copper_graphics"):
            for item in geom[kind]:
                with self.subTest(kind=kind, id=item["id"]):
                    payload = {"provenance": copy.deepcopy(geom["provenance"]),
                               "changes": [{"id": item["id"], "before": copy.deepcopy(item),
                                            "after": copy.deepcopy(item)}],
                               "generated_ids": [], "locked_changes": [], "critical_net_changes": []}
                    self.assertIs(validate_delta_result(payload, geom), payload)
                    payload["changes"][0]["after"]["locked"] = "yes"
                    with self.assertRaises(ContractError) as raised:
                        validate_delta_result(payload, geom)
                    self.assertEqual(raised.exception.path, "/changes/0/after/locked")


class DocumentedDeltaTest(unittest.TestCase):
    TEXT = (Path(__file__).resolve().parents[1] / "skills/kicad-verify-route/references/pcb-edits.md").read_text(
        encoding="utf-8")

    def test_every_operation_is_documented_with_its_fields(self):
        table = self.TEXT.split("| `op` | Fields | Effect |", 1)[1].split("\n\n", 1)[0]
        rows = [line.strip("|").split("|") for line in table.splitlines() if line.startswith("| `")]
        fields = {name: re.findall(r"`([a-z_]+)`", row[1]) for row in rows for name in re.findall(r"`(\w+)`", row[0])}
        self.assertEqual(set(fields), set(pcb_contract.DELTA_OPERATIONS))
        for name, listed in fields.items():
            if "sync" not in listed and "kai pcb sync" not in " ".join(" ".join(r) for r in rows if name in r[0]):
                self.assertEqual(tuple(listed), pcb_contract.DELTA_OPERATIONS[name], name)

    def test_the_example_is_a_valid_delta(self):
        spec = json.loads(self.TEXT.split("```json", 1)[1].split("```", 1)[0])
        geom = geometry()
        geom["nets"].append("SDA")
        spec["input_hashes"] = dict(geom["provenance"]["input_hashes"])
        ids = {"remove": uid(4), "placement": uid(1)}
        for op in spec["operations"]:
            if "id" in op:
                op["id"] = ids[op["op"]]
        self.assertEqual(validate_delta(spec, geom), spec)


if __name__ == "__main__":
    unittest.main()
