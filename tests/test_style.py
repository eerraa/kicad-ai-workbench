"""Routing style (kailib.style), `kai fillet` (scripts/fillet_ops.py, kailib.fillet) and the routing-style parts of
kai compare / inefficiency. Synthetic facts need no KiCad; the fillet tests run KiCad 10's
pcbnew and kicad-cli on synthetic boards in temp runs (skipped without KiCad)."""
import argparse
import io
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import core, fillet, routing, style  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.board import board_facts  # noqa: E402
from kai.run import Run  # noqa: E402

KICAD = core.KICAD_PY.exists() and core.KICAD_CLI.exists()
S90 = {"angle": 90, "fillet_radius_mm": 0.25}
S45 = {"angle": 45, "fillet_radius_mm": None}


def seg(id_, start, end, net="A", layer="F.Cu", width=0.2):
    return {"id": id_, "kind": "segment", "net": net, "layer": layer, "start": list(start), "end": list(end),
            "width": width, "length": math.dist(start, end)}


def arc(id_, start, mid, end, net="A", layer="F.Cu", width=0.2):
    return dict(seg(id_, start, end, net, layer, width), kind="arc", mid=list(mid))


def facts(tracks, footprints=()):
    return {"tracks": list(tracks), "footprints": list(footprints), "vias": [], "zones": [], "nets": ["A", "B"]}


def r6(p):
    return [round(p[0], 6), round(p[1], 6)]


def fillet_at(p, u1, u2, r, prefix="f", leg=5.0, net="A"):
    """Two legs of length `leg` from corner p along u1 and u2 (unit, 90 degrees apart), filleted with radius r:
    [leg 1, arc, leg 2]."""
    a = r6((p[0] + u1[0] * r, p[1] + u1[1] * r))
    b = r6((p[0] + u2[0] * r, p[1] + u2[1] * r))
    k = r * (math.sqrt(2) - 1) / math.sqrt(2)
    m = r6((p[0] + (u1[0] + u2[0]) * k, p[1] + (u1[1] + u2[1]) * k))
    return [seg(f"{prefix}1", r6((p[0] + u1[0] * leg, p[1] + u1[1] * leg)), a, net),
            arc(f"{prefix}a", a, m, b, net), seg(f"{prefix}2", b, r6((p[0] + u2[0] * leg, p[1] + u2[1] * leg)), net)]


def kinds(res):
    return sorted((v["id"], v["kind"]) for v in res["violations"])


class ParseStyleTest(unittest.TestCase):
    def dies(self, value):
        with mock.patch.object(sys, "stderr", io.StringIO()) as err, self.assertRaises(SystemExit):
            style.parse_style(value, "profile 'x'")
        return err.getvalue()

    def test_valid_and_absent(self):
        self.assertIsNone(style.parse_style(None, "p"))
        self.assertEqual(style.parse_style({"angle": 90, "fillet_radius_mm": 0.25}, "p"),
                         {"angle": 90, "fillet_radius_mm": 0.25})
        self.assertEqual(style.parse_style({"angle": 45.0}, "p"), {"angle": 45, "fillet_radius_mm": None})

    def test_invalid(self):
        for bad in ({"angle": 30}, {"angle": True}, {"fillet_radius_mm": 0.25}, {"angle": 90, "fillet_radius_mm": 0},
                    {"angle": 90, "fillet_radius_mm": "0.25"}, {"angle": 90, "radius": 1}, [90], "90"):
            with self.subTest(value=bad):
                self.assertIn("style must be", self.dies(bad))


