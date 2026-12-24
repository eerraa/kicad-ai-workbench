"""Geometry diff on tiny synthetic geometries; expected values are hand-derived."""
import copy
import hashlib
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai.pcb_contract import ContractError, result_envelope
from kai.pcb_diff import changed_copper, diff, track_length

TOL = 0.001
R2 = math.sqrt(2) / 2


def uid(n):
    return f"00000000-0000-0000-0000-{n:012x}"


def rect(x0, y0, x1, y1, holes=()):
    return {"outer": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]], "holes": list(holes)}


COMMON = {"locked": False, "group": None}
T1, A1, T2, T3 = uid(40), uid(41), uid(42), uid(43)


def seg(n, start, end, net, layer="F.Cu", width=0.25):
    return {"id": uid(n), "kind": "segment", "net": net, "layer": layer, "start": list(start),
            "end": list(end), "width": width, "length": math.dist(start, end), **COMMON}


def arc(n, start, mid, end, length, net="SIG"):
    return {"id": uid(n), "kind": "arc", "net": net, "layer": "F.Cu", "start": list(start), "mid": list(mid),
            "end": list(end), "width": 0.25, "length": length, **COMMON}


def states(copper):
    return {"saved": copy.deepcopy(copper), "refilled": copy.deepcopy(copper)}


def pad(n, number, net, box):
    copper = {"F.Cu": [rect(*box)]}
    return {"id": uid(n), "footprint": uid(1), "number": number, "net": net, "pos": [5, 5], "rotation": 0,
            "kind": "smd", "plated": False, "layers": ["F.Cu"], "copper": copper, "copper_by_fill": states(copper),
            "drill": None, "clearance": {"pad": None, "footprint": None}, **COMMON}


def via_copper(r=0.3):
    ring = rect(20 - r, 20 - r, 20 + r, 20 + r, holes=[rect(19.85, 19.85, 20.15, 20.15)["outer"]])
    return {"F.Cu": [ring], "B.Cu": [copy.deepcopy(ring)]}


def geometry():
    """Tracks: T1 SIG 3-4-5 segment (5 mm), A1 SIG quarter arc r=1 (pi/2 mm), T2 GND 3 mm, T3 VCC 4 mm."""
    fill = {"F.Cu": [rect(30.5, 30.5, 39.5, 39.5)]}
    return {
        "schema": "kai.pcb-geometry/1",
        "provenance": {"input_hashes": {"board": "a" * 64, "project": None, "rules": None},
                       "kicad_version": "synthetic", "tolerance": TOL, "fill_mode": "both",
                       "simulated_removals": []},
        "units": "mm", "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
        "layers": ["F.Cu", "B.Cu"], "nets": ["", "GND", "SIG", "VCC"], "outline": [rect(0, 0, 50, 50)],
        "footprints": [{"id": uid(1), "ref": "U1", "pos": [5, 5], "rotation": 0, "side": "F",
                        "courtyards": {"F.CrtYd": [rect(3, 3, 8, 7)]},
                        "reference_text": {"pos": [5, 3], "rotation": 0, "layer": "F.SilkS"}, **COMMON}],
        "pads": [pad(2, "1", "SIG", (4.5, 4.5, 5.5, 5.5)), pad(4, "2", "VCC", (6, 4.5, 7, 5.5))],
        "non_copper_pads": [{"id": uid(3), "footprint": uid(1), "number": "", "net": "", "pos": [7, 5],
                             "rotation": 0, "kind": "smd", "plated": False, "layers": [], "copper": {},
                             "drill": None, "clearance": {"pad": None, "footprint": None},
                             "technical_layers": ["F.Paste"], **COMMON}],
        "tracks": [seg(40, (10, 10), (13, 14), "SIG"),
                   arc(41, (16, 25), (15 + R2, 25 + R2), (15, 26), math.pi / 2),
                   seg(42, (10, 20), (10, 23), "GND", "B.Cu"),
                   seg(43, (12, 30), (16, 30), "VCC")],
        "vias": [{"id": uid(10), "net": "GND", "pos": [20, 20], "kind": "through", "layers": ["F.Cu", "B.Cu"],
                  "diameter": 0.6, "drill": 0.3, "copper": via_copper(), "copper_by_fill": states(via_copper()),
                  **COMMON}],
        "zones": [{"id": uid(20), "footprint": None, "net": "GND", "layers": ["F.Cu"],
                   "outline": [rect(30, 30, 40, 40)], "rule_area": False,
                   "rules": dict.fromkeys(("tracks", "vias", "pads", "copperpour", "footprints"), False),
                   "fills": states(fill), **COMMON}],
        "copper_graphics": [{"id": uid(30), "footprint": None, "kind": "shape", "layer": "F.Cu", "net": "GND",
                             "polygons": [rect(1, 40, 3, 42)], **COMMON}],
        "unsupported": [],
    }


