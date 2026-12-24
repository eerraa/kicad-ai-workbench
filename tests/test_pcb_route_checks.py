"""Routing-policy checks of the acceptance gate (kailib.pcb_route_checks) and the policy's ground_returns and rails
(kailib.pcb_route_spec); every expected value is hand-derived.

Canonical geometry is hand-built: test_pcb_sensitive's board (a B.Cu USB pair DP/DM crossed by the F.Cu tracks
SIG at x 5, a PWR diagonal and a SIG stub, and by a GND track; an F.Cu RF line crossed by a B.Cu PWR track) and
test_pcb_geodesic's 5 mm GND pour. In the gate tests it stands in for KiCad's extraction, and test_acceptance's
GateStubs replace the gate's other KiCad steps. The native class builds the geodesic kernel (MSVC x64) and
registers it for the test only; the KiCad class runs the whole gate on a two-layer board.
"""
import argparse
import copy
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from kai import acceptance, core, edit, history, pcb_io, pcb_route_checks, pcb_route_spec  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.pcb_build import BuildError  # noqa: E402
from kai.pcb_contract import ContractError  # noqa: E402
from kai.run import Run  # noqa: E402
from test_acceptance import (  # noqa: E402
    EV_OK, KICAD, OK_INTEGRITY, Captured, GateStubs, facts, fp, kboard, kfp, kseg, temp_run)
from test_pcb_query import rect, seg, uid, via, zone  # noqa: E402
from test_pcb_sensitive import DM, DP, GZ, PWRB, PWRD, RAILS, RF, SIG5, STUB, board  # noqa: E402
import test_pcb_geodesic as geo  # noqa: E402

GNDF = uid(0x55)  # the board's F.Cu GND track at x 16, across DP and DM
NEW = uid(0x70)   # a SIG track a candidate adds at y 8, clear of every sensitive track
USB = {"id": "usb", "nets": ["DP", "DM"], "reference_nets": ["GND"]}
RFG = {"id": "rf", "nets": ["RF"], "reference_nets": []}
# The 5 mm GND pour's pads J1.1 at (0.5, 2.5) and J2.1 at (4.5, 2.5) (test_pcb_geodesic.pad numbering).
RETURNS = geo.spec({"uuid": geo.uid(11)}, {"uuid": geo.uid(21)}, layers=["F.Cu"])


def policy(**extra):
    return {**copy.deepcopy(pcb_route_spec.EMPTY_POLICY), "sensitive": copy.deepcopy([USB, RFG]), **extra}


def without(geometry, *ids):
    geometry["tracks"] = [t for t in geometry["tracks"] if t["id"] not in ids]
    return geometry


VIA, RR1, RR2 = uid(0x75), uid(0x76), uid(0x77)


def with_via(geometry):
    """A SIG via at (3, -0.3) (0.6 mm square ring, drill 0.3) whose F.Cu ring covers DP's projection over
    y -0.1..0 (0.6 x 0.1 = 0.06 mm2) and whose B.Cu ring KiCad removed (unconnected layer)."""
    v = via(0x75, "SIG", (3, -0.3))
    for copper in (v["copper"], v["copper_by_fill"]["saved"], v["copper_by_fill"]["refilled"]):
        copper["B.Cu"] = []
    geometry["vias"].append(v)
    return geometry


def rerouted(geometry):
    """SIG at x 5 rerouted as (5,-3)-(5,1) and (5,1)-(7,3) under new UUIDs: its crossings of DP and DM are
    recreated exactly, the rest of the route differs."""
    without(geometry, SIG5)
    geometry["tracks"] += [seg(0x76, (5, -3), (5, 1), "SIG"), seg(0x77, (5, 1), (7, 3), "SIG")]
    return geometry


def pour(cut=None):
    """test_pcb_geodesic's GND pour over 0..5 mm on F.Cu with J1.1 and J2.1: whole, holed at 2..3 mm (cut
    "hole") or split by a slot x 2..3 (cut "slot")."""
    g = geo.geometry()
    geo.pad(g, 1, (.5, 2.5))
    geo.pad(g, 2, (4.5, 2.5))
    if cut == "slot":
        polygons = [geo.rect(0, 0, 2, 5), geo.rect(3, 0, 5, 5)]
    else:
        polygons = [geo.rect(0, 0, 5, 5, [geo.rect(2, 2, 3, 3)["outer"]] if cut == "hole" else [])]
    geo.zone(g, polygons)
    return g


# --------------------------------------------------------------------------
# kai.route-policy/1: ground_returns and rails
# --------------------------------------------------------------------------

class SelectedProjectPolicyTest(unittest.TestCase):
    def test_policy_job_integrity_compares_selected_project_not_work(self):
        path = temp_run(self, {"work/proj/p.kicad_pcb": "work", "work/proj/p.kicad_pro": "{}"})
        run = Run(path)
        selected = path / "scratch/edit/placed/proj/p.kicad_pcb"
        candidate = path / "candidates/001-grid-edit/project/proj/p.kicad_pcb"
        geometry = board()
        hashes = geometry["provenance"]["input_hashes"]
        plan = {"start_pcb": selected, "resolved": {"jobs": []}, "policy_sha256": "policy",
                "job_file": "jobs", "groups": [], "ground_returns": None, "backend": None}
        detail, blocking, findings = {}, [], []
        def extract(run, pcb, *args):
            self.assertIn(pcb, (selected, candidate))
            return hashes, pcb.with_suffix(".json"), geometry
        with mock.patch.object(pcb_route_checks, "_extract", side_effect=extract) as extract_mock, \
             mock.patch.object(pcb_route_checks, "diff", return_value={"ok": True}), \
             mock.patch.object(pcb_route_checks, "changed_copper",
                               return_value={c: [] for c in pcb_route_checks.CLASSES}), \
             mock.patch.object(pcb_route_checks, "job_file_violations", return_value=[]) as violations:
            pcb_route_checks._evaluate(run, path / "tmp", candidate, 10, plan, detail, blocking, findings)
        self.assertEqual(extract_mock.call_args_list[0].args[1], selected)
        self.assertEqual(violations.call_args.kwargs["hashes"], hashes)
        self.assertEqual(blocking, [])

    def test_selected_edit_does_not_replace_work_reference_connectivity_baseline(self):
        path = temp_run(self, {"work/proj/p.kicad_pcb": "work"})
        run = Run(path)
        work = run.project_files("work")["pcb"]
        selected, candidate = path / "selected.kicad_pcb", path / "candidate.kicad_pcb"
        plan = {"start_pcb": selected, "resolved": None, "groups": [], "backend": None,
                "ground_returns": {"net": "GND"}}
        detail, blocking = {}, []
        def extract(run, pcb, *args):
            g = pour() if pcb == work else pour("slot")
            return g["provenance"]["input_hashes"], pcb.with_suffix(".json"), g
        with mock.patch.object(pcb_route_checks, "_extract", side_effect=extract):
            pcb_route_checks._evaluate(run, path / "tmp", candidate, 10, plan, detail, blocking, [])
        self.assertTrue(any("baseline-connected pads split" in b for b in blocking))
        self.assertIn("reference_baseline", detail["boards"])