class SegmentRuleTest(unittest.TestCase):
    def test_orthogonal_and_diagonal(self):
        f = facts([seg("h", (0, 0), (5, 0)), seg("v", (5, 0), (5, -3)), seg("d", (5, -3), (7, -5)),
                   seg("odd", (7, -5), (9, -4))])
        self.assertEqual(kinds(style.check(S90, f)), [("d", "segment_off_angle"), ("odd", "segment_off_angle")])
        self.assertEqual(kinds(style.check(S45, f)), [("odd", "segment_off_angle")])

    def test_short_diagonal_jog_counts_but_nanometre_rounding_does_not(self):
        f = facts([seg("jog", (0, 0), (0.002, 0.002)), seg("round", (0, 1), (5, 1.000001)), seg("zero", (3, 3), (3, 3))])
        self.assertEqual(kinds(style.check(S90, f)), [("jog", "segment_off_angle")])

    def test_ses_rounding_tolerance_allows_half_unit_diagonal_and_blocks_full_unit_axis(self):
        # One end of a -45° diagonal shifted by (+50 nm, +50 nm) (SES 0.1 um half-unit rounding): 70.71 nm normal.
        ses_diag = seg("ses_diag", (0.0, 0.0), (1.00005, -0.99995))
        # Axis segment shifted sideways by one full SES unit (100 nm normal) and a 2,000 nm jog.
        axis_100nm = seg("axis_100nm", (0.0, 0.0), (5.0, 0.0001))
        jog_2000nm = seg("jog", (0.0, 0.0), (0.002, 0.002))
        self.assertEqual(kinds(style.check(S45, facts([ses_diag, axis_100nm]))),
                         [("axis_100nm", "segment_off_angle")])
        self.assertEqual(kinds(style.check(S90, facts([axis_100nm, jog_2000nm]))),
                         [("axis_100nm", "segment_off_angle"), ("jog", "segment_off_angle")])
        # Keep fillet_ops.GRID_TOL_NM coupled with style.SEGMENT_TOL_MM.
        src = fillet.FILLET_OPS.read_text(encoding="utf-8")
        self.assertIn(f"GRID_TOL_NM = {round(style.SEGMENT_TOL_MM * 1e6)}", src)

    def test_rotated_footprint_pad_entry(self):
        def fp(rot, pos=(10.0, 10.0)):
            return {"ref": "U1", "rot": rot, "pads": [{"number": "1", "net": "A", "pos": list(pos), "layers": ["F.Cu"]}]}
        at30 = (10 + 2 * math.cos(math.radians(30)), 10 + 2 * math.sin(math.radians(30)))
        at120 = (10 + 2 * math.cos(math.radians(120)), 10 + 2 * math.sin(math.radians(120)))
        entry, entry2, other = seg("e", r6(at30), (10, 10)), seg("e2", r6(at120), (10, 10)), seg("x", (10, 10), (12, 11))
        res = style.check(S90, facts([entry, entry2, other], [fp(30.0)]))
        self.assertEqual(kinds(res), [("x", "segment_off_angle")])  # 30 + k*90 only
        self.assertEqual(res["pad_entries"], 2)
        self.assertIn("footprint's 30", res["violations"][0]["detail"])
        # the exception needs the footprint's angle, its net, its layer and the pad position
        self.assertEqual(kinds(style.check(S90, facts([entry], [fp(30.0, pos=(10.0, 10.5))]))), [("e", "segment_off_angle")])
        self.assertEqual(kinds(style.check(S90, facts([dict(entry, net="B")], [fp(30.0)]))), [("e", "segment_off_angle")])
        self.assertEqual(kinds(style.check(S90, facts([dict(entry, layer="B.Cu")], [fp(30.0)]))),
                         [("e", "segment_off_angle")])
        # a footprint at a multiple of 45 degrees gets no exception: 45 is not 0/90
        diag = seg("d", r6((10 + math.sqrt(2), 10 + math.sqrt(2))), (10, 10))
        self.assertEqual(kinds(style.check(S90, facts([diag], [fp(45.0)]))), [("d", "segment_off_angle")])


class ArcRuleTest(unittest.TestCase):
    def test_tangent_corner_fillet_is_allowed(self):
        f = facts(fillet_at((10, 0), (-1, 0), (0, 1), 0.25))
        res = style.check(S90, f)
        self.assertEqual((res["violations"], res["fillets"]), ([], 1))
        diag = [(-math.sqrt(0.5), -math.sqrt(0.5)), (math.sqrt(0.5), -math.sqrt(0.5))]
        f45 = facts(fillet_at((10, 10), *diag, 0.5))
        self.assertEqual(kinds(style.check(S45, f45)), [])
        self.assertEqual(sorted(k for _, k in kinds(style.check(S90, f45))),  # 90-degree corner of diagonals
                         ["arc_not_fillet", "segment_off_angle", "segment_off_angle"])

    def test_two_fillets_meeting_directly(self):
        # a 0.5 mm jog filleted with r 0.25 at both corners: the middle leg is used up, the arcs meet
        one, two = fillet_at((10, 0), (-1, 0), (0, 1), 0.25, "p"), fillet_at((10, 0.5), (0, -1), (1, 0), 0.25, "q")
        res = style.check(S90, facts([one[0], one[1], two[1], two[2]]))
        self.assertEqual((res["violations"], res["fillets"]), ([], 2))

    def test_curves_and_loose_arcs_are_flagged(self):
        leg1, fil, leg2 = fillet_at((10, 0), (-1, 0), (0, 1), 0.25)
        c60 = arc("c60", (0, 0), r6((1 - math.cos(math.radians(30)), -math.sin(math.radians(30)))),
                  r6((1 - math.cos(math.radians(60)), -math.sin(math.radians(60)))), net="B")
        cases = {"loose end": [leg1, fil], "kinked": [leg1, fil, seg("k", leg2["start"], (11, 3))],
                 "60 degrees": [c60]}
        for name, tracks in cases.items():
            with self.subTest(case=name):
                found = [v for v in style.check(S90, facts(tracks))["violations"] if v["kind"] == "arc_not_fillet"]
                self.assertEqual(len(found), 1)
        self.assertIn("sweeps 60.0", style.check(S90, facts([c60]))["violations"][0]["detail"])
        kinked = style.check(S90, facts(cases["kinked"]))["violations"]
        arc_v = next(v for v in kinked if v["kind"] == "arc_not_fillet")
        self.assertEqual(sorted(arc_v["ids"]), ["f1", "fa", "k"])  # the arc and the tracks at its ends


