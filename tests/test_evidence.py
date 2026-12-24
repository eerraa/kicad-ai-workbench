"""kai evidence and kai disposition: what is current, what a label rests on and that neither changes a verdict.

KiCad is stubbed: DRC reports, board facts and geometry are synthetic; hashes, caches and the files in the run are
real.
"""
import contextlib
import copy
import json
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import (acceptance, advisory, board, core, dispositions, evidence, export, pcb_io, pcb_snapshot,  # noqa: E402
                 schematic)
from kai.check_inputs import external_libraries  # noqa: E402
from kai.run import Run, read_journal  # noqa: E402
from kai.source_apply import work_snapshot  # noqa: E402
from test_board_findings import land, lands  # noqa: E402
from test_lifecycle import Base, Capture, FinalVerdictTest, kai  # noqa: E402
from test_pcb_query import footprint, geometry, rect, uid, via, zone  # noqa: E402

VIA, NEAR, AREA, PART, PAD, OTHER = (uid(n) for n in (0x601, 0x602, 0x603, 0x604, 0x605, 0x606))
DECISION = ("--as", "retained", "--reason", "r", "--author", "a")
BOARD = f'''(kicad_pcb
 (footprint "S:SW" (layer "F.Cu") (uuid "{PART}") (at 10 10)
  (pad "1" smd rect (at 0 0) (size 2 2) (net 1 "SIG") (uuid "{PAD}")))
 (footprint "R:R" (layer "F.Cu") (uuid "{OTHER}") (at 40 40))
 (via (at 1 1) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2 "GND") (uuid "{VIA}"))
 (via (at 5 1) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2 "GND") (uuid "{NEAR}"))
 (zone (net 0) (layer "F.Cu") (name "RF") (uuid "{AREA}")))
'''


def viol(type_, *uuids, excluded=False, text="as measured"):
    return {"type": type_, "severity": "error", "description": text, **({"excluded": True} if excluded else {}),
            "items": [{"uuid": u, "description": f"item {u[-3:]}", "pos": {"x": 1, "y": 1}} for u in uuids]}


def facts(**kw):
    out = {**lands(land(npth=1.0)), "schema": board.FACTS_SCHEMA, "kicad_version": "10.0.7", "outline_sha1": "o1",
           "land_tolerance": 0.001}
    pad = out["footprints"][0]["pads"][0]
    pad.update(geometry="g1", angle=0.0)
    pad["land"][0]["lost"] = [[[0, 0], [1, 0], [1, 2]]]
    return {**out, **kw}


class Case(Base):
    def setUp(self):
        super().setUp()
        (self.pro.parent / "p.kicad_pcb").write_text(BOARD, encoding="utf-8", newline="\n")
        self.dir = self.new_run()
        self.pcb = self.dir / "work/p/p.kicad_pcb"
        self.ordinary, self.strict, self.unconnected, self.parity, self.facts = [], [], [], [], facts()
        self.erc = []  # [(sheet path, violations)]

        def drc(name):
            def run_cmd(cmd, **kw):
                raw = {"$schema": "https://schemas.kicad.org/drc.v1.json", "kicad_version": "10.0.7",
                       "coordinate_units": "mm", "included_severities": ["error", "warning", "exclusion"],
                       "ignored_checks": [{"key": "silk_overlap", "description": "x"}] if name == "ordinary" else [],
                       "violations": getattr(self, name), "unconnected_items": self.unconnected,
                       "schematic_parity": self.parity}
                Path(cmd[cmd.index("--output") + 1]).write_text(json.dumps(raw), encoding="utf-8")
                return 0, "", "", 0.1
            return run_cmd

        def erc(cmd, **kw):
            raw = {"$schema": "https://schemas.kicad.org/erc.v1.json", "kicad_version": "10.0.7", "ignored_checks": [],
                   "sheets": [{"path": path, "uuid_path": "/root" + path, "violations": found}
                              for path, found in self.erc]}
            Path(cmd[cmd.index("--output") + 1]).write_text(json.dumps(raw), encoding="utf-8")
            return 0, "", "", 0.1

        def board_facts(pcb, out):
            core.write_json(out, self.facts)
            return copy.deepcopy(self.facts)
        for target, name, stub in ((board, "run_cmd", drc("ordinary")), (acceptance, "run_cmd", drc("strict")),
                                   (schematic, "run_cmd", erc),
                                   (board, "board_facts", board_facts),
                                   (board, "compute_metrics", lambda f, pro: {"totals": {}, "per_net": {},
                                                                              "netclass_width_violations": []})):
            p = mock.patch.object(target, name, stub)
            p.start()
            self.addCleanup(p.stop)

    def ok(self, *argv):
        code, out, err = kai(*argv)
        self.assertEqual(code, 0, err or out)
        return out

    def view(self, *argv):
        return self.ok("evidence", self.dir, "--items", *argv)["runs"][0]

    def edit(self, old, new, path=None):
        path = path or self.pcb
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        path.write_text(text.replace(old, new), encoding="utf-8", newline="\n")

    def items(self, kind):
        return [i for i in self.view()["items"] if i["id"].startswith(kind + ":")]

    def label(self, id_, reason="accepted for this board", category="retained"):
        return self.ok("disposition", self.dir, id_, "--as", category, "--reason", reason, "--author", "a person")

    def layout(self, name):
        run = Run(self.dir)
        run.meta["profile"] = {**(run.meta.get("profile") or {}), "assembly_layout": name}
        run.save()


