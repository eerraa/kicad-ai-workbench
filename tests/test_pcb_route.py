"""Grid routing adapter (kailib.pcb_route) on tiny invented boards; every expected value is hand-derived.

Rules and geometry tests use hand-built KiCad rule values and canonical geometry (no KiCad). The KiCad
class builds the native route kernel (MSVC x64) into a private folder, registers it for the test only and
routes a two-layer board through `kai route --engine grid`.
"""
import argparse
import hashlib
import io
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from kai import core, pcb_io, pcb_route, pcb_route_spec, routing  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.pcb_contract import ContractError  # noqa: E402
from kai.pcb_route import EDGE, WILD, Board, Job, Plan, Routed, Rules, evaluate, parse_rules  # noqa: E402
from kai.pcb_route_native import NONE, NO_START, RouteStep  # noqa: E402
from kai.run import Run  # noqa: E402

KICAD = core.KICAD_PY.exists() and core.KICAD_CLI.exists()
TOL = 0.001  # extraction tolerance of the hand-built geometry: pads/graphics reach this far beyond their core
E, NE, N, NW, W, SW, S, SE = range(8)


def uid(n):
    return f"00000000-0000-0000-0000-{n:012x}"


# --------------------------------------------------------------------------
# hand-built KiCad rule values (pcb_rule_ops.py's output format)
# --------------------------------------------------------------------------

def rule_values(own=0.1, items=(), nets=("A", "B", "DM", "DP", "RF", "W", "GND"), edges=None):
    """Board minimums: clearance 0.1, hole clearance 0.25, hole to hole 0.25, edge 0.3; every net's own
    clearance `own` (netclass Default, W: composite Wide,Default, RF: RF_50R); items: {uid: overrides};
    edges: the Edge.Cuts stroke and Margin shapes (none by default)."""
    classes = {"RF": "RF_50R", "W": "Wide,Default"}
    out = {"board": {"min_clearance": 0.1, "hole_clearance": 0.25, "hole_to_hole": 0.25, "edge_clearance": 0.3,
                     "min_track_width": 0.1, "min_via_diameter": 0.4, "min_through_drill": 0.2,
                     "min_annular_width": 0.1, "min_connection_width": 0.0},
           "netclasses": {net: {"name": classes.get(net, "Default"), "clearance": own, "track_width": None,
                                "via_diameter": None, "via_drill": None} for net in nets},
           "netclass_names": ["Default", "RF_50R", "Wide"], "items": {}, "new": {},
           "edges": edges or {"stroke_max": 0.0, "margins": []}}
    for net in nets:
        out["new"][net] = {"track": {"F.Cu": own, "B.Cu": own}, "via": {"F.Cu": own, "B.Cu": own}}
    for key, extra in dict(items).items():
        out["items"][key] = {"own": {"F.Cu": own, "B.Cu": own}, "connected": True, "override": None,
                             "footprint": None, **extra}
    return out


class RulesTest(unittest.TestCase):
    PAD, OVERRIDE, ZONE = uid(1), uid(2), uid(3)

    def test_explicit_dimensions_use_required_limits_not_netclass_preferences(self):
        ops = rule_values()
        ops["netclasses"]["A"].update(track_width=0.775, via_diameter=0.8, via_drill=0.4)
        rules = Rules(ops, parse_rules('(version 1) (rule "width" (constraint track_width (max 0.3)))'))
        spec = job_spec(0x10, 0x11, (1, 1, 9, 6))
        spec["width"] = 0.15
        spec["via"] = {"diameter": 0.4, "drill": 0.2, "layers": ["F.Cu", "B.Cu"], "max": 1}
        pcb_route._check_rules({"jobs": [spec]}, rules, ["F.Cu", "B.Cu"])
        for width in (0.05, 0.4):
            spec["width"] = width
            with self.assertRaises(ContractError):
                pcb_route._check_rules({"jobs": [spec]}, rules, ["F.Cu", "B.Cu"])

    def rules(self, text="", **items):
        ops = rule_values(items={self.PAD: {"footprint": "U1", "attribute": "smd"},
                                 self.OVERRIDE: {"footprint": "J1", "override": 0.3, "own": {"F.Cu": 0.3}},
                                 self.ZONE: {}})
        return Rules(ops, parse_rules(text))

    def props(self, rules, which, net="B", kind="pad"):
        return rules.props(which, kind, net, layer="F.Cu")

    def test_rules_files_read_with_comments_strings_severity_and_layers(self):
        text = """(version 1)
        # a comment with (parentheses), "quotes" and it's apostrophe
        (rule "edge exception (user-approved)"
          (constraint edge_clearance)
          (condition "A.memberOfFootprint('SW:*') || B.memberOfFootprint('SW:*')")
          (severity ignore))
        (rule "RF gap" (layer outer)
          (constraint clearance (min 0.2mm))
          (condition "(A.NetClass == 'RF_50R' && B.Type == 'Zone') || (B.NetClass == 'RF_50R' && A.Type == 'Zone')"))
        (rule "thin" (constraint track_width (min 8mil) (max 1mm)))"""
        edge, rf, thin = parse_rules(text)
        self.assertEqual((edge.name, edge.constraints, edge.problems), ("edge exception (user-approved)",
                                                                       [("edge_clearance", {})], []))
        self.assertEqual(edge.condition[0], "or")
        self.assertEqual((rf.layer, rf.constraints), ("outer", [("clearance", {"min": 0.2})]))
        self.assertEqual(thin.constraints, [("track_width", {"min": 8 * 0.0254, "max": 1.0})])
        self.assertIsNone(thin.condition)
        with self.assertRaises(ContractError):
            parse_rules('(rule "x" (condition "A.NetName == \'A\')')  # unbalanced

    def test_two_items_without_custom_rules_keep_the_larger_own_clearance_or_the_override(self):
        rules = self.rules()
        track = rules.new_track("A", "F.Cu")
        self.assertEqual(rules.pair("clearance", track, self.props(rules, self.PAD), "F.Cu"), 0.1)
        self.assertEqual(rules.pair("clearance", track, self.props(rules, self.OVERRIDE), "F.Cu"), 0.3)
        self.assertEqual(rules.pair("hole_clearance", track, self.props(rules, self.PAD), "F.Cu"), 0.25)
        self.assertEqual(rules.pair("edge_clearance", track, EDGE, "F.Cu"), 0.3)

    def test_raising_rules_apply_unless_ruled_out_and_lowering_rules_only_when_exact(self):
        cases = [
            # an unknown function leaves the condition undetermined: a raise applies, a lowering does not
            ('(constraint clearance (min 0.5)) (condition "A.insideCourtyard(\'U1\')")', 0.5),
            ('(constraint clearance (min 0.05)) (condition "A.insideCourtyard(\'U1\')")', 0.1),
            # exactly true: KiCad's matching rule replaces the implicit value, board minimum included
            ('(constraint clearance (min 0.05)) (condition "A.NetName == \'A\' && B.Type == \'Pad\'")', 0.05),
            # exactly false: ignored, whatever it says
            ('(constraint clearance (min 0.9)) (condition "A.NetName == \'GND\' || B.NetName == \'GND\'")', 0.1),
            # case-insensitive, wildcards in the literal; conditions are commutative over A and B
            ('(constraint clearance (min 0.4)) (condition "B.NetName == \'a\' && A.Type == \'P*\'")', 0.4),
            # composite netclass Wide,Default: NetClass matches a constituent
            ('(constraint clearance (min 0.6)) (condition "A.NetClass == \'Wide\'")', 0.1),
        ]
        for body, expected in cases:
            with self.subTest(rule=body):
                rules = self.rules(f'(version 1) (rule "r" {body})')
                track = rules.new_track("A", "F.Cu")
                self.assertAlmostEqual(rules.pair("clearance", track, self.props(rules, self.PAD), "F.Cu"), expected)
        rules = self.rules('(version 1) (rule "w" (constraint clearance (min 0.6)) (condition "A.NetClass == \'Wide\'"))')
        self.assertEqual(rules.pair("clearance", rules.new_track("W", "F.Cu"), self.props(rules, self.PAD), "F.Cu"),
                         0.6)

    def test_the_last_matching_rule_wins_and_physical_clearance_holds_beside_an_override(self):
        rules = self.rules('(version 1) (rule "a" (constraint clearance (min 0.5)))'
                           ' (rule "b" (constraint clearance (min 0.2)) (condition "A.NetName == \'A\'"))')
        self.assertEqual(rules.pair("clearance", rules.new_track("A", "F.Cu"), self.props(rules, self.PAD), "F.Cu"),
                         0.2)
        # regression: a clearance override once returned before the physical clearance rules were read
        rules = self.rules('(version 1) (rule "p" (constraint physical_clearance (min 0.45)))')
        self.assertEqual(rules.pair("clearance", rules.new_track("A", "F.Cu"), self.props(rules, self.OVERRIDE),
                                    "F.Cu"), 0.45)

    def test_rules_the_router_cannot_honour_refuse_only_where_they_may_apply(self):
        rules = self.rules('(version 1) (rule "len" (constraint length (max 10)) (condition "A.NetName == \'A\'"))'
                           ' (rule "odd" (constraint clearance (foo 1)) (condition "A.NetName == \'B\'"))'
                           ' (rule "nt" (constraint disallow track) (condition "A.insideArea(\'K\')"))')
        def names(net):
            return [r.split("'")[1] for r in rules.refusals(rules.new_track(net, "F.Cu"), "F.Cu")]
        # len applies to A only; odd (unreadable) to any pair with a B item, so to every track; nt may apply
        self.assertEqual(names("A"), ["len", "odd", "nt"])
        self.assertEqual(names("B"), ["odd", "nt"])
        self.assertEqual(names("GND"), ["odd", "nt"])
        rules = self.rules('(version 1) (rule "w" (constraint track_width (min 0.3) (max 0.5)) '
                           '(condition "A.NetClass == \'Default\'"))')
        self.assertEqual(rules.limits("track_width", rules.new_track("A", "F.Cu"), "F.Cu"), (0.3, 0.5))
        self.assertEqual(rules.limits("track_width", rules.new_track("RF", "F.Cu"), "F.Cu"), (0.1, None))

    def test_condition_semantics(self):
        rules = self.rules()
        a, w = rules.new_track("A", "F.Cu"), rules.new_track("W", "F.Cu")
        pad = self.props(rules, self.PAD)
        expr = pcb_route._parse_expression
        self.assertIs(evaluate(expr("A.hasExactNetclass('Default')"), w, None), False)
        self.assertIs(evaluate(expr("A.hasNetclass('Default')"), w, None), True)
        self.assertIs(evaluate(expr("A.memberOfFootprint('U1')"), pad, None), True)
        self.assertIsNone(evaluate(expr("A.memberOfFootprint('U*')"), pad, None))
        self.assertIs(evaluate(expr("A.memberOfFootprint('U1')"), a, None), False)
        self.assertIs(evaluate(expr("B.Type == 'Pad'"), a, None), False)  # no second item
        self.assertIsNone(evaluate(expr("A.Type == 'Pad'"), WILD, None))
        self.assertEqual(expr("A.NetName == "), "unknown")