class GateCheckTest(unittest.TestCase):
    def test_no_style_no_judgement(self):
        res = style.gate_check(None, facts([seg("d", (0, 0), (1, 1))]), facts([]))
        self.assertEqual(res, {"blocking": [], "diagnostics": {"style": None}})

    def test_new_violations_block_existing_only_reported(self):
        leg1, fil, leg2 = fillet_at((10, 0), (-1, 0), (0, 1), 0.25)
        kinked = [seg("old", (0, 5), (1, 6)), leg1, fil, seg("k", leg2["start"], (11, 3))]
        res = style.gate_check(S90, facts([*kinked, seg("new", (0, 8), (1, 9))]), facts(kinked))
        self.assertEqual(len(res["blocking"]), 1)
        self.assertIn("1 violation(s) the current board does not have", res["blocking"][0])
        d = res["diagnostics"]
        self.assertEqual((d["new_by_kind"], d["existing_by_kind"]),
                         ({"segment_off_angle": 1}, {"arc_not_fillet": 1, "segment_off_angle": 2}))
        # turning the leg at an unchanged fillet's end makes that arc's violation new too
        res = style.gate_check(S90, facts([leg1, fil, seg("k", leg2["start"], (11, 3))]), facts([leg1, fil, leg2]))
        self.assertEqual(res["diagnostics"]["new_by_kind"], {"arc_not_fillet": 1, "segment_off_angle": 1})
        self.assertEqual(style.gate_check(S90, facts(fillet_at((10, 0), (-1, 0), (0, 1), 0.25)), facts([]))["blocking"],
                         [])

    def test_loose_arc_after_a_leg_move_blocks(self):
        base = facts(fillet_at((10, 0), (-1, 0), (0, 1), 0.25))
        leg1, fil, leg2 = base["tracks"]
        moved = dict(leg2, start=[leg2["start"][0] + 1, leg2["start"][1]], end=[leg2["end"][0] + 1, leg2["end"][1]])
        res = style.gate_check(S90, facts([leg1, fil, moved]), base)
        self.assertEqual(res["diagnostics"]["new_by_kind"], {"arc_not_fillet": 1})  # the unchanged arc, now loose
        self.assertEqual(len(res["blocking"]), 1)
        self.assertIn("1 violation(s) the current board does not have", res["blocking"][0])

    def test_old_non_fillet_arc_stays_old_beside_a_new_fillet(self):
        c60 = arc("c60", (0, 0), r6((1 - math.cos(math.radians(30)), -math.sin(math.radians(30)))),
                  r6((1 - math.cos(math.radians(60)), -math.sin(math.radians(60)))))
        q = (5.5, c60["end"][1])
        filleted = fillet_at(q, (-1, 0), (0, 1), 0.25)  # as kai fillet does: f1 shortened at its far end
        self.assertEqual(filleted[0]["start"], c60["end"])
        base = facts([c60, seg("f1", c60["end"], q), seg("f2", q, filleted[2]["end"])])
        res = style.gate_check(S90, facts([c60, *filleted]), base)
        self.assertEqual(res["blocking"], [])
        d = res["diagnostics"]
        self.assertEqual((d["new_by_kind"], d["existing_by_kind"], d["fillets"]), ({}, {"arc_not_fillet": 1}, 1))

    def test_matched_by_geometry_not_kiid(self):
        old = seg("d", (0, 5), (1, 6))
        churned = dict(old, id="d-new", start=old["end"], end=old["start"])  # re-routed: new KIID, reversed
        res = style.gate_check(S90, facts([churned, seg("e", (0, 8), (1, 9))]), facts([old]))
        d = res["diagnostics"]
        self.assertEqual(([v["id"] for v in d["new"]], [v["id"] for v in d["existing"]]), (["e"], ["d-new"]))
        self.assertEqual(len(res["blocking"]), 1)


class NoMidTest(unittest.TestCase):
    def test_arcs_without_mid_are_unknown_with_a_message(self):
        leg1, fil, leg2 = fillet_at((10, 0), (-1, 0), (0, 1), 0.25)
        stale = {k: v for k, v in fil.items() if k != "mid"}  # facts of a kai before arc mid points
        f = dict(facts([leg1, stale, leg2]), board="C:/runs/r/candidates/009-x/project/p.kicad_pcb")
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            res = style.check(S90, f)
            j = style.jogs(f)
        self.assertEqual(kinds(res), [("fa", "arc_unknown")])
        self.assertIn("candidates/009-x/project/p.kicad_pcb", res["violations"][0]["detail"])
        self.assertIn("kai reevaluate", res["violations"][0]["detail"])
        self.assertIn("1 arc(s) in the board facts of C:/runs/r/candidates/009-x/project/p.kicad_pcb have no mid point",
                      err.getvalue())
        self.assertEqual(j["A"], 1)  # the arc itself; its ends are not judged