def item(g, kind, n):
    return next(i for i in g[kind] if i["id"] == uid(n))


def entries(result, cls, view="identity"):
    return {e.get("id", e.get("base_id")): e for e in result["data"][view][cls]}


def run(base, new, fills=("saved", "saved"), **kw):
    return diff(base, new, base_fills=fills[0], new_fills=fills[1], **kw)


def mutated():
    new = geometry()
    item(new, "tracks", 40).update(end=[13, 15], width=0.3, length=math.sqrt(34))
    item(new, "tracks", 42)["layer"] = "F.Cu"
    item(new, "tracks", 43)["net"] = "SIG"
    v = item(new, "vias", 10)
    v.update(diameter=0.8, copper=via_copper(0.4), copper_by_fill=states(via_copper(0.4)))
    item(new, "pads", 2)["net"] = "GND"
    p2 = item(new, "pads", 4)
    bigger = {"F.Cu": [rect(6, 4.4, 7, 5.6)]}
    p2.update(copper=bigger, copper_by_fill=states(bigger))
    item(new, "zones", 20)["outline"] = [rect(30, 30, 41, 40)]
    return new


class EnvelopeAndTerms(unittest.TestCase):
    def test_expired_budget_is_not_success(self):
        from kai.pcb_query import Budgets
        with mock.patch("kai.pcb_query.time.perf_counter", side_effect=[0, 2, 2]):
            result = run(geometry(), geometry(), budgets=Budgets(timeout_s=1))
        self.assertEqual((result["ok"], result["completeness"], result["data"]), (False, "timed_out", None))

    def test_identical_inputs(self):
        g = geometry()
        result = run(g, copy.deepcopy(g))
        self.assertTrue(result["ok"])
        self.assertEqual(result["schema_version"], "kai.pcb-diff/1")
        self.assertEqual(result["data"]["classification"], "identical")
        self.assertEqual(result["data"]["counts"]["tracks"]["unchanged"], 4)
        self.assertEqual(result["data"]["tolerance"], TOL)
        self.assertEqual(result["input_hashes"]["base/board"], "a" * 64)
        self.assertEqual(set(result["parameters"]), {"base_fills", "new_fills", "nets", "detail", "budgets"})
        for cls in ("added", "removed", "modified", "fill_only", "equivalent"):
            self.assertEqual(result["data"]["identity"][cls], [])

    def test_p2_envelope_and_path_inputs(self):
        g = geometry()
        envelope = result_envelope(schema_version="kai.pcb-geometry/1", model_version="kai.pcb-snapshot/1",
                                   tool_version="t", input_hashes=dict(g["provenance"]["input_hashes"]),
                                   parameters={}, elapsed_s=0, data=g)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "g.json"
            path.write_text(json.dumps(g), encoding="utf-8")
            result = run(envelope, path)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertTrue(result["ok"])
        self.assertEqual(result["input_hashes"]["new"], digest)
        self.assertEqual(result["data"]["classification"], "identical")

    def test_incomparable_inputs_refused(self):
        for key, value, path in (("tolerance", 0.002, "/new/provenance/tolerance"),
                                 ("kicad_version", "other", "/new/provenance/kicad_version")):
            new = geometry()
            new["provenance"][key] = value
            result = run(geometry(), new)
            self.assertFalse(result["ok"])
            self.assertEqual((result["completeness"], result["data"]), ("error", None))
            self.assertEqual(result["errors"][0]["path"], path)
        new = geometry()
        new["frame"]["origin"] = [1, 0]
        self.assertEqual(run(geometry(), new)["errors"][0]["path"], "/new/frame")

    def test_unsupported_and_incomplete_inputs_refused(self):
        new = geometry()
        new["unsupported"].append({"id": None, "kind": "pads", "reason": "custom primitive"})
        result = run(geometry(), new)
        self.assertEqual((result["ok"], result["completeness"], result["data"]), (False, "incomplete", None))
        partial = result_envelope(schema_version="kai.pcb-geometry/1", model_version="m", tool_version="t",
                                  input_hashes={"board": "a" * 64}, parameters={}, elapsed_s=0,
                                  data=new, completeness="incomplete")
        self.assertEqual(run(partial, geometry())["completeness"], "incomplete")

    def test_unavailable_fill_state_refused_without_fallback(self):
        g = geometry()
        g["provenance"]["fill_mode"] = "saved"
        for kind in ("pads", "vias"):
            for i in g[kind]:
                i["copper_by_fill"]["refilled"] = None
        g["zones"][0]["fills"]["refilled"] = None
        result = run(g, g, ("saved", "refilled"))
        self.assertEqual(result["completeness"], "error")
        self.assertEqual(result["errors"][0]["path"], "/new/pads/0/copper_by_fill/refilled")
        g = geometry()
        for kind in ("pads", "vias"):
            for i in g[kind]:
                del i["copper_by_fill"]
        result = run(g, g)  # plain copper is the refilled state of a "both" snapshot
        self.assertEqual(result["errors"][0]["path"], "/base/pads/0/copper_by_fill/saved")

    def test_invalid_parameters_raise(self):
        g = geometry()
        with self.assertRaises(ContractError):
            diff(g, g, base_fills="both", new_fills="saved")
        with self.assertRaises(ContractError):
            run(g, g, nets="SIG")
        result = run(g, g, nets=["NOPE"])
        self.assertEqual(result["errors"][0]["path"], "/parameters/nets")