class PolicyTest(unittest.TestCase):
    def refused(self, value, path):
        with self.assertRaises(ContractError) as caught:
            pcb_route_spec.validate_policy(value)
        self.assertEqual(caught.exception.path, path)

    def test_ground_returns_and_rails_are_checked_by_their_own_validators_and_hashed(self):
        value = policy(ground_returns=copy.deepcopy(RETURNS), rails=copy.deepcopy(RAILS))
        self.assertEqual(pcb_route_spec.validate_policy(copy.deepcopy(value)), value)
        hashes = {pcb_route_spec.policy_sha256({"policy": p, "style_angle": None})
                  for p in (policy(), value, dict(value, ground_returns=dict(RETURNS, resolution=0.5)))}
        self.assertEqual(len(hashes), 3)
        cases = [(policy(ground_returns=dict(RETURNS, model="nearest")), "/policy/ground_returns/model"),
                 (policy(ground_returns=dict(RETURNS, layers=["In1.Cu"])), "/policy/ground_returns/layers"),
                 (policy(ground_returns=dict(RETURNS, queries=[])), "/policy/ground_returns/queries"),
                 (policy(ground_returns=dict(RETURNS, fills="saved")), "/policy/ground_returns/fills"),
                 (policy(rails=dict(RAILS, extra=1)), "/policy/rails/extra"),
                 (policy(rails=dict(RAILS, fills="saved")), "/policy/rails/fills")]
        for value, path in cases:
            with self.subTest(path=path):
                self.refused(value, path)


# --------------------------------------------------------------------------
# the checks themselves, on hand-built geometry
# --------------------------------------------------------------------------

def brief(row):
    return (row["group"], row["net"], row["layer"], [i["id"] for i in row["aggressors"]],
            [i["id"] for i in row["sensitive"]], [round(site["angle_deg"], 6) for site in row["sites"]])


def moved(dx):
    """board() with SIG at x 5 moved dx to the right."""
    g = without(board(), SIG5)
    g["tracks"].append(seg(0x51, (5 + dx, -3), (5 + dx, 3), "SIG"))
    return g


class CrossingRowsTest(unittest.TestCase):
    """Regions on test_pcb_sensitive's board (tolerance 0.001 mm): SIG (0.25 mm) over DP and DM (0.2 mm) at x 5
    overlap 0.25 x 0.2 = 0.05 mm2 each, the B.Cu PWR track (0.25 mm) under RF (0.3 mm) 0.3 x 0.25 = 0.075 mm2."""

    def rows(self, start, changed=None, groups=(USB, RFG), **kw):
        return pcb_route_checks.crossing_rows(start, board() if changed is None else changed, list(groups), **kw)

    def test_new_regions_are_overlap_growth_in_both_layer_directions_and_reference_nets_never(self):
        rows = self.rows(without(board(), SIG5, PWRB, GNDF))
        self.assertEqual([brief(r) for r in rows["new"]], [("usb", "SIG", "F.Cu", [SIG5], [DP], [90.0]),
                                                          ("usb", "SIG", "F.Cu", [SIG5], [DM], [90.0]),
                                                          ("rf", "PWR", "B.Cu", [PWRB], [RF], [90.0])])
        self.assertEqual([round(r["area_mm2"], 9) for r in rows["new"]], [0.05, 0.05, 0.075])
        self.assertEqual(rows["new"][2]["sensitive"][0]["layer"], "F.Cu")  # the RF line is crossed from below
        # the stub only overlaps DP's copper (no centreline intersection); the diagonal crosses at 45 degrees
        self.assertEqual([brief(r) for r in rows["existing"]], [("usb", "PWR", "F.Cu", [PWRD], [DP], [45.0]),
                                                               ("usb", "PWR", "F.Cu", [PWRD], [DM], [45.0]),
                                                               ("usb", "SIG", "F.Cu", [STUB], [DP], [90.0])])
        self.assertEqual({g: {k: c[k]["regions"] for k in c} for g, c in rows["counts"].items()},
                         {"usb": {"new": 2, "existing": 3}, "rf": {"new": 1, "existing": 0}})
        self.assertEqual(rows["errors"], [])

    def test_a_zone_fill_of_another_net_over_the_projection_is_a_new_region(self):
        changed = board()
        changed["zones"].append(zone(0x78, "PWR", ["F.Cu"], rect(0, -2, 3, 2), {"F.Cu": [rect(1, -0.5, 2, 0.5)]}))
        rows = self.rows(board(), changed)
        # 1 mm of fill over DP's y -0.1..0.1 and DM's y 0.4..0.6 up to its edge at y 0.5
        self.assertEqual([(r["net"], round(r["area_mm2"], 9),
                           [(i["kind"], i["id"], i["polygon"]) for i in r["aggressors"]],
                           [i["id"] for i in r["sensitive"]], r["sites"]) for r in rows["new"]],
                         [("PWR", 0.2, [("zones", uid(0x78), 0)], [DP], []),
                          ("PWR", 0.1, [("zones", uid(0x78), 0)], [DM], [])])

    def test_overlap_that_moves_within_the_tolerance_does_not_grow(self):
        self.assertEqual(self.rows(board(), moved(0.0005))["new"], [])
        rows = self.rows(board(), moved(0.01))  # 0.01 - 0.001 mm beyond the old copper's buffered edge
        self.assertEqual([(r["layer"], [i["id"] for i in r["sensitive"]], round(r["area_mm2"], 9))
                          for r in rows["new"]], [("F.Cu", [DP], 0.0018), ("F.Cu", [DM], 0.0018)])

    def test_rails_are_reported_at_new_and_existing_crossings(self):
        rails = self.rows(without(board(), SIG5), rails=copy.deepcopy(RAILS))["rails"]
        # test_pcb_sensitive: GND rails on both exterior sides only where SIG crosses at x 5
        self.assertEqual([(s["group"], s["crossing"], s["aggressor"], s["exterior_ok"]) for s in rails["sites"]],
                         [("usb", "new", SIG5, True), ("usb", "existing", PWRD, False),
                          ("usb", "existing", STUB, False), ("usb", "new", SIG5, True),
                          ("usb", "existing", PWRD, False)])
        self.assertEqual(rails["errors"], [])

    def test_regions_that_cannot_be_computed_are_errors(self):
        rows = self.rows(board(), groups=[{"id": "x", "nets": ["NOPE"], "reference_nets": []}])
        self.assertEqual(len(rows["errors"]), 1)
        self.assertIn("'x'", rows["errors"][0])