class JogTest(unittest.TestCase):
    def test_jogs(self):
        sharp = [seg("a", (0, 0), (5, 0), "S"), seg("b", (5, 0), (5, 5), "S")]
        straight = [seg("c", (0, 1), (5, 1), "T"), seg("d", (5, 1), (9, 1), "T")]
        filleted = fillet_at((10, 0), (-1, 0), (0, 1), 0.25, net="F")
        one, two = fillet_at((20, 0), (-1, 0), (0, 1), 0.25, "p", net="W"), fillet_at((20, 0.5), (0, -1), (1, 0), 0.25, "q", net="W")
        j = style.jogs(facts(sharp + straight + filleted + [one[0], one[1], two[1], two[2]]))
        self.assertEqual((j["S"], j["T"], j["F"], j["W"]), (1, 0, 1, 2))


class Captured(io.TextIOWrapper):
    def __init__(self):
        super().__init__(io.BytesIO(), encoding="utf-8")

    def getvalue(self) -> str:
        self.flush()
        return self.buffer.getvalue().decode("utf-8")


def temp_run(case, files, meta=None) -> Path:
    t = tempfile.TemporaryDirectory()
    case.addCleanup(t.cleanup)
    p = mock.patch.object(runmod, "RUNS", Path(t.name))
    p.start()
    case.addCleanup(p.stop)
    case.addCleanup(core.set_active_run, None)
    run = Path(t.name) / "20260101-000000-style"
    for rel, text in files.items():
        (run / rel).parent.mkdir(parents=True, exist_ok=True)
        (run / rel).write_text(text, encoding="utf-8")
    (run / "reports").mkdir(parents=True, exist_ok=True)
    (run / "run.json").write_text(json.dumps({"project_rel_dir": "proj", "project_name": "p", "copied_dirs": ["proj"],
                                              "accepted": [], **(meta or {})}))
    return run


def drc_summary(unconnected_by_net):
    return json.dumps({"unconnected_by_net": unconnected_by_net, "unconnected_count": sum(unconnected_by_net.values())})


class CompareTest(unittest.TestCase):
    def setUp(self):
        off = facts([seg("d", (0, 0), (1, 1))])
        ok = facts(fillet_at((10, 0), (-1, 0), (0, 1), 0.25))
        cand = {"id": "001-freerouting-x", "engine": "freerouting", "route": {"ok": True, "seconds": 1},
                "evaluation": {"drc": {"unconnected_count": 7}, "netclass_width_violations": 0,
                               "width_semantics": "preferred-width/1", "preferred_width_deviations": 2}}
        failed = {"id": "002-freerouting-y", "engine": "freerouting", "route": {"ok": False}}
        self.files = {"reports/baseline-original/facts-original.json": json.dumps(off),
                      "reports/baseline-work/facts-work.json": json.dumps(ok),
                      "reports/baseline-original/drc-original.json": drc_summary({"GND": 2, "/AGND": 1, "SIG": 4}),
                      "reports/baseline-work/drc-work.json": drc_summary({}),
                      "candidates/001-freerouting-x/candidate.json": json.dumps(cand),
                      "candidates/001-freerouting-x/facts.json": json.dumps(off),
                      "candidates/001-freerouting-x/drc-candidate.json": drc_summary({"vss": 3, "N": 4}),
                      "candidates/002-freerouting-y/candidate.json": json.dumps(failed)}

    def compare(self, meta):
        run_dir = temp_run(self, self.files, meta)
        rec = {"route": {"ok": True, "seconds": 0}, "engine": "-", "evaluation": {"drc": {}}}
        out = Captured()
        with mock.patch.object(routing, "baseline_record", lambda run, target="work": dict(rec, id=target)), \
                mock.patch.object(sys, "stdout", out):
            routing.cmd_compare(argparse.Namespace(run=str(run_dir), candidates=[]))
        return {r["id"]: r for r in json.loads((run_dir / "reports/comparison.json").read_text())}, out.getvalue()

    def test_gnd_unconnected_and_style_violations(self):
        rows, text = self.compare({"profile": {"style": S90}})
        self.assertEqual({k: (r["gnd_unconnected"], r["style_violations"]) for k, r in rows.items()},
                         {"original": (3, 1), "work": (0, 0), "001-freerouting-x": (3, 1),
                          "002-freerouting-y": (None, None)})
        self.assertEqual(rows["original"]["style_by_kind"], {"segment_off_angle": 1})
        self.assertEqual((rows["001-freerouting-x"]["result_state"], rows["002-freerouting-y"]["result_state"]),
                         ("unknown", None))
        self.assertIn("result_state", text.splitlines()[0].split(" | "))
        self.assertIn("001-freerouting-x: unknown result: ", text)
        header = text.splitlines()[0].split(" | ")
        self.assertIn("gnd_unconnected", header)
        self.assertIn("style_violations", header)
        self.assertIn("preferred_width_deviations", header)
        self.assertNotIn("width_violations", header)
        cand_row = next(line.split(" | ") for line in text.splitlines()[1:]
                        if line.startswith("001-freerouting-x | "))
        self.assertEqual(cand_row[header.index("preferred_width_deviations")], "2")
        self.assertIn("not a quality verdict on its own", text)

    def test_no_style_in_the_profile(self):
        rows, text = self.compare({"profile": {}})
        self.assertEqual({r["style_violations"] for r in rows.values()}, {None})
        self.assertEqual(rows["original"]["gnd_unconnected"], 3)
        self.assertIn("defines no routing style", text)