class Classification(unittest.TestCase):
    def test_same_id_mutations(self):
        result = run(geometry(), mutated())
        modified = entries(result, "modified")
        self.assertEqual({k: v["aspects"] for k, v in modified.items()}, {
            uid(2): ["net"], uid(4): ["shape"], T1: ["position", "size"], T2: ["layer"], T3: ["net"],
            uid(10): ["shape", "size"], uid(20): ["shape"]})
        self.assertEqual(modified[T3]["net_change"], {"before": "VCC", "after": "SIG"})
        self.assertEqual(modified[uid(2)]["net_change"], {"before": "SIG", "after": "GND"})
        self.assertAlmostEqual(modified[T1]["length_mm"]["before"], 5.0)
        self.assertAlmostEqual(modified[T1]["length_mm"]["after"], math.sqrt(34))
        self.assertEqual(result["data"]["counts"]["tracks"]["modified"], 3)
        self.assertEqual(result["data"]["classification"], "changed")
        self.assertEqual(result["data"]["by_net"]["SIG"]["modified"], 3)  # T1, T3 (to SIG), pad 1 (from SIG)

    def test_endpoint_reversal_and_reversed_arc_are_equivalent(self):
        new = geometry()
        t = item(new, "tracks", 40)
        t["start"], t["end"] = t["end"], t["start"]
        a = item(new, "tracks", 41)
        a["start"], a["end"] = a["end"], a["start"]
        result = run(geometry(), new)
        self.assertEqual({k: v["notes"] for k, v in entries(result, "equivalent").items()},
                         {T1: ["endpoint_reversal"], A1: ["reversed_arc"]})
        self.assertEqual(result["data"]["classification"], "equivalent")
        selection = changed_copper(result)
        self.assertEqual([selection[k] for k in ("added", "removed", "modified")], [[], [], []])

    def test_arc_with_any_other_mid_is_a_shape_change(self):
        # Fix 3: a mid at 30 degrees on the same circle (same quarter arc) and a 1 nm mid drift are
        # both stored-geometry changes; only exact or reversed start/mid/end are equivalent.
        for mid in ([15 + math.sqrt(3) / 2, 25.5], [15 + R2 + 1e-6, 25 + R2]):
            new = geometry()
            item(new, "tracks", 41)["mid"] = mid
            result = run(geometry(), new)
            self.assertEqual(entries(result, "modified")[A1]["aspects"], ["shape"])
            self.assertEqual(result["data"]["identity"]["equivalent"], [])
        reversed_other_mid = geometry()
        a = item(reversed_other_mid, "tracks", 41)
        a.update(start=a["end"], end=a["start"], mid=[15 + math.sqrt(3) / 2, 25.5])
        self.assertEqual(entries(run(geometry(), reversed_other_mid), "modified")[A1]["aspects"], ["shape"])

    def test_arcs_compare_by_start_mid_end_with_true_length(self):
        complement = geometry()
        # A mid at 225 degrees: the same endpoints, the other three quarters of the circle.
        item(complement, "tracks", 41).update(mid=[15 - R2, 25 - R2], length=3 * math.pi / 2)
        modified = entries(run(geometry(), complement), "modified")[A1]
        self.assertEqual(modified["aspects"], ["shape"])
        self.assertAlmostEqual(modified["length_mm"]["before"], math.pi / 2)
        self.assertAlmostEqual(modified["length_mm"]["after"], 3 * math.pi / 2)
        self.assertNotAlmostEqual(track_length(item(geometry(), "tracks", 41)), math.sqrt(2))

    def test_added_and_removed_lengths_are_true_lengths(self):
        base = geometry()
        new = geometry()
        new["tracks"] = [t for t in new["tracks"] if t["id"] not in (T1, A1)]
        result = run(base, new)
        self.assertEqual(sorted(entries(result, "removed")), [T1, A1])
        self.assertAlmostEqual(result["data"]["by_net"]["SIG"]["removed_track_mm"], 5 + math.pi / 2)
        self.assertEqual(result["data"]["by_net"]["SIG"]["removed"], 2)
        reverse = run(new, base)
        self.assertAlmostEqual(reverse["data"]["by_net"]["SIG"]["added_track_mm"], 5 + math.pi / 2)

    def test_reidentified_duplicate_and_new_copper_are_separate(self):
        base, new = geometry(), geometry()
        base["tracks"].append(seg(52, (12, 30), (16, 30), "VCC"))  # T6 duplicates T3 in base
        new["tracks"] = [t for t in new["tracks"] if t["id"] != T2]
        new["tracks"] += [seg(50, (10, 23), (10, 20), "GND", "B.Cu"),  # T4: T2 reversed, new UUID
                          seg(51, (10, 10), (13, 14), "SIG"),           # T5 duplicates retained T1
                          seg(53, (12, 30), (16, 30), "SIG")]           # T7: T3's place, other net
        result = run(base, new)
        data = result["data"]
        self.assertEqual(data["geometry"]["reidentified"], [
            {"kind": "tracks", "base_id": T2, "new_id": uid(50), "nets": ["GND"], "partner_modified": False,
             "other_aspects": [], "notes": ["endpoint_reversal"]}])
        # Two copies of T1's copper in new against one in base, two of T3's in base against one in new.
        self.assertEqual([(e["id"], e["duplicate_of"]) for e in data["geometry"]["added"]],
                         [(uid(51), [T1]), (uid(53), [])])
        self.assertEqual([(e["id"], e["duplicate_of"]) for e in data["geometry"]["removed"]], [(uid(52), [T3])])
        added, removed = entries(result, "added"), entries(result, "removed")
        self.assertEqual(sorted(added), [uid(50), uid(51), uid(53)])  # UUID view lists every new UUID
        self.assertEqual(sorted(removed), [T2, uid(52)])
        self.assertEqual((added[uid(50)]["geometry"], added[uid(50)]["equivalent_to"]), ("reidentified", T2))
        self.assertEqual(added[uid(51)]["duplicate_of"], [T1])
        self.assertEqual(removed[uid(52)]["duplicate_of"], [T3])
        self.assertEqual(data["duplicates"], {"base": [{"kind": "tracks", "ids": [T3, uid(52)]}],
                                              "new": [{"kind": "tracks", "ids": [T1, uid(51)]}]})
        self.assertEqual(data["counts"]["tracks"]["reidentified"], 1)
        selection = changed_copper(result)
        self.assertEqual([e["id"] for e in selection["added"]], [uid(51), uid(53)])
        self.assertEqual([e["id"] for e in selection["removed"]], [uid(52)])
        self.assertEqual((added[uid(51)]["geometry"], removed[uid(52)]["geometry"]), ("added", "removed"))
        only_reidentified = geometry()
        only_reidentified["tracks"] = [t for t in only_reidentified["tracks"] if t["id"] != T2]
        only_reidentified["tracks"].append(seg(50, (10, 23), (10, 20), "GND", "B.Cu"))
        self.assertEqual(run(geometry(), only_reidentified)["data"]["classification"], "equivalent")

    def test_fill_only_changes(self):
        g = geometry()
        g["zones"][0]["fills"]["saved"] = {"F.Cu": [rect(31, 31, 39, 39)]}
        g["vias"][0]["copper_by_fill"]["saved"]["B.Cu"] = []  # unflashed in the saved state
        g["pads"][1]["copper_by_fill"]["saved"]["F.Cu"] = []
        result = run(g, g, ("saved", "refilled"))
        fill_only = entries(result, "fill_only")
        self.assertEqual({k: (v["aspects"], v["layers"]) for k, v in fill_only.items()},
                         {uid(4): (["flash"], ["F.Cu"]), uid(10): (["flash"], ["B.Cu"]),
                          uid(20): (["fill"], ["F.Cu"])})
        self.assertEqual(result["data"]["classification"], "fill_only")
        self.assertEqual(result["data"]["identity"]["modified"], [])
        self.assertEqual(run(g, g, ("saved", "saved"))["data"]["classification"], "identical")

    def test_fill_only_selection_carries_before_after_geometry(self):
        # Fix 2: pad flash, via flash and zone fill changes give the selected states' copper.
        g = geometry()
        g["zones"][0]["fills"]["saved"] = {"F.Cu": [rect(31, 31, 39, 39)]}
        g["vias"][0]["copper_by_fill"]["saved"]["B.Cu"] = []
        g["pads"][1]["copper_by_fill"]["saved"]["F.Cu"] = []
        selection = changed_copper(run(g, g, ("saved", "refilled")))
        got = {e["id"]: e for e in selection["fill_only"]}
        self.assertEqual(sorted(got), [uid(4), uid(10), uid(20)])
        self.assertEqual((got[uid(4)]["before"]["copper"], got[uid(4)]["after"]["copper"]),
                         ({"F.Cu": []}, {"F.Cu": [rect(6, 4.5, 7, 5.5)]}))
        self.assertEqual((got[uid(10)]["before"]["copper"]["B.Cu"], got[uid(10)]["after"]["copper"]["B.Cu"]),
                         ([], via_copper()["B.Cu"]))
        self.assertEqual((got[uid(20)]["before"]["fill"], got[uid(20)]["after"]["fill"]),
                         ({"F.Cu": [rect(31, 31, 39, 39)]}, {"F.Cu": [rect(30.5, 30.5, 39.5, 39.5)]}))
        self.assertEqual(got[uid(20)]["after"]["outline"], [rect(30, 30, 40, 40)])
        self.assertEqual(selection["modified"], [])

    def test_zone_equivalence_includes_selected_fill(self):
        # Fix 1: same outline under a new UUID with a larger fill is new copper, not a reidentification.
        new = geometry()
        z = item(new, "zones", 20)
        z.update(id=uid(21), fills=states({"F.Cu": [rect(30.2, 30.2, 39.8, 39.8)]}))
        result = run(geometry(), new)
        self.assertEqual(result["data"]["geometry"]["reidentified"], [])
        self.assertEqual(result["data"]["classification"], "changed")
        selection = changed_copper(result)
        self.assertEqual(([e["id"] for e in selection["added"]], [e["id"] for e in selection["removed"]]),
                         ([uid(21)], [uid(20)]))
        self.assertEqual(selection["added"][0]["after"]["fill"], {"F.Cu": [rect(30.2, 30.2, 39.8, 39.8)]})
        # Equal outlines with different fills are not duplicate copper.
        two = geometry()
        two["zones"].append(dict(copy.deepcopy(two["zones"][0]), id=uid(22),
                                 fills=states({"F.Cu": [rect(31, 31, 39, 39)]})))
        self.assertEqual(run(two, two)["data"]["duplicates"], {"base": [], "new": []})

    def test_duplicates_matched_one_to_one_by_multiplicity(self):
        # Fix 4: identical A/B; the edit moves A and deletes B, so both copies at the old place are gone.
        base = geometry()
        base["tracks"].append(seg(54, (10, 10), (13, 14), "SIG"))  # B duplicates A = T1
        new = geometry()
        item(new, "tracks", 40).update(end=[13, 15], length=math.sqrt(34))
        result = run(base, new)
        self.assertEqual(entries(result, "removed")[uid(54)]["geometry"], "removed")
        selection = changed_copper(result)
        self.assertEqual([(e["id"], e["duplicate_of"]) for e in selection["removed"]], [(uid(54), [T1])])
        self.assertEqual([e["id"] for e in selection["modified"]], [T1])
        # A moves onto B's place and B is deleted: B's copper persists under A's UUID.
        base = geometry()
        base["tracks"].append(seg(55, (10, 10), (13, 15), "SIG"))
        result = run(base, new)
        self.assertEqual(result["data"]["geometry"]["reidentified"], [
            {"kind": "tracks", "base_id": uid(55), "new_id": T1, "nets": ["SIG"], "partner_modified": True,
             "other_aspects": [], "notes": []}])
        selection = changed_copper(result)
        self.assertEqual((selection["removed"], [e["id"] for e in selection["modified"]]), ([], [T1]))

    def test_copper_graphics_polygons_within_tolerance(self):
        rotated, close, moved = geometry(), geometry(), geometry()
        rotated["copper_graphics"][0]["polygons"] = [{"outer": [[3, 40], [3, 42], [1, 42], [1, 40]], "holes": []}]
        close["copper_graphics"][0]["polygons"] = [{"outer": [[1, 40], [3.0005, 40], [3, 42], [1, 42]],
                                                    "holes": []}]
        moved["copper_graphics"][0]["polygons"] = [rect(1, 40, 3.01, 42)]
        self.assertEqual(run(geometry(), rotated)["data"]["classification"], "identical")
        self.assertEqual(entries(run(geometry(), close), "equivalent")[uid(30)]["notes"],
                         ["polygon_within_tolerance"])
        self.assertEqual(entries(run(geometry(), moved), "modified")[uid(30)]["aspects"], ["shape"])

    def test_non_copper_pads_are_never_copper(self):
        new = geometry()
        new["non_copper_pads"][0]["pos"] = [7, 6]
        result = run(geometry(), new)
        self.assertEqual(entries(result, "modified")[uid(3)]["aspects"], ["position"])
        selection = changed_copper(result)
        self.assertEqual([selection[k] for k in ("added", "removed", "modified", "metadata_only", "fill_only")],
                         [[], [], [], [], []])
        self.assertEqual(result["data"]["geometry"], {"reidentified": [], "added": [], "removed": []})

    def test_slotted_drill_shape_position_size_and_rotation(self):
        # Regression: a slotted drill compares by shape, position, size and rotation; each is a drill change.
        def slotted(**drill):
            g = geometry()
            ring = {layer: [rect(6, 4.5, 7, 5.5)] for layer in ("F.Cu", "B.Cu")}
            item(g, "pads", 4).update(kind="thru_hole", plated=True, layers=["F.Cu", "B.Cu"], copper=ring,
                                      copper_by_fill=states(ring),
                                      drill={"shape": "slot", "pos": [6.5, 5], "size": [0.8, 0.4], "rotation": 0,
                                             **drill})
            return g
        self.assertEqual(run(slotted(), slotted())["data"]["classification"], "identical")
        for base, new in (({"size": [0.4, 0.4]}, {"shape": "circle", "size": [0.4, 0.4]}), ({}, {"pos": [6.6, 5]}),
                          ({}, {"size": [0.9, 0.4]}), ({}, {"rotation": 90})):
            result = run(slotted(**base), slotted(**new))
            self.assertEqual(entries(result, "modified")[uid(4)]["aspects"], ["drill"], new)
            self.assertEqual([e["id"] for e in changed_copper(result)["modified"]], [uid(4)], new)