# --------------------------------------------------------------------------
# hand-built canonical geometry (two layers, 10 x 10 mm unless stated)
# --------------------------------------------------------------------------

def rect(x0, y0, x1, y1, holes=()):
    return {"outer": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
            "holes": [[[a, b], [c, b], [c, d], [a, d]] for a, b, c, d in holes]}


def pad(n, net, x, y, w, h, *, layers=("F.Cu",), kind="smd", drill=None):
    copper = {} if kind == "np_thru_hole" else {l: [rect(x - w / 2, y - h / 2, x + w / 2, y + h / 2)] for l in layers}
    return {"id": uid(n), "footprint": uid(0xF0), "number": str(n), "net": net, "pos": [x, y], "rotation": 0,
            "kind": kind, "plated": kind == "thru_hole", "layers": list(layers), "copper": copper, "drill": drill}


def segment(n, net, layer, start, end, width=0.2):
    return {"id": uid(n), "net": net, "layer": layer, "kind": "segment", "start": list(start), "end": list(end),
            "width": width, "locked": False}


def via(n, net, x, y, copper, diameter=0.6, drill=0.3):
    return {"id": uid(n), "net": net, "pos": [x, y], "kind": "through", "layers": ["F.Cu", "B.Cu"],
            "diameter": diameter, "drill": drill, "copper": copper, "locked": False}


def zone(n, net, layer, *rects):
    """A copper zone filled with `rects` on `layer`, the same in both fill states."""
    fill = {layer: [rect(*r) for r in rects]}
    return {"id": uid(n), "footprint": None, "net": net, "layers": [layer], "outline": [rect(*rects[0])],
            "rule_area": False, "rules": {k: False for k in ("tracks", "vias", "pads", "copperpour", "footprints")},
            "fills": {"saved": fill, "refilled": fill}}


def canonical(*, pads=(), tracks=(), graphics=(), vias=(), zones=(), outline=None):
    return {"provenance": {"tolerance": TOL}, "layers": ["F.Cu", "B.Cu"],
            "nets": ["", "A", "B", "DM", "DP", "GND"], "outline": [outline or rect(0, 0, 10, 10)], "footprints": [],
            "pads": list(pads), "tracks": list(tracks), "vias": list(vias), "copper_graphics": list(graphics),
            "zones": list(zones)}


def plan_for(geom, groups=(), angle=None, *, custom="", items=None, edges=None):
    """A Plan over hand-built geometry: own clearance 0.1 everywhere, board minimums as rule_values(), the
    custom rules text `custom`, item overrides {uid: {...}} and edges as rule_values() takes them."""
    ids = [item["id"] for kind in ("pads", "tracks", "vias", "copper_graphics", "zones") for item in geom[kind]]
    extra = dict(items or {})
    rules = Rules(rule_values(items={i: extra.get(i, {}) for i in ids}, edges=edges), parse_rules(custom))
    board = Board(geom, rules)
    effective = {"policy": json.loads(json.dumps(pcb_route_spec.EMPTY_POLICY)), "style_angle": angle}
    return Plan(doc={}, resolved={}, effective=effective, hashes={}, geometry=geom, rules=rules, board=board,
                kernel={}, removed=set(), groups=list(groups))


def job_spec(start, goal, region, *, net="A", layers=("F.Cu",), width=0.1, exit=None, via=None):
    return {"id": "j", "net": net, "start": {"item": uid(start), "exit": exit or list(pcb_route_spec.DIRECTIONS)},
            "goal": {"item": uid(goal), "exit": list(pcb_route_spec.DIRECTIONS)}, "region": list(region),
            "grid": {"pitch": 0.025, "origin": list(region[:2])}, "layers": list(layers), "width": width,
            "via": via, "keepouts": [], "costs": json.loads(json.dumps(pcb_route_spec.DEFAULT_COSTS)), "remove": []}


def at(job, x, y):
    """(row, col) of the grid node at (x, y) mm."""
    return job.grid.index(round(x * 1e6), round(y * 1e6))


DELTA = 0.025 / math.sqrt(2)  # grid growth with diagonal moves at a 0.025 mm pitch