class ViewTest(Case):
    def test_strict_findings_and_exclusions_stand_beside_a_clean_drc(self):
        rows = self.view()["rows"]
        self.assertEqual({rows[n]["state"] for n in ("drc", "drc_strict", "erc", "erc_strict", "advisory", "lands",
                                                     "final")}, {"not_run"})
        self.assertNotIn("violations", rows["drc_strict"])
        self.ordinary = [viol("clearance", VIA, NEAR, excluded=True)]
        self.strict = [viol("hole_clearance", VIA, PAD), viol("silk_overlap", PART, OTHER), *self.ordinary]
        self.ok("drc", self.dir)
        shown = self.ok("drc", self.dir, "--strict")
        self.assertEqual((shown["by_type"], shown["excluded_by_type"], shown["unconnected_count"]),
                         ({"error:hole_clearance": 1, "error:silk_overlap": 1}, {"clearance": 1}, 0))
        self.assertIn("missing_courtyard", shown["raised"])
        self.ok("facts", self.dir)
        view = self.view()
        rows = view["rows"]
        self.assertEqual((rows["drc"]["by_severity"], rows["drc"]["excluded_by_type"], rows["drc"]["ignored_checks"]),
                         ({}, {"clearance": {"no comment": 1}}, ["silk_overlap"]))
        self.assertEqual((rows["drc_strict"]["violations"], rows["drc_strict"]["only_in_strict"],
                          rows["drc_strict"]["excluded"]), (2, 2, 1))
        self.assertEqual((rows["lands"]["cut_lands"], len(view["items"])), (1, 3))
        self.ok("report", self.dir)
        text = (self.dir / "reports/REPORT.md").read_text(encoding="utf-8")
        self.assertLess(text.index("## Evidence at a glance"), text.index("## Gate"))
        self.assertIn("DRC 0, unconnected 0, parity 0, excluded 1, ignored checks 1 | "
                      "Strict DRC 2 (labelled 0, open 2), excluded 1, new since start 0 | ERC not run | Strict ERC not run | "
                      "Advisory not run | Cut lands 1 (labelled 0, open 1)", text)

    def test_custom_rules_that_ignore_their_check_are_listed(self):
        rows = self.refreshed()
        self.assertEqual([rows[n]["ignoring_custom_rules"] for n in ("drc", "drc_strict")], [[], []])
        (self.dir / "work/p/p.kicad_dru").write_text(
            '(version 1)\n(rule "edge pads" (constraint edge_clearance (min 0.1mm)) (severity ignore))\n')
        self.assertEqual(self.view()["rows"]["drc"]["state"], "stale")
        rows = self.refreshed()
        self.assertEqual([rows[n]["ignoring_custom_rules"] for n in ("drc", "drc_strict")],
                         [["edge pads: edge_clearance"]] * 2)
        self.assertEqual(self.view()["headline"].count("custom rules with severity ignore 1"), 2)

    def refreshed(self):
        shown = [self.ok("drc", self.dir, *strict)["ignoring_custom_rules"] for strict in ((), ("--strict",))]
        rows = self.view()["rows"]
        self.assertEqual(shown, [rows[n]["ignoring_custom_rules"] for n in ("drc", "drc_strict")])
        return rows

    def test_facts_name_outside_anchors_and_count_the_lands_checked(self):
        pads = self.facts["footprints"][0]["pads"]
        pads.append({**pads[0], "id": "h", "number": "", "type": "np_thru_hole", "inside_outline": False})
        del pads[1]["land"]
        shown = self.ok("facts", self.dir)
        self.assertEqual((shown["lands_checked"], shown["anchors_outside"], len(shown["cut_lands"])),
                         (1, ["SW1:(np_thru_hole)"], 1))

    def test_excluded_unconnected_and_parity_entries_count_as_excluded_only(self):
        self.unconnected = [viol("unconnected_items", VIA, NEAR), viol("unconnected_items", VIA, PAD, excluded=True)]
        self.parity = [viol("net_conflict", PAD, excluded=True)]
        self.ok("drc", self.dir)
        self.ok("drc", self.dir, "--strict")
        view = self.view()
        row, strict = view["rows"]["drc"], view["rows"]["drc_strict"]
        self.assertEqual((row["unconnected"], row["parity"], row["excluded"]), (1, 0, 2))
        self.assertEqual((strict["violations"], strict["excluded"], strict["only_in_strict"]), (1, 2, 0))

    def test_drc_strict_renews_a_result_of_an_earlier_layout(self):
        with mock.patch.object(acceptance, "STRICT_CACHE", "strict-drc:v6"):
            self.ok("drc", self.dir, "--strict")
            path = self.dir / "reports/strict-drc-work-manual.json"
            core.write_json(path, {k: v for k, v in core.read_json(path).items() if k != "kicad_version"})
            cache = path.with_suffix(".cache.json")
            core.write_json(cache, {**core.read_json(cache), "sha256": {path.name: core.sha256_file(path)}})
        self.assertEqual(self.view()["rows"]["drc_strict"]["state"], "stale")
        self.ok("drc", self.dir, "--strict")
        self.assertEqual(self.view()["rows"]["drc_strict"]["state"], "current")

    def test_strict_drc_of_the_unmodified_copy_stays_the_baseline(self):
        path = self.dir / "reports/strict-drc-baseline.json"
        old, fixed, new = viol("hole_clearance", VIA, PAD), viol("clearance", VIA, NEAR), viol("clearance", PART, OTHER)
        self.strict, self.unconnected = [old, fixed], [viol("unconnected_items", VIA, NEAR)]
        same = {"new_by_type": {}, "gone_by_type": {}, "unconnected_before": 1, "unconnected_now": 1}
        first = self.ok("drc", self.dir, "--strict")
        self.assertEqual((first["since_start"], first["since_start_baseline"]),
                         (same, "the unmodified copy (reports/strict-drc-baseline.json)"))
        before = path.read_bytes()
        self.edit("(at 40 40)", "(at 41 40)")
        self.strict, self.unconnected = [{**old, "excluded": True}, new], []  # an exclusion does not repair anything
        delta = {"new_by_type": {"clearance": 1}, "gone_by_type": {"clearance": 1}, "unconnected_before": 1,
                 "unconnected_now": 0}
        self.assertEqual(self.ok("drc", self.dir, "--strict")["since_start"], delta)
        self.assertEqual(self.view()["rows"]["drc_strict"]["since_start"], delta)
        self.assertIn("new since start 1, unconnected 1 -> 0 |", self.view()["headline"])
        self.assertEqual(path.read_bytes(), before)
        core.write_json(path, {**core.read_json(path), "kicad_version": "10.0.6"})
        self.assertEqual(self.ok("drc", self.dir, "--strict")["since_start"],
                         {**delta, "kicad_versions": {"now": "10.0.7", "before": "10.0.6"}})
        self.assertIn("(other KiCad version) |", self.view()["headline"])
        path.write_text("{", encoding="utf-8")
        self.assertIsNone(self.ok("drc", self.dir, "--strict")["since_start"])
        self.assertNotIn("since_start", self.view()["rows"]["drc_strict"])

    def test_a_strict_drc_first_made_after_a_change_is_no_baseline(self):
        self.edit("(at 40 40)", "(at 41 40)")
        first = self.ok("drc", self.dir, "--strict")
        self.assertEqual((first["since_start"], first["since_start_baseline"]), (None, None))  # there is no such file
        self.assertFalse((self.dir / "reports/strict-drc-baseline.json").exists())

    def test_a_changed_input_makes_each_source_stale_and_hides_its_counts(self):
        self.strict = [viol("hole_clearance", VIA, PAD)]
        for argv in (("drc",), ("facts",), ("drc", "--strict")):
            self.ok(argv[0], self.dir, *argv[1:])
        self.edit("(at 40 40)", "(at 41 40)")
        view = self.view()
        for name in ("drc", "drc_strict", "lands"):
            self.assertEqual(view["rows"][name]["state"], "stale")
            self.assertTrue(view["rows"][name]["refresh"].startswith("kai "))
        self.assertEqual(view["items"], [])
        self.assertIn("DRC stale | Strict DRC stale", view["headline"])

    def test_evidence_that_was_edited_or_is_of_an_older_layout_is_not_current(self):
        for argv in (("drc",), ("facts",), ("drc", "--strict")):
            self.ok(argv[0], self.dir, *argv[1:])
        for name, row in (("drc-work.json", "drc"), ("facts-work.json", "lands"),
                          ("strict-drc-work-manual.json", "drc_strict")):
            path = self.dir / "reports" / name
            path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
            self.assertEqual(self.view()["rows"][row]["state"], "stale", name)
        self.facts = {k: v for k, v in facts().items() if k != "kicad_version"}
        self.ok("facts", self.dir)
        self.assertEqual(self.view()["rows"]["lands"]["state"], "stale")
        self.facts = facts(has_board_outline=False)
        self.ok("facts", self.dir)
        self.assertEqual(self.view()["rows"]["lands"]["state"], "incomplete")

    def test_a_strict_result_is_judged_by_the_checks_it_raised(self):
        run = Run(self.dir)
        acceptance.strict_baseline(run, acceptance.strict_raise(run) | {"track_dangling"}, strict_evidence=True)
        self.assertEqual(self.view()["rows"]["drc_strict"]["state"], "current")
        path = self.dir / "reports/strict-drc-work-manual.json"
        core.write_json(path, {**core.read_json(path), "raised": []})
        self.assertEqual(self.view()["rows"]["drc_strict"]["state"], "stale")
        path.unlink()
        acceptance.strict_baseline(run)  # the gate's run has no schematic parity
        self.assertEqual(self.view()["rows"]["drc_strict"]["state"], "incomplete")

    def test_a_run_that_cannot_be_read_hides_no_other(self):
        other = self.new_run("t2")
        real = evidence.run_manifest

        def broken(run, op):
            if run.path == self.dir:
                raise ValueError("unreadable input")
            return real(run, op)
        with mock.patch.object(evidence, "run_manifest", broken):
            code, out, err = kai("evidence", self.dir, other)
            self.assertEqual((code, [r["consistency"] for r in out["runs"]]), (1, ["unreadable", "stable"]), err)
            rows = out["runs"][0]["rows"]
            self.assertEqual({r["state"] for r in rows.values()}, {"unreadable"})
            self.assertIn("unreadable input", rows["drc"]["reason"])
            self.assertIn("Gate unreadable | DRC unreadable", out["runs"][0]["headline"])
            self.assertIn(f"{self.dir.name}: unreadable", out["reason"])
            self.assertEqual(out["totals"]["lands.cut_lands"], {"incomplete": [self.dir.name, other.name]})
            code, _, err = kai("disposition", self.dir, "drc_item:0", *DECISION)
            self.assertEqual(code, 2)
            self.assertIn("cannot be read", err)
            self.ok("report", self.dir)
        text = (self.dir / "reports/REPORT.md").read_text(encoding="utf-8")
        self.assertIn("- drc: unreadable, ValueError: unreadable input", text)

    def test_a_damaged_project_file_or_nesting_without_end_stops_no_view(self):
        self.ok("drc", self.dir)
        pro = self.dir / "work/p/p.kicad_pro"
        good = pro.read_bytes()
        pro.write_bytes(b'{"board": {,}')
        rows = self.view()["rows"]
        self.assertEqual(rows["drc"]["state"], "stale")
        self.assertIn("project settings", [e["input"] for e in rows["drc"]["unbound_inputs"]])
        self.ok("report", self.dir)
        self.ok("drc", self.dir)
        self.assertEqual(self.view()["rows"]["drc"]["state"], "current")
        pro.write_bytes(good)
        labels = self.dir / "review/dispositions.json"
        labels.parent.mkdir(exist_ok=True)
        labels.write_text("[" * 100000, encoding="utf-8")
        self.assertEqual(self.view()["rows"]["dispositions"]["state"], "unreadable")
        labels.unlink()
        self.pcb.write_text("(kicad_pcb " + "(a " * 5000 + ")" * 5001, encoding="utf-8")
        self.assertEqual(self.view()["rows"]["items"]["state"], "unreadable")
        self.ok("report", self.dir)

    def test_every_source_that_is_not_current_names_the_command_that_renews_it(self):
        rows = self.view()["rows"]
        self.assertEqual(rows["advisory"]["refresh"], f"kai happy {self.dir.name}")
        self.assertIn("run kai happy", rows["advisory"]["reason"])
        for state, name in ((None, "not_run"), ("{}", "stale")):
            if state:
                core.write_text(self.dir / "reports/advisory.json", state)
            with mock.patch.object(advisory, "bound_inputs", return_value=({}, {})):
                row = self.view()["rows"]["advisory"]
            self.assertEqual((row["state"], row["refresh"]), (name, f"kai advisory {self.dir.name}"))
        self.pcb.unlink()
        rows = self.view()["rows"]
        self.assertEqual({n for n, r in rows.items() if r.get("reason") == "no board in this project"
                          and "refresh" not in r}, {"drc", "drc_strict", "advisory", "lands"})

    def test_a_damaged_cache_record_is_renewed_by_the_named_command(self):
        self.ok("drc", self.dir)
        self.ok("drc", self.dir, "--strict")
        reports = self.dir / "reports"
        for name, row, command in (("drc-work.inputs.json", "drc", "drc {}"),
                                   ("strict-drc-work-manual.cache.json", "drc_strict", "drc {} --strict")):
            for damaged in ("{", "[]", '{"sha256": 1}'):
                (reports / name).write_text(damaged, encoding="utf-8")
                got = self.view()["rows"][row]
                self.assertNotEqual(got["state"], "current")
                self.assertEqual(got["refresh"], "kai " + command.format(self.dir.name))
                self.ok(*(self.dir if x == "{}" else x for x in command.split()))
                self.assertEqual(self.view()["rows"][row]["state"], "current")
        core.write_text(reports / "advisory.json", "{}")
        core.write_text(reports / "advisory.cache.json", "{")
        with mock.patch.object(advisory, "bound_inputs", return_value=({}, {})):
            self.assertEqual(self.view()["rows"]["advisory"]["refresh"], f"kai advisory {self.dir.name}")

    def test_strict_drc_is_made_again_on_force(self):
        self.ok("drc", self.dir, "--strict")
        self.strict = [viol("hole_clearance", VIA, PAD)]
        self.assertEqual(self.ok("drc", self.dir, "--strict")["by_type"], {})
        self.assertEqual(self.ok("drc", self.dir, "--strict", "--force")["by_type"], {"error:hole_clearance": 1})

    def test_a_strict_erc_that_left_checks_ignored_is_incomplete(self):
        summary = {"by_severity": {"warning": 1}, "by_type": {}, "excluded_by_type": {}, "strict_raised_rules": []}
        for ignored, state in ((["four_way_junction"], "incomplete"), ([], "current")):
            with mock.patch.object(evidence, "cached", return_value={**summary, "ignored_checks": ignored}):
                view = self.view()
            self.assertEqual((view["rows"]["erc"]["state"], view["rows"]["erc_strict"]["state"]), ("current", state))
            self.assertEqual("four_way_junction" in view["rows"]["erc_strict"].get("reason", ""), bool(ignored))

    def test_a_total_over_runs_needs_every_run_current(self):
        other = self.new_run("t2")
        self.ordinary = [viol("clearance", VIA, NEAR, excluded=True)]
        self.unconnected = [viol("unconnected_items", VIA, NEAR)]
        for run in (self.dir, other):
            self.ok("drc", run)
        totals = self.ok("evidence", self.dir, other)["totals"]
        self.assertEqual([totals["drc." + k] for k in ("by_severity", "unconnected", "parity", "excluded")],
                         [{}, 2, 0, 2])  # open connections are no severity: a total must not look clean
        twice = self.ok("evidence", self.dir, str(self.dir / ".." / self.dir.name), other)  # one run, two spellings
        self.assertEqual((len(twice["runs"]), twice["totals"]["drc.excluded"]), (2, 2))
        self.edit("(at 40 40)", "(at 41 40)")
        self.assertEqual(self.ok("evidence", self.dir, other)["totals"]["drc.excluded"],
                         {"incomplete": [self.dir.name]})

    def test_totals_of_severities_and_item_states(self):
        other = self.new_run("t2")
        self.ordinary, self.strict = [viol("clearance", VIA, NEAR)], [viol("hole_clearance", VIA, PAD)]
        self.erc = [("/", [viol("pin_not_driven", OTHER)])]
        for run in (self.dir, other):
            for argv in (("drc",), ("drc", "--strict"), ("erc", "--strict")):
                self.ok(argv[0], run, *argv[1:])
        self.label(self.items("erc_item")[0]["id"], category="to-measure")
        self.label(self.items("drc_item")[0]["id"])
        totals = self.ok("evidence", self.dir, other)["totals"]
        self.assertEqual((totals["drc.by_severity"], totals["erc_strict.by_severity"], totals["drc_strict.violations"]),
                         ({"error": 2}, {"error": 2}, 2))
        none = dict.fromkeys(dispositions.STATES, 0)
        self.assertEqual(totals["drc_strict.items"], {**none, "total": 2, "open": 1, "retained": 1})
        self.assertEqual(totals["erc_strict.items"], {**none, "total": 2, "open": 1, "to-measure": 1})
        both = {"incomplete": [self.dir.name, other.name]}
        self.assertEqual((totals["erc.by_severity"], totals["advisory.labels"]), (both, both))
        (self.dir / "review/dispositions.json").write_text("{}", encoding="utf-8")  # labels that cannot be read
        totals = self.ok("evidence", self.dir, other)["totals"]
        self.assertEqual((totals["drc_strict.items"], totals["drc_strict.violations"]),
                         ({"incomplete": [self.dir.name]}, 2))

    def test_strict_results_of_two_runs_of_a_board_are_compared_only_when_both_are_current(self):
        other = self.new_run("t2")
        old, fixed = viol("hole_clearance", VIA, PAD), viol("clearance", VIA, NEAR)
        new = viol("clearance", PART, OTHER)
        self.strict = [old, fixed]
        self.ok("drc", other, "--strict")
        code, out, _ = kai("evidence", self.dir, "--since", other)
        self.assertEqual((code, out["runs"][0]["since"]["state"]), (1, "not_compared"))
        self.assertNotIn("new", out["runs"][0]["since"])
        self.assertIn(f"kai drc {self.dir.name} --strict", out["reason"])
        self.strict = [old, new, new]
        self.ok("drc", self.dir, "--strict")
        since = self.ok("evidence", self.dir, "--since", other)["runs"][0]["since"]
        self.assertEqual((since["state"], since["run_id"], since["new_by_type"], since["gone_by_type"]),
                         ("compared", other.name, {"clearance": 2}, {"clearance": 1}))
        self.assertEqual([[i["uuid"] for i in v["items"]] for v in since["new"] + since["gone"]],
                         [[PART, OTHER], [PART, OTHER], [VIA, NEAR]])
        self.assertEqual(since["new"][0]["items"][0]["position"], {"x": 1, "y": 1})
        self.edit("(at 40 40)", "(at 41 40)", other / "work/p/p.kicad_pcb")
        code, out, _ = kai("evidence", self.dir, "--since", other)
        self.assertEqual(code, 1)
        self.assertIn(f"strict DRC of {other.name} is stale", out["reason"])
        for argv in ((self.dir,), (other, self.dir)):
            self.assertEqual(kai("evidence", self.dir, *argv[:-1], "--since", argv[-1])[0], 2)
        run = Run(other)
        run.meta["project_name"] = "q"
        run.save()
        self.assertEqual(kai("evidence", self.dir, "--since", other)[0], 2)

    def test_a_strict_result_without_every_check_is_not_compared(self):
        other = self.new_run("t2")
        for path in (self.dir, other):
            acceptance.strict_baseline(Run(path))  # the gate's run has no schematic parity
        code, out, _ = kai("evidence", self.dir, "--since", other)
        self.assertEqual((code, out["runs"][0]["since"]["state"]), (1, "not_compared"))
        self.assertIn("is incomplete", out["reason"])

    def test_a_final_verdict_is_current_until_the_run_changes(self):
        run = Run(self.dir)

        def final():
            core.write_json(self.dir / "reports/final.json", {
                "at": "t", "work_files": export.work_files(run), "verdict": {"status": "PASS"},
                "source_apply_work_files": work_snapshot(run), "external_libraries": external_libraries(run)})
            run.record_work_pcb()
            run.journal("final")
            self.assertEqual(self.view()["rows"]["final"]["state"], "current")
        final()
        run.journal("rollback")
        self.assertEqual(self.view()["rows"]["final"]["state"], "stale")
        final()
        run.meta["work_pcb_sha256"] = "0" * 64  # the board was changed outside kai
        run.save()
        self.assertEqual(self.view()["rows"]["final"]["state"], "stale")
        final()
        with mock.patch.object(evidence, "_library_changes", lambda *a: (["a library changed"], [])):
            self.assertEqual(self.view()["rows"]["final"]["state"], "stale")
        path = self.dir / "reports/final.json"  # a shared library changed: kai export only notes it, so does the view
        core.write_json(path, {**core.read_json(path), "external_libraries": {"fp:R": {"path": "C:/x", "sha256": "0"}}})
        row = self.view()["rows"]["final"]
        self.assertEqual((row["state"], len(row["notes"])), ("current", 1))
        self.assertIn("fp:R", row["notes"][0])
        self.ok("report", self.dir)
        self.assertIn("- final: libraries outside the run changed", (self.dir / "reports/REPORT.md").read_text(
            encoding="utf-8"))

    def test_the_view_writes_nothing_and_a_change_while_reading_is_reported(self):
        self.ok("drc", self.dir)
        tree = lambda: {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.dir.rglob("*")  # noqa: E731
                        if p.is_file()}
        before = tree()
        self.view()
        self.assertEqual(tree(), before)
        real = evidence._final

        def changing(*a):
            self.edit("(at 40 40)", "(at 42 40)")
            return real(*a)
        with mock.patch.object(evidence, "_final", changing):
            code, out, _ = kai("evidence", self.dir)
        self.assertEqual((code, out["runs"][0]["consistency"]), (1, "unstable"))