def target(status, distance):
    return {"selector": {"uuid": uid(1)}, "pad_uuid": uid(1), "status": status, "distance_mm": distance}


class GroundReturnRowsTest(unittest.TestCase):
    def test_only_a_lost_return_or_growth_beyond_one_cell_regresses(self):
        before = [("reachable", 5.0), ("reachable", 5.0), ("reachable", 5.0), ("disconnected", None),
                  ("reachable", 4.0), ("empty", None)]
        after = [("reachable", 5.05), ("reachable", 5.1), ("disconnected", None), ("disconnected", None),
                 ("reachable", 3.0), ("reachable", 2.0)]
        rows, findings = pcb_route_checks.ground_return_rows(
            {"resolution": 0.05}, {"queries": [{"targets": [target(*t) for t in before]}]},
            {"queries": [{"targets": [target(*t) for t in after]}]})
        self.assertEqual([r["verdict"] for r in rows],
                         ["unchanged", "worse", "unreachable", "unreachable_at_start", "better", "now_reachable"])
        self.assertEqual(len(findings), 2)
        self.assertIn("grows 5 -> 5.1 mm", findings[0])
        self.assertIn("becomes unreachable (5 mm at the start, disconnected after)", findings[1])


HASHES = {"board": "a" * 64, "project": "b" * 64, "rules": None}


def resolved(remove=(), hashes=HASHES, policy_hash="c" * 64):
    """A resolved kai.route-jobs/1 file: one SIG job on F.Cu that may remove `remove`."""
    every = list(pcb_route_spec.DIRECTIONS)
    job = {"id": "j1", "net": "SIG", "start": {"item": SIG5, "exit": every}, "goal": {"item": STUB, "exit": every},
           "region": [0, -3, 20, 3], "grid": {"pitch": 0.05, "origin": [0, -3]}, "layers": ["F.Cu"], "width": 0.25,
           "via": None, "keepouts": [], "costs": copy.deepcopy(pcb_route_spec.DEFAULT_COSTS), "remove": list(remove)}
    return pcb_route_spec.validate_jobs({"schema": pcb_route_spec.JOBS_SCHEMA, "units": "mm",
                                         "input_hashes": dict(hashes), "policy_sha256": policy_hash,
                                         "sensitive": [], "jobs": [job]})


def selection(**classes):
    return {cls: classes.get(cls, []) for cls in pcb_route_checks.CLASSES}


def item(kind, id_, net=None, aspects=None):
    return {"kind": kind, "id": id_, **({"after": {"net": net}} if net else {}),
            **({"aspects": aspects} if aspects else {})}


class JobFileTest(unittest.TestCase):
    def violations(self, doc, changed, hashes=HASHES, policy_hash="c" * 64):
        return pcb_route_checks.job_file_violations(doc, changed, hashes=hashes, policy_hash=policy_hash)

    def test_listed_removals_and_tracks_and_vias_of_job_nets_conform(self):
        changed = selection(removed=[item("tracks", STUB)],
                            added=[item("tracks", NEW, "SIG"), item("vias", uid(0x71), "SIG")],
                            fill_only=[item("zones", GZ, aspects=["fill"])])  # refills follow from routed copper
        self.assertEqual(self.violations(resolved([STUB.upper()]), changed), [])

    def test_anything_else_removed_changed_or_added_is_beyond_the_job_file(self):
        changed = selection(removed=[item("tracks", PWRD)], modified=[item("tracks", SIG5, aspects=["position"])],
                            metadata_only=[item("vias", uid(0x72), aspects=["lock"])],
                            added=[item("tracks", uid(0x73), "PWR"), item("zones", uid(0x74), "SIG")])
        got = self.violations(resolved([STUB]), changed)
        self.assertEqual(len(got), 5, got)
        for needle, line in zip((PWRD, SIG5, uid(0x72), uid(0x73), uid(0x74)), got):
            self.assertIn(needle, line)
        self.assertIn("(position) is on no job's remove list", got[1])

    def test_the_job_file_binds_the_current_work_board_and_routing_policy(self):
        got = self.violations(resolved(), selection(), hashes=dict(HASHES, board="d" * 64), policy_hash="e" * 64)
        self.assertEqual(len(got), 2, got)
        self.assertIn("another work/ board", got[0])
        self.assertIn("another routing policy", got[1])


