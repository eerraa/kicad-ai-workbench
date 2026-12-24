"""Deterministic, diagnostic Pareto fronts. No real board, approvals or process calls."""
import copy
from unittest import TestCase, mock

import test_comparison as fixture
from test_comparison import facts
from test_lifecycle import Base, kai
from test_pcb_drc_diff import report, entry
from kai import comparison, core


def row(name, length, vias, **args):
    return {"id": name, "kind": "edit", "state": "needs_review", "reasons": [],
            "totals": {"track_length": length, "vias": vias}, "unverified": [], "holds": [],
            "coverage": {"policy_sha256": "abc", "groups": ["data"]}, **args}


class ParetoTest(TestCase):
    def rank(self, rows):
        return comparison.rank({"totals": {"track_length": 20, "vias": 1}, "holds": []},
                               rows, ["track_length", "vias"])

    def test_multiple_fronts_ties_tradeoffs_and_work_are_order_independent(self):
        rows = [row("A", 18, 2), row("B", 18, 2), row("C", 20, 3), row("D", 21, 3),
                row("A", 19, 2, kind="candidate")]
        ranking = self.rank(rows)
        self.assertEqual(ranking, self.rank(list(reversed(rows))))
        self.assertEqual([o["unit"] for o in ranking["objectives"]], ["mm", "count"])
        self.assertFalse(ranking["automatic_selection"])
        group, = ranking["groups"]
        self.assertEqual(group["fronts"], [["edit:A", "edit:B", "work"], ["candidate:A"], ["edit:C"], ["edit:D"]])
        a = group["entries"]["edit:A"]
        self.assertEqual(a["better_than_work"], ["track_length"])
        self.assertEqual(a["worse_than_work"], ["vias"])
        self.assertEqual(group["entries"]["edit:D"]["dominated_by"], "edit:C")
        self.assertEqual(group["scope"], "diagnostic")

    def test_no_reward_for_disconnections_new_errors_or_incomplete_checks(self):
        rows = [row("bad", 1, 0, state="blocked", reasons=["drc"]), row("stale", 0, 0, state="incomplete"),
                row("open", 0, 0, holds=["strict.unconnected_items"]),
                row("unknown", 0, 0, unverified=["drc_identity"]), row("missing", None, 0),
                row("clean", 19, 1)]
        ranking = self.rank(rows)
        self.assertEqual(len(ranking["excluded"]), 5)
        self.assertEqual(ranking["groups"][0]["fronts"], [["edit:clean"], ["work"]])
        self.assertFalse(self.rank(rows[:-1])["groups"])

    def test_incomplete_policy_is_measurement_only_and_different_scopes_never_compete(self):
        result = self.rank([row("A", 18, 1, unverified=["ground_returns"]),
                            row("B", 17, 1), row("C", 15, 0, coverage={"groups": ["other"]})])
        self.assertEqual(len(result["groups"]), 3)
        for group in result["groups"]:
            self.assertEqual(len(group["entries"]), 2)
            if "edit:A" in group["entries"]:
                self.assertEqual(group["scope"], "measurements_only")
                self.assertIn("ground_returns", group["unverified"])