class LabelTest(Case):
    def strict_item(self):
        (self.dir / "reports/strict-drc-work-manual.cache.json").unlink(missing_ok=True)  # the stub changed, not work
        self.ok("drc", self.dir, "--strict")
        return self.items("drc_item")

    def test_a_label_holds_until_an_input_of_the_finding_changes(self):
        self.strict = [viol("hole_clearance", VIA, PAD)]
        item, = self.strict_item()
        self.assertEqual(item["state"], "open")
        self.assertFalse(self.label(item["id"])["replaced"])
        self.edit("(at 40 40)", "(at 41 40)")  # an unrelated part
        item, = self.strict_item()
        self.assertEqual((item["state"], item["disposition"]["author"]), ("retained", "a person"))
        for old, new, changed in (("(at 1 1)", "(at 1.1 1)", ["objects"]), ('2 "GND"', '1 "SIG"', ["objects"]),
                                  ("(at 10 10)", "(at 11 10)", ["objects"])):
            with self.subTest(new):
                saved = self.pcb.read_bytes()
                self.edit(old, new)
                item, = self.strict_item()
                self.assertEqual((item["state"], item["changed_inputs"]), ("expired", changed))
                self.pcb.write_bytes(saved)
        self.strict = [viol("hole_clearance", VIA, PAD, text="as measured now")]
        dru = self.pcb.with_suffix(".kicad_dru")
        dru.write_text("(version 1)", encoding="utf-8")
        item, = self.strict_item()
        self.assertEqual((item["state"], item["changed_inputs"]), ("expired", ["description", "rules_sha256"]))
        self.ok("report", self.dir)
        self.assertIn("- Expired (retained): hole_clearance",
                      (self.dir / "reports/REPORT.md").read_text(encoding="utf-8"))
        self.assertTrue(self.label(item["id"])["replaced"])  # only a new decision labels it again
        self.assertEqual(self.items("drc_item")[0]["state"], "retained")

    def test_rows_show_what_a_finding_says_and_the_ones_that_need_a_person_come_first(self):
        warning = {**viol("silk_overlap", OTHER), "severity": "warning"}
        self.strict = [warning, viol("hole_clearance", VIA, PAD), viol("clearance", VIA, NEAR),
                       viol("track_width", NEAR)]
        rows = {i["rule"]: i for i in self.strict_item()}
        self.assertEqual([i["rule"] for i in self.items("drc_item")],
                         ["hole_clearance", "clearance", "track_width", "silk_overlap"])
        self.assertEqual({k: rows["clearance"][k] for k in ("source", "label", "reason", "severity", "objects",
                                                            "position")},
                         {"source": "drc_strict", "label": None, "reason": "as measured", "severity": "error",
                          "objects": [VIA, NEAR], "position": [1, 1]})
        self.label(rows["hole_clearance"]["id"], category="explained")
        self.label(rows["clearance"]["id"], category="to-measure")
        self.label(rows["silk_overlap"]["id"])
        self.edit("(at 40 40)", "(at 41 40)")  # the part of the warning
        self.assertEqual([(i["rule"], i["state"]) for i in self.strict_item()],
                         [("silk_overlap", "expired"), ("clearance", "to-measure"), ("track_width", "open"),
                          ("hole_clearance", "explained")])
        view = self.view()
        self.assertEqual(view["rows"]["drc_strict"]["items"],
                         {"total": 4, "open": 1, "expired": 1, "retained": 0, "explained": 1, "to-measure": 1})
        self.assertIn("Strict DRC 4 (labelled 1, open 3)", view["headline"])  # what is to be measured stays open
        view = self.view("--only", "expired", "--only", "to-measure")
        self.assertEqual([i["state"] for i in view["items"]], ["expired", "to-measure"])
        self.assertEqual(view["not_listed"], {"contradicted": 0, "info": 0, "other": 2})
        self.assertEqual(len(self.ok("evidence", self.dir, "--only", "all")["runs"][0]["items"]), 4)
        self.assertNotIn("items", self.ok("evidence", self.dir)["runs"][0])

    def test_another_assembly_layout_expires_every_label(self):
        self.layout("option A")
        self.strict = [viol("hole_clearance", VIA, PAD)]
        self.erc = [("/", [viol("pin_not_driven", OTHER)])]
        self.ok("erc", self.dir, "--strict")
        self.ok("facts", self.dir)
        self.strict_item()
        for item in self.view()["items"]:
            self.label(item["id"])
        view = self.view()
        self.assertEqual((view["assembly_layout"], [i["state"] for i in view["items"]]), ("option A", ["retained"] * 3))
        self.ok("report", self.dir)
        self.assertIn("declared in the run profile: option A", (self.dir / "reports/REPORT.md").read_text(
            encoding="utf-8"))
        for name in ("option B", None):
            self.layout(name)
            self.assertEqual([(i["state"], i["changed_inputs"]) for i in self.view()["items"]],
                             [("expired", ["assembly_layout"])] * 3)
        self.layout("option A")
        self.assertEqual([i["state"] for i in self.view()["items"]], ["retained"] * 3)

    def erc_items(self, *found):
        self.erc = [("/", list(found)), ("/sub/", [])]
        self.ok("erc", self.dir, "--strict", "--force")
        return self.items("erc_item")

    def test_a_strict_erc_item_rests_on_its_sheet_or_on_every_sheet(self):
        folder = self.dir / "work/p"
        folder.joinpath("a.kicad_sch").write_text(f'(kicad_sch (global_label "X" (uuid "{PART}")))', encoding="utf-8")
        folder.joinpath("b.kicad_sch").write_text("(kicad_sch)", encoding="utf-8")
        local, wide = viol("single_global_label", PART), viol("pin_not_driven", PART)
        items = {i["rule"]: i for i in self.erc_items(local, wide, viol("pin_not_driven", PART, excluded=True))}
        self.assertEqual(sorted(items), ["pin_not_driven", "single_global_label"])
        row = items["single_global_label"]
        self.assertEqual((row["source"], row["sheet"], row["objects"], row["position"]),
                         ("erc_strict", "/", [PART], [1, 1]))
        for item in items.values():
            self.label(item["id"])
        self.assertIn("Strict ERC 2 error (labelled 2, open 0), excluded 1", self.view()["headline"])
        folder.joinpath("b.kicad_sch").write_text("(kicad_sch (version 1))", encoding="utf-8")
        self.assertEqual(self.items("erc_item"), [])  # stale: nothing is listed
        self.assertEqual({i["rule"]: (i["state"], i.get("changed_inputs")) for i in self.erc_items(local, wide)},
                         {"single_global_label": ("retained", None), "pin_not_driven": ("expired", ["schematic"])})
        folder.joinpath("a.kicad_sch").write_text(f'(kicad_sch (global_label "Y" (uuid "{PART}")))', encoding="utf-8")
        self.assertEqual({i["state"] for i in self.erc_items(local, wide)}, {"expired"})
        self.label(self.erc_items(viol("single_global_label", VIA))[0]["id"])  # an item no sheet file names
        folder.joinpath("b.kicad_sch").write_text("(kicad_sch (version 2))", encoding="utf-8")
        self.assertEqual(self.erc_items(viol("single_global_label", VIA))[0]["changed_inputs"], ["schematic"])

    def test_strict_erc_items_need_the_raw_report_of_the_summary(self):
        self.assertEqual(len(self.erc_items(viol("pin_not_driven", PART))), 1)
        path = self.dir / "reports/erc-work-strict.raw.json"
        raw = core.read_json(path)
        raw["sheets"][0]["violations"] = []
        for damage in (lambda: core.write_json(path, raw), path.unlink):
            damage()
            view = self.view()
            row = view["rows"]["erc_strict"]
            self.assertEqual((view["items"], row["by_severity"]), ([], {"error": 1}))
            self.assertNotIn("items", row)
            self.assertIn("not the one of the strict ERC summary", row["items_unavailable"])
            self.assertEqual(row["refresh"], f"kai erc {self.dir.name} --strict --force")
            self.assertIn("Strict ERC 1 error (labels unreadable)", view["headline"])

    def test_a_finding_without_objects_rests_on_every_file(self):
        self.strict = [viol("invalid_outline")]
        self.label(self.strict_item()[0]["id"])
        self.assertEqual(self.items("drc_item")[0]["state"], "retained")
        self.edit("(at 40 40)", "(at 41 40)")
        self.assertEqual(self.strict_item()[0].get("changed_inputs"), ["work_files"])

    def test_parity_and_library_findings_rest_on_the_schematic_and_the_libraries(self):
        self.strict, self.parity = [viol("lib_footprint_mismatch", OTHER)], [viol("net_conflict", PAD)]
        self.strict_item()
        inputs = {i["subject"]["type"]: i["inputs"] for i in evidence.observe(Run(self.dir))["found"]}
        self.assertEqual(list(inputs["net_conflict"]["schematic"]), ["p/p.kicad_sch"])
        self.assertEqual(sorted(inputs["lib_footprint_mismatch"]["libraries"]), ["fp:R", "fp:S"])

    def test_every_item_of_a_repeated_uuid_counts(self):
        self.edit(OTHER, VIA)  # the part before the via now has the via's UUID
        self.strict = [viol("hole_clearance", VIA, PAD)]
        self.label(self.strict_item()[0]["id"])
        self.edit("(at 40 40)", "(at 41 40)")
        self.assertEqual(self.strict_item()[0].get("changed_inputs"), ["objects"])

    def test_a_reason_stays_on_its_line_of_the_report(self):
        self.strict = [viol("hole_clearance", VIA, PAD)]
        self.label(self.strict_item()[0]["id"], "looked at\n\n## Final: PASS")
        self.ok("report", self.dir)
        text = (self.dir / "reports/REPORT.md").read_text(encoding="utf-8")
        self.assertNotIn("\n## Final: PASS", text)
        self.assertIn("looked at ## Final: PASS (a person", text)

    def test_a_label_covers_one_finding(self):
        self.strict = [viol("hole_clearance", VIA, PAD)]
        self.label(self.strict_item()[0]["id"])
        self.strict = [viol("hole_clearance", VIA, PAD), viol("hole_clearance", NEAR, PAD)]
        self.assertEqual(sorted(i["state"] for i in self.strict_item()), ["open", "retained"])
        self.strict = [viol("hole_clearance", VIA, PAD)] * 2
        self.assertEqual(sorted(i["state"] for i in self.strict_item()), ["open", "retained"])
        self.strict = []
        self.strict_item()
        self.assertEqual(len(self.view()["rows"]["drc_strict"]["entries_without_item"]), 1)

    def test_equal_findings_keep_their_own_labels_when_a_shared_input_changes(self):
        self.strict = [{**viol("hole_clearance", VIA, PAD), "description": f"actual 0.{n} mm"} for n in range(6)]
        for item in self.strict_item():
            self.label(item["id"], item["reason"])
        self.assertEqual({i["state"] for i in self.view()["items"]}, {"retained"})
        (self.dir / "work/p/p.kicad_dru").write_text("(version 1)\n", encoding="utf-8")
        for item in self.strict_item():
            self.assertEqual((item["disposition"]["reason"], item["changed_inputs"]),
                             (item["reason"], ["rules_sha256"]))

    def test_a_cut_land_rests_on_the_pad_the_holes_and_the_outline(self):
        self.ok("facts", self.dir)
        self.label(self.items("cut_land")[0]["id"])

        def changed(edit):
            self.facts = facts()
            part = self.facts["footprints"][0]
            edit(part, part["pads"][0], part["pads"][0]["land"][0])
            self.ok("facts", self.dir)
            item, = self.items("cut_land")
            return item.get("changed_inputs")
        self.assertIsNone(changed(lambda part, pad, cut: None))
        self.assertIsNone(changed(lambda part, pad, cut: self.facts.update(outline_sha1="o2")))  # no edge cut
        self.assertEqual(changed(lambda part, pad, cut: part.update(rot=90.0)), ["footprint"])
        self.assertEqual(changed(lambda part, pad, cut: pad.update(geometry="g2")), ["pad_geometry"])
        self.assertEqual(changed(lambda part, pad, cut: pad.update(angle=45.0)), ["at"])
        self.assertEqual(changed(lambda part, pad, cut: pad.update(net="B")), ["net"])
        self.assertEqual(changed(lambda part, pad, cut: self.facts.update(land_tolerance=0.005)), ["tolerance_mm"])
        self.assertEqual(changed(lambda part, pad, cut: cut["cutters"][0].update(size=[3.2, 3.2])), ["cutters"])
        # as much is gone, but elsewhere: an oval hole turned about its centre
        self.assertEqual(changed(lambda part, pad, cut: cut.update(lost=[[[0, 0], [2, 0], [2, 1]]])), ["lost_sha256"])
        # the track that joined the land is gone
        self.assertEqual(changed(lambda part, pad, cut: cut["fragments"][0].update(contacts=[])), ["pieces"])
        self.assertEqual(changed(lambda part, pad, cut: (cut.update(edge_lost_mm2=0.5, retained_mm2=2.5),
                                                         self.facts.update(outline_sha1="o2"))),
                         ["outline_sha1", "retained_mm2"])
        self.facts = facts()
        (self.dir / "work/p/p.kicad_pro").write_text(
            json.dumps({"board": {"design_settings": {"rules": {"min_hole_clearance": 0.1}}}}), encoding="utf-8")
        self.assertEqual(changed(lambda part, pad, cut: None), ["minimums"])

    def test_entries_edited_by_hand_are_no_labels(self):
        self.strict = [viol("hole_clearance", VIA, PAD)]
        id_ = self.strict_item()[0]["id"]
        self.label(id_)
        path = self.dir / "review/dispositions.json"
        saved = core.read_json(path)

        def damage(change):
            data = copy.deepcopy(saved)
            change(data["entries"], data)
            core.write_json(path, data)
        for change in (lambda e, d: e[0]["inputs"].update(severity="warning"), lambda e, d: e.append(e[0]),
                       lambda e, d: e[0].update(id="*"), lambda e, d: e[0].update(reason=" "),
                       lambda e, d: e[0].pop("author"), lambda e, d: d.update(schema="kai.dispositions/2"),
                       lambda e, d: e[0].update(category="explained"), lambda e, d: e[0].update(reason="another")):
            damage(change)
            view = self.view()
            self.assertEqual(view["rows"]["dispositions"]["state"], "unreadable")
            self.assertEqual([i["state"] for i in view["items"]], ["open"])
            self.assertNotEqual(kai("disposition", self.dir, id_, *DECISION)[0], 0)

    def test_only_a_current_finding_can_be_labelled(self):
        self.strict = [viol("hole_clearance", VIA, PAD)]
        id_ = self.strict_item()[0]["id"]
        for id_given, category, reason, author, why in (
                ("drc_item:0", "retained", "r", "a", "no current finding"), (id_, "retained", " ", "a", "not be empty"),
                (id_, "retained", "r", " ", "not be empty"), (id_, "accepted", "r", "a", "invalid choice")):
            code, _, err = kai("disposition", self.dir, id_given, "--as", category, "--reason", reason,
                               "--author", author)
            self.assertEqual((code, why in err), (2, True), err)
        self.assertIn("required: --as", kai("disposition", self.dir, id_, "--reason", "r", "--author", "a")[2])
        self.assertNotEqual(kai("--plan-only", "disposition", self.dir, id_, *DECISION)[0], 0)
        seen = {**evidence.observe(Run(self.dir)), "consistency": "unstable"}
        with mock.patch.object(evidence, "observe", lambda run: seen):
            code, _, err = kai("disposition", self.dir, id_, *DECISION)
        self.assertNotEqual(code, 0)
        self.assertIn("changed while it was read", err)
        self.edit("(at 40 40)", "(at 41 40)")
        code, _, err = kai("disposition", self.dir, id_, *DECISION)
        self.assertNotEqual(code, 0)
        self.assertIn("drc_strict stale", err)
        self.assertFalse((self.dir / "review/dispositions.json").exists())