class InefficiencyJogTest(unittest.TestCase):
    def test_arcs_count_as_jogs_and_arc_nets_are_listed_apart(self):
        wiggle = [arc(f"w{i}", (i, 0), (i + 0.5, 0.5 * (-1) ** i), (i + 1, 0), net="W") for i in range(8)]
        stairs = []
        x = y = 0.0
        for i in range(8):
            nx, ny = (x + 1, y) if i % 2 == 0 else (x, y + 1)
            stairs.append(seg(f"z{i}", (x, 20 + y), (nx, 20 + ny), net="Z"))
            x, y = nx, ny
        pads = lambda net, a, b: [{"number": "1", "net": net, "pos": list(a)}, {"number": "2", "net": net, "pos": list(b)}]  # noqa: E731
        f = facts(wiggle + stairs, [{"ref": "R1", "rot": 0, "pads": pads("W", (0, 0), (8, 0))},
                                    {"ref": "R2", "rot": 0, "pads": pads("Z", (0, 20), (4, 24))}])
        f["nets"], f["schema"] = ["W", "Z"], routing.FACTS_SCHEMA
        run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "board", "work/proj/p.kicad_pro": "{}",
                                  "reports/baseline-work/facts-work.json": json.dumps(f)})
        out = Captured()
        with mock.patch.object(routing, "baseline_record", lambda run: {}), mock.patch.object(sys, "stdout", out):
            routing.cmd_inefficiency(argparse.Namespace(run=str(run_dir), candidate=None, detour=9.0,
                                                        vias_per_connection=1.0, segments_per_10mm=6.0, top=20))
        res = json.loads(out.getvalue())
        self.assertEqual([(r["net"], r["jogs"]) for r in res["candidates"]], [("Z", 7)])
        self.assertEqual([(r["net"], r["jogs"], r["arcs"]) for r in res["arc_nets_flagged"]], [("W", 8, 8)])
        self.assertEqual(res["arc_nets_skipped"], ["W"])
        self.assertIn("8 jogs (8 arcs)", res["arc_nets_flagged"][0]["reasons"][0])


# --------------------------------------------------------------------------
# kai fillet on synthetic boards (KiCad 10)
# --------------------------------------------------------------------------

NETS = {"": 0, "A": 1, "B": 2, "GND": 3}


def uid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012x}"


def kboard(*items) -> str:
    layers = ('(0 "F.Cu" signal) (31 "B.Cu" signal) (36 "B.SilkS" user "B.Silkscreen") '
              '(37 "F.SilkS" user "F.Silkscreen") (38 "B.Mask" user) (39 "F.Mask" user) (44 "Edge.Cuts" user)')
    edge = f'(gr_rect (start 0 0) (end 40 30) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts") ' \
           f'(uuid "{uid(0xE1)}"))'
    nets = "".join(f'(net {n} "{name}")' for name, n in NETS.items())
    return (f'(kicad_pcb (version 20240108) (generator "kai_test") (generator_version "8.0") '
            f'(general (thickness 1.6) (legacy_teardrops no)) (paper "A4") (layers {layers}) '
            f'(setup (pad_to_mask_clearance 0)) {nets} {edge} {" ".join(items)})\n')


def kpath(n, net, *pts, w=0.2, widths=None):
    return " ".join(f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {(widths or {}).get(i, w)}) '
                    f'(layer "F.Cu") (net {NETS[net]}) (uuid "{uid(n + i)}"))' for i, (a, b) in enumerate(zip(pts, pts[1:])))


def kvia(n, net, x, y):
    return f'(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {NETS[net]}) (uuid "{uid(n)}"))'