# --------------------------------------------------------------------------
# the gate: kai accept, kai optimize and kai edit --apply (extraction and the gate's other KiCad steps stubbed)
# --------------------------------------------------------------------------

class StandInExtraction:
    """pcb_route_checks.extract_source replaced: a board's canonical geometry is looked up by its file's text and
    written where KiCad's extraction writes it; an unknown board fails as a KiCad failure does."""

    def __init__(self, case):
        self.geometries, self.calls = {}, []

        def extract(run, board_file, hashes, folder, timeout, *, fills):
            text = Path(board_file).read_text()
            self.calls.append((text, fills))
            if text not in self.geometries:
                raise BuildError("/execution", f"KiCad extract exited 1 (log: {folder / 'extract.log'})")
            path = folder / "source.json"
            path.write_text(json.dumps(self.geometries[text]), encoding="utf-8")
            return board_file, path, copy.deepcopy(self.geometries[text])
        patcher = mock.patch.object(pcb_route_checks, "extract_source", extract)
        patcher.start()
        case.addCleanup(patcher.stop)


class GateCase(unittest.TestCase):
    """A run whose profile declares the USB and RF groups; work/ lacks the SIG track at x 5 that the candidate
    (and an edit copy of the same board) adds across DP and DM."""
    CID, ENGINE = "001-freerouting-full", "freerouting"

    def setUp(self):
        self.g, self.x = GateStubs(self), StandInExtraction(self)
        cand = f"candidates/{self.CID}/project/proj/p.kicad_pcb"
        self.run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "work-board", "work/proj/p.kicad_pro": "{}",
                                       cand: "cand-board", cand.replace(".kicad_pcb", ".kicad_pro"): "{}"},
                                meta={"profile": {"routing": policy()}})
        record = {"id": self.CID, "engine": self.ENGINE, "route": {"ok": True}, "ripup_nets": [], "excluded_nets": [],
                  "evaluation": {**copy.deepcopy(EV_OK), "totals": {}, "integrity": OK_INTEGRITY}}
        (self.run_dir / "candidates" / self.CID / "candidate.json").write_text(json.dumps(record))
        for text in ("work-board", "cand-board"):
            self.g.facts[text] = facts(fps=[fp("f1", "R1")])
        self.x.geometries.update({"work-board": without(board(), SIG5), "cand-board": board()})

    def set_policy(self, value):
        meta = json.loads((self.run_dir / "run.json").read_text())
        meta["profile"] = {"routing": value}
        (self.run_dir / "run.json").write_text(json.dumps(meta))

    def accept(self):
        """kai accept (DRC regressions allowed): (its output, or None when refused; stderr)."""
        out, err = Captured(), io.StringIO()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            try:
                history.cmd_accept(argparse.Namespace(run=str(self.run_dir), candidate=self.CID, reason="reviewed",
                                                      allow_drc_regression=True))
            except SystemExit:
                return None, err.getvalue()
        return json.loads(out.getvalue()), err.getvalue()

    def work_pcb(self):
        return (self.run_dir / "work/proj/p.kicad_pcb").read_text()

    def report(self, name):
        return json.loads((self.run_dir / "reports" / name / "route-checks.json").read_text())

    def optimize(self):
        from kai import board as boardmod
        (self.run_dir / "original/proj").mkdir(parents=True)
        (self.run_dir / "original/proj/p.kicad_pcb").write_text("orig-board")
        self.g.facts["orig-board"] = copy.deepcopy(self.g.facts["work-board"])
        work = dict(facts(fps=[fp("f1", "R1")]), schema=boardmod.FACTS_SCHEMA)
        core.write_json(self.run_dir / "reports/baseline-work/facts-work.json", work)

        def candidate(run, engine, label, ripup, exclude, a, src_pcb=None, notes=None):
            d = run.path / "candidates" / "002-freerouting-opt"
            (d / "project/proj").mkdir(parents=True)
            (d / "project/proj/p.kicad_pcb").write_text("cand-board")
            (d / "metrics.json").write_text(json.dumps({"per_net": {"SIG": {"length": 0.5, "vias": 0}}}))
            rec = {"id": d.name, "engine": engine, "ripup_nets": sorted(ripup), "route": {"ok": True},
                   "evaluation": {**EV_OK, "totals": {}, "integrity": OK_INTEGRITY}}
            (d / "candidate.json").write_text(json.dumps(rec))
            return rec
        stubs = {"board_facts": lambda pcb, out: facts(), "baseline_record": lambda run: {"evaluation": EV_OK},
                 "critical_set": lambda run: set(), "make_candidate": candidate}
        out = Captured()
        with mock.patch.multiple(history, **stubs), mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            history.cmd_optimize(argparse.Namespace(run=str(self.run_dir), nets="SIG", engine="freerouting", label="",
                                                    passes=1, threads=0, timeout=60, min_gain=0.02, via_mm=2.0,
                                                    allow_user_copper=False))
        return json.loads(out.getvalue())