class OrderedAttemptsTest(unittest.TestCase):
    def test_v2_retries_only_grid_failures_with_fresh_copper_and_shared_budget(self):
        from types import SimpleNamespace
        from kai import pcb_build, route_source
        for failure in ("no_path", "no_endpoint", "invalid_path", "invalid_input",
                        "budget_exceeded", "deadline"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                folder = root / "route"
                folder.mkdir()
                temp = root / "tmp"
                temp.mkdir()
                plan = plan_for(canonical())
                plan.hashes = {"board": "a" * 64, "project": None, "rules": None}
                plan.kernel = {"build_record": "p", "build_record_sha256": "b" * 64}
                plan.resolved = {"schema": "kai.route-jobs/2", "policy_sha256": "c" * 64,
                                 "jobs": [{"id": "a"}, {"id": "b"}],
                                 "orders": [["a", "b"], ["b", "a"]]}
                calls, deadlines, budgets = [], [], []

                def job(spec, plan, copper, work, deadline, *, max_expansions=None):
                    calls.append((spec["id"], list(copper.segments)))
                    deadlines.append(deadline)
                    budgets.append(max_expansions)
                    if len(calls) == 1:
                        copper.segments.append("discarded")
                        return {"id": "a", "status": failure, "reason": failure, "expansions": 7}
                    copper.segments.append(spec["id"])
                    return {"id": spec["id"], "status": "routed", "expansions": 3}

                def apply(*args):
                    args[6].parent.mkdir(parents=True, exist_ok=True)
                    args[6].write_bytes(b"candidate")
                    return None, {"board": hashlib.sha256(b"candidate").hexdigest()}, {
                        "changes": [{"id": "1", "before": None, "after": {}},
                                    {"id": "2", "before": None, "after": {}}]}

                with mock.patch.object(pcb_route, "run_job", side_effect=job), \
                        mock.patch.object(pcb_route, "candidate_delta", return_value={}), \
                        mock.patch.object(pcb_io, "allocate_temp", return_value=temp), \
                        mock.patch.object(pcb_io, "resolve_board", return_value=Path("p.kicad_pcb")), \
                        mock.patch.object(route_source, "check"), \
                        mock.patch.object(pcb_build, "extract_source", return_value=(None, None, {})), \
                        mock.patch.object(pcb_build, "check_delta", return_value=[]), \
                        mock.patch.object(pcb_build, "apply_and_verify", side_effect=apply) as publish:
                    result = pcb_route.route_candidate(SimpleNamespace(path=root), plan,
                                                       root / "out.kicad_pcb", folder, timeout=10)
                retry = failure in ("no_path", "no_endpoint")
                self.assertEqual(result["ok"], retry, result)
                self.assertEqual(len(calls), 3 if retry else 1)
                self.assertEqual(publish.call_count, int(retry))
                self.assertEqual(len(set(deadlines)), 1)
                self.assertEqual(result["attempts"][0]["jobs"][0]["status"], failure)
                self.assertEqual(result["attempts"][0]["input_hashes"], plan.hashes)
                if retry:
                    self.assertEqual(calls[1:], [("b", []), ("a", ["b"])])
                    self.assertEqual(budgets[1], budgets[0] - 7)
                    self.assertEqual(result["selected_order"], ["b", "a"])
                    self.assertNotIn("discarded", calls[-1][1])


class GridProblemTest(unittest.TestCase):
    def test_declared_net_tie_is_diagnostic_not_an_obstacle_exemption(self):
        graphic = {"id": uid(0x12), "kind": "shape", "net": "", "layer": "F.Cu",
                   "polygons": [rect(1.6, 1.6, 2.4, 2.4)]}
        geom = canonical(pads=[pad(0x10, "A", 2, 2, 0.4, 0.4),
                               pad(0x11, "A", 8, 2, 0.4, 0.4)], graphics=[graphic])
        metadata = {"footprint": "AE1", "footprint_uuid": uid(0xF0), "net_tie_pad_groups": ["16,17"]}
        plan = plan_for(geom, items={uid(0x10): metadata, uid(0x12): metadata})
        entry = pcb_route.run_job(job_spec(0x10, 0x11, (1, 1, 9, 6)), plan, Routed(), Path("."), math.inf)
        self.assertEqual(entry["status"], "no_endpoint")
        finding = next(f for f in entry["diagnostics"]["findings"] if f.get("topology") == "declared_net_tie")
        self.assertEqual(finding["blocker_item"], uid(0x12))
        self.assertEqual(finding["pad_groups"], ["16,17"])
        self.assertTrue(finding["approval_required"])
        for endpoint_metadata, blocker_metadata in (
                (metadata, {**metadata, "footprint_uuid": uid(0xF1)}),
                ({**metadata, "net_tie_pad_groups": []}, metadata)):
            with self.subTest(endpoint=endpoint_metadata, blocker=blocker_metadata):
                plan = plan_for(geom, items={uid(0x10): endpoint_metadata, uid(0x12): blocker_metadata})
                entry = pcb_route.run_job(job_spec(0x10, 0x11, (1, 1, 9, 6)),
                                          plan, Routed(), Path("."), math.inf)
                self.assertEqual(entry["status"], "no_endpoint")
                self.assertFalse(any(f.get("topology") == "declared_net_tie"
                                     for f in entry["diagnostics"]["findings"]))

    def test_blocked_endpoint_diagnostics_attribute_only_exact_grid_blockers(self):
        geom = canonical(pads=[pad(0x10, "A", 2, 2, 0.4, 0.4),
                               pad(0x11, "A", 8, 2, 0.4, 0.4),
                               pad(0x12, "B", 2, 2, 0.8, 0.8),
                               pad(0x13, "B", 5, 5, 0.8, 0.8)])
        plan = plan_for(geom)
        spec = job_spec(0x10, 0x11, (1, 1, 9, 6))
        entry = pcb_route.run_job(spec, plan, Routed(), Path("."), math.inf)
        self.assertEqual(entry["status"], "no_endpoint")
        diag = entry["diagnostics"]
        self.assertEqual(diag["classification"], "blocked_endpoints")
        start = diag["endpoints"]["start"]
        self.assertGreater(start["grid_nodes"], 0)
        self.assertEqual(start["free_nodes"], 0)
        self.assertEqual(start["blocker_uuids"], [uid(0x12)])
        blocker = start["blockers"][0]
        self.assertEqual((blocker["item"], blocker["net"], blocker["layer"]), (uid(0x12), "B", "F.Cu"))
        self.assertAlmostEqual(blocker["required_clearance_mm"], 0.1)
        self.assertGreater(blocker["required_model_blocked_nodes"], 0)
        self.assertTrue(diag["findings"])
        self.assertEqual(entry["bounds"]["region"], spec["region"])

    def blocked(self, job, problem, x, y, layer=0):
        return bool(problem.blocked[(layer, *at(job, x, y))])

    def test_fine_pitch_fanout_starts_inside_its_pad_between_neighbours_at_clearance(self):
        # 0.25 x 1 mm pads at 0.5 mm pitch: B, A, B; a 0.1 mm A track keeps 0.1 mm clearance. A node is blocked
        # below 0.1 + 0.05 + TOL + EPS + DELTA = 0.16868 mm from a neighbour's copper.
        geom = canonical(pads=[pad(0x10, "B", 4.5, 5, 0.25, 1), pad(0x11, "A", 5, 5, 0.25, 1),
                               pad(0x12, "B", 5.5, 5, 0.25, 1), pad(0x13, "A", 8, 5, 0.6, 0.6)])
        plan = plan_for(geom)
        job = Job(job_spec(0x11, 0x13, (3, 3, 9, 7), exit=["N"]), plan.board, plan, Routed())
        problem, reason = job.problem()
        self.assertIsNone(reason)
        self.assertEqual([self.blocked(job, problem, x, 5) for x in (4.775, 4.8, 5.2, 5.225)],
                         [True, False, False, True])
        starts = np.argwhere(problem.starts != NO_START)
        self.assertEqual(len(starts), 9 * 39)  # x 4.9..5.1, y 4.525..5.475: strictly inside the pad
        self.assertTrue((problem.starts[problem.starts != NO_START] == NONE).all())
        self.assertEqual(set(problem.allowed[problem.starts != NO_START].tolist()), {1 << N})
        self.assertEqual(int(problem.goals.sum()), 23 * 23)
        self.assertEqual(problem.step_costs, ((250, 354),))  # 0.025 mm and its diagonal at 10 000 per mm

    def test_arcs_slots_polygon_holes_and_cutouts_are_exact_obstacles(self):
        frame = {"id": uid(0x22), "kind": "shape", "net": "B", "layer": "F.Cu",
                 "polygons": [rect(2, 6, 4, 8, holes=[(2.5, 6.5, 3.5, 7.5)])]}
        arc = {"id": uid(0x20), "net": "B", "layer": "F.Cu", "kind": "arc", "start": [2, 2], "mid": [3, 1],
               "end": [4, 2], "width": 0.2, "locked": False}
        slot = pad(0x21, "", 6, 2, 0, 0, layers=("F.Cu", "B.Cu"), kind="np_thru_hole",
                   drill={"shape": "slot", "pos": [6, 2], "size": [0.5, 2.0], "rotation": 0})
        geom = canonical(pads=[slot, pad(0x23, "A", 1, 5, 0.4, 0.4), pad(0x24, "A", 9, 5, 0.4, 0.4)], tracks=[arc],
                         graphics=[frame], outline=rect(0, 0, 10, 10, holes=[(7, 7, 9, 9)]))
        plan = plan_for(geom)
        job = Job(job_spec(0x23, 0x24, (0.5, 0.5, 9.5, 9.5)), plan.board, plan, Routed())
        problem, _ = job.problem()
        cases = {
            # arc: centreline radius 1 about (3, 2), reach 0.1 + 0.0005 sagitta: blocked below 0.26818 mm
            (3, 2.1): False,   # 1.005 mm from the arc (0.1 mm from its chord, which is no copper)
            (3, 1.0): True, (3, 1.25): True, (3, 1.3): False,
            # oblong NPTH slot (6, 1.25)-(6, 2.75), radius 0.25: KiCad checks it as board edge too, so
            # max(hole clearance 0.25, edge clearance 0.3) + 0.05 + 0.25 -> blocked below 0.61768
            (6.55, 2): True, (6.6, 2): True, (6.625, 2): False, (6, 3.35): True, (6, 3.375): False,
            # frame copper with a 1 x 1 mm hole: the hole's centre is 0.5 mm from copper
            (3, 7): False, (2.4, 7): True,
            # board cut-out (7..9, 7..9): inside it, or below 0.3 + 0.05 + TOL + EPS + DELTA = 0.36868 mm
            (8, 8): True, (8, 6.5): False, (8, 6.65): True,
        }
        self.assertEqual({p: self.blocked(job, problem, *p) for p in cases}, cases)

    def test_sensitive_copper_is_projected_onto_the_other_layer_except_for_its_nets_and_references(self):
        geom = canonical(
            pads=[pad(0x31, "DP", 5, 8, 0.6, 0.6), pad(0x32, "A", 1, 2, 0.4, 0.4), pad(0x33, "A", 9, 2, 0.4, 0.4),
                  pad(0x34, "GND", 1, 3, 0.4, 0.4), pad(0x35, "GND", 9, 3, 0.4, 0.4)],
            tracks=[segment(0x30, "DP", "B.Cu", (1, 5), (9, 5))])
        usb = {"id": "usb", "nets": ["DP"], "reference_nets": ["GND"]}
        layers, region = ("F.Cu", "B.Cu"), (0.5, 0.5, 9.5, 9.5)

        def problem(net, start, goal, groups):
            plan = plan_for(geom, groups)
            job = Job(job_spec(start, goal, region, net=net, layers=layers), plan.board, plan, Routed())
            return job, job.problem()[0]
        job, a = problem("A", 0x32, 0x33, [usb])
        # F.Cu over the B.Cu DP track (reach 0.1): blocked below 0.05 + 0.1 + EPS + DELTA = 0.16768 mm
        self.assertEqual([self.blocked(job, a, 5, y) for y in (5, 5.15, 5.175)], [True, True, False])
        # B.Cu under the F.Cu DP pad (edge y 8.3): blocked below 0.05 + TOL + EPS + DELTA = 0.06868 mm
        self.assertEqual([self.blocked(job, a, 5, y, layer=1) for y in (8.2, 8.35, 8.375)], [True, True, False])
        for net, start, goal, groups in (("GND", 0x34, 0x35, [usb]), ("A", 0x32, 0x33, [])):
            job, other = problem(net, start, goal, groups)
            with self.subTest(net=net, groups=groups):
                self.assertFalse(self.blocked(job, other, 5, 5))
                self.assertFalse(self.blocked(job, other, 5, 8.35, layer=1))
        plan = plan_for(geom, [usb])
        crossing = [("F.Cu", (2_000_000, 4_000_000), (2_000_000, 6_000_000))]
        for net, start, goal, expected in (("A", 0x32, 0x33, 1), ("GND", 0x34, 0x35, 0)):
            job = Job(job_spec(start, goal, region, net=net, layers=layers), plan.board, plan, Routed())
            ends = (("F.Cu", (2_000_000, 4_000_000)), ("F.Cu", (2_000_000, 6_000_000)))
            found = [p for p in job.validate(crossing, [], ends) if "projection of sensitive group 'usb'" in p]
            with self.subTest(net=net):
                self.assertEqual(len(found), expected, found)

    def test_paths_become_merged_segments_and_vias_checked_exactly(self):
        geom = canonical(pads=[pad(0x40, "A", 2, 2, 0.4, 0.4), pad(0x41, "A", 8, 8, 0.4, 0.4),
                               pad(0x42, "B", 5, 3, 0.4, 0.4)])
        plan = plan_for(geom)
        job = Job(job_spec(0x40, 0x41, (0.5, 0.5, 9.5, 9.5), layers=("F.Cu", "B.Cu"),
                           via={"diameter": 0.6, "drill": 0.3, "layers": ["F.Cu", "B.Cu"], "max": 2}),
                  plan.board, plan, Routed())
        steps = [RouteStep(0, 10, 10, NONE), RouteStep(0, 10, 11, E), RouteStep(0, 10, 12, E),
                 RouteStep(0, 11, 13, SE), RouteStep(0, 12, 14, SE), RouteStep(1, 12, 14, NONE),
                 RouteStep(1, 13, 14, S), RouteStep(1, 14, 14, S), RouteStep(0, 14, 14, NONE),
                 RouteStep(1, 14, 14, NONE), RouteStep(1, 15, 14, S)]
        node = job.grid.node
        segments, vias = job.convert(steps)
        self.assertEqual(segments, [("F.Cu", node(10, 10), node(10, 12)), ("F.Cu", node(10, 12), node(12, 14)),
                                    ("B.Cu", node(12, 14), node(14, 14)), ("B.Cu", node(14, 14), node(15, 14))])
        self.assertEqual(vias, [node(12, 14), node(14, 14)])
        # B's pad edge is at x 4.8 and a 0.1 mm track's centreline needs 0.1 + 0.05 + TOL + EPS = 0.151001 mm
        ends = (("F.Cu", (2_000_000, 2_000_000)), ("F.Cu", (8_000_000, 8_000_000)))
        for x, bad in ((4.7, True), (4.649, True), (4.648, False)):
            line = [("F.Cu", (round(x * 1e6), 2_000_000), (round(x * 1e6), 4_000_000))]
            found = [p for p in job.validate(line, [], ends) if uid(0x42) in p]
            with self.subTest(x=x):
                self.assertEqual(bool(found), bad, found)
        self.assertTrue(any("two vias" in p for p in job.validate([], [node(12, 14), node(12, 14)], ends)))

    def test_margin_shapes_and_layer_restricted_edge_rules_keep_kicads_edge_clearance(self):
        # KiCad checks copper against Edge.Cuts and Margin shapes with edge_clearance evaluated on no layer, so a
        # rule limited to inner layers binds F.Cu copper too: 0.5 + 0.05 + TOL + EPS + DELTA = 0.56868 mm
        geom = canonical(pads=[pad(0x50, "A", 1, 5, 0.4, 0.4), pad(0x51, "A", 9, 5, 0.4, 0.4)])
        margin = {"id": uid(0x52), "footprint": None, "polygons": [rect(6, 6, 8, 8)]}
        plan = plan_for(geom, custom='(version 1) (rule "inner" (layer inner) (constraint edge_clearance (min 0.5)))',
                        edges={"stroke_max": 0.0, "margins": [margin]})
        job = Job(job_spec(0x50, 0x51, (0.5, 0.5, 9.5, 9.5)), plan.board, plan, Routed())
        problem, _ = job.problem()
        cases = {(5, 0.55): True, (5, 0.575): False,                  # the board edge y 0
                 (7, 7): True, (5.45, 7): True, (5.425, 7): False}   # the Margin rectangle 6..8
        self.assertEqual({p: self.blocked(job, problem, *p) for p in cases}, cases)
        ends = (("F.Cu", (1_000_000, 5_000_000)), ("F.Cu", (9_000_000, 5_000_000)))
        line = [("F.Cu", (5_450_000, 6_000_000), (5_450_000, 8_000_000))]
        self.assertTrue(any(uid(0x52) in p for p in job.validate(line, [], ends)))

    def test_physical_clearances_bind_own_net_copper_own_net_holes_and_the_board_edge(self):
        # U9's A pad: physical_clearance 0.4 to the job's A track; U8's A pad: physical_hole_clearance 0.3 to its
        # hole only; Edge.Cuts drawn with a 0.1 mm stroke: physical_clearance 0.6, beyond edge clearance 0.3
        def tht(n, y, size, ref):
            return pad(n, "A", 5, y, size, size, layers=("F.Cu", "B.Cu"), kind="thru_hole",
                       drill={"shape": "circle", "pos": [5, y], "size": [0.3, 0.3], "rotation": 0})
        geom = canonical(pads=[pad(0x60, "A", 1, 5, 0.4, 0.4), pad(0x61, "A", 9, 5, 0.4, 0.4),
                               tht(0x62, 2, 0.6, "U9"), tht(0x63, 8, 1.2, "U8")])
        custom = ('(version 1)'
                  ' (rule "U9" (constraint physical_clearance (min 0.4)) (condition "B.memberOfFootprint(\'U9\')"))'
                  ' (rule "U8" (constraint physical_hole_clearance (min 0.3)) (condition "B.memberOfFootprint(\'U8\')"))'
                  ' (rule "edge" (constraint physical_clearance (min 0.6))'
                  ' (condition "B.Type != \'Pad\' && B.Layer == \'Edge.Cuts\'"))')
        plan = plan_for(geom, custom=custom, items={uid(0x62): {"footprint": "U9"}, uid(0x63): {"footprint": "U8"}},
                        edges={"stroke_max": 0.1, "margins": []})
        job = Job(job_spec(0x60, 0x61, (0.5, 0.5, 9.5, 9.5)), plan.board, plan, Routed())
        problem, _ = job.problem()
        cases = {
            (5, 2.75): True, (5, 2.775): False,  # U9 copper edge y 2.3: 0.4 + 0.05 + TOL + EPS + DELTA = 0.46868
            # U8's hole (5, 8), radius 0.15: 0.3 + 0.05 + 0.15 + EPS + DELTA = 0.51768; its own-net copper is free
            (5, 8.5): True, (5, 8.525): False, (5.55, 8): False,
            # edge y 10 and half the stroke: 0.6 + 0.05 + 0.05 + TOL + EPS + DELTA = 0.71868
            (5, 9.3): True, (5, 9.275): False,
        }
        self.assertEqual({p: self.blocked(job, problem, *p) for p in cases}, cases)

    def test_physical_clearance_to_copper_a_job_must_touch_refuses_the_job(self):
        geom = canonical(pads=[pad(0x64, "A", 1, 5, 0.4, 0.4), pad(0x65, "A", 9, 5, 0.4, 0.4)],
                         zones=[zone(0x66, "A", "B.Cu", (0, 0, 10, 10))])
        two = ("F.Cu", "B.Cu")
        via_ = {"diameter": 0.6, "drill": 0.3, "layers": ["F.Cu", "B.Cu"], "max": 1}
        silk = ('(rule "s" (constraint physical_hole_clearance (min 0.2))'
                ' (condition "B.Type != \'Via\' && B.Type != \'Track\' && B.Layer == \'F.SilkS\'"))')
        cases = [
            ('(rule "p" (constraint physical_clearance (min 0.1)) (condition "B.Type == \'Pad\'"))', {}, "start item"),
            ('(rule "t" (constraint physical_clearance (min 0.1)) (condition "A.Type == \'Track\' && B.Type == \'Track\'"))',
             {}, "own"),
            ('(rule "z" (constraint physical_clearance (min 0.1)) (condition "B.Type == \'Zone\'"))', {"layers": two},
             "zone"),
            (silk, {"layers": two, "via": via_}, "non-copper"),
        ]
        for custom, changes, why in cases:
            plan = plan_for(geom, custom="(version 1) " + custom)
            spec = job_spec(0x64, 0x65, (0.5, 0.5, 9.5, 9.5), **changes)
            with self.subTest(why=why), self.assertRaises(ContractError) as caught:
                pcb_route._check_physical({"jobs": [spec]}, plan.rules, plan.board)
            self.assertIn(why, caught.exception.reason)
        plan = plan_for(geom, custom="(version 1) " + silk)  # holes only: a job without vias is not refused
        pcb_route._check_physical({"jobs": [job_spec(0x64, 0x65, (0.5, 0.5, 9.5, 9.5), layers=two)]}, plan.rules,
                                  plan.board)

    def test_group_net_jobs_keep_off_other_nets_copper_on_the_other_layers(self):
        geom = canonical(
            pads=[pad(0x70, "DP", 1, 5, 0.4, 0.4), pad(0x71, "DP", 9, 5, 0.4, 0.4)],
            tracks=[segment(0x72, "A", "B.Cu", (5, 1), (5, 9)), segment(0x73, "GND", "B.Cu", (3, 1), (3, 9)),
                    segment(0x74, "DM", "B.Cu", (7, 1), (7, 9))],
            zones=[zone(0x75, "B", "B.Cu", (1.5, 7, 2.5, 9))])
        usb = {"id": "usb", "nets": ["DP", "DM"], "reference_nets": ["GND"]}
        plan = plan_for(geom, [usb])
        job = Job(job_spec(0x70, 0x71, (0.5, 0.5, 9.5, 9.5), net="DP"), plan.board, plan, Routed())
        problem, _ = job.problem()
        # over the B.Cu A track (reach 0.1): blocked below 0.05 + 0.1 + EPS + DELTA = 0.16768 mm; over net B's
        # zone fill (exact, reach 0) below 0.06768 mm; never over the reference GND or the group's own DM
        cases = {(5.15, 6): True, (5.175, 6): False, (2, 8): True, (2, 6.95): True, (2, 6.925): False,
                 (3, 6): False, (7, 6): False}
        self.assertEqual({p: self.blocked(job, problem, *p) for p in cases}, cases)
        ends = (("F.Cu", (1_000_000, 5_000_000)), ("F.Cu", (9_000_000, 5_000_000)))
        line = [("F.Cu", (4_000_000, 6_000_000), (6_000_000, 6_000_000))]
        found = [p for p in job.validate(line, [], ends) if "sensitive group 'usb'" in p]
        self.assertEqual(len(found), 1, found)
        self.assertIn(uid(0x72), found[0])

    def test_a_paths_own_vias_keep_the_hole_to_hole_distance(self):
        geom = canonical(pads=[pad(0x40, "A", 2, 2, 0.4, 0.4), pad(0x41, "A", 8, 8, 0.4, 0.4)])
        plan = plan_for(geom)
        job = Job(job_spec(0x40, 0x41, (0.5, 0.5, 9.5, 9.5), layers=("F.Cu", "B.Cu"),
                           via={"diameter": 0.6, "drill": 0.3, "layers": ["F.Cu", "B.Cu"], "max": 4}),
                  plan.board, plan, Routed())
        ends = (("F.Cu", (2_000_000, 2_000_000)), ("F.Cu", (8_000_000, 8_000_000)))
        # hole to hole 0.25 between drills of radius 0.15: centres 0.55 mm + EPS apart at least
        for gap, bad in ((0.5, True), (0.55, True), (0.575, False)):
            vias = [(5_000_000, 5_000_000), (5_000_000 + round(gap * 1e6), 5_000_000)]
            found = [p for p in job.validate([], vias, ends) if "hole to hole" in p]
            with self.subTest(gap=gap):
                self.assertEqual(bool(found), bad, found)

    def test_the_time_budget_also_bounds_building_the_grid_and_checking_the_path(self):
        from kai import pcb_route_native
        from kai.pcb_route_native import RouteResult
        geom = canonical(pads=[pad(0x80, "A", 2, 2, 0.4, 0.4), pad(0x81, "A", 3, 2, 0.4, 0.4)])
        plan = plan_for(geom)
        spec = job_spec(0x80, 0x81, (0.5, 0.5, 9.5, 9.5))
        steps = (RouteStep(0, 60, 60, NONE),) + tuple(RouteStep(0, 60, c, E) for c in range(61, 101))
        clock = [0.0]

        def kernel(problem, *, backend, work, budgets):  # a valid path, returned after the deadline
            clock[0] = 200.0
            return RouteResult("routed", {}, 0.0, steps=steps, cost=1, expansions=1)
        with mock.patch.object(pcb_route, "time", mock.Mock(monotonic=lambda: clock[0])), \
                mock.patch.object(pcb_route_native, "route", kernel):
            entry = pcb_route.run_job(spec, plan, Routed(), Path("."), 100.0)
        self.assertEqual(entry["status"], "deadline", entry)
        with self.assertRaises(pcb_route.RouteDeadline):  # a deadline already gone stops building the grid
            Job(spec, plan.board, plan, Routed(), deadline=-1.0).problem()

    def test_existing_vias_are_obstacles_with_their_copper_on_each_layer(self):
        # a through via of net B: 0.6 mm on F.Cu, a 1 x 1 mm pad on B.Cu (edge x 5.5); the job routes on B.Cu:
        # blocked below 0.1 + 0.05 + TOL + EPS + DELTA = 0.16868 mm from that pad
        copper = {"F.Cu": [rect(4.7, 4.7, 5.3, 5.3)], "B.Cu": [rect(4.5, 4.5, 5.5, 5.5)]}
        geom = canonical(pads=[pad(0x90, "A", 1, 5, 0.4, 0.4, layers=("B.Cu",)),
                               pad(0x91, "A", 9, 5, 0.4, 0.4, layers=("B.Cu",))], vias=[via(0x92, "B", 5, 5, copper)])
        plan = plan_for(geom)
        job = Job(job_spec(0x90, 0x91, (0.5, 0.5, 9.5, 9.5), layers=("B.Cu",)), plan.board, plan, Routed())
        problem, _ = job.problem()
        self.assertEqual([self.blocked(job, problem, x, 5) for x in (5.65, 5.675)], [True, False])


class NativeKernelRegistrationTest(unittest.TestCase):
    def test_a_malformed_registration_is_refused_as_such(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t, "kernels.json")
            for registry in ({"schema": core.NATIVE_KERNELS_SCHEMA, "kernels": []}, {"kernels": "route"}):
                path.write_text(json.dumps(registry), encoding="utf-8")
                with self.subTest(registry=registry), mock.patch.object(core, "NATIVE_KERNELS", path), \
                        self.assertRaises(core.NativeKernelError):
                    core.native_kernel("route")


class EditProjectRouteTest(unittest.TestCase):
    def prepared(self):
        from test_acceptance import temp_run
        from kai import edit
        path = temp_run(self, {"work/proj/p.kicad_pcb": "work",
                               "work/proj/p.kicad_pro": "{}",
                               "work/proj/p.kicad_sch": "schematic",
                               "critical-nets.json": '{"nets": {}}'})
        run = Run(path)
        edit.edit_prepare(run, "placed")
        source = path / "scratch/edit/placed/proj/p.kicad_pcb"
        source.write_text("placed")
        return run, source

    def test_both_engines_route_selected_project_into_new_checked_edit(self):
        from kai import cli, edit, pcb_route_checks, history, route_source
        for engine in ("freerouting", "grid"):
            with self.subTest(engine=engine):
                run, source = self.prepared()
                original = (source.parent.parent / edit.EDIT_MARKER).read_bytes()
                args = argparse.Namespace(run=str(run.path), board="edit:placed", engine=engine, nets="A",
                                          exclude=None, allow_critical=False, allow_offboard=False, label="route",
                                          angle=None, no_fanout=False, jobs=None, timeout=10)
                facts = {"nets": ["A"], "footprints": [], "tracks": [], "vias": [], "zones": []}
                def router(run, selected, out, *args, **kw):
                    self.assertEqual(Path(selected).read_text(), "placed")
                    out.write_text("routed")
                    return {"ok": True}
                def grid_router(run, plan, cdir, out, work, args):
                    return router(run, source, out)
                def evaluate(run, cdir, pcb, *args, **kwargs):
                    if engine == "grid":
                        self.assertEqual(pcb_route_checks.job_file(run, pcb), cdir / "route-jobs.json")
                    return {"integrity": {"ok": True}}
                if engine == "grid":
                    args.nets, args.jobs = None, "jobs.json"
                    core.write_json(run.path / args.jobs, {})
                argv = ["route", str(run.path), "--board", "edit:placed", "--engine", engine, "--label", "route"]
                argv += ["--jobs", "jobs.json"] if engine == "grid" else ["--nets", "A"]
                with mock.patch.multiple(routing, board_facts=lambda *a: facts,
                                         evaluate_candidate=evaluate,
                                         _route_freerouting=router, _route_grid=grid_router), \
                     mock.patch.object(pcb_route, "load_jobs", return_value={"jobs": [{"net": "A"}]}), \
                     mock.patch.object(pcb_route, "prepare",
                                       return_value=argparse.Namespace(source_revision=route_source.select(
                                           run, "edit:placed")[2])) as prepare, \
                     mock.patch.object(edit, "edit_check", return_value={"acceptance": {"blocking": []}}) as check, \
                     mock.patch.object(pcb_route_checks, "route_checks",
                                       return_value={"blocking": [], "findings": []}), \
                     mock.patch.object(sys, "stdout", Captured()) as output:
                    self.assertEqual(cli.main(argv), 0)
                rec = json.loads(output.getvalue())
                label = rec["derived_edit"]
                self.assertNotEqual(label, "placed")
                derived = run.path / "scratch/edit" / label
                self.assertEqual((derived / "proj/p.kicad_pcb").read_text(), "routed")
                self.assertEqual((derived / "proj/p.kicad_sch").read_text(), "schematic")
                self.assertEqual(core.read_json(derived / edit.EDIT_MARKER)["base_sha256"],
                                 core.read_json(source.parent.parent / edit.EDIT_MARKER)["base_sha256"])
                self.assertEqual(check.call_count, 1)
                self.assertEqual((check.call_args.args[0].path, check.call_args.args[1]), (run.path, label))
                if engine == "grid":
                    self.assertEqual(prepare.call_args.kwargs["selector"], "edit:placed")
                self.assertEqual(source.read_text(), "placed")
                self.assertEqual((source.parent.parent / edit.EDIT_MARKER).read_bytes(), original)
                self.assertEqual(run.project_files("work")["pcb"].read_text(), "work")
                with mock.patch.object(sys, "stderr", Captured()) as error, self.assertRaises(SystemExit):
                    history.accept_candidate(run, rec, "not approval", {})
                self.assertIn(label, error.getvalue())

    def test_selected_edit_requires_unchanged_original_work_and_live_project(self):
        from kai import edit, route_source
        run, source = self.prepared()
        _, _, revision = route_source.select(run, "edit:placed")
        self.assertIn("proj/p.kicad_sch", revision["tree_sha256"])
        source.with_suffix(".kicad_sch").write_text("edited schematic")
        with self.assertRaisesRegex(ContractError, "STALE"):
            route_source.check(run, revision)
        source.with_suffix(".kicad_sch").write_text("schematic")
        marker = source.parent.parent / edit.EDIT_MARKER
        saved = marker.read_bytes()
        core.write_json(marker, {**core.read_json(marker), "prepared": "different"})
        with self.assertRaisesRegex(ContractError, "STALE"):
            route_source.check(run, revision)
        marker.write_bytes(saved)
        run.project_files("work")["pcb"].write_text("new work")
        with self.assertRaisesRegex(ContractError, "STALE"):
            route_source.select(run, "edit:placed")
        self.assertEqual(source.read_text(), "placed")

    def test_failed_selected_integrity_leaves_diagnostics_without_a_derived_edit(self):
        from kai import edit
        run, source = self.prepared()
        args = argparse.Namespace(board="edit:placed", timeout=10)
        base = {"nets": ["A"], "footprints": [], "tracks": [], "vias": [], "zones": []}
        with mock.patch.multiple(
                routing, board_facts=lambda *a: base,
                _route_freerouting=lambda *a, **kw: {"ok": True},
                evaluate_candidate=lambda *a, **kw: {"integrity": {
                    "ok": False, "issues": [{"type": "incomplete policy check"}]}}), \
                mock.patch.object(edit, "edit_check", return_value={"acceptance": {"blocking": []}}):
            candidate = routing.make_candidate(run, "freerouting", "invalid", {"A"}, set(), args)
        self.assertFalse(candidate["evaluation"]["integrity"]["ok"])
        self.assertNotIn("derived_edit", candidate)
        self.assertEqual(sorted(p.name for p in (run.path / "scratch/edit").iterdir()), ["placed"])
        self.assertTrue((Path(candidate["dir"]) / "candidate.json").is_file())
        self.assertEqual(source.read_text(), "placed")
        self.assertEqual(run.project_files("work")["pcb"].read_text(), "work")

    def test_source_check_reloads_policy_after_on_disk_change(self):
        from kai import route_source
        run, _ = self.prepared()
        _, _, revision = route_source.select(run, "edit:placed")
        meta = core.read_json(run.meta_path)
        meta["profile"] = {**(meta.get("profile") or {}), "style": {
            "angle": 90, "fillet_radius_mm": 0.25}}
        core.write_json(run.meta_path, meta)
        with self.assertRaisesRegex(ContractError, "STALE"):
            route_source.check(run, revision)

    def test_router_integrity_uses_selected_rules_not_original_work_rules(self):
        from kai import route_source, pcb_route_checks
        run, source = self.prepared()
        source.with_suffix(".kicad_pro").write_text('{"edited_rules": true}')
        source.with_suffix(".kicad_dru").write_text("(version 1)")
        _, _, revision = route_source.select(run, "edit:placed")
        cdir = run.path / "candidates/001-freerouting-edit"
        mirror = route_source.mirror(run, source.parent.parent, cdir / "project")
        mirror["pcb"].write_text("routed")
        drc = {"by_severity": {}, "by_type": {}, "unconnected_count": 0, "parity_count": 0}
        with mock.patch.multiple(routing, board_facts=lambda *a: {},
                                 run_drc=lambda *a: drc,
                                 compute_metrics=lambda *a: {"totals": {}, "netclass_width_violations": []},
                                 integrity=lambda *a: {"ok": True, "issues": []}), \
             mock.patch.object(pcb_route_checks, "route_checks",
                               return_value={"blocking": [], "findings": []}) as policy:
            result = routing.evaluate_candidate(run, cdir, mirror["pcb"], mirror["pro"], {}, set(), {"A"},
                                                source_revision=revision)
        self.assertTrue(result["integrity"]["ok"], result)
        self.assertEqual(policy.call_args.kwargs["source_revision"], revision)
        mirror["pro"].write_text("{}")
        with self.assertRaisesRegex(ContractError, "context differs"):
            route_source.check_project(run, cdir / "project", revision, routed=True)

    def test_unprepared_applied_and_nonproject_sources_refuse(self):
        from kai import route_source
        run, source = self.prepared()
        for selector in ("original", "candidate:x", "scratch:scratch/x.kicad_pcb", str(source)):
            with self.subTest(selector=selector), self.assertRaises(ContractError):
                route_source.select(run, selector)
        marker = source.parent.parent / "kai-edit.json"
        marker.write_text("{}")
        with self.assertRaisesRegex(ContractError, "prepared"):
            route_source.select(run, "edit:placed")
        run.meta["accepted"].append({"candidate": "manual:PLACED"})
        with mock.patch.object(sys, "stderr", Captured()) as error, self.assertRaises(SystemExit):
            route_source.select(run, "edit:placed")
        self.assertIn("already applied", error.getvalue())

    def test_changed_schematic_during_route_keeps_failed_diagnostics_not_new_edit(self):
        from kai import route_source
        run, source = self.prepared()
        _, _, revision = route_source.select(run, "edit:placed")
        def route(run, src, out, *args):
            out.write_text("routed")
            source.with_suffix(".kicad_sch").write_text("concurrent schematic")
            return {"ok": True}
        with mock.patch.object(routing, "board_facts", return_value={}), \
             mock.patch.object(routing, "_route_freerouting", side_effect=route), \
             mock.patch.object(sys, "stderr", Captured()) as error, self.assertRaises(SystemExit):
            routing.make_candidate(run, "freerouting", "stale", {"A"}, set(),
                                   argparse.Namespace(board="edit:placed"), source_revision=revision)
        record = core.read_json(next((run.path / "candidates").glob("*/candidate.json")))
        self.assertFalse(record["route"]["ok"])
        self.assertNotIn("derived_edit", record)
        self.assertIn("STALE", error.getvalue())
        self.assertEqual(source.read_text(), "placed")
        self.assertEqual(run.project_files("work")["pcb"].read_text(), "work")
        self.assertEqual([p.name for p in (run.path / "scratch/edit").iterdir()], ["placed"])

    def test_refine_reevaluate_and_accept_refuse_edit_derived_context(self):
        from kai import history
        run, _ = self.prepared()
        directory = run.path / "candidates/001-grid-edit"
        directory.mkdir(parents=True)
        core.write_json(directory / "candidate.json",
                        {"id": directory.name, "source_revision": {"selector": "edit:placed"},
                         "derived_edit": "route-result"})
        args = argparse.Namespace(run=str(run.path), candidate=directory.name)
        for command, message in ((routing.cmd_refine, "unsupported"),
                                 (routing.cmd_reevaluate, "refresh from work"),
                                 (history.cmd_accept, "route-result")):
            with self.subTest(command=command.__name__), mock.patch.object(sys, "stderr", Captured()) as error, \
                 self.assertRaises(SystemExit):
                command(args)
            self.assertIn(message, error.getvalue())


class RefinedGridCandidateTest(unittest.TestCase):
    def test_a_refined_grid_candidate_records_its_own_engine(self):
        from kai import pcb_route_checks
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        patcher = mock.patch.object(runmod, "RUNS", Path(t.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(core.set_active_run, None)
        run_dir = Path(t.name) / "20260101-000000-refine"
        for rel in ("work/proj/p.kicad_pcb", "work/proj/p.kicad_pro"):
            (run_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            (run_dir / rel).write_text("{}" if rel.endswith(".kicad_pro") else "(kicad_pcb)")
        (run_dir / "run.json").write_text(json.dumps({"project_rel_dir": "proj", "project_name": "p",
                                                      "copied_dirs": ["proj"], "accepted": []}))
        cid = "001-grid-jobs"
        cdir = run_dir / "candidates" / cid
        (cdir / "project" / "proj").mkdir(parents=True)
        (cdir / "project" / "proj" / "p.kicad_pcb").write_text("(kicad_pcb)")
        (cdir / "_route").mkdir()
        (cdir / "_route" / "base-facts.json").write_text(json.dumps({"tracks": [], "vias": [], "nets": ["A"]}))
        (cdir / "route-jobs.json").write_text("{}")
        (cdir / "candidate.json").write_text(json.dumps({"id": cid, "engine": "grid", "source_pcb": "x",
                                                         "ripup_nets": ["A"], "excluded_nets": []}))

        def run_drc(pcb, out_dir, label):
            (Path(out_dir) / f"drc-{label}.raw.json").write_text(json.dumps({"violations": []}))
        stubs = {"run_drc": run_drc, "critical_set": lambda run: set(),
                 "evaluate_candidate": lambda *a: {"integrity": {"ok": True, "issues": []}}}
        with mock.patch.multiple(routing, **stubs), mock.patch.object(sys, "stdout", Captured()):
            self.assertEqual(routing.cmd_refine(argparse.Namespace(run=str(run_dir), candidate=cid, max_iter=1)), 0)
        new = next(d for d in (run_dir / "candidates").iterdir() if d.name != cid)
        record = json.loads((new / "candidate.json").read_text(encoding="utf-8"))
        self.assertEqual((record["engine"], record["refined_from"]), ("refine", cid))
        self.assertIsNone(pcb_route_checks.job_file(Run(run_dir), Path(record["pcb"])))


# --------------------------------------------------------------------------
# KiCad 10 and the native kernel: kai route --engine grid on a two-layer board
# --------------------------------------------------------------------------

class Captured(io.StringIO):
    def reconfigure(self, **_):
        pass


PRO = json.dumps({"board": {"design_settings": {"rules": {"min_clearance": 0.15, "min_track_width": 0.15}}},
                  "net_settings": {"classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.25,
                                                "via_diameter": 0.6, "via_drill": 0.3}]},
                  "meta": {"filename": "p.kicad_pro", "version": 3}})
# A and B items closer than 0.5 mm violate it; KiCad's netclass clearance alone would allow 0.2 mm.
DRU = "(version 1)\n(rule \"A to B\" (constraint clearance (min 0.5)) (condition \"A.NetName == 'A' && B.NetName == 'B'\"))\n"


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadGridRouteTest(unittest.TestCase):
    """R1.1 and R2.1 (net A) on either side of a B track at x 15 (y 8..12); a dangling A track 0x102 the job
    removes. kfp(n) has UUID 0x10000 + 16 n and its pad 1 (net A) + 8."""

    @classmethod
    def setUpClass(cls):
        from kai.pcb_native.build import MsvcUnavailable, build
        from test_acceptance import kboard, kfp, kicad_run, kseg
        local = ROOT / "tools" / "pcb-native"
        local.mkdir(parents=True, exist_ok=True)
        cls.tmp = tempfile.TemporaryDirectory(prefix="test-grid-", dir=local)
        cls.addClassCleanup(cls.tmp.cleanup)
        root = Path(cls.tmp.name).resolve()
        try:
            record = build(root / "build", "route")
        except MsvcUnavailable as exc:
            raise unittest.SkipTest(f"grid routing needs the MSVC x64 route kernel: {exc}") from exc
        registration = root / "kernels.json"
        registration.write_text(json.dumps({"schema": core.NATIVE_KERNELS_SCHEMA, "kernels": {"route": {
            "build_record": record.relative_to(root).as_posix(),
            "build_record_sha256": hashlib.sha256(record.read_bytes()).hexdigest()}}}), encoding="utf-8")
        for patcher in (mock.patch.object(core, "NATIVE_KERNELS", registration),
                        mock.patch.object(runmod, "RUNS", root / "runs")):
            patcher.start()
            cls.addClassCleanup(patcher.stop)
        cls.addClassCleanup(core.set_active_run, None)
        margin = ('(gr_rect (start 30 2) (end 34 4) (stroke (width 0.2) (type default)) (fill none) '
                  f'(layer "Margin") (uuid "{uid(0xE3)}"))')
        board = kboard(kfp(1, "R1", 10, 10), kfp(2, "R2", 20, 10), kseg(0x100, "B", 15, 8, 15, 12),
                       kseg(0x102, "A", 25, 20, 27, 20), margin)
        board = board.replace('(44 "Edge.Cuts" user)', '(44 "Edge.Cuts" user) (45 "Margin" user)')
        project = {"p.kicad_pcb": board, "p.kicad_pro": PRO, "p.kicad_dru": DRU}
        cls.run_dir = kicad_run(root / "runs", "20260101-000000-grid", project, project)
        (cls.run_dir / "critical-nets.json").write_text(json.dumps({"nets": {"B": {}}}), encoding="utf-8")
        cls.work = Run(cls.run_dir).project_files()["pcb"]
        cls.work_bytes = cls.work.read_bytes()
        cls.code, cls.rec, _ = cls.route(cls.jobs([cls.job()], remove=True), "main")

    @classmethod
    def job(cls, **changes):
        value = {"id": "a1", "net": "A", "start": {"pad": {"ref": "R1", "number": "1"}},
                 "goal": {"pad": {"ref": "R2", "number": "1"}}, "region": [9, 4, 22, 15],
                 "grid": {"pitch": 0.05}, "layers": ["F.Cu"]}
        value.update(changes)
        return value

    @classmethod
    def jobs(cls, jobs, remove=False):
        run = Run(cls.run_dir)
        effective = pcb_route_spec.effective_policy({}, None)
        if remove:
            jobs[0] = dict(jobs[0], remove=[uid(0x102)])
        return {"schema": pcb_route_spec.JOBS_SCHEMA, "units": "mm",
                "input_hashes": pcb_io.input_hashes(run, run.project_files()["pcb"]),
                "policy_sha256": pcb_route_spec.policy_sha256(effective), "jobs": jobs}

    @classmethod
    def route(cls, doc, label, **flags):
        """kai route --engine grid on `doc`: (exit code, candidate record, stderr); a refusal (kai's die) gives
        (its message, None, stderr)."""
        path = cls.run_dir / "scratch" / f"jobs-{label}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(doc), encoding="utf-8")
        args = argparse.Namespace(run=str(cls.run_dir), nets=None, exclude=None, allow_critical=False,
                                  allow_offboard=False, engine="grid", label=label, passes=1, threads=0, timeout=600,
                                  angle=None, no_fanout=False, jobs=str(path), **flags)
        out, err = Captured(), Captured()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            try:
                code = routing.cmd_route(args)
            except SystemExit:
                return err.getvalue(), None, err.getvalue()
        return code, json.loads(out.getvalue()), err.getvalue()

    def candidates(self):
        return sorted(p.name for p in (self.run_dir / "candidates").iterdir())

    def test_the_routed_job_set_is_an_ordinary_candidate_with_exactly_its_copper(self):
        self.assertEqual(self.code, 0, self.rec and self.rec["route"])
        route, cand_dir = self.rec["route"], self.run_dir / "candidates" / self.rec["id"]
        self.assertEqual((self.rec["engine"], self.rec["ripup_nets"], route["ok"]), ("grid", ["A"], True))
        self.assertEqual(route["jobs"][0]["status"], "routed")
        self.assertEqual(route["removed"], [uid(0x102)])
        self.assertEqual(len(route["added"]), route["jobs"][0]["segments"])
        self.assertEqual(self.work.read_bytes(), self.work_bytes)  # work/ is untouched until accepted
        evaluation = self.rec["evaluation"]
        self.assertTrue(evaluation["integrity"]["ok"], evaluation["integrity"])
        self.assertFalse([t for t in evaluation["drc"]["by_type"] if t.startswith("error:")], evaluation["drc"])
        resolved = json.loads((cand_dir / "route-jobs.json").read_text(encoding="utf-8"))
        self.assertEqual(resolved["input_hashes"], pcb_io.input_hashes(Run(self.run_dir), self.work))
        self.assertEqual((resolved["jobs"][0]["start"]["item"], resolved["jobs"][0]["goal"]["item"]),
                         (uid(0x10018), uid(0x10028)))
        # every new 0.25 mm A segment keeps the custom 0.5 mm from the 0.2 mm B track: centrelines 0.725 apart
        delta = json.loads((cand_dir / "_route" / "delta.json").read_text(encoding="utf-8"))
        from shapely.geometry import LineString as Line
        track = Line([(15, 8), (15, 12)])
        added = [op["item"] for op in delta["operations"] if op["op"] == "add_segment"]
        self.assertTrue(added)
        self.assertGreaterEqual(min(Line([o["start"], o["end"]]).distance(track) for o in added), 0.725)
        self.assertEqual({o["width"] for o in added}, {pcb_route.kicad_mm(250_000)})

    def test_kicad_rule_values_and_custom_rules_bind_the_plan(self):
        run = Run(self.run_dir)
        plan = pcb_route.prepare(run, self.jobs([self.job()]), timeout=600)
        ops = plan.rules.ops
        self.assertEqual((ops["board"]["min_clearance"], ops["new"]["A"]["track"]["F.Cu"]), (0.15, 0.2))
        self.assertEqual(ops["netclasses"]["A"]["track_width"], 0.25)
        b_track = plan.rules.props(uid(0x100), "track", "B", layer="F.Cu")
        r1_gnd = plan.rules.props(uid(0x10019), "pad", "GND", layer="F.Cu")
        new = plan.rules.new_track("A", "F.Cu")
        self.assertEqual(plan.rules.pair("clearance", new, b_track, "F.Cu"), 0.5)
        self.assertEqual(plan.rules.pair("clearance", new, r1_gnd, "F.Cu"), 0.2)
        # KiCad's edge model beyond the outline: the widest Edge.Cuts stroke (kboard: 0.05) and the Margin
        # rectangle 30..34 x 2..4 as its 0.2 mm stroke draws it, a ring 29.9..34.1 x 1.9..4.1 around 30.1..33.9 x
        # 2.1..3.9 (round outer corners drawn inside by at most the tolerance)
        edges = ops["edges"]
        self.assertEqual(edges["stroke_max"], 0.05)
        self.assertEqual([m["id"] for m in edges["margins"]], [uid(0xE3)])
        ring = pcb_route._shape(edges["margins"][0]["polygons"])
        self.assertEqual(len(ring.interiors), 1)
        tol = plan.geometry["provenance"]["tolerance"]
        for got, want in zip(ring.bounds, (29.9, 1.9, 34.1, 4.1)):
            self.assertAlmostEqual(got, want, delta=tol)
        for got, want in zip(ring.interiors[0].bounds, (30.1, 2.1, 33.9, 3.9)):
            self.assertAlmostEqual(got, want, delta=1e-6)
        self.assertFalse(list((self.run_dir / "tmp").glob("pcb-route-plan-*")))  # its tmp/ folder is gone

    def test_refusals_come_before_any_routing_and_write_no_candidate(self):
        before = self.candidates()
        stale = self.jobs([self.job()])
        stale["input_hashes"]["board"] = "0" * 64
        cases = [(stale, {}, "stale input hash"),
                 (self.jobs([self.job(net="B", start={"item": uid(0x100)}, goal={"item": uid(0x100)})]), {},
                  "critical nets ['B']"),
                 (self.jobs([self.job(width=0.05)]), {}, "track_width on F.Cu must lie"),
                 (self.jobs([self.job(region=[9, 4, 200, 150], grid={"pitch": 0.01})]), {}, "kernel budget")]
        for doc, flags, message in cases:
            with self.subTest(message=message):
                code, rec, _ = self.route(doc, "refused", **flags)
                self.assertIsNone(rec)
                self.assertIn(message, code)
        with mock.patch.object(core, "NATIVE_KERNELS", self.run_dir / "no-kernels.json"):
            code, rec, _ = self.route(self.jobs([self.job()]), "refused")
        self.assertIn("build it with", code)
        self.assertEqual(self.candidates(), before)
        self.assertEqual(self.work.read_bytes(), self.work_bytes)

    def test_an_incomplete_job_set_yields_no_candidate_board_only_reports(self):
        unreachable = self.job(id="a2", region=[9, 4, 14, 15])  # R2.1 lies outside this job's region
        code, rec, _ = self.route(self.jobs([self.job(), unreachable]), "incomplete")
        self.assertEqual(code, 1)
        route = rec["route"]
        self.assertFalse(route["ok"])
        self.assertEqual([j["status"] for j in route["jobs"]], ["routed", "no_endpoint"])
        self.assertIn("a2: no_endpoint", route["error"])
        self.assertNotIn("evaluation", rec)
        _, pcb = routing.candidate_paths(Run(self.run_dir), rec)
        self.assertEqual(pcb.read_bytes(), self.work_bytes)


class GridEffortTest(unittest.TestCase):
    def test_grid_effort_dispatch_memory_clamp_cell_limits_and_refusals(self):
        from types import SimpleNamespace
        from test_acceptance import temp_run
        from kai import cli, dispatch, job_schema, pcb_build, pcb_route_intent, pcb_route_native
        from kai.pcb_route_native import RouteBudgets, RouteResult

        geom = canonical(pads=[pad(0x10, "A", 2, 2, 0.4, 0.4), pad(0x11, "A", 8, 2, 0.4, 0.4)])
        spec = job_spec(0x10, 0x11, (1, 1, 9, 6))
        run_path = temp_run(self, {"work/proj/p.kicad_pcb": "board", "work/proj/p.kicad_pro": "{}",
                                   "critical-nets.json": '{"nets": {}}'})
        run = Run(run_path)
        jobs_doc = {"schema": "kai.route-jobs/2", "units": "mm",
                    "input_hashes": {"board": "a" * 64, "project": None, "rules": None},
                    "policy_sha256": "c" * 64, "jobs": [spec], "orders": [[spec["id"]]]}
        core.write_json(run_path / "jobs.json", jobs_doc)

        # (a) CLI dispatch with --grid-effort 4 scales labels, queue, max_cells, max_bytes, and shared expansions 4x
        seen_prepare, seen_budgets = [], []

        def fake_prepare(r, doc, *, timeout=600, selector="work", grid_effort=1):
            seen_prepare.append(grid_effort)
            plan = plan_for(geom)
            plan.hashes = dict(jobs_doc["input_hashes"])
            plan.kernel = {"build_record": "p", "build_record_sha256": "b" * 64}
            plan.resolved = dict(jobs_doc)
            plan.grid_effort = grid_effort
            return plan

        def fake_route(problem, *, backend, work, budgets=RouteBudgets()):
            seen_budgets.append(budgets)
            return RouteResult("no_path", {}, 0.01, expansions=10)

        out, err = Captured(), Captured()
        with mock.patch.object(pcb_route, "load_jobs", return_value=jobs_doc), \
                mock.patch.object(pcb_route, "prepare", side_effect=fake_prepare), \
                mock.patch.object(pcb_route_native, "route", side_effect=fake_route), \
                mock.patch.object(routing, "board_facts", return_value={"nets": ["A"], "footprints": [], "tracks": []}), \
                mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            rc = cli.main(["route", str(run_path), "--engine", "grid", "--jobs", "jobs.json",
                           "--grid-effort", "4", "--label", "eff4"])
        self.assertEqual(rc, 1, err.getvalue())
        self.assertEqual(seen_prepare, [4])
        self.assertEqual(len(seen_budgets), 1)
        b = seen_budgets[0]
        self.assertEqual((b.max_cells, b.max_labels, b.max_queue, b.max_expansions, b.max_bytes),
                         (16_000_000, 16_000_000, 16_000_000, 200_000_000, 2 * 1024 ** 3))
        rec = json.loads(out.getvalue())
        self.assertEqual(rec["route"]["budget"]["max_expansions"], 200_000_000)
        bounds = rec["route"]["jobs"][0]["bounds"]
        self.assertEqual((bounds["grid_effort"], bounds["max_cells"], bounds["max_labels"],
                          bounds["max_queue"], bounds["max_expansions"], bounds["max_bytes"]),
                         (4, 16_000_000, 16_000_000, 16_000_000, 200_000_000, 2 * 1024 ** 3))

        # (b) High-cell job clamps labels==queue into the 2 GiB kernel memory formula and <= 32M
        big_plan = plan_for(geom)
        big_plan.grid_effort = 4
        fake_job = SimpleNamespace(
            grid=SimpleNamespace(cells=16_000_000, width=4000, height=4000, layers=["F.Cu"]),
            problem=lambda: (object(), None),
        )
        big_budgets = []
        with mock.patch.object(pcb_route, "Job", return_value=fake_job), \
                mock.patch.object(pcb_route_native, "route",
                                  side_effect=lambda prob, *, backend, work, budgets: (
                                      big_budgets.append(budgets), RouteResult("no_path", {}, 0.01, expansions=1))[1]):
            big_entry = pcb_route.run_job(spec, big_plan, Routed(), run_path, math.inf)
        bb = big_budgets[0]
        self.assertEqual(bb.max_labels, bb.max_queue)
        self.assertLess(bb.max_labels, 16_000_000)
        self.assertEqual(bb.max_bytes, 2 * 1024 ** 3)
        kernel_mem = (16_000_000 * 8 + 16_000_000 + 16_000_000 * 10 * 8
                      + bb.max_labels * 48 + bb.max_queue * 40 + bb.max_path * 8)
        self.assertLessEqual(kernel_mem, 2 * 1024 ** 3)
        self.assertEqual(big_entry["bounds"]["max_labels"], bb.max_labels)
        self.assertEqual(big_entry["bounds"]["grid_effort"], 4)
        e8_raw = pcb_route_native.effort_budgets(8)
        self.assertEqual((e8_raw.max_cells, e8_raw.max_labels, e8_raw.max_queue),
                         (32_000_000, 32_000_000, 32_000_000))
        e8 = pcb_route_native.effort_budgets(8, cells=1000, plane=1000)
        self.assertEqual(e8.max_labels, e8.max_queue)
        self.assertLessEqual(e8.max_labels, 32_000_000)
        self.assertLessEqual(1000 * 88 + 1000 + e8.max_labels * 88 + e8.max_path * 8, 2 * 1024 ** 3)

        # (c) Cell limit scales in both _check_rules and compile_intent
        wide_spec = job_spec(0x10, 0x11, (0, 0, 50, 50), layers=("F.Cu",))  # 2001*2001 = 4,004,001 cells
        rules = Rules(rule_values(), parse_rules(""))
        with self.assertRaisesRegex(ContractError, "kernel budget"):
            pcb_route._check_rules({"jobs": [wide_spec]}, rules, ["F.Cu", "B.Cu"], grid_effort=1)
        pcb_route._check_rules({"jobs": [wide_spec]}, rules, ["F.Cu", "B.Cu"], grid_effort=2)

        wide_geom = canonical(
            pads=[pad(0x10, "A", 10, 10, 0.4, 0.4), pad(0x11, "A", 110, 110, 0.4, 0.4)],
            outline=rect(0, 0, 120, 120),
        )
        with mock.patch.object(pcb_build, "extract_source", return_value=(None, None, wide_geom)):
            with self.assertRaisesRegex(ContractError, "budget 4000000"):
                pcb_route_intent.compile_intent(run, connects=[(uid(0x10), uid(0x11))], margin=5.0, pitch=0.05,
                                                layers=["F.Cu"], via_max=0, grid_effort=1)
            _, compiled = pcb_route_intent.compile_intent(run, connects=[(uid(0x10), uid(0x11))], margin=5.0, pitch=0.05,
                                                          layers=["F.Cu"], via_max=0, grid_effort=2)
            self.assertEqual(len(compiled["jobs"]), 1)

        # (d) Refused with freerouting, out of range 1..8, and rejected by job closed schema; dispatch defaults to 1
        for bad_argv in (
            ["route", str(run_path), "--engine", "freerouting", "--grid-effort", "2"],
            ["route", str(run_path), "--engine", "freerouting", "--grid-effort", "1"],
            ["route", str(run_path), "--engine", "grid", "--jobs", "jobs.json", "--grid-effort", "0"],
            ["route", str(run_path), "--engine", "grid", "--jobs", "jobs.json", "--grid-effort", "9"],
        ):
            with self.subTest(bad_argv=bad_argv), mock.patch.object(sys, "stderr", Captured()), \
                    self.assertRaises(SystemExit) as cm:
                cli.main(bad_argv)
            self.assertNotEqual(cm.exception.code, 0)

        with self.assertRaises(ValueError):
            job_schema.validate_request({
                "schema": "kai.job-request/1", "request_id": "a" * 32, "run_id": "example",
                "operation": "stage.route",
                "parameters": {"label": "r1", "engine": "grid", "jobs": "jobs.json", "grid_effort": 2},
            })
        job_req = job_schema.validate_request({
            "schema": "kai.job-request/1", "request_id": "a" * 32, "run_id": "example",
            "operation": "stage.route",
            "parameters": {"label": "r1", "engine": "grid", "jobs": "jobs.json"},
        })
        seen_ns = []
        with mock.patch.object(routing, "cmd_route", side_effect=lambda ns: (seen_ns.append(ns), 0)[1]):
            self.assertEqual(dispatch.execute_request(job_req, run_dir=run_path), 0)
        self.assertIsNone(seen_ns[-1].grid_effort)