class BatchTest(Case):
    """Several decisions in one file: a preview, one write under the digest of the preview, and what refuses it."""

    def setUp(self):
        super().setUp()
        self.strict = [viol("hole_clearance", VIA, PAD), viol("silk_overlap", PART, OTHER), viol("clearance", NEAR, PAD)]
        self.ok("drc", self.dir, "--strict")
        self.file, self.labels = self.root / "decisions.json", self.dir / "review/dispositions.json"

    def rows(self, **decision):
        out = self.ok("evidence", self.dir, "--template")
        self.assertEqual(out["schema"], dispositions.BATCH_SCHEMA)
        decision = {"category": "retained", "author": "a person", "reason": "accepted for this board", **decision}
        return [{**row, **decision} for row in out["rows"]]

    def batch(self, rows, *options, **document):
        core.write_json(self.file, {"schema": dispositions.BATCH_SCHEMA, "rows": rows, **document})
        return kai("disposition", self.dir, "--batch", self.file, *options)

    def record(self, rows):
        code, seen, err = self.batch(rows)
        self.assertEqual(code, 0, err)
        code, out, err = self.batch(rows, "--record", seen["batch_sha256"])
        self.assertEqual(code, 0, err or out)
        return out

    def refused(self, rows, *options):
        """{row number: reason} of a batch that must record nothing."""
        before = self.tree()
        code, out, err = self.batch(rows, *options)
        self.assertEqual((code, self.tree()), (2, before), err)
        self.assertIn("nothing was recorded", out["error"])
        return {e["row"]: e["reason"] for e in out["errors"]}

    def tree(self):
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.dir.rglob("*") if p.is_file()}

    def events(self):
        return [e for e in read_journal(self.dir) if e["event"] == "disposition"]

    def test_the_template_names_each_finding_and_decides_nothing(self):
        before = self.tree()
        items = {i["id"]: i for i in self.view()["items"]}
        rows = self.ok("evidence", self.dir, "--template")["rows"]
        self.assertEqual({r["id"]: (r["run"], r["evidence_sha256"], r["text"]) for r in rows},
                         {k: (self.dir.name, i["evidence_sha256"], i["text"]) for k, i in items.items()})
        self.assertEqual((len(rows), {(r["category"], r["author"], r["reason"]) for r in rows}), (3, {("", "", "")}))
        errors = self.refused(rows)
        self.assertEqual(sorted(errors), [1, 2, 3])
        for part in ("category", "author", "reason"):
            self.assertIn(part, errors[1])
        self.assertEqual(self.tree(), before)
        self.label(rows[0]["id"])  # decided findings are offered only on request
        self.assertEqual([r["id"] for r in self.rows()], [r["id"] for r in rows[1:]])
        self.assertEqual(len(self.ok("evidence", self.dir, "--template", "--only", "retained")["rows"]), 1)
        self.assertEqual(kai("evidence", self.dir, self.new_run("t2"), "--template")[0], 2)

    def test_the_template_names_every_source_that_lacks_findings(self):
        def said():
            code, out, err = kai("evidence", self.dir, "--template")
            self.assertEqual((code, len(out["rows"])), (0, rows), err)
            return err
        rows = 3
        self.assertIn(f"lands not_run (kai facts {self.dir.name})", said())
        self.assertNotIn("drc_strict", said())
        self.record(self.rows())
        rows = 0
        self.assertNotIn("decisions", said())
        saved = self.labels.read_text(encoding="utf-8")
        self.labels.write_text(saved.replace("accepted", "changed"), encoding="utf-8")
        rows = 3
        told = "the recorded decisions cannot be read, so every finding counts as undecided: "
        self.assertIn(told, said())
        for state, count in (("open", 3), ("retained", 0), ("expired", 0)):  # what it says holds for every selection
            code, out, err = kai("evidence", self.dir, "--template", "--only", state)
            self.assertEqual((code, len(out["rows"]), told in err), (0, count, True), err)
        self.labels.unlink()
        (self.dir / "reports/strict-drc-work-manual.json").unlink()
        acceptance.strict_baseline(Run(self.dir))  # the gate's run has no schematic parity
        self.assertIn("drc_strict incomplete, made without schematic parity", said())
        rows = 0
        with mock.patch.object(dispositions, "board_records", side_effect=ValueError("no board")):
            self.assertIn("drc_strict unreadable, ValueError: no board", said())

    def test_findings_with_equal_text_are_told_apart(self):
        for n, v in enumerate(self.strict):
            v.update(type="track_dangling", description=f"actual 0.{n} mm")
            v["items"] = [{**v["items"][0], "description": "Track", "pos": {"x": 100.1234, "y": n}}]
        self.ok("drc", self.dir, "--strict", "--force")
        rows = self.rows()
        self.assertEqual({r["text"] for r in rows}, {"track_dangling: Track"})
        details = [f"actual 0.{n} mm, at (100.1234, {n}) mm" for n in range(3)]
        self.assertEqual(sorted(r["detail"] for r in rows), details)
        code, seen, err = self.batch(rows)
        self.assertEqual((code, [(r["id"], r["detail"]) for r in seen["rows"]]),
                         (0, [(r["id"], r["detail"]) for r in rows]), err)
        self.assertIn("detail is not that of", self.refused([{**rows[0], "detail": rows[1]["detail"]}])[1])
        self.assertEqual(self.batch([{k: v for k, v in r.items() if k not in ("text", "detail")} for r in rows])[0], 0)

    def test_findings_that_share_their_first_item_are_told_apart(self):
        def missing(type_, uuid, x, y):
            return {**viol(type_, VIA, uuid, text="Missing connection"), "items": [
                {"uuid": u, "description": "Via [GND]", "pos": {"x": a, "y": b}} for u, a, b in (
                    (VIA, 100, 100), (uuid, x, y))]}
        self.strict, self.unconnected = [], [missing("unconnected_items", NEAR, 100, 95),
                                             missing("unconnected_items", PAD, 105, 100)]
        self.erc = [("/", [missing("pin_not_connected", NEAR, 100, 95), missing("pin_not_connected", PAD, 105, 100)])]
        self.ok("drc", self.dir, "--strict", "--force")
        self.ok("erc", self.dir, "--strict")
        rows = self.rows()
        details = [f"Missing connection, at (100, 100) and {second} mm" for second in ("(100, 95)", "(105, 100)")]
        self.assertEqual(sorted((r["text"], r["detail"]) for r in rows),
                         [(text, detail) for text in ("pin_not_connected: Via [GND], Via [GND] on sheet /",
                                                      "unconnected_items: Via [GND], Via [GND]") for detail in details])
        self.assertEqual([(i["position"], i["positions"][0]) for i in self.view()["items"]],
                         [([100, 100], [100, 100])] * 4)
        code, seen, err = self.batch(rows)
        self.assertEqual((code, [r["detail"] for r in seen["rows"]]), (0, [r["detail"] for r in rows]), err)

    def test_the_template_survives_a_pipeline_that_reads_another_code_page(self):
        for v in self.strict:
            v["items"][0]["description"] = "\ud48b\ud504\ub9b0\ud2b8"
        self.ok("drc", self.dir, "--strict", "--force")
        out = Capture()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(Capture()):
            self.assertEqual(evidence.cmd_evidence(SimpleNamespace(
                run=str(self.dir), more=[], template=True, only=None, since=None)), 0)
        self.assertTrue(out.getvalue().isascii())
        rows = self.rows()
        self.assertIn("\ud48b", rows[0]["text"])
        lost = {**rows[0], "text": rows[0]["text"].encode("utf-8").decode("cp949", errors="replace")}
        reason = self.refused([lost])[1]
        self.assertIn(repr(lost["text"]), reason)
        self.assertIn(repr(rows[0]["text"]), reason)
        self.file.write_text(json.dumps({"schema": dispositions.BATCH_SCHEMA, "rows": rows}), encoding="utf-16")
        code, _, err = kai("disposition", self.dir, "--batch", self.file)
        self.assertEqual((code, "not UTF-8" in err), (2, True), err)

    def test_the_file_may_be_named_from_the_run(self):
        rows, name = self.rows(), "scratch/decisions.json"
        core.write_json(self.dir / name, {"schema": dispositions.BATCH_SCHEMA, "rows": rows})
        with contextlib.chdir(self.root):
            seen = self.ok("disposition", self.dir, "--batch", name)
            self.assertEqual(seen["counts"], {"new": 3})
            code, _, err = kai("disposition", self.dir, "--batch", "scratch/none.json")
            self.assertEqual((code, "current directory or in the run" in err), (2, True), err)
            core.write_json(self.root / name, {"schema": dispositions.BATCH_SCHEMA, "rows": rows[:1]})
            self.assertEqual(self.ok("disposition", self.dir, "--batch", name)["counts"], {"new": 1})
            (self.root / name).unlink()
            self.assertEqual(self.ok("disposition", self.dir, "--batch", name, "--record",
                                     seen["batch_sha256"])["recorded"], 3)

    def test_the_digest_is_that_of_what_an_entry_stores(self):
        shown = self.view()["items"][0]
        self.label(shown["id"])
        entry, = core.read_json(self.labels)["entries"]
        self.assertEqual(shown["evidence_sha256"],
                         dispositions.digest({"subject": entry["subject"], "inputs": entry["inputs"]}))

    def test_a_preview_writes_nothing_and_its_digest_records_all_rows_at_once(self):
        rows, before = self.rows(), self.tree()
        rows[1].update(category="to-measure", reason="measure the gap")
        code, seen, err = self.batch(rows)
        self.assertEqual((code, self.tree()), (0, before), err)
        self.assertEqual((seen["recorded"], seen["counts"]), (0, {"new": 3}))
        self.assertEqual([(r["id"], r["category"], r["reason"], r["text"]) for r in seen["rows"]],
                         [(r["id"], r["category"], r["reason"], r["text"]) for r in rows])
        self.assertIn(f"--record {seen['batch_sha256']}", seen["next"])
        writes, real = [], dispositions.write_json
        with mock.patch.object(dispositions, "write_json", lambda path, data: (writes.append(path), real(path, data))):
            code, out, err = self.batch(rows, "--record", seen["batch_sha256"])
        self.assertEqual((code, out["recorded"], writes), (0, 3, [self.labels]), err)
        entries = {e["id"]: e for e in core.read_json(self.labels)["entries"]}
        self.assertEqual([(r["id"], r["action"], r["entry_sha256"]) for r in out["rows"]],
                         [(r["id"], "new", entries[r["id"]]["sha256"]) for r in rows])
        self.assertEqual([(e["id"], e["entry_sha256"], e["category"]) for e in self.events()],
                         [(r["id"], entries[r["id"]]["sha256"], r["category"]) for r in rows])
        self.assertEqual({i["id"]: i["state"] for i in self.view()["items"]}, {r["id"]: r["category"] for r in rows})
        self.assertEqual(Run(self.dir).meta["gate"]["status"], "UNSET")

    def test_the_same_batch_again_changes_nothing(self):
        rows = self.rows()
        sha = self.record(rows)["batch_sha256"]
        before = {p: v for p, v in self.tree().items() if p.name != ".kai-lock"}
        for options in ((), ("--record", sha)):
            code, out, err = self.batch(rows, *options)
            self.assertEqual((code, out["recorded"], out["counts"]), (0, 0, {"already recorded": 3}), err)
            self.assertIn("nothing to record", out["note"])
            self.assertNotIn("next", out)
            self.assertEqual({p: v for p, v in self.tree().items() if p.name != ".kai-lock"}, before)

    def test_a_retry_completes_the_journal_of_an_interrupted_recording(self):
        rows, real = self.rows(), Run.journal

        def cut(run, event, **data):
            if len(self.events()) == 1:
                raise OSError("disk full")
            real(run, event, **data)
        sha = self.batch(rows)[1]["batch_sha256"]
        with mock.patch.object(Run, "journal", cut), self.assertRaises(OSError):
            self.batch(rows, "--record", sha)
        labels = self.labels.read_bytes()
        self.assertEqual((len(core.read_json(self.labels)["entries"]), len(self.events())), (3, 1))
        code, out, err = self.batch(rows, "--record", sha)
        self.assertEqual((code, out["recorded"], out["journal_completed"]), (0, 0, 2), err)
        self.assertEqual((self.labels.read_bytes(), [e["id"] for e in self.events()]),
                         (labels, [r["id"] for r in rows]))

    def test_a_reason_may_hold_any_line_separator(self):
        rows = self.rows(reason="accepted\u2028because\u2029of\x85this")
        sha = self.record(rows)["batch_sha256"]
        journal = (self.dir / "journal.jsonl").read_bytes()
        code, out, err = self.batch(rows, "--record", sha)
        self.assertEqual((code, out["recorded"], "journal_completed" in out), (0, 0, False), err)
        self.assertEqual((self.dir / "journal.jsonl").read_bytes(), journal)
        self.assertEqual([(e["id"], e["reason"]) for e in self.events()], [(r["id"], r["reason"]) for r in rows])

    def test_one_retry_completes_a_journal_with_a_torn_line(self):
        rows = self.rows(reason="\ud655\uc778\ud568")
        sha = self.record(rows)["batch_sha256"]
        journal = self.dir / "journal.jsonl"
        lines = journal.read_bytes().split(b"\n")
        first = next(n for n, line in enumerate(lines) if b'"disposition"' in line)
        inside = lines[first + 1].index("\ud568".encode()) + 1
        for cut in (40, inside):  # in the JSON, in a character
            with self.subTest(cut=cut):
                journal.write_bytes(b"\n".join([*lines[:first + 1], lines[first + 1][:cut]]))
                code, out, err = self.batch(rows, "--record", sha)
                self.assertEqual((code, out["recorded"], out["journal_completed"]), (0, 0, 2), err)
                self.assertEqual([e["id"] for e in self.events()], [r["id"] for r in rows])
                self.assertNotIn("journal_completed", self.batch(rows, "--record", sha)[1])

    def test_a_journal_that_cannot_be_read_refuses_before_anything_is_recorded(self):
        rows = self.rows()
        sha = self.batch(rows)[1]["batch_sha256"]
        with mock.patch.object(dispositions, "read_journal", side_effect=PermissionError(13, "denied")):
            code, _, err = self.batch(rows, "--record", sha)
        self.assertEqual((code, "nothing was recorded" in err, self.labels.exists()), (2, True, False), err)

    def test_every_bad_row_is_listed_and_refuses_the_whole_batch(self):
        good = self.rows()[0]
        other = {**self.rows()[1]}
        missing = {k: v for k, v in good.items() if k != "reason"}
        bad = [good, {**other, "run": "another"}, {**other, "id": "drc_item:*"}, {**other, "id": "*"},
               {**other, "evidence_sha256": "0" * 64}, {**other, "category": "waived"}, {**other, "reason": " "},
               {**other, "author": ""}, {**other, "waive": True}, missing, "row", {**other, "category": ["retained"]},
               {**other, "text": "another finding"}, {**other, "replaces": "0" * 64}]
        for row, why in zip(range(2, 15), ("is for run another", "no current finding", "no current finding",
                                           "stale evidence_sha256", "category must be one of", "reason is empty",
                                           "author is empty", "unknown keys: waive", "missing keys: reason",
                                           "not an object", "category must be text", "text is not that of",
                                           "no decision is recorded")):
            with self.subTest(why):
                self.assertIn(why, self.refused([good, bad[row - 1]])[2])
        self.assertEqual(sorted(self.refused(bad)), list(range(1, 15)))  # the good one is repeated by row 10
        self.assertEqual(self.refused([good, other, good]), {1: "the id is in the file 2 times",
                                                             3: "the id is in the file 2 times"})
        self.assertFalse(self.labels.exists())

    def test_the_file_is_one_strict_document(self):
        rows = self.rows()
        for options in ({"schema": "kai.disposition-batch/2"}, {"rows": []}, {"rows": {}}, {"waive": "clearance"}):
            code, _, err = self.batch(**{"rows": rows, **options})
            self.assertEqual((code, dispositions.BATCH_SCHEMA in err), (2, True), err)
        lone = json.dumps({"schema": dispositions.BATCH_SCHEMA, "rows": [{**rows[0], "reason": chr(0xD800)}]})
        for text in ('{"schema": "x", "schema": "y"}', "{", "", lone):
            self.file.write_text(text, encoding="utf-8")
            self.assertEqual(kai("disposition", self.dir, "--batch", self.file)[0], 2)
        self.assertEqual(kai("disposition", self.dir, "--batch", self.root / "none.json")[0], 2)

    def test_evidence_that_changed_refuses_the_batch_and_names_the_rows(self):
        rows = self.rows()
        sha = self.batch(rows)[1]["batch_sha256"]
        self.strict[1]["severity"] = "warning"  # the same finding, another input

        def again():
            (self.dir / "reports/strict-drc-work-manual.cache.json").unlink()
            self.ok("drc", self.dir, "--strict")
        again()

        def silk():
            return next(n for n, r in enumerate(rows, 1) if r["text"].startswith("silk_overlap"))
        errors = self.refused(rows, "--record", sha)
        self.assertEqual((list(errors), "stale evidence_sha256" in errors[silk()]), ([silk()], True), errors)
        rows = self.rows()
        sha = self.record(rows)["batch_sha256"]
        self.strict[1]["severity"] = "error"  # after success too: the label expired, the batch does not renew it
        again()
        self.assertEqual(list(self.refused(rows, "--record", sha)), [silk()])
        self.edit("(at 40 40)", "(at 41 40)")
        self.assertIn("(drc_strict stale)", self.refused(rows, "--record", sha)[1])

    def test_another_decision_is_replaced_only_when_the_row_names_it(self):
        rows = self.rows()
        self.record(rows)
        old = {e["id"]: e for e in core.read_json(self.labels)["entries"]}
        rows[0].update(category="explained", reason="the context shows it")
        code, out, _ = self.batch(rows)
        self.assertEqual((code, [e["row"] for e in out["errors"]]), (2, [1]))
        entry, shown = old[rows[0]["id"]], out["errors"][0]
        self.assertEqual(shown["recorded"], {k: entry[k] for k in ("category", "reason", "author", "at", "sha256")})
        self.assertIn(f'"replaces": "{entry["sha256"]}"', shown["reason"])
        self.assertIn("another decision", self.refused([{**rows[0], "replaces": "0" * 64}, *rows[1:]])[1])
        rows[0]["replaces"] = entry["sha256"]
        code, seen, err = self.batch(rows)
        self.assertEqual((code, seen["counts"]), (0, {"replaced": 1, "already recorded": 2}), err)
        self.assertEqual(seen["rows"][0]["replaces"], shown["recorded"])
        out = self.record(rows)
        self.assertEqual((out["recorded"], [r["action"] for r in out["rows"]]),
                         (1, ["replaced", "already recorded", "already recorded"]))
        now = {e["id"]: e for e in core.read_json(self.labels)["entries"]}
        self.assertEqual({k: v for k, v in now.items() if k != entry["id"]},
                         {k: v for k, v in old.items() if k != entry["id"]})
        self.assertEqual((now[entry["id"]]["category"], len(self.events())), ("explained", 4))
        self.assertEqual(self.record(rows)["recorded"], 0)  # a retry of the replacement

    def test_an_expired_decision_is_named_too(self):
        rows = self.rows()
        self.record(rows)
        self.edit("(at 1 1)", "(at 1.1 1)")
        self.ok("drc", self.dir, "--strict")
        row, = self.rows()
        code, out, _ = self.batch([row])
        self.assertEqual((code, "replaces" in out["errors"][0]["reason"]), (2, True))
        self.assertEqual(self.record([{**row, "replaces": out["errors"][0]["recorded"]["sha256"]}])["recorded"], 1)

    def test_only_the_digest_of_the_preview_records(self):
        rows = self.rows()
        sha = self.batch(rows)[1]["batch_sha256"]
        before = self.tree()
        rows[0]["reason"] = "another reason"
        for given in (sha, "0" * 64, ""):
            code, _, err = self.batch(rows, "--record", given)
            self.assertEqual((code, "preview" in err), (2, True), err)
        id_ = rows[0]["id"]
        for argv in ((id_, *DECISION, "--record", sha), (id_, "--batch", self.file), ("--batch", self.file, *DECISION)):
            self.assertEqual(kai("disposition", self.dir, *argv)[0], 2, argv)
        self.assertEqual(self.tree(), before)

    def test_plan_only_and_a_held_lock_stop_the_recording_not_the_preview(self):
        rows = self.rows()
        core.write_json(self.file, {"schema": dispositions.BATCH_SCHEMA, "rows": rows})
        argv = ("disposition", self.dir, "--batch", self.file)
        sha = self.ok("--plan-only", *argv)["batch_sha256"]
        code, _, err = kai("--plan-only", *argv, "--record", sha)
        self.assertEqual((code, "plan-only" in err), (2, True))
        ready, done = self.root / "ready", self.root / "done"
        script = ("import sys, time, pathlib; from kai.lifecycle import run_lock\n"
                  "with run_lock(pathlib.Path(sys.argv[1]), 'other'):\n"
                  "    pathlib.Path(sys.argv[2]).touch()\n"
                  "    while not pathlib.Path(sys.argv[3]).exists(): time.sleep(0.02)")
        src = str(Path(__file__).resolve().parent.parent / "src")
        with subprocess.Popen([sys.executable, "-c", script, self.dir, ready, done],
                              env={**os.environ, "PYTHONPATH": src}) as other:
            try:
                while not ready.exists() and other.poll() is None:
                    time.sleep(0.02)
                self.assertEqual(kai(*argv, "--record", sha)[0], 3)
                self.assertEqual(self.ok(*argv)["batch_sha256"], sha)
                self.assertFalse(self.labels.exists())
            finally:
                done.touch()
        self.assertEqual(self.ok(*argv, "--record", sha)["recorded"], 3)

    def test_the_envelope_carries_the_refusal(self):
        rows = self.rows()
        core.write_json(self.file, {"schema": dispositions.BATCH_SCHEMA, "rows": [{**rows[0], "author": ""}]})
        code, out, _ = kai("--json", "disposition", self.dir, "--batch", self.file)
        self.assertEqual((code, out["execution"], out["error"]["message"], len(out["data"]["errors"])),
                         (2, "refused", "1 of 1 rows refused, nothing was recorded", 1))