class AutomaticAdoptionTest(GateCase):
    def test_accept_refuses_a_candidate_whose_new_track_crosses_a_sensitive_group(self):
        out, err = self.accept()
        self.assertIsNone(out)
        self.assertIn("the acceptance gate refuses this candidate", err)
        self.assertIn("2 new crossing region(s) of sensitive group 'usb'", err)
        self.assertEqual(self.work_pcb(), "work-board")
        rows = self.report(f"acceptance-{self.CID}")["crossings"]
        self.assertEqual([([i["id"] for i in r["sensitive"]], [i["id"] for i in r["aggressors"]]) for r in rows["new"]],
                         [([DP], [SIG5]), ([DM], [SIG5])])
        self.assertEqual(len(rows["existing"]), 4)  # deviations: reported, never judged
        self.assertEqual(self.x.calls, [("work-board", "both"), ("cand-board", "both")])
        self.assertEqual(list((self.run_dir / "tmp").iterdir()), [])  # the private tmp/ folder is gone

    def test_accept_refuses_a_new_via_across_the_projection_of_a_sensitive_group(self):
        self.x.geometries.update({"work-board": board(), "cand-board": with_via(board())})
        out, err = self.accept()
        self.assertIsNone(out)
        self.assertIn("1 new crossing region(s) of sensitive group 'usb'", err)
        self.assertIn(f"via {VIA}", err)
        new = self.report(f"acceptance-{self.CID}")["crossings"]["new"]
        self.assertEqual([(r["group"], r["net"], r["layer"], round(r["area_mm2"], 9),
                           [(i["kind"], i["id"]) for i in r["aggressors"]],
                           [(i["kind"], i["id"]) for i in r["sensitive"]])
                          for r in new], [("usb", "SIG", "F.Cu", 0.06, [("vias", VIA)], [("tracks", DP)])])
        self.assertEqual(self.work_pcb(), "work-board")

    def test_a_reroute_that_recreates_an_existing_crossing_exactly_is_accepted(self):
        self.x.geometries.update({"work-board": board(), "cand-board": rerouted(board())})
        out, err = self.accept()
        self.assertIsNotNone(out, err)
        self.assertEqual(self.work_pcb(), "cand-board")
        crossings = out["acceptance"]["route_policy"]["crossings"]
        self.assertEqual((crossings["new"], crossings["existing"]), (0, 6))

    def test_existing_crossings_alone_are_reported_not_refused(self):
        self.x.geometries["work-board"] = board()
        out, err = self.accept()
        self.assertIsNotNone(out, err)
        self.assertEqual(self.work_pcb(), "cand-board")
        self.assertEqual(out["acceptance"]["route_policy"]["crossings"]["existing"], 6)

    def test_optimize_rolls_back_a_candidate_whose_new_track_crosses_a_sensitive_group(self):
        decision = self.optimize()
        self.assertEqual(decision["result"], "ROLLED_BACK")
        self.assertTrue(any("2 new crossing region(s) of sensitive group 'usb'" in r for r in decision["reasons"]))
        self.assertEqual(self.work_pcb(), "work-board")

    def test_a_board_that_cannot_be_extracted_blocks_and_its_files_are_kept(self):
        del self.x.geometries["cand-board"]
        out, err = self.accept()
        self.assertIsNone(out)
        self.assertIn("routing policy checks could not be completed: the changed board could not be extracted", err)
        self.assertIn("files kept in", err)
        self.assertEqual(len(list((self.run_dir / "tmp").glob("route-checks-*"))), 1)

    def test_without_a_routing_policy_nothing_is_extracted(self):
        self.set_policy(copy.deepcopy(pcb_route_spec.EMPTY_POLICY))
        out, err = self.accept()
        self.assertIsNotNone(out, err)
        self.assertEqual((self.work_pcb(), self.x.calls), ("cand-board", []))
        self.assertNotIn("route_policy", out["acceptance"])


class ReferenceConnectivityTest(GateCase):
    def check_reference(self, before, after):
        self.set_policy({**copy.deepcopy(pcb_route_spec.EMPTY_POLICY),
                         "sensitive": [{"id": "return", "nets": ["SIG"], "reference_nets": ["GND"]}]})
        self.x.geometries.update({"work-board": before, "cand-board": after})
        run = Run(self.run_dir)
        out = run.reports / "reference-check"
        out.mkdir(exist_ok=True)
        result = pcb_route_checks.route_checks(
            run, out, cand_pcb=run.path / "candidates" / self.CID / "project/proj/p.kicad_pcb")
        return result, json.loads((out / "route-checks.json").read_text())["reference_connectivity"]

    def test_preexisting_pad_splits_and_connectivity_improvements_are_legal_deviations(self):
        after = pour("slot")
        after["zones"][0]["fills"]["refilled"]["F.Cu"].append(geo.rect(2.2, 2, 2.4, 3))
        result, evidence = self.check_reference(pour("slot"), after)
        self.assertEqual(result["blocking"], [])
        self.assertEqual(len(evidence["existing"]), 1)
        self.assertEqual(len(evidence["existing"][0]["components"]), 2)
        self.assertEqual(evidence["after"]["data"]["nets"]["GND"]["islands"], 1)
        result, evidence = self.check_reference(pour("slot"), pour())
        self.assertEqual(result["blocking"], [])
        self.assertEqual(evidence["splits"], [])

    def test_missing_or_reassigned_baseline_pad_identity_fails_closed(self):
        for change in ("missing", "net", "uuid"):
            with self.subTest(change=change):
                candidate = pour()
                if change == "missing":
                    candidate["pads"].pop()
                elif change == "net":
                    candidate["pads"][-1]["net"] = "SIG"
                else:
                    candidate["pads"][-1]["id"] = geo.uid(999)
                result, evidence = self.check_reference(pour(), candidate)
                self.assertTrue(any(geo.uid(21) in b and "GND" in b for b in result["blocking"]))
                self.assertTrue(evidence["errors"])

    def test_missing_or_ambiguous_pad_copper_evidence_fails_closed(self):
        for role in ("before", "after"):
            for ambiguous in (False, True):
                with self.subTest(role=role, ambiguous=ambiguous):
                    before, after = pour(), pour()
                    changed = before if role == "before" else after
                    changed["zones"] = []
                    pad = changed["pads"][0]
                    pad["copper"]["F.Cu"] = ([geo.rect(0, 0, .2, .2), geo.rect(1, 0, 1.2, .2)]
                                               if ambiguous else [])
                    result, evidence = self.check_reference(before, after)
                    self.assertTrue(any(geo.uid(11) in b and role in b for b in result["blocking"]))
                    self.assertTrue(evidence["errors"])

    def test_unknown_reference_net_and_incomplete_connectivity_fail_closed(self):
        before, after = pour(), pour()
        after["unsupported"].append({"id": None, "kind": "tracks", "reason": "unsupported track"})
        result, evidence = self.check_reference(before, after)
        self.assertTrue(any("incomplete" in b for b in result["blocking"]))
        self.assertEqual(evidence["after"]["completeness"], "incomplete")
        after = pour()
        after["nets"].remove("GND")
        result, evidence = self.check_reference(before, after)
        self.assertTrue(result["blocking"])
        self.assertFalse(evidence["after"]["ok"])