class FiltersAndSelection(unittest.TestCase):
    def test_net_filter_keeps_either_side_and_footprints(self):
        new = mutated()
        new["footprints"][0]["pos"] = [5, 6]
        result = run(geometry(), new, nets=["SIG"])
        self.assertEqual(sorted(entries(result, "modified")), [uid(1), uid(2), T1, T3])
        self.assertEqual(result["data"]["filters"]["nets"], ["SIG"])

    def test_detail_limits_entries_not_counts(self):
        result = run(geometry(), mutated(), detail=["GND"])
        self.assertEqual(sorted(entries(result, "modified")), [uid(2), uid(10), uid(20), T2])
        self.assertEqual(result["data"]["filters"]["detail_omitted"]["identity.modified"], 3)
        self.assertEqual(result["data"]["counts"]["tracks"]["modified"], 3)
        with self.assertRaises(ContractError):
            changed_copper(result)

    def test_changed_copper_contract(self):
        g = geometry()
        bigger = {"F.Cu": [rect(6, 4.4, 7, 5.6)]}
        g["pads"][1]["copper_by_fill"]["refilled"] = bigger
        g["pads"][1]["copper"] = copy.deepcopy(bigger)
        new = copy.deepcopy(g)
        item(new, "tracks", 41)["locked"] = True
        item(new, "tracks", 40)["end"], item(new, "tracks", 40)["length"] = [13, 15], math.sqrt(34)
        new["tracks"] = [t for t in new["tracks"] if t["id"] != T3]
        new["vias"].append(dict(copy.deepcopy(new["vias"][0]), id=uid(11), pos=[25, 25],
                                copper={"F.Cu": [rect(24.7, 24.7, 25.3, 25.3)], "B.Cu": [rect(24.7, 24.7, 25.3, 25.3)]},
                                copper_by_fill=states({"F.Cu": [rect(24.7, 24.7, 25.3, 25.3)],
                                                       "B.Cu": [rect(24.7, 24.7, 25.3, 25.3)]})))
        selection = changed_copper(run(g, new, ("saved", "refilled")))
        self.assertEqual(selection["schema"], "kai.pcb-changed-copper/1")
        self.assertEqual(selection["fills"], {"base": "saved", "new": "refilled"})
        self.assertEqual([(e["kind"], e["id"]) for e in selection["added"]], [("vias", uid(11))])
        self.assertEqual([(e["kind"], e["id"]) for e in selection["removed"]], [("tracks", T3)])
        self.assertEqual(selection["removed"][0]["before"]["end"], [16, 30])
        modified = {e["id"]: e for e in selection["modified"]}
        self.assertEqual(sorted(modified), [uid(4), T1])
        self.assertEqual(modified[uid(4)]["before"]["copper"], {"F.Cu": [rect(6, 4.5, 7, 5.5)]})  # saved state
        self.assertEqual(modified[uid(4)]["after"]["copper"], bigger)                         # refilled state
        self.assertEqual((modified[T1]["before"]["end"], modified[T1]["after"]["end"]), ([13, 14], [13, 15]))
        self.assertEqual(selection["metadata_only"], [{"kind": "tracks", "id": A1, "aspects": ["lock"]}])


if __name__ == "__main__":
    unittest.main()