class RankingCli(Base):
    def setUp(self):
        super().setUp()
        fixture.prepare(self)
    def test_refuse_invalid_objective_before_measurement(self):
        with mock.patch.object(comparison, "board_facts", side_effect=AssertionError("measurement started")):
            for opts in (["--objective", "vias"], ["--no-overlay"],
                         ["--explain", "--objective", "pad_distance_mm"],
                         ["--explain", "--objective", "vias", "--objective", "vias"]):
                self.assertEqual(kai("compare", self.run.path, "--edit", "A", *opts)[0], 2)

    def compare(self, *, ordinary=None, strict=None, checks=None, extra=(), read_facts=None, after=None,
                group_nets=None):
        def board(pcb, out):
            return facts({"A": 1.6, "B": 2.1}.get(pcb.read_text(), 3.8))

        def check(run, out, *, cand_pcb, **kw):
            name = cand_pcb.read_text()
            core.write_json(out / "drc-candidate.raw.json", (ordinary or {}).get(name, report()))
            core.write_json(out / "strict-drc-candidate.raw.json", (strict or {}).get(name, report()))
            if checks and checks.get("checked"):
                groups = [{"id": g, "nets": group_nets[name] if group_nets else ["VDD"]}
                          for g in checks.get("groups", [])]
                core.write_json(out / "route-checks.json", {"groups": groups})
            if after:
                after(name)
            return {"blocking": [], "regressions": [], "route_findings": [], "board_findings": [],
                    "diagnostics": {"route_policy": copy.deepcopy(checks or {"checked": False})},
                    "strict": {"enabled": True}}

        def write(pcb, out, label, **kw):
            core.write_json(out / f"drc-{label}.raw.json", (ordinary or {}).get("work", report()))

        def strict_work(run, root, pcb, label, out, **kw):
            core.write_json(out / f"strict-drc-{label}.raw.json", (strict or {}).get("work", report()))

        with mock.patch.object(comparison, "board_facts", side_effect=read_facts or board), \
                mock.patch.object(comparison, "run_drc", side_effect=write), \
                mock.patch.object(comparison, "strict_drc", side_effect=strict_work), \
                mock.patch.object(comparison, "acceptance_gate", side_effect=check):
            return kai("compare", self.run.path, "--explain", "--edit", "A", "--edit", "B",
                       "--pads", "U1.1", "C1.1", "--no-overlay", *extra)

    def test_complete_vs_unconfigured_and_strict_only_regression(self):
        rc, result, err = self.compare(strict={"A": report([entry("clearance", "error", [1])])})
        self.assertEqual(rc, 0, err)
        a, b = result["alternatives"]
        self.assertEqual(a["state"], "blocked")
        self.assertEqual(a["strict_drc_added"], 1)
        self.assertEqual(a["drc_added"], 0)
        self.assertEqual(a["overlay"]["status"], "skipped")
        self.assertEqual(result["ranking"]["groups"][0]["fronts"], [["edit:B"], ["work"]])
        self.assertEqual(result["ranking"]["groups"][0]["scope"], "measurements_only")
        self.assertEqual(core.read_json(self.run.path / result["report"]), result)
        core.write_json(self.run.path / "critical-nets.json", {"status": "reviewed", "nets": {}})
        checks = {"checked": True, "policy_sha256": "abc", "groups": ["data"], "crossings": {"new": 0},
                  "ground_returns": {"unchanged": 1}, "reference_connectivity": {"nets": ["GND"], "splits": 0}}
        rc, result, err = self.compare(checks=checks, extra=["--objective", "vias"])
        self.assertEqual(rc, 0, err)
        group, = result["ranking"]["groups"]
        self.assertEqual(group["scope"], "diagnostic")
        self.assertEqual(group["fronts"], [["edit:A", "edit:B", "work"]])

    def test_group_names_alone_do_not_make_different_routing_scopes_comparable(self):
        checks = {"groups": ["bus"], "checked": True, "job_file": "route-jobs.json",
                  "policy_sha256": "abc", "crossings": {"new": 0}}
        rc, result, err = self.compare(checks=checks, group_nets={"A": ["CLK"], "B": ["D+"]})
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(result["ranking"]["groups"]), 2)

    def test_shared_errors_allow_only_separate_measurements_with_identical_drc(self):
        common = report([entry("missing_courtyard", "error", [1])])
        parity = report(parity=[entry("extra_footprint", "warning", [3])])
        changed = report([entry("missing_courtyard", "error", [2])])
        rc, result, err = self.compare(strict={"work": common, "A": common, "B": changed},
                                       ordinary=dict.fromkeys(("work", "A", "B"), parity))
        self.assertEqual(rc, 0, err)
        ranking = result["ranking"]
        self.assertEqual(ranking["groups"], [])
        self.assertEqual(len(ranking["excluded"]), 3)
        group, = ranking["shared_measurements"]
        self.assertEqual(group["scope"], "measurements_only")
        self.assertEqual(group["baseline_shared_holds"], ["ordinary.schematic_parity", "strict.error"])
        self.assertEqual(group["fronts"], [["edit:A"], ["work"]])
        self.assertEqual(result["alternatives"][1]["state"], "blocked")

    def test_shared_opens_or_strict_omissions_never_get_comparative_fronts(self):
        common = entry("missing_courtyard", "error", [1])
        for raw in (report([common], unconnected=[entry("unconnected_items", "error", [2], excluded=True)]),
                    report([common], ignored=["clearance"])):
            rc, result, err = self.compare(strict=dict.fromkeys(("work", "A", "B"), raw))
            self.assertEqual(rc, 0, err)
            self.assertFalse(result["ranking"]["groups"])
            self.assertFalse(result["ranking"]["shared_measurements"])

    def test_excluded_opens_cannot_improve_measured_length(self):
        excluded = report(unconnected=[entry("unconnected_items", "error", [1], excluded=True)])
        rc, result, err = self.compare(strict={"A": excluded})
        self.assertEqual(rc, 0, err)
        self.assertIn("strict.unconnected_items", result["alternatives"][0]["holds"])
        self.assertNotIn("edit:A", result["ranking"]["groups"][0]["entries"])

    def test_hold_changed_pad_identity_and_unreachable_return(self):
        def read(pcb, out):
            data = facts(1.5)
            if pcb.read_text() == "B":
                data["footprints"][0]["pads"][0]["id"] = "replacement"
            return data
        rc, result, err = self.compare(read_facts=read, checks={"checked": True,
                                      "ground_returns": {"unreachable_at_start": 1}})
        self.assertEqual(rc, 0, err)
        self.assertIn("pad_identity", result["alternatives"][1]["unverified"])
        self.assertFalse(result["ranking"]["groups"])
        self.assertIn("unreachable", str(result["ranking"]["excluded"]))

    def test_drift_while_comparing_a_later_copy_invalidates_prior_measurements(self):
        def change(name):
            if name == "B":
                (self.run.path / "scratch/edit/A/p/p.kicad_pcb").write_text("changed")
        rc, result, err = self.compare(after=change)
        self.assertNotEqual(rc, 0)
        self.assertIn("changed", str(result) + err)