class ApprovedEditTest(GateCase):
    def edit(self):
        """kai edit --prepare, the copy's board replaced by the candidate's, then --check: (report, printed)."""
        run = Run(self.run_dir)
        edit.edit_prepare(run, "e1")
        (self.run_dir / "scratch/edit/e1/proj/p.kicad_pcb").write_text("cand-board")
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            rep = edit.edit_check(run, "e1")
            edit.print_edit_summary(run, rep)
        return rep, out.getvalue()

    def apply(self):
        err = io.StringIO()
        with mock.patch.object(sys, "stdout", io.StringIO()), mock.patch.object(sys, "stderr", err):
            try:
                return edit.edit_apply(Run(self.run_dir), "e1", "approved by the user"), err.getvalue()
            except SystemExit:
                return None, err.getvalue()

    def test_reference_pad_split_blocks_automatic_and_approved_non_strict_edit_despite_fewer_opens(self):
        self.set_policy({**copy.deepcopy(pcb_route_spec.EMPTY_POLICY),
                         "sensitive": [{"id": "return", "nets": ["SIG"], "reference_nets": ["RETURN"]}]})
        for text, geometry in (("work-board", pour()), ("cand-board", pour("slot"))):
            geometry["nets"] = ["RETURN" if n == "GND" else n for n in geometry["nets"]]
            for kind in ("pads", "zones"):
                for item in geometry[kind]:
                    item["net"] = "RETURN"
            self.x.geometries[text] = geometry
        baseline = copy.deepcopy(EV_OK)
        baseline["drc"]["unconnected_count"] = 29
        candidate = copy.deepcopy(EV_OK)
        candidate["drc"]["unconnected_count"] = 25
        self.g.cand_drc = candidate["drc"]
        record_path = self.run_dir / "candidates" / self.CID / "candidate.json"
        record = json.loads(record_path.read_text())
        record["evaluation"].update(candidate)
        record_path.write_text(json.dumps(record))
        with mock.patch.object(acceptance, "baseline_record", return_value={"evaluation": baseline}):
            decision = self.optimize()
            self.assertEqual(decision["result"], "ROLLED_BACK")
            self.assertTrue(any("baseline-connected pads split" in r for r in decision["reasons"]))
            out, err = self.accept()
            self.assertIsNone(out, "aggregate improvement must not permit a new reference-pad split")
            self.assertIn("RETURN", err)
            self.assertIn(geo.uid(11), err)
            self.assertIn(geo.uid(21), err)
            rep, _ = self.edit()
            self.assertTrue(rep["acceptance"]["blocking"])
            self.assertEqual(rep["acceptance"]["route_findings"], [])
            entry, err = self.apply()
        self.assertIsNone(entry)
        self.assertIn("user approval does not override", err)
        self.assertEqual(self.work_pcb(), "work-board")
        evidence = self.report(f"acceptance-{self.CID}")["reference_connectivity"]
        self.assertEqual(evidence["before"]["completeness"], "complete")
        self.assertEqual(evidence["after"]["parameters"]["fills"], "refilled")
        self.assertTrue(evidence["after"]["parameters"]["zone_fills"])
        self.assertEqual(evidence["splits"][0]["net"], "RETURN")

    def test_the_check_shows_new_crossings_and_the_approval_record_keeps_them(self):
        rep, shown = self.edit()
        self.assertEqual(rep["acceptance"]["blocking"], [])
        findings = rep["acceptance"]["route_findings"]
        self.assertEqual(len(findings), 1)
        self.assertIn("2 new crossing region(s) of sensitive group 'usb'", findings[0])
        self.assertIn("ROUTING POLICY (applying needs the user's explicit approval and records this)", shown)
        self.assertIn("routing policy: 4 existing crossing region(s) of sensitive groups", shown)
        entry, err = self.apply()
        self.assertIsNotNone(entry, err)
        self.assertEqual(self.work_pcb(), "cand-board")
        recorded = json.loads((self.run_dir / "run.json").read_text())["accepted"][-1]["reason"]
        self.assertEqual(recorded, entry["reason"])
        self.assertIn("[accepted despite the routing policy: 2 new crossing region(s) of sensitive group 'usb'",
                      recorded)

    def test_a_check_that_cannot_be_completed_blocks_even_an_approved_edit(self):
        self.set_policy(policy(ground_returns=copy.deepcopy(RETURNS)))
        with mock.patch.object(core, "NATIVE_KERNELS", self.run_dir / "no-kernels.json"):
            rep, _ = self.edit()
            entry, err = self.apply()
        self.assertIsNone(entry)
        self.assertEqual(len(rep["acceptance"]["blocking"]), 1)
        self.assertIn("no Python fallback", rep["acceptance"]["blocking"][0])
        self.assertIn("build it with", rep["acceptance"]["blocking"][0])
        self.assertIn("user approval does not override", err)
        self.assertEqual(self.work_pcb(), "work-board")

    def test_an_unexpected_failure_inside_the_checks_blocks_every_path_and_keeps_its_files(self):
        # shapely refusing a degenerate ring mid-check: an exception none of the checks anticipates
        failure = ValueError("A linearring requires at least 4 coordinates.")
        with mock.patch.object(pcb_route_checks, "overlaps", side_effect=failure):
            out, err = self.accept()
            rep, _ = self.edit()
            entry, apply_err = self.apply()
        reason = ("routing policy checks could not be completed: ValueError: A linearring requires at least 4 "
                  "coordinates. (files kept in ")
        self.assertIsNone(out)
        self.assertIn(reason, err)
        [blocked] = rep["acceptance"]["blocking"]
        self.assertTrue(blocked.startswith(reason), blocked)
        self.assertTrue(self.report("edit-e1")["blocking"][0].startswith(reason))  # reported as incomplete checks are
        self.assertIsNone(entry)
        self.assertIn("user approval does not override it", apply_err)
        self.assertIn(reason, apply_err)
        self.assertEqual(self.work_pcb(), "work-board")
        kept = sorted(p.resolve() for p in (self.run_dir / "tmp").glob("route-checks-*"))
        self.assertEqual(len(kept), 3)  # kai accept, edit --check and edit --apply (which checks again): one each
        self.assertIn(Path(blocked[len(reason):-1]).resolve(), kept)


