"""Strict manual adoption uses identities, live evidence and exact-net exceptions."""
import copy
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

from test_acceptance import GateStubs, Run, edit, acceptance, core, facts, fp, temp_run, viol as short_viol
from test_pcb_drc_diff import report, uid
from kai import board


IDS = {name: uid(n) for n, name in enumerate(("p1", "p2", "p3", "old", "unknown"), 1)}


def viol(type_, *ids, severity="error"):
    return short_viol(type_, *(IDS[i] for i in ids), severity=severity)


class StrictEditTest(unittest.TestCase):
    def setUp(self):
        real_strict = acceptance.strict_drc
        real_refill = acceptance.refilled_board
        self.g = GateStubs(self)
        pro = json.dumps({"board": {"design_settings": {"rule_severities": {"net_mismatch": "ignore"}}}})
        self.run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "work-board", "work/proj/p.kicad_pro": pro})
        self.g.facts["work-board"] = facts(fps=[fp("f1", "R1")])
        for pad in self.g.facts["work-board"]["footprints"][0]["pads"]:
            pad["id"] = IDS[pad["id"]]
        self.g.facts["edited-board"] = copy.deepcopy(self.g.facts["work-board"])
        self.raw = {"work-board": report(), "edited-board": report()}
        self.raised = {"work-board": report(), "edited-board": report()}
        self.effect = {"work-board": report(), "edited-board": report()}
        self.rc = {"ordinary": 0, "raised": 0, "effect": 0}
        self.commands = []

        def run_cmd(cmd, **kw):
            self.commands.append(cmd)
            kind = ("effect" if "rules-edit-" in str(cmd[-1])
                    else "raised" if "--all-track-errors" in cmd else "ordinary")
            reports = {"raised": self.raised, "ordinary": self.raw, "effect": self.effect}
            raw = copy.deepcopy(reports[kind][Path(cmd[-1]).read_text()])
            if "--schematic-parity" not in cmd:
                raw["schematic_parity"] = []
            core.write_json(Path(cmd[cmd.index("--output") + 1]), raw)
            return self.rc[kind], "", "simulated failure" if self.rc[kind] else "", 0.1

        for p in (mock.patch.object(acceptance, "run_drc", board.run_drc),
                  mock.patch.object(acceptance, "strict_drc", real_strict),
                  mock.patch.object(acceptance, "refilled_board", real_refill),
                  mock.patch.object(acceptance, "run_cmd", run_cmd),
                  mock.patch.object(board, "run_cmd", run_cmd)):
            p.start()
            self.addCleanup(p.stop)
        self.run = Run(self.run_dir)
        edit.edit_prepare(self.run, "e1")
        self.cpcb = self.run_dir / "scratch/edit/e1/proj/p.kicad_pcb"
        self.cpcb.write_text("edited-board")
        p = mock.patch.object(sys, "stdout", io.StringIO())
        p.start()
        self.addCleanup(p.stop)

    def check(self, **kw):
        return edit.edit_check(Run(self.run_dir), "e1", **kw)

    def apply(self, **kw):
        return edit.edit_apply(Run(self.run_dir), "e1", "advance approval", **kw)

    def refused(self, **kw):
        before = (self.run_dir / "work/proj/p.kicad_pcb").read_bytes()
        with self.assertRaises(SystemExit):
            self.apply(**kw)
        self.assertEqual((self.run_dir / "work/proj/p.kicad_pcb").read_bytes(), before)
        self.assertFalse((self.run_dir / "snapshots").exists())
        self.assertEqual(Run(self.run_dir).meta["accepted"], [])

    def test_identity_replacement_warning_is_blocked_but_legacy_applies(self):
        self.raw["work-board"] = report([viol("clearance", "old", severity="warning")])
        self.raw["edited-board"] = report([viol("clearance", "p1", severity="warning")])
        rep = self.check(strict=True)
        self.assertEqual(rep["strict"]["reasons"][0]["source"], "ordinary")
        self.refused(strict=True)
        self.check()
        self.apply()

    def test_each_reason_says_whether_its_violation_is_new_or_known(self):
        def close(actual):
            v = viol("clearance", "p1", "old")
            v["description"] = f"Clearance violation (0.2000 mm; actual {actual} mm)"
            return v
        self.raw["work-board"] = report([close("0.1500"), viol("track_dangling", "old")])
        self.raw["edited-board"] = report([close("0.1000"), viol("track_dangling", "p2")],
                                          unconnected=[viol("unconnected_items", "p1", "p3")])
        self.g.facts["edited-board"]["footprints"][0]["pads"][0]["size"] = [2, 2]
        got = self.check(strict=True)["strict"]
        reasons = {r["violation"]["type"]: {k: v for k, v in r.items() if k not in ("source", "violation")}
                   for r in got["reasons"]}
        self.assertEqual(reasons, {
            "clearance": {"status": "recheck", "changed": {IDS["p1"]: ["resized"]}, "effect": "worse",
                          "measured_mm": [0.15, 0.1]},
            "track_dangling": {"status": "new"}, "unconnected_items": {"status": "new"}})
        blocked = [b for b in self.check(strict=True)["acceptance"]["blocking"] if b.startswith("strict manual")]
        self.assertEqual(sorted(b.split(": ")[:2] for b in blocked),
                         [["strict manual ordinary, known to recheck", "clearance"],
                          ["strict manual ordinary, new", "track_dangling"],
                          ["strict manual ordinary, new", "unconnected_items"]])
        self.assertEqual(got["breakdown"]["ordinary"],
                         {"new": 2, "recheck": 1, "unchanged": 0, "resolved": 1, "uncertain": 0})
        self.raw["work-board"]["unconnected_items"] = [viol("unconnected_items", "p2", "p3")]
        got = self.check(strict=True)["strict"]  # KiCad may name other ends of the same open connection
        self.assertEqual([r["status"] for r in got["reasons"] if r["violation"]["type"] == "unconnected_items"],
                         ["uncertain"])

    def test_exact_open_exception_is_bound_to_report_and_journal(self):
        self.raw["edited-board"] = report(unconnected=[viol("unconnected_items", "p1", "p3")])
        self.g.facts["edited-board"]["footprints"].append(fp("f2", "R2", pads=(("1", "A", IDS["p3"]),)))
        rep = self.check(strict=True, allow_open=["A"])
        self.assertFalse(rep["acceptance"]["blocking"])
        self.assertEqual(rep["strict"]["allowed_open"][0]["net"], "A")
        self.apply(strict=True, allow_open=["A"])
        event = json.loads((self.run_dir / "journal.jsonl").read_text().splitlines()[-1])
        self.assertEqual(event["strict"]["copy_sha256"], rep["copy_sha256"])
        self.assertEqual(event["strict"]["allow_open"], ["A"])

    def test_unchanged_drc_inputs_accept_alternative_ratsnest_endpoints(self):
        self.cpcb.write_text("work-board")
        self.g.facts["work-board"] = facts(fps=[fp("f1", "J1", pads=(
            ("1", "A", IDS["p1"]), ("2", "A", IDS["p2"]), ("3", "A", IDS["p3"])))])
        extra = self.cpcb.parent / "build" / "reference.kicad_pcb"
        extra.parent.mkdir()
        extra.write_text("independent-reference-board")
        for reports in (self.raw, self.raised):
            reports["work-board"] = report(unconnected=[viol("unconnected_items", "p1", "p2")])
        run_cmd = board.run_cmd

        def alternate_endpoints(cmd, **kw):
            result = run_cmd(cmd, **kw)
            output = Path(cmd[cmd.index("--output") + 1])
            if "candidate" in output.name:
                raw = json.loads(output.read_text())
                raw["unconnected_items"] = [viol("unconnected_items", "p3", "p2")]
                core.write_json(output, raw)
            return result

        with mock.patch.object(board, "run_cmd", alternate_endpoints), \
                mock.patch.object(acceptance, "run_cmd", alternate_endpoints):
            rep = self.check(strict=True)
            self.assertFalse(rep["acceptance"]["blocking"])
            self.assertFalse(rep["strict"]["allowed_open"])
            self.apply(strict=True)
        self.assertEqual((self.run_dir / "work/proj/build/reference.kicad_pcb").read_text(),
                         "independent-reference-board")

    def test_exception_requires_all_known_endpoints_on_one_exact_net(self):
        self.raw["edited-board"] = report(unconnected=[viol("unconnected_items", "p1", "p2")])
        self.check(strict=True, allow_open=["A", "B"])
        self.refused(strict=True, allow_open=["A", "B"])
        self.raw["edited-board"] = report(unconnected=[viol("unconnected_items", "p1", "unknown")])
        self.assertTrue(self.check(strict=True, allow_open=["A"])["acceptance"]["blocking"])

    def test_allowed_net_does_not_exempt_other_findings(self):
        self.raw["edited-board"] = report([viol("track_dangling", "p1")], parity=[viol("net_mismatch", "p1")])
        self.raised["edited-board"] = report([viol("silk_over_copper", "p1")])
        rep = self.check(strict=True, allow_open=["A"])
        self.assertEqual({r["source"] for r in rep["strict"]["reasons"]},
                         {"ordinary", "parity", "strict"})
        self.refused(strict=True, allow_open=["A"])

    def test_apply_rechecks_policy_before_any_snapshot(self):
        self.check(strict=True)
        with mock.patch("kai.pcb_route_checks.route_checks",
                        return_value={"blocking": [], "findings": ["return regressed"], "diagnostics": {}}):
            self.refused(strict=True)

    def test_invalid_exception_options_are_rejected(self):
        for kw in ({"allow_open": ["A"]}, {"strict": True, "allow_open": ["*"]},
                   {"strict": True, "allow_open": ["missing"]}):
            with self.subTest(kw=kw), self.assertRaises(SystemExit):
                self.check(**kw)

    def test_ignored_parity_is_raised_and_refuses_strict_apply(self):
        self.raised["edited-board"] = report(parity=[viol("net_mismatch", "p1")])
        self.check()  # Also leaves a legacy strict-DRC cache without raised parity evidence.
        rep = self.check(strict=True)
        self.assertEqual([r["violation"]["type"] for r in rep["strict"]["reasons"]
                          if r["source"] == "raised_parity"], ["net_mismatch"])
        self.refused(strict=True)

    def test_incomplete_or_failed_evidence_refuses_strict_before_mutation(self):
        self.check()
        for kind, reports in (("ordinary", self.raw), ("raised", self.raised)):
            for field in ("violations", "unconnected_items", "schematic_parity", "ignored_checks"):
                invalid = report()
                del invalid[field]
                with self.subTest(kind=kind, missing=field):
                    reports["edited-board"] = invalid
                    with self.assertRaises(SystemExit):
                        self.check(strict=True)
                reports["edited-board"] = report()
            for rc in (1, 124):
                with self.subTest(kind=kind, rc=rc):
                    self.rc[kind] = rc
                    with self.assertRaises(SystemExit):
                        self.check(strict=True)
                self.rc[kind] = 0
            for field, bad in (("ignored_checks", None), ("included_severities", []),
                               ("violations", [short_viol("clearance", "not-a-uuid")])):
                with self.subTest(kind=kind, malformed=field):
                    reports["edited-board"] = {**report(), field: bad}
                    with self.assertRaises(SystemExit):
                        self.check(strict=True)
                reports["edited-board"] = report()
        original = self.run_dir / "original/proj"
        original.mkdir(parents=True)
        core.copy_file(self.run_dir / "work/proj/p.kicad_pcb", original / "p.kicad_pcb")
        core.copy_file(self.run_dir / "work/proj/p.kicad_pro", original / "p.kicad_pro")
        self.cpcb.with_suffix(".kicad_dru").write_text("(version 1)\n")
        self.check()  # Prime a legacy rule-effect result, too: it carries no completion evidence.
        self.effect["edited-board"] = {}
        with self.subTest(kind="rule_effect"), self.assertRaises(SystemExit):
            self.check(strict=True)
        self.raw["edited-board"] = {}
        self.refused(strict=True)


if __name__ == "__main__":
    unittest.main()