ZONE = (f'(zone (net 3) (net_name "GND") (layer "B.Cu") (uuid "{uid(0x900)}") (hatch edge 0.5) '
        '(connect_pads (clearance 0.2)) (min_thickness 0.2) (filled_areas_thickness no) '
        '(fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 30 20) (xy 38 20) (xy 38 28) (xy 30 28))) '
        '(filled_polygon (layer "B.Cu") (pts (xy 30.5 20.5) (xy 37.5 20.5) (xy 37.5 27.5) (xy 30.5 27.5))))')
# a via of net B just inside the 90-degree corner of A at (21, 20): clear of the legs, too close to a 1 mm fillet
CLEAR_VIA = (round(21 - 0.9 / math.sqrt(2), 4), round(20 + 0.9 / math.sqrt(2), 4))
FILLET_BOARD = kboard(
    kpath(0x100, "A", (2, 2), (8, 2), (8, 8)),                       # filleted, r 1
    kpath(0x110, "B", (12, 2), (16, 2), (16, 2.6), (20, 2.6)),         # two corners share a 0.6 mm leg: r 0.3, leg used up
    kpath(0x120, "GND", (24, 2), (28, 2), (28, 6)),                    # critical net
    kpath(0x130, "A", (2, 12), (6, 12), (6, 16)), kvia(0x138, "A", 6, 12),        # via at the corner
    kpath(0x140, "B", (12, 12), (12.03, 12), (12.03, 16)),             # leg too short
    kpath(0x150, "A", (16, 20), (21, 20), (21, 25)), kvia(0x158, "B", *CLEAR_VIA),  # clearance
    kpath(0x160, "A", (26, 16), (26, 12), (26.4, 12)), kvia(0x168, "A", 26.4, 12),  # arc end would sit on the via
    kpath(0x170, "B", (2, 22), (6, 22), (6, 26), widths={1: 0.3}),     # legs of different widths
    kpath(0x180, "B", (30, 12), (33, 12), (34, 13)),                   # a 45-degree bend: not a corner
    kpath(0x190, "A", (33, 2), (35, 4), (37, 2)),                      # 90 degrees between diagonals: off the grid
    ZONE)
EXPECTED = {"corners_90": 10, "filleted": 3, "radius_shrunk": 2, "smallest_radius_mm": 0.3, "consumed_legs_removed": 1,
            "other_bends": 1, "left_sharp_total": 7,
            "left_sharp": {"arc_end_on_via_or_pad": 1, "clearance": 1, "corner_on_via_or_pad": 1, "critical_net": 1,
                           "off_angle": 1, "short_legs": 1, "width_differs": 1}}


def tracks_by_id(f):
    return {t["id"]: t for t in f["tracks"]}