class GridCandidateTest(GateCase):
    """A grid candidate whose resolved job file lets job j1 (net SIG) remove the SIG stub: it removes the stub
    and adds a SIG track at y 8 (NEW), clear of every sensitive track."""
    CID, ENGINE = "001-grid-g1", "grid"

    def setUp(self):
        super().setUp()
        run = Run(self.run_dir)
        effective = pcb_route_spec.effective_policy(run.meta["profile"], None)
        self.jobs = self.run_dir / "candidates" / self.CID / "route-jobs.json"
        self.jobs.write_text(json.dumps(resolved([STUB], hashes=pcb_io.input_hashes(run, run.project_files()["pcb"]),
                                                 policy_hash=pcb_route_spec.policy_sha256(effective))))
        routed = without(board(), STUB)
        routed["tracks"].append(seg(0x70, (2, 8), (4, 8), "SIG"))
        self.x.geometries.update({"work-board": board(), "cand-board": routed})

    def test_a_grid_candidate_within_its_job_file_is_accepted(self):
        out, err = self.accept()
        self.assertIsNotNone(out, err)
        self.assertEqual(self.work_pcb(), "cand-board")
        summary = out["acceptance"]["route_policy"]
        self.assertEqual((summary["job_file_violations"], summary["crossings"]["new"]), (0, 0))
        self.assertEqual((summary["changed_copper"]["removed"], summary["changed_copper"]["added"]), (1, 1))

    def test_copper_removed_beyond_the_job_file_is_refused(self):
        without(self.x.geometries["cand-board"], PWRD)
        out, err = self.accept()
        self.assertIsNone(out)
        self.assertIn("routing policy: grid candidate changes beyond its resolved job file", err)
        self.assertIn(f"removed tracks item {PWRD} is on no job's remove list", err)
        self.assertEqual(self.work_pcb(), "work-board")

    def test_a_stale_or_missing_job_file_is_refused(self):
        doc = json.loads(self.jobs.read_text())
        doc["input_hashes"]["board"] = "0" * 64
        self.jobs.write_text(json.dumps(doc))
        self.assertIn("it was routed from another work/ board", self.accept()[1])
        self.jobs.unlink()
        self.assertIn("route-jobs.json is missing or invalid at /schema", self.accept()[1])
        self.assertEqual(self.work_pcb(), "work-board")


# --------------------------------------------------------------------------
# ground returns on the registered native geodesic kernel
# --------------------------------------------------------------------------

class NativeGroundReturnTest(unittest.TestCase):
    """The policy's ground return J1.1 -> J2.1 over the GND pour (legacy-retm-4, 1 mm cells on F.Cu): 4 mm whole,
    6 mm around a 1 mm hole in its way (two more steps), cut off by a slot. The geodesic kernel is built (MSVC
    x64) and registered for this class only."""

    @classmethod
    def setUpClass(cls):
        from kai.pcb_native.build import MsvcUnavailable, build
        local = ROOT / "tools" / "pcb-native"
        local.mkdir(parents=True, exist_ok=True)
        cls.tmp = tempfile.TemporaryDirectory(prefix="test-route-checks-", dir=local)
        cls.addClassCleanup(cls.tmp.cleanup)
        root = Path(cls.tmp.name).resolve()
        try:
            record = build(root / "build", "geodesic")
        except MsvcUnavailable as exc:
            raise unittest.SkipTest(f"the ground-return check needs the MSVC x64 geodesic kernel: {exc}") from exc
        registration = root / "kernels.json"
        registration.write_text(json.dumps({"schema": core.NATIVE_KERNELS_SCHEMA, "kernels": {"geodesic": {
            "build_record": record.relative_to(root).as_posix(),
            "build_record_sha256": hashlib.sha256(record.read_bytes()).hexdigest()}}}), encoding="utf-8")
        patcher = mock.patch.object(core, "NATIVE_KERNELS", registration)
        patcher.start()
        cls.addClassCleanup(patcher.stop)

    def setUp(self):
        self.x = StandInExtraction(self)
        folder = "candidates/001-freerouting-full"
        routing = {**copy.deepcopy(pcb_route_spec.EMPTY_POLICY), "ground_returns": copy.deepcopy(RETURNS)}
        self.run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "work-board", "work/proj/p.kicad_pro": "{}",
                                       f"{folder}/project/proj/p.kicad_pcb": "cand-board",
                                       f"{folder}/candidate.json": json.dumps({"engine": "freerouting"})},
                                meta={"profile": {"routing": routing}})
        self.x.geometries["work-board"] = pour()

    def check(self, cut):
        self.x.geometries["cand-board"] = pour(cut)
        run = Run(self.run_dir)
        out = run.reports / f"acc-{cut}"
        out.mkdir()
        res = pcb_route_checks.route_checks(
            run, out, cand_pcb=run.path / "candidates/001-freerouting-full/project/proj/p.kicad_pcb")
        return res, json.loads((out / "route-checks.json").read_text())

    def test_a_ground_return_that_grows_beyond_one_cell_or_is_cut_off_is_a_finding(self):
        for cut, verdict, finding in (("hole", "worse", "grows 4 -> 6 mm, more than the model's resolution 1 mm"),
                                      ("slot", "unreachable", "becomes unreachable (4 mm at the start, disconnected "
                                                              "after)")):
            with self.subTest(cut=cut):
                res, report = self.check(cut)
                if cut == "slot":
                    self.assertTrue(any("baseline-connected pads split" in b for b in res["blocking"]))
                else:
                    self.assertEqual(res["blocking"], [])
                self.assertEqual(len(res["findings"]), 1, res["findings"])
                self.assertIn(finding, res["findings"][0])
                rows = report["ground_returns"]["rows"]
                self.assertEqual([r["verdict"] for r in rows], [verdict])
                self.assertEqual(report["ground_returns"]["backend"]["name"], "native-geodesic")

    def test_an_unchanged_ground_return_is_no_finding(self):
        res, report = self.check(None)
        self.assertEqual((res["blocking"], res["findings"]), ([], []))
        self.assertEqual([(r["verdict"], r["changed"]["distance_mm"]) for r in report["ground_returns"]["rows"]],
                         [("unchanged", 4.0)])

    def test_ground_return_net_without_sensitive_groups_protects_unsampled_pads(self):
        before, after = pour(), pour("slot")
        for geometry in (before, after):
            pad = geometry["pads"][1]
            pad["pos"] = [1.5, 2.5]
            pad["copper"] = {"F.Cu": [geo.rect(1.3, 2.3, 1.7, 2.7)]}
            geo.pad(geometry, 3, (4.5, 2.5))
        self.x.geometries.update({"work-board": before, "cand-board": after})
        run = Run(self.run_dir)
        out = run.reports / "unsampled"
        out.mkdir()
        result = pcb_route_checks.route_checks(
            run, out, cand_pcb=run.path / "candidates/001-freerouting-full/project/proj/p.kicad_pcb")
        self.assertTrue(any(geo.uid(31) in b for b in result["blocking"]))
        self.assertEqual(result["findings"], [])
        report = json.loads((out / "route-checks.json").read_text())
        self.assertEqual([r["verdict"] for r in report["ground_returns"]["rows"]], ["unchanged"])