class AdvisoryTest(Case):
    """One via inside, one via outside and one part beside the bounding box of an L-shaped area."""

    def setUp(self):
        super().setUp()
        area = zone(0, "", ["F.Cu"], {"outer": [[0, 0], [9, 0], [9, .5], [2, .5], [2, 9], [0, 9]], "holes": []}, {},
                    rule_area=True)
        area = {**area, "id": AREA, "name": "RF", "rules": {**area["rules"], "vias": True}}
        near, inside = dict(via(0, "GND", (5, 1)), id=NEAR), dict(via(0, "GND", (1, 1)), id=VIA)
        for v in (near, inside):  # copper no wider than its diameter
            x, y = v["pos"]
            ring = [[x - .3, y], [x, y - .3], [x + .3, y], [x, y + .3]]
            copper = {layer: [{"outer": ring, "holes": []}] for layer in v["layers"]}
            v.update(copper=copper, copper_by_fill={"saved": copper, "refilled": copper})
        self.geometry = {**geometry(), "footprints": [footprint(PART, "SW1", (10, 10), "F", rect(9, 9, 11, 11))],
                         "pads": [], "non_copper_pads": [], "tracks": [], "copper_graphics": [],
                         "vias": [near, inside], "zones": [area]}
        self.findings = [{"rule_id": "KO-001", "severity": "error", "summary": f"via at {x}", "keepout_name": "RF",
                          "keepout_layers": ["F.Cu"], "via_x": x, "via_y": 1, "finding_id": f"KO-{x}"} for x in (1, 5)]
        self.findings.append({"rule_id": "PS-002", "severity": "warning", "summary": "plane split"})

        def shot(run, **kw):
            data = copy.deepcopy(self.geometry)
            data["provenance"]["input_hashes"] = pcb_io.input_hashes(run, pcb_io.resolve_board(run, "work"))
            path = run.path / "scratch/pcb/geometry.json"
            core.write_json(path, data)
            return SimpleNamespace(geometry_path=path, result={"errors": []})
        self.during = lambda: None

        def analyzers(cmd, **kw):
            folder = self.dir / "analysis/a1"
            core.write_json(self.dir / "analysis/manifest.json", {"current": "a1"})
            for name in ("schematic", "pcb", "cross_analysis"):
                if any(name.removesuffix("_analysis") in Path(str(c)).name for c in cmd[1:2]):
                    core.write_json(folder / f"{name}.json", {"findings": self.findings if name == "pcb" else []})
            self.during()
            return 0, "{}", "", 0.1
        for target, name, stub in ((pcb_snapshot, "snapshot", shot), (schematic, "run_cmd", analyzers),
                                   (advisory, "analyzer_digest", lambda: advisory.ANALYZER_SHA256)):
            p = mock.patch.object(target, name, stub)
            p.start()
            self.addCleanup(p.stop)

    def test_labels_are_saved_shown_and_stale_with_the_board(self):
        code, out, _ = kai("advisory", self.dir)
        self.assertEqual((code, out["state"]), (1, "stale"))
        self.ok("happy", self.dir)
        out = self.ok("advisory", self.dir)
        self.assertEqual((out["state"], out["labels"]), ("current", {"confirmed": 1, "contradicted": 1, "open": 1}))
        saved = core.read_json(self.dir / "reports/advisory.json")
        self.assertEqual([r["label"] for r in saved["findings"]], ["confirmed", "contradicted", "open"])
        self.assertEqual(self.view()["rows"]["advisory"]["state"], "current")
        items = self.items("advisory")
        self.assertEqual([(i["label"], i["severity"], i["found_by"]) for i in items],
                         [("confirmed", "error", "pcb"), ("open", "warning", "pcb")])
        self.assertEqual(items[0]["position"], [1, 1])
        self.assertEqual(self.view()["not_listed"], {"contradicted": 1, "info": 0, "other": 0})
        closed, = self.view("--only", "contradicted")["items"]  # needs no label, so it has no id
        self.assertEqual((closed["id"], closed["state"], closed["objects"]), (None, "contradicted", [NEAR, AREA]))
        self.assertIn("mm from via copper to the area", closed["reason"])
        for item in items:
            self.label(item["id"])
        self.assertIn("not judged 1, only kai 0 (labelled 2, open 0)", self.view()["headline"])
        self.findings.reverse()  # another order and other analyzer ids are the same findings
        for f in self.findings:
            f["finding_id"] = "new"
        self.ok("happy", self.dir)
        row = self.view()["rows"]["advisory"]
        self.assertEqual(row["state"], "stale")
        self.assertIn("run kai advisory", row["reason"])
        self.ok("advisory", self.dir)
        self.assertEqual([i["state"] for i in self.items("advisory")], ["retained"] * 2)
        self.edit("(at 40 40)", "(at 41 40)")
        self.assertEqual(self.view()["rows"]["advisory"]["state"], "stale")
        self.assertEqual(kai("advisory", self.dir)[0], 1)  # the analyzer read the board before
        self.ok("happy", self.dir)
        self.ok("advisory", self.dir)
        states = {i["text"].split()[0]: i for i in self.items("advisory")}
        self.assertEqual(states["KO-001"]["state"], "retained")  # its via and area did not change
        self.assertEqual((states["PS-002"]["state"], states["PS-002"]["changed_inputs"]), ("expired", ["board"]))

    def refresh(self):
        self.ok("happy", self.dir)
        self.ok("advisory", self.dir)
        return {i["rule"]: i for i in self.items("advisory")}

    def test_an_open_finding_keeps_its_identity_and_rests_on_what_its_rule_reads(self):
        self.edit('(uuid "' + PART + '") (at 10 10)', '(uuid "' + PART + '") (at 10 10) (property "Reference" "SW1")')
        self.edit("(zone (net 0)", f'(gr_line (start 0 0) (end 50 0) (layer "Edge.Cuts") (uuid "{uid(0x610)}"))'
                                   "\n (zone (net 0)")
        edge = {"rule_id": "PM-002", "severity": "error", "component": "SW1", "summary": "0.1 mm from the edge"}
        narrow = {"rule_id": "CC-002", "severity": "warning", "net": "SIG", "net_number": 1, "nets": ["SIG"],
                  "summary": "narrow"}
        side = {"rule_id": "FD-001", "severity": "error", "side": "F.Cu", "summary": "no fiducials"}
        self.findings = [edge, narrow, side]
        items = self.refresh()
        self.assertEqual((items["PM-002"]["objects"], items["PM-002"]["position"]), ([PART], [10, 10]))
        for item in items.values():
            self.label(item["id"])

        def changed():
            return {rule: i.get("changed_inputs") for rule, i in self.refresh().items() if rule != "KO-001"}
        narrow["net_number"] = 7  # numbered anew: the same net
        self.edit("(at 40 40)", "(at 41 40)")  # an unrelated part
        self.assertEqual(changed(), {"PM-002": None, "CC-002": None, "FD-001": ["board"]})
        edge["summary"] = "0.2 mm from the edge"  # another value of the same finding
        self.edit("(end 50 0)", "(end 51 0)")
        self.assertEqual(changed(), {"PM-002": ["finding_sha256", "outline"], "CC-002": None, "FD-001": ["board"]})
        self.edit("(size 2 2)", "(size 2 3)")
        self.assertEqual(changed()["CC-002"], ["net"])
        with mock.patch.object(advisory, "analyzer_digest", lambda: "0" * 64):  # an analyzer kai has not examined
            self.assertEqual(changed()["CC-002"], ["analyzer_sha256", "net", "work_files"])
        rows = self.refresh()
        self.assertEqual({rows[r]["id"] for r in rows}, {i["id"] for i in items.values()})

    def test_a_part_that_is_not_unique_and_a_cross_finding_rest_on_more(self):
        self.edit('(uuid "' + PART + '")', '(uuid "' + PART + '") (property "Reference" "X1")')
        self.edit('(uuid "' + OTHER + '")', '(uuid "' + OTHER + '") (property "Reference" "X1")')
        board = dispositions.board_records(self.pcb.read_bytes())
        self.assertEqual(sorted(board["refs"]["X1"]), sorted([PART, OTHER]))
        files = {"project": "a", "rules": "b", "work": {"p.kicad_pcb": "c", "p.kicad_sch": "d", "p.kicad_pro": "a"}}

        def inputs(source, **finding):
            record = {"rule": finding["rule_id"], "source": source, "label": "open", "reason": "r", "objects": [],
                      "witness": {}, "finding": finding}
            return dispositions.advisory_item(record, ("x", True), files, board)["inputs"]
        self.assertEqual(inputs("pcb", rule_id="PM-002", component="X1")["board"], {"p.kicad_pcb": "c"})
        self.assertEqual(inputs("pcb", rule_id="CC-002", net="none")["board"], {"p.kicad_pcb": "c"})
        self.assertEqual(inputs("schematic", rule_id="UC-003", components=["X1", {"ref": "X2"}])["schematic"],
                         {"p.kicad_sch": "d"})
        self.assertEqual(inputs("cross", rule_id="PS-002", nets=["GND"])["work_files"], files["work"])

    def test_nets_of_an_older_board_are_found_by_their_number(self):
        old = b"""(kicad_pcb (net 0 "") (net 1 "SIG") (segment (start 0 0) (end 1 0) (net 1) (uuid "a"))
                  (footprint "R:R" (uuid "b") (pad "1" smd rect (net 1 "SIG") (uuid "c"))))"""
        self.assertEqual(len(dispositions.board_records(old)["nets"]["SIG"]), 2)

    def test_info_entries_are_counted_until_they_are_asked_for(self):
        self.findings.append({"rule_id": "TB-001", "severity": "info", "summary": "tombstoning", "component": "R1"})
        self.findings.append({"rule_id": "ZZ-001", "severity": ["info"], "summary": "no severity kai knows"})
        items = self.refresh()
        self.assertNotIn("TB-001", items)
        self.assertIsNone(items["ZZ-001"]["severity"])
        view = self.view()
        self.assertEqual((view["not_listed"]["info"], view["rows"]["advisory"]["unjudged_info"]), (1, 1))
        self.assertEqual(self.view("--only", "open")["not_listed"]["info"], 1)
        info, = self.view("--only", "info")["items"]
        self.label(info["id"], category="explained")
        self.assertEqual((self.items("advisory")[-1]["rule"], self.view()["not_listed"]["info"]), ("TB-001", 0))

    def test_an_overlap_only_kai_found_is_an_item_unless_strict_drc_lists_it(self):
        self.findings = [self.findings[2]]  # the analyzer names no via
        item = self.refresh()["KO-001"]
        self.assertEqual((item["found_by"], item["label"], item["objects"], item["severity"], item["position"]),
                         ("kai", "confirmed", [VIA, AREA], None, [1, 1]))
        self.label(item["id"])
        self.edit("(at 40 40)", "(at 41 40)")
        self.assertEqual(self.refresh()["KO-001"]["state"], "retained")
        for found, listed in (([viol("items_not_allowed", NEAR, AREA)], 1), ([viol("items_not_allowed", VIA)], 0),
                              ([viol("items_not_allowed", VIA, excluded=True)], 1)):
            self.strict = found
            self.ok("drc", self.dir, "--strict", "--force")
            self.assertEqual("KO-001" in self.refresh(), bool(listed))
            row = self.view()["rows"]["advisory"]
            self.assertEqual((row["kai_only"], row["kai_only_in_strict_drc"]), (1, 1 - listed))

    def test_strict_drc_is_part_of_the_answer(self):
        self.ok("happy", self.dir)
        self.ok("advisory", self.dir)
        self.strict = [viol("items_not_allowed", NEAR, AREA)]
        self.ok("drc", self.dir, "--strict")
        self.assertEqual(self.view()["rows"]["advisory"]["state"], "stale")
        self.assertEqual(self.ok("advisory", self.dir)["labels"], {"confirmed": 1, "unresolved": 1, "open": 1})

    def test_a_check_strict_drc_could_not_raise_is_no_comparison(self):
        self.ok("happy", self.dir)
        real = acceptance.completed_drc_report
        with mock.patch.object(acceptance, "completed_drc_report", lambda *a: {
                **real(*a), "ignored_checks": [{"key": "items_not_allowed", "description": "x"}]}):
            self.ok("drc", self.dir, "--strict")
        self.assertEqual(self.view()["rows"]["drc_strict"]["state"], "incomplete")
        self.ok("advisory", self.dir)
        saved = core.read_json(self.dir / "reports/advisory.json")
        self.assertFalse(saved["summary"]["strict_drc_compared"])
        self.assertIsNone(saved["findings"][0]["strict_drc"])

    def test_analyzer_output_without_findings_is_refused(self):
        self.ok("happy", self.dir)
        path = self.dir / "analysis/a1/pcb.json"
        core.write_json(path, {"error": "x"})
        summary = core.read_json(self.dir / "reports/happy-summary.json")
        summary["steps"]["pcb"]["sha256"] = core.sha256_file(path)
        core.write_json(self.dir / "reports/happy-summary.json", summary)
        code, out, err = kai("advisory", self.dir)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("pcb.json", err)

    def test_geometry_or_analysis_of_another_board_is_refused(self):
        self.ok("happy", self.dir)
        core.write_json(self.dir / "scratch/old.json", self.geometry)
        code, out, err = kai("advisory", self.dir, "--geometry", "scratch/old.json")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("not the current work board", err)
        run = Run(self.dir)
        self.geometry["provenance"].update(simulated_removals=[OTHER], input_hashes=pcb_io.input_hashes(run, self.pcb))
        core.write_json(self.dir / "scratch/old.json", self.geometry)
        code, _, err = kai("advisory", self.dir, "--geometry", "scratch/old.json")
        self.assertEqual((code, "not the current work board" in err), (2, True), err[-600:])
        self.geometry["provenance"]["simulated_removals"] = []
        real = advisory.judge

        def changing(*a, **kw):
            self.edit("(at 40 40)", "(at 40 41)")
            return real(*a, **kw)
        with mock.patch.object(advisory, "judge", changing):
            self.assertNotEqual(kai("advisory", self.dir)[0], 0)
        self.assertFalse((self.dir / "reports/advisory.json").exists())
        self.edit("(at 40 41)", "(at 40 40)")
        self.during = lambda: self.edit("(at 40 40)", "(at 41 40)") if "41 40" not in self.pcb.read_text() else None
        _, _, err = kai("happy", self.dir)
        self.assertIn("work files changed while the analyzers ran", err)
        self.assertEqual(kai("advisory", self.dir)[0], 1)

    def test_the_cross_analysis_is_bound_too(self):
        self.ok("happy", self.dir)
        core.write_json(self.dir / "analysis/a1/cross_analysis.json", {"findings": [], "edited": True})
        self.assertFalse(schematic.happy_current(Run(self.dir), pcb=True))
        path = self.dir / "reports/happy-summary.json"
        summary = core.read_json(path)
        del summary["steps"]["cross"]["sha256"]  # written by an older kai
        core.write_json(path, summary)
        self.assertTrue(schematic.happy_current(Run(self.dir), pcb=True))
        code, out, _ = kai("advisory", self.dir)
        self.assertEqual((code, out["state"]), (1, "stale"))


class VerdictTest(FinalVerdictTest):
    """Every final verdict test again, in a run with a dispositions file, and one direct comparison."""

    def setUp(self):
        super().setUp()
        subject, inputs = {"type": "clearance", "items": [VIA]}, {"severity": "error"}
        entry = {"id": dispositions._id("drc_item", subject), "kind": "drc_item", "subject": subject, "inputs": inputs,
                 "category": "retained", "reason": "r", "author": "a", "at": "t"}
        core.write_json(self.dir / "review/dispositions.json", {"schema": dispositions.SCHEMA, "entries": [
            {**entry, "sha256": dispositions._hash(entry)}]})

    def test_final_and_gate_are_the_same_without_the_file(self):
        self.drc["by_severity"] = {"error": 1}
        seen = []
        for _ in range(2):
            code, res = self.final()
            seen.append((code, res["verdict"], re.sub(r'"at": "[^"]*"', "", json.dumps(res))))
            (self.dir / "review/dispositions.json").unlink(missing_ok=True)
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[0][1]["reasons"], ["DRC errors: 1"])


del FinalVerdictTest  # imported as a base only


if __name__ == "__main__":
    unittest.main()