def shortened(before, after) -> bool:
    """`after` is `before` cut back along its own line (same net, layer, width)."""
    (ax, ay), (bx, by) = before["start"], before["end"]
    length = math.hypot(bx - ax, by - ay)

    def on(p):
        along = ((p[0] - ax) * (bx - ax) + (p[1] - ay) * (by - ay)) / length
        return abs((bx - ax) * (p[1] - ay) - (by - ay) * (p[0] - ax)) / length < 1e-6 and -1e-6 <= along <= length + 1e-6
    return (all(before[k] == after[k] for k in ("net", "layer", "width", "kind"))
            and on(after["start"]) and on(after["end"]) and after["length"] < before["length"])


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class FilletOpsTest(unittest.TestCase):
    """scripts/fillet_ops.py with KiCad's pcbnew: which corners get fillets and what else changes (nothing)."""

    def test_fillets_only_on_eligible_corners(self):
        with tempfile.TemporaryDirectory() as t:
            src, out = Path(t, "b.kicad_pcb"), Path(t, "out.kicad_pcb")
            src.write_text(FILLET_BOARD, encoding="utf-8")
            Path(t, "skip.json").write_text('["GND"]')
            rc, stdout, err, _ = core.run_cmd([core.KICAD_PY, fillet.FILLET_OPS, "--board", src, "--out", out,
                                               "--radius", "1", "--skip-nets", Path(t, "skip.json"), "--angle", "90"],
                                              timeout=300)
            self.assertEqual(rc, 0, err)
            res = json.loads(stdout.strip().splitlines()[-1])
            before, after = board_facts(src, Path(t, "f0.json")), board_facts(out, Path(t, "f1.json"))
        self.assertEqual({k: res[k] for k in EXPECTED}, EXPECTED)
        b, a = tracks_by_id(before), tracks_by_id(after)
        arcs = [x for i, x in a.items() if i not in b]
        self.assertEqual((len(arcs), {x["kind"] for x in arcs}), (3, {"arc"}))
        self.assertEqual(sorted(round(style.arc_geometry(x)["radius"], 4) for x in arcs), [0.3, 0.3, 1.0])
        self.assertEqual(sorted(set(b) - set(a)), [uid(0x111)])  # the used-up middle leg
        changed = [i for i in set(a) & set(b) if a[i] != b[i]]
        self.assertEqual(len(changed), 4)  # A's two legs and B's outer legs
        self.assertTrue(all(shortened(b[i], a[i]) for i in changed))
        self.assertEqual(sorted(c["ids"][0] for c in res["filleted_corners"]), sorted(x["id"] for x in arcs))
        found = style.check(S90, after)  # only the drawn 45-degree bend and the diagonal legs, all unchanged
        self.assertEqual(sorted(v["id"] for v in found["violations"]), [uid(0x181), uid(0x190), uid(0x191)])
        self.assertEqual(found["fillets"], 3)
        for k in ("footprints", "vias", "zones", "nets"):  # zone fills too: never refilled (order may change)
            key = (lambda x: json.dumps(x, sort_keys=True))
            self.assertEqual(sorted(before[k], key=key), sorted(after[k], key=key), k)


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KaiFilletTest(unittest.TestCase):
    """kai fillet: scratch edit copy, fillets, `kai edit --check` (DRC, acceptance gate); work/ untouched."""

    def test_edit_copy_with_fillets_passes_the_check(self):
        pro = json.dumps({"meta": {"filename": "p.kicad_pro", "version": 3}})
        board = kboard(kpath(0x100, "A", (2, 2), (8, 2), (8, 8)), kpath(0x120, "GND", (24, 2), (28, 2), (28, 6)))
        files = {f"{tree}/proj/{name}": text for tree in ("work", "original")
                 for name, text in (("p.kicad_pcb", board), ("p.kicad_pro", pro))}
        files["critical-nets.json"] = json.dumps({"nets": {"GND": {}}})
        run_dir = temp_run(self, files, {"profile": {"style": S90}})
        out = Captured()
        with mock.patch.object(sys, "stdout", out):
            code = fillet.cmd_fillet(argparse.Namespace(run=str(run_dir), label="f1", radius=None, min_radius=0.05,
                                                        force=False))
        self.assertEqual(code, 0)
        rep = json.loads((run_dir / "reports/edit-f1.json").read_text(encoding="utf-8"))
        self.assertEqual((rep["fillet"]["radius_mm"], rep["fillet"]["radius_from"]), (0.25, "profile style"))
        self.assertEqual((rep["fillet"]["filleted"], rep["fillet"]["left_sharp"]), (1, {"critical_net": 1}))
        self.assertEqual(rep["acceptance"]["blocking"], [])
        self.assertEqual(rep["drc"]["regressions"], [])
        self.assertEqual(rep["files"]["changed"], ["proj/p.kicad_pcb"])
        self.assertEqual(rep["pcb"]["critical_nets_copper_changed"], [])
        self.assertEqual((run_dir / "work/proj/p.kicad_pcb").read_text(encoding="utf-8"), board)
        self.assertEqual((rep["fillet"]["drc"]["rounds"], rep["fillet"]["drc"]["verified"]), (1, True))
        text = out.getvalue()
        self.assertIn("1 filleted, 1 left sharp: 1 critical net", text)
        self.assertIn("kai edit 20260101-000000-style f1 --apply", text)

    def fillet_by_a_cutout(self, severities: dict) -> tuple:
        """kai fillet r 1 on a board where one corner's arc would break min_copper_edge_clearance (0.5 mm), under
        the project DRC severities `severities`; returns the edit report, stdout and stderr."""
        design = {"rules": {"min_copper_edge_clearance": 0.5}, **({"rule_severities": severities} if severities else {})}
        pro = json.dumps({"board": {"design_settings": design}, "meta": {"filename": "p.kicad_pro", "version": 3}})
        cutout = (f'(gr_rect (start 10 10) (end 14 14) (stroke (width 0.05) (type default)) (fill none) '
                  f'(layer "Edge.Cuts") (uuid "{uid(0xE2)}"))')
        board = kboard(cutout,
                       # round the cutout corner (14, 14) 0.51 mm off its edges: an r 1 arc passes it at 0.35 mm
                       kpath(0x100, "A", (5, 14.61), (14.61, 14.61), (14.61, 5)),
                       kpath(0x110, "B", (20, 5), (25, 5), (25, 10)),  # filleted
                       kpath(0x120, "B", (30, 5), (32, 7), (34, 5)))   # diagonal legs: off the 0/90 grid
        files = {f"{tree}/proj/{name}": text for tree in ("work", "original")
                 for name, text in (("p.kicad_pcb", board), ("p.kicad_pro", pro))}
        files["critical-nets.json"] = json.dumps({"nets": {"GND": {}}})
        run_dir = temp_run(self, files, {"profile": {"style": S90}})
        out, err = Captured(), io.StringIO()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            code = fillet.cmd_fillet(argparse.Namespace(run=str(run_dir), label="f2", radius=1.0, min_radius=0.05,
                                                        force=False))
        self.assertEqual(code, 0)
        return json.loads((run_dir / "reports/edit-f2.json").read_text(encoding="utf-8")), out.getvalue(), err.getvalue()

    def test_off_grid_corners_and_new_drc_violations_stay_sharp(self):
        rep, out, err = self.fillet_by_a_cutout({})
        f = rep["fillet"]
        self.assertEqual((f["angle"], f["filleted"], f["left_sharp"]), (90, 1, {"drc_violation": 1, "off_angle": 1}))
        self.assertEqual((f["drc"]["rounds"], f["drc"]["verified"]), (2, True))
        self.assertEqual([(c["net"], c["at_mm"], c["types"]) for c in f["drc"]["left_sharp"]],
                         [("A", [14.61, 14.61], ["copper_edge_clearance"])])
        self.assertEqual(rep["drc"]["regressions"], [])
        self.assertEqual(rep["acceptance"]["blocking"], [])
        # only B's corner changed: its 2 legs shortened (2 removed, 2 added) and 1 arc added; A is untouched
        self.assertEqual(rep["pcb"]["copper"], {"B": {"added": 3, "removed": 2}})
        self.assertIn("1 the fillet made a new DRC violation", out)
        self.assertIn("fillet DRC round 1: 1 fillet(s) made new DRC violations ['copper_edge_clearance']", err)

    def test_a_check_the_project_ignores_still_keeps_a_corner_sharp(self):
        """The fillet's DRC rounds are the edit gate's strict DRC: copper_edge_clearance, which the project ignores,
        is raised there too, so the corner stays sharp instead of the gate refusing the whole edit."""
        rep, _, err = self.fillet_by_a_cutout({"copper_edge_clearance": "ignore"})
        f = rep["fillet"]
        self.assertEqual((f["filleted"], f["left_sharp"]), (1, {"drc_violation": 1, "off_angle": 1}))
        self.assertEqual([(c["net"], c["types"]) for c in f["drc"]["left_sharp"]], [("A", ["copper_edge_clearance"])])
        self.assertEqual(rep["acceptance"]["blocking"], [])
        self.assertEqual(rep["pcb"]["copper"], {"B": {"added": 3, "removed": 2}})
        self.assertIn("['copper_edge_clearance']", err)

    def test_a_leg_already_in_an_ignored_violation_stays_sharp(self):
        """A leg whose far end already breaks a check the project ignores: shortening it for a fillet makes the
        gate count that old violation as new (a changed item, never a rigid move), so the corner stays sharp."""
        design = {"rules": {"min_copper_edge_clearance": 0.5}, "rule_severities": {"copper_edge_clearance": "ignore"}}
        pro = json.dumps({"board": {"design_settings": design}, "meta": {"filename": "p.kicad_pro", "version": 3}})
        board = kboard(kpath(0x100, "A", (5, 5), (12, 5), (12, 29.75)),  # ends 0.15 mm (copper) off the edge y 30
                       kpath(0x110, "B", (20, 5), (25, 5), (25, 10)))    # filleted
        files = {f"{tree}/proj/{name}": text for tree in ("work", "original")
                 for name, text in (("p.kicad_pcb", board), ("p.kicad_pro", pro))}
        files["critical-nets.json"] = json.dumps({"nets": {"GND": {}}})
        run_dir = temp_run(self, files, {"profile": {"style": S90}})
        with mock.patch.object(sys, "stdout", Captured()), mock.patch.object(sys, "stderr", io.StringIO()):
            code = fillet.cmd_fillet(argparse.Namespace(run=str(run_dir), label="f3", radius=1.0, min_radius=0.05,
                                                        force=False))
        self.assertEqual(code, 0)
        rep = json.loads((run_dir / "reports/edit-f3.json").read_text(encoding="utf-8"))
        f = rep["fillet"]
        self.assertEqual((f["filleted"], f["left_sharp"]), (1, {"drc_violation": 1}))
        self.assertEqual([(c["net"], c["at_mm"], c["types"]) for c in f["drc"]["left_sharp"]],
                         [("A", [12.0, 5.0], ["copper_edge_clearance"])])
        self.assertEqual(rep["acceptance"]["blocking"], [])
        self.assertEqual(rep["pcb"]["copper"], {"B": {"added": 3, "removed": 2}})

    def test_refusals(self):
        run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "x", "work/proj/p.kicad_pro": "{}"}, {"profile": {}})
        for kw, msg in (({"radius": None}, "give --radius"), ({"radius": 0.25, "min_radius": 0.5}, "--min-radius"),
                        ({"radius": 0.25}, "kai classify")):
            with self.subTest(msg=msg), mock.patch.object(sys, "stderr", io.StringIO()) as err, \
                    self.assertRaises(SystemExit):
                fillet.cmd_fillet(argparse.Namespace(**{"run": str(run_dir), "label": "x", "min_radius": 0.05,
                                                        "force": False, **kw}))
            self.assertIn(msg, err.getvalue())
        self.assertFalse((run_dir / "scratch").exists())


if __name__ == "__main__":
    unittest.main()