# --------------------------------------------------------------------------
# KiCad 10: the whole gate with real extraction
# --------------------------------------------------------------------------

@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadGateTest(unittest.TestCase):
    """Net A (sensitive group "sig", reference net GND) joins R1.1 and R2.1 on F.Cu at y 13.35, and a net B track
    on B.Cu already crosses it at x 15 (an existing crossing). One candidate adds a B track on B.Cu across it at
    x 20 (joined to the old one at y 25), the other a GND track at x 25."""
    PRO = json.dumps({"meta": {"filename": "p.kicad_pro", "version": 3}})
    PARTS = (kfp(1, "R1", 9.5, 13.35), kfp(2, "R2", 30.5, 13.35, pads=(("1", -0.5, 0, "A"), ("2", 0.5, 0, "GND"))),
             kseg(0x100, "A", 10, 13.35, 30, 13.35), kseg(0x110, "B", 15, 5, 15, 25, layer="B.Cu"))
    ADDED = {"cross": [kseg(0x120, "B", 20, 5, 20, 25, layer="B.Cu"), kseg(0x121, "B", 15, 25, 20, 25, layer="B.Cu")],
             "reference": [kseg(0x122, "GND", 25, 5, 25, 25, layer="B.Cu")]}

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        runs = Path(cls.tmp.name)
        run_dir = runs / "20260101-000000-route-checks"
        files = {"work/proj/p.kicad_pcb": kboard(*cls.PARTS), "work/proj/p.kicad_pro": cls.PRO}
        for name, added in cls.ADDED.items():
            files[f"candidates/{name}/project/proj/p.kicad_pcb"] = kboard(*cls.PARTS, *added)
            files[f"candidates/{name}/project/proj/p.kicad_pro"] = cls.PRO
        for rel, text in files.items():
            (run_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            (run_dir / rel).write_text(text, encoding="utf-8")
        routing = {**copy.deepcopy(pcb_route_spec.EMPTY_POLICY),
                   "sensitive": [{"id": "sig", "nets": ["A"], "reference_nets": ["GND"]}]}
        (run_dir / "run.json").write_text(json.dumps({"project_rel_dir": "proj", "project_name": "p",
                                                      "copied_dirs": ["proj"], "accepted": [],
                                                      "profile": {"routing": routing}}))
        with mock.patch.object(runmod, "RUNS", runs):
            run = Run(run_dir)
            cls.reports = run.reports
            cls.gates = {name: acceptance.acceptance_gate(
                run, run.reports / f"acceptance-{name}", targets=set(),
                cand_pcb=run.path / f"candidates/{name}/project/proj/p.kicad_pcb") for name in cls.ADDED}
        core.set_active_run(None)

    def crossings(self, name):
        rows = json.loads((self.reports / f"acceptance-{name}" / "route-checks.json").read_text())["crossings"]
        return {kind: [([i["id"] for i in r["sensitive"]], [i["id"] for i in r["aggressors"]],
                        [(s["sensitive"]["id"], s["aggressor"]["id"], [round(c, 6) for c in s["pos"]],
                          round(s["angle_deg"], 6)) for s in r["sites"]]) for r in rows[kind]]
                for kind in ("new", "existing")}

    def policy_lines(self, name):
        return [b for b in self.gates[name]["blocking"] if b.startswith("routing policy")]

    def test_a_new_track_across_the_sensitive_net_blocks(self):
        lines = self.policy_lines("cross")
        self.assertEqual(len(lines), 1, self.gates["cross"]["blocking"])
        self.assertIn("1 new crossing region(s) of sensitive group 'sig'", lines[0])
        self.assertEqual(self.crossings("cross"), {"new": [self.region(0x120, 20)],
                                                   "existing": [self.region(0x110, 15)]})

    def test_reference_net_copper_across_it_is_exempt(self):
        self.assertEqual(self.policy_lines("reference"), [])
        self.assertEqual(self.crossings("reference"), {"new": [], "existing": [self.region(0x110, 15)]})

    @staticmethod
    def region(track, x):
        """Net A's track over a B.Cu track of net B at x: the only items, crossing at 90 degrees."""
        return [uid(0x100)], [uid(track)], [(uid(0x100), uid(track), [float(x), 13.35], 90.0)]
