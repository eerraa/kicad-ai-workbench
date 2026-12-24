"""Unit tests for manual-edit change reports and snapshot rollback (no KiCad needed)."""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import acceptance, board, core, edit, history  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.run import Run  # noqa: E402


def fp(ref, pos=(10.0, 10.0), rot=0.0, layer="F.Cu", fpid="R:R_0402", value="10k", pads=None):
    return {"ref": ref, "pos": list(pos), "rot": rot, "layer": layer, "fpid": fpid, "value": value,
            "pads": [{"number": n, "net": net, "inside_outline": True} for n, net in (pads or {"1": "A", "2": "B"}).items()]}


def facts(footprints, tracks=(), vias=(), zones=(), nets=("A", "B")):
    return {"footprints": list(footprints), "tracks": list(tracks), "vias": list(vias),
            "zones": list(zones), "nets": list(nets)}


def track(net, start, end, layer="F.Cu", width=0.2):
    return {"net": net, "layer": layer, "start": list(start), "end": list(end), "width": width}


def zone(net="GND", name="", keepout=False, outline="aaaa"):
    return {"net": net, "layers": ["F.Cu"], "priority": 0, "keepout": keepout, "name": name,
            "outline_sha1": outline, "rules": None}


class EditChangesTest(unittest.TestCase):
    def test_unchanged_board_reports_nothing(self):
        f = facts([fp("R1")], [track("A", (0, 0), (1, 0))], zones=[zone()])
        ch = edit.edit_changes(f, json.loads(json.dumps(f)))
        self.assertEqual(ch["footprints"]["moved"], [])
        self.assertEqual(ch["copper"], {})
        self.assertEqual(ch["zones"], {"added": [], "removed": []})
        self.assertEqual(ch["nets"], {"added": [], "removed": []})

    def test_moved_rotated_flipped_with_before_after(self):
        base = facts([fp("R1"), fp("R2"), fp("R3"), fp("R4", rot=180.0)])
        new = facts([fp("R1", pos=(12.5, 10.0)), fp("R2", rot=90.0), fp("R3", layer="B.Cu"),
                     fp("R4", rot=-180.0)])
        moved = {m["ref"]: m for m in edit.edit_changes(base, new)["footprints"]["moved"]}
        self.assertEqual(sorted(moved), ["R1", "R2", "R3"])  # 180 == -180: not rotated
        self.assertEqual((moved["R1"]["moved"], moved["R1"]["rotated"], moved["R1"]["flipped"]), (True, False, False))
        self.assertEqual(moved["R1"]["before"]["pos"], [10.0, 10.0])
        self.assertEqual(moved["R1"]["after"]["pos"], [12.5, 10.0])
        self.assertEqual((moved["R2"]["rotated"], moved["R2"]["after"]["rot"]), (True, 90.0))
        self.assertEqual((moved["R3"]["flipped"], moved["R3"]["after"]["layer"]), (True, "B.Cu"))

    def test_footprint_set_fpid_value_and_pad_nets(self):
        base = facts([fp("R1"), fp("R2"), fp("U1")])
        new = facts([fp("R1", fpid="R:R_0603", value="4k7"), fp("U1", pads={"1": "A", "2": "C"}), fp("C1")],
                    nets=("A", "C"))
        ch = edit.edit_changes(base, new)
        f = ch["footprints"]
        self.assertEqual(f["added"], ["C1"])
        self.assertEqual(f["removed"], ["R2"])
        self.assertEqual(f["fpid_changed"], [{"ref": "R1", "before": "R:R_0402", "after": "R:R_0603"}])
        self.assertEqual(f["value_changed"], [{"ref": "R1", "before": "10k", "after": "4k7"}])
        self.assertEqual(f["pad_net_changed"], [{"ref": "U1", "pads": {"2": ["B", "C"]}}])
        self.assertEqual(ch["nets"], {"added": ["C"], "removed": ["B"]})

    def test_zone_and_copper_changes(self):
        base = facts([fp("R1")], [track("A", (0, 0), (1, 0)), track("B", (0, 1), (1, 1))],
                     vias=[{"net": "A", "pos": [1, 0]}], zones=[zone(), zone("", "KO", True, "k1")])
        new = facts([fp("R1")], [track("A", (0, 0), (1, 0)), track("B", (0, 1), (2, 1)), track("B", (2, 1), (3, 1))],
                    vias=[], zones=[zone(), zone("", "KO", True, "k2")])
        ch = edit.edit_changes(base, new)
        self.assertEqual(ch["copper"], {"A": {"added": 0, "removed": 1}, "B": {"added": 2, "removed": 1}})
        self.assertEqual([z["outline_sha1"] for z in ch["zones"]["added"]], ["k2"])
        self.assertEqual([z["outline_sha1"] for z in ch["zones"]["removed"]], ["k1"])

    def test_refilled_zone_is_not_a_new_zone(self):
        before, after = zone(), zone()
        before["fill"] = {"F.Cu": {"sha1": "aaaa", "area_mm2": 10.0, "outside_mm2": 0.0}}
        after["fill"] = {"F.Cu": {"sha1": "bbbb", "area_mm2": 9.5, "outside_mm2": 0.0}}
        self.assertEqual(edit.edit_changes(facts([], zones=[before]), facts([], zones=[after]))["zones"],
                         {"added": [], "removed": []})

    def test_pads_outside(self):
        f = facts([fp("J1")])
        f["footprints"][0]["pads"][1]["inside_outline"] = False
        self.assertEqual(edit.pads_outside(f), ["J1:2"])


class ProjectFileDiffTest(unittest.TestCase):
    def test_changed_added_missing(self):
        with tempfile.TemporaryDirectory() as t:
            w, c = Path(t, "w"), Path(t, "c")
            for root in (w, c):
                (root / "p").mkdir(parents=True)
                (root / "p" / "p.kicad_sch").write_text("same")
                (root / "p" / "p.kicad_prl").write_text(str(root))  # ignored view state
            (w / "p" / "p.kicad_pcb").write_text("old")
            (c / "p" / "p.kicad_pcb").write_text("new")
            (w / "p" / "gone.txt").write_text("x")
            (c / "p" / "new.txt").write_text("x")
            d = edit.project_file_diff(edit.tree_hashes(edit.tree_files(w, ["p"])),
                                      edit.tree_hashes(edit.tree_files(c, ["p"])))
            self.assertEqual(d, {"changed": ["p/p.kicad_pcb"], "added": ["p/new.txt"],
                                 "missing_in_copy": ["p/gone.txt"]})


class RollbackTest(unittest.TestCase):
    def make_run(self, t):
        run = Path(t, "run")
        p = mock.patch.object(runmod, "RUNS", Path(t))  # Run admits only direct children of RUNS
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(core.set_active_run, None)
        for tree in ("work", "original"):
            (run / tree / "proj" / "sheets").mkdir(parents=True)
            (run / tree / "libs").mkdir(parents=True)
            for rel, text in (("proj/p.kicad_pcb", "pcb-" + tree), ("proj/p.kicad_pro", "pro-" + tree),
                              ("proj/sheets/s.kicad_sch", "sch-" + tree), ("libs/l.kicad_sym", "lib-" + tree)):
                (run / tree / rel).write_text(text)
        (run / "reports").mkdir()
        meta = {"project_rel_dir": "proj", "project_name": "p", "copied_dirs": ["proj", "libs"], "accepted": []}
        (run / "run.json").write_text(json.dumps(meta))
        return run

    def add_snapshot(self, run, name, files):
        snap = run / "snapshots" / name
        for rel, text in files.items():
            (snap / rel).parent.mkdir(parents=True, exist_ok=True)
            (snap / rel).write_text(text)
        meta = json.loads((run / "run.json").read_text())
        meta["accepted"].append({"candidate": "manual:x", "snapshot": str(snap), "at": "t", "reason": ""})
        (run / "run.json").write_text(json.dumps(meta))
        return snap

    def rollback(self, run, to=None):
        history.cmd_rollback(argparse.Namespace(run=str(run), to=to, reason="test"))

    def test_restores_every_snapshot_file(self):
        with tempfile.TemporaryDirectory() as t:
            run = self.make_run(t)
            snap = self.add_snapshot(run, "001-before-manual-x", {
                "p.kicad_pcb": "pcb-snap", "p.kicad_pro": "pro-snap", "sheets/s.kicad_sch": "sch-snap",
                f"{history.LEGACY_OUTSIDE}/libs/l.kicad_sym": "lib-snap"})
            self.rollback(run)
            w = run / "work"
            self.assertEqual([(w / r).read_text() for r in ("proj/p.kicad_pcb", "proj/p.kicad_pro",
                                                              "proj/sheets/s.kicad_sch", "libs/l.kicad_sym")],
                             ["pcb-snap", "pro-snap", "sch-snap", "lib-snap"])
            meta = json.loads((run / "run.json").read_text())
            self.assertEqual(meta["rollbacks"][-1]["to"], str(snap / "p.kicad_pcb"))
            self.assertEqual(meta["work_pcb_sha256"], core.sha256_file(w / "proj" / "p.kicad_pcb"))
            ev = json.loads((run / "journal.jsonl").read_text().splitlines()[-1])
            self.assertEqual(ev["event"], "rollback")

    def test_legacy_pcb_only_snapshot(self):
        with tempfile.TemporaryDirectory() as t:
            run = self.make_run(t)
            self.add_snapshot(run, "001-before-001-freerouting-full", {"p.kicad_pcb": "pcb-snap"})
            self.rollback(run, "001")
            self.assertEqual((run / "work/proj/p.kicad_pcb").read_text(), "pcb-snap")
            self.assertEqual((run / "work/proj/p.kicad_pro").read_text(), "pro-work")

    def test_to_original_restores_pcb_only(self):
        with tempfile.TemporaryDirectory() as t:
            run = self.make_run(t)
            (run / "work/proj/p.kicad_pro").write_text("pro-edited")
            self.rollback(run, "original")
            self.assertEqual((run / "work/proj/p.kicad_pcb").read_text(), "pcb-original")
            self.assertEqual((run / "work/proj/p.kicad_pro").read_text(), "pro-edited")

    def test_snapshot_layout_outside_prefix_never_collides(self):
        with tempfile.TemporaryDirectory() as t:
            run = Run(self.make_run(t))
            lay = history.snapshot_layout(run, ["proj/p.kicad_pcb", "proj/_outside/x.kicad_sym", "libs/l.kicad_sym"])
            self.assertEqual(lay, {"p.kicad_pcb": "proj/p.kicad_pcb", "_outside/x.kicad_sym": "proj/_outside/x.kicad_sym",
                                   "_outside_/libs/l.kicad_sym": "libs/l.kicad_sym"})

    def test_snapshot_path_fallback_and_not_found(self):
        with tempfile.TemporaryDirectory() as t:
            run = self.make_run(t)
            self.add_snapshot(run, "001-before-manual-x", {"p.kicad_pcb": "pcb-snap"})
            meta = json.loads((run / "run.json").read_text())
            meta["accepted"][0]["snapshot"] = r"D:\elsewhere\snapshots\001-before-manual-x"
            (run / "run.json").write_text(json.dumps(meta))
            self.rollback(run)
            self.assertEqual((run / "work/proj/p.kicad_pcb").read_text(), "pcb-snap")
            meta["accepted"][0]["snapshot"] = r"D:\elsewhere\snapshots\002-gone"
            (run / "run.json").write_text(json.dumps(meta))
            with self.assertRaises(SystemExit):
                self.rollback(run)

    def test_to_original_without_pcb_is_a_clear_error(self):
        with tempfile.TemporaryDirectory() as t:
            run = self.make_run(t)
            (run / "original/proj/p.kicad_pcb").unlink()
            with self.assertRaises(SystemExit):
                self.rollback(run, "original")
            self.assertEqual((run / "work/proj/p.kicad_pcb").read_text(), "pcb-work")

    def test_legacy_manual_snapshot_warns_about_lacking_files(self):
        with tempfile.TemporaryDirectory() as t:
            run = self.make_run(t)
            (run / "work/proj/p.kicad_dru").write_text("dru")
            self.add_snapshot(run, "001-before-manual-x", {"p.kicad_pcb": "pcb-snap", "p.kicad_pro": "pro-snap"})
            self.rollback(run)
            rb = json.loads((run / "run.json").read_text())["rollbacks"][-1]
            self.assertEqual(len(rb["warnings"]), 1)
            self.assertIn("proj/p.kicad_dru", rb["warnings"][0])
            self.assertTrue((run / "work/proj/p.kicad_dru").exists())


DRC_OK = {"by_severity": {}, "by_type": {}, "unconnected_count": 0, "parity_count": 0}


class EditApplyTest(unittest.TestCase):
    """prepare -> check -> apply -> rollback on a temp run; KiCad steps are stubbed."""

    def setUp(self):
        self.copy_drc, self.gate_blocking, self.gate_calls = DRC_OK, [], []
        self.board_findings = []
        stubs = {"board_facts": lambda pcb, out: facts([]), "critical_set": lambda run: set(),
                 "acceptance_gate": self.fake_gate}
        p = mock.patch.multiple(edit, **stubs)  # the callers (edit_check) live in kailib.edit
        p.start()
        self.addCleanup(p.stop)
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.run_dir = RollbackTest.make_run(self, t.name)
        self.work = self.run_dir / "work"

    def fake_gate(self, run, out, *, cand_pcb, cand_root=None, **kw):
        """acceptance_gate without KiCad (test_acceptance.py runs the real one): DRC from self.copy_drc."""
        self.gate_calls.append({"cand_pcb": cand_pcb, "cand_root": cand_root, **kw})
        res = {"blocking": list(self.gate_blocking), "regressions": [], "route_findings": [],
               "board_findings": list(self.board_findings), "diagnostics": {}}
        if cand_pcb is not None:
            base, cand = ({"drc": DRC_OK, "netclass_width_violations": 0},
                          {"drc": self.copy_drc, "netclass_width_violations": 0})
            res.update(base_ev=base, cand_ev=cand, regressions=acceptance.drc_regressions(base, cand))
        return res

    @property
    def krun(self):
        return Run(self.run_dir)

    def prepare(self, label="e1"):
        edit.edit_prepare(self.krun, label)
        return self.run_dir / "scratch" / "edit" / label

    def check(self, label="e1"):
        return edit.edit_check(self.krun, label)

    def apply(self, label="e1", reason="ok"):
        return edit.edit_apply(self.krun, label, reason)

    def test_apply_refuses_a_finding_the_reviewed_check_did_not_show(self):
        root = self.prepare()
        board = next(root.rglob("*.kicad_pcb"))
        board.write_bytes(board.read_bytes() + b"\n")
        self.board_findings = ["excluded violation changed: x"]
        self.check()
        self.board_findings = ["excluded violation changed: x", "land cut elsewhere: y"]  # e.g. kai was updated
        work = self.krun.project_files()["pcb"]
        before = work.read_bytes()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as err:
            self.apply()
        self.assertIn("land cut elsewhere: y;", err.getvalue())
        self.assertNotIn("changed: x", err.getvalue())
        self.assertEqual(work.read_bytes(), before)
        self.assertIn("land cut elsewhere: y", self.apply()["reason"])  # now it was shown

    def test_fillet_and_place_details_of_the_copy_are_kept_across_rechecks(self):
        self.prepare()
        rep = self.check()
        rep["fillet"] = {"radius_from": "profile style", "filleted": 3, "radius_shrunk": 1, "left_sharp": 2}
        rep["place"] = {"spec": "placement-spec.json", "placed": 2, "flipped": [], "locked_moved": []}
        (self.run_dir / "reports/edit-e1.json").write_text(json.dumps(rep))  # as `kai fillet` / `kai place` store it
        again = self.check()  # a later `kai edit --check`
        self.assertEqual((again["fillet"], again["place"]), (rep["fillet"], rep["place"]))
        self.assertEqual(json.loads((self.run_dir / "reports/edit-e1.json").read_text())["fillet"], rep["fillet"])
        stored = json.loads((self.run_dir / "reports/edit-e1.json").read_text())
        stored["prepared"] = "an earlier copy"  # details of another copy of the label are not carried over
        (self.run_dir / "reports/edit-e1.json").write_text(json.dumps(stored))
        self.assertNotIn("fillet", self.check())

    def test_staged_erc_failure_short_circuits_before_facts_and_gate(self):
        (self.work / "proj/p.kicad_sch").write_text("(kicad_sch)\n", encoding="utf-8")
        root = self.prepare()
        (root / "proj/p.kicad_sch").write_text("(kicad_sch (broken))\n", encoding="utf-8")
        marker = json.loads((root / edit.EDIT_MARKER).read_text(encoding="utf-8"))
        place_rec = {"spec": "placement-spec.json", "placed": 2, "flipped": [], "locked_moved": []}
        fillet_rec = {"radius_from": "profile style", "filleted": 1, "radius_shrunk": 0, "left_sharp": 0}
        (self.run_dir / "reports/edit-e1.json").write_text(json.dumps({
            "prepared": marker["prepared"], "place": place_rec, "fillet": fillet_rec,
        }), encoding="utf-8")

        def fake_sch_cmd(cmd, **_kw):
            out_p = Path(cmd[cmd.index("--output") + 1])
            if out_p.name == "erc-copy.raw.json":
                return 2, "", "staged schematic parse error\n", 0.0
            if "erc" in cmd:
                out_p.write_text('{"violations": []}', encoding="utf-8")
            else:
                out_p.write_text('<export version="E"><components/><nets/></export>', encoding="utf-8")
            return 0, "", "", 0.0

        def forbid(*_a, **_kw):
            raise AssertionError("board_facts/acceptance_gate must not run after schematic check failure")

        with mock.patch.object(edit, "run_cmd", side_effect=fake_sch_cmd), \
                mock.patch.object(edit, "board_facts", side_effect=forbid), \
                mock.patch.object(edit, "acceptance_gate", side_effect=forbid):
            rep = edit.edit_check(self.krun, "e1", strict=True)

        self.assertTrue(any("staged schematic parse error" in b for b in rep["acceptance"]["blocking"]),
                        rep["acceptance"]["blocking"])
        self.assertNotIn("pcb", rep)
        self.assertNotIn("drc", rep)
        self.assertTrue(rep["strict"]["enabled"])
        self.assertEqual(rep["strict"]["copy_sha256"], rep["copy_sha256"])
        self.assertTrue(any("staged schematic parse error" in r["finding"] for r in rep["strict"]["reasons"]),
                        rep["strict"]["reasons"])
        self.assertEqual((rep["place"], rep["fillet"]), (place_rec, fillet_rec))
        saved = json.loads((self.run_dir / "reports/edit-e1.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, rep)

    def meta(self):
        return json.loads((self.run_dir / "run.json").read_text())

    def state(self):
        return {r: p.read_bytes() for r, p in edit.tree_files(self.work, ["proj", "libs"]).items()}

    def assert_refused(self, fn, *args):
        before = self.state()
        with self.assertRaises(SystemExit):
            fn(*args)
        self.assertEqual(self.state(), before)

    def test_label_validation(self):
        for ok in ("a", "v2", "a.b", "place_v2-1", "console", "com10", "nul_x", "E1"):
            self.assertEqual(edit._edit_root(self.krun, ok).name, ok)
        for bad in (".", "..", "...", "a.", "a..", ".a", "a/b", "a\\b", "", "a\n", "a\nb",
                    "NUL", "nul", "CON", "con.x", "COM1", "com9.txt", "aux", "Lpt0", "PRN.a.b"):
            with self.assertRaises(SystemExit, msg=bad):
                edit._edit_root(self.krun, bad)

    def test_apply_record_shape_snapshot_and_refusal_of_reapply(self):
        (self.work / "proj/p.kicad_dru").write_text("dru-0")
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        self.check()
        entry = self.apply()
        m = self.meta()
        self.assertEqual(list(m["accepted"][0]), ["candidate", "snapshot", "at", "reason"])
        self.assertEqual(m["accepted"][0]["candidate"], "manual:e1")
        ev = json.loads((self.run_dir / "journal.jsonl").read_text().splitlines()[-1])
        self.assertEqual(list(ev), ["at", "event", "candidate", "snapshot", "reason"])
        self.assertEqual((ev["event"], ev["snapshot"]), ("manual-edit", entry["snapshot"]))
        snap = Path(entry["snapshot"])
        self.assertEqual(snap.name, "001-before-manual-e1")
        self.assertEqual(sorted(p.name for p in snap.iterdir()), ["p.kicad_dru", "p.kicad_pcb", "p.kicad_pro"])
        self.assertEqual((snap / "p.kicad_pcb").read_text(), "pcb-work")
        self.assertEqual((self.work / "proj/p.kicad_pcb").read_text(), "pcb-edited")
        self.assertEqual(m["work_pcb_sha256"], core.sha256_file(self.work / "proj/p.kicad_pcb"))
        self.assertTrue(history.snapshot_sidecar(snap).is_file())
        self.assert_refused(self.apply)

    def test_drc_regression_is_recorded_in_reason(self):
        self.copy_drc = {"by_severity": {"error": 2}, "by_type": {"error:clearance": 2},
                         "unconnected_count": 0, "parity_count": 0}
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        self.check()
        self.assertIn("[accepted despite: DRC errors 0 -> 2", self.apply(reason="approved")["reason"])

    def test_check_and_apply_go_through_the_gate_with_the_copy(self):
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        self.check()
        self.apply()
        self.assertEqual(len(self.gate_calls), 2)  # --check, and the re-check inside --apply
        for call in self.gate_calls:
            self.assertEqual((call["cand_pcb"], call["cand_root"]), (root / "proj/p.kicad_pcb", root))

    def test_gate_blocking_refuses_apply_whatever_the_reason(self):
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        self.gate_blocking = ["copper outside the board outline: 1 new or changed item(s)"]
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            edit.print_edit_summary(self.krun, self.check())  # what `kai edit --check` shows
        self.assertIn("BLOCKED (acceptance gate", out.getvalue())
        self.assert_refused(self.apply)
        self.assertFalse((self.run_dir / "snapshots").exists())
        self.assertEqual(self.meta()["accepted"], [])

    def test_lost_restrictions_and_pad_copper_are_shown_and_recorded_by_name(self):
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        steered = "rule area 'x\n  (nothing lost)\x1b[2K' was removed"
        self.board_findings = [steered]
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            edit.print_edit_summary(self.krun, self.check())
        self.assertIn(r"rule area 'x\n  (nothing lost)\x1b[2K' was removed", out.getvalue())
        self.board_findings = ["rule area 'RF' of the board was removed", "pad SW1.1 keeps 75 %"]
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            edit.print_edit_summary(self.krun, self.check())
        self.assertEqual(out.getvalue().count("BOARD RESTRICTION OR PAD COPPER LOST"), 2)
        self.assertIn("[accepted board restriction or pad copper losses: rule area 'RF' of the board was removed; "
                      "pad SW1.1 keeps 75 %]", self.apply(reason="approved")["reason"])

    def test_the_summary_names_unclassified_critical_nets_and_ignoring_custom_rules(self):
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        (root / "proj/p.kicad_dru").write_text(
            '(version 1)\n(rule "edge pads" (constraint edge_clearance (min 0.1mm)) (severity ignore))\n')

        def shown():
            out = io.StringIO()
            with mock.patch.object(sys, "stdout", out):
                rep = self.check()
                edit.print_edit_summary(self.krun, rep)
            return rep, out.getvalue()
        rep, text = shown()
        self.assertIsNone(rep["pcb"]["critical_nets_copper_changed"])
        self.assertEqual(rep["acceptance"]["blocking"], [])
        self.assertIn("NOTICE: critical nets were never classified", text)
        self.assertIn("silence their checks, in strict DRC too: ['edge pads: edge_clearance']", text)
        (self.run_dir / "critical-nets.json").write_text('{"nets": {}}')
        rep, text = shown()
        self.assertEqual(rep["pcb"]["critical_nets_copper_changed"], [])
        self.assertNotIn("never classified", text)
        (self.run_dir / "critical-nets.json").write_text('{"nets": ["USB_DP"]}')  # critical_set reads a list too
        with mock.patch.object(edit, "critical_set", board.critical_set), mock.patch.object(
                edit, "edit_changes", return_value={**rep["pcb"], "copper": {
                    "USB_DP": {"added": 1, "removed": 0}}}):
            text = shown()[1]
        self.assertIn("CRITICAL nets with copper changes: ['USB_DP']", text)
        self.assertNotIn("never classified", text)

    def test_the_summary_names_each_pad_whose_net_changed(self):
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")

        def tabs(*rows):
            return facts([dict(fp("J1"), pads=[{"id": i, "number": n, "net": net} for i, n, net in rows])])
        rep, shown = self.check(), io.StringIO()
        rep["pcb"] |= edit.edit_changes(
            tabs(("t1", "MP", "A"), ("t2", "MP", "A"), ("p1", "1", ""), ("", "S", "A"), ("", "S", "B")),
            tabs(("t1", "MP", "B"), ("t2", "MP", "A"), ("p1", "1", "A"), ("", "S", "B"), ("", "S", "A"),
                 *((f"n{i:02}", "MP", "A") for i in range(50))))
        with mock.patch.object(sys, "stdout", shown):
            edit.print_edit_summary(self.krun, rep)
        lines = shown.getvalue().splitlines()
        self.assertEqual(rep["schema"], "kai.edit-report/2")
        at = lines.index("footprints pad_net_changed: ['J1']")
        self.assertEqual(lines[at + 1:at + 4],
                         ["  J1.S: A, B -> A, B; which pad is not known (UUIDs are missing or repeated)",
                          "  J1.1: (no net) -> A", "  J1.MP [n00]: (no pad) -> A"])
        self.assertEqual(lines[at + 41], "  ... 13 more in the report")
        found = edit.edit_changes(tabs(("p1", "1", "A"), ("p2", "", "")), tabs(("p1", "2", "B"), ("p2", "1", "")))
        self.assertEqual(edit._pad_net_lines(found["footprints"]["pad_net_changed"]),
                         ["  J1.1 [p1] is now 2: A -> B", "  J1.(unnumbered) [p2] is now 1: (no net) -> (no net)"])

    def test_the_summary_separates_new_strict_findings_from_known_ones_to_recheck(self):
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")

        def row(check, *items, **more):
            return {"check": check, "severity": "error", "description": check,
                    "items": [{"uuid": u, "description": text, "position": None} for text, u in items], **more}
        new = [row("lib_footprint_mismatch", (f"Footprint R{i}", f"r{i}")) for i in range(13)]
        known = [row("hole_clearance", ("Pad of H1", "h1"), ("Track [A]", "t1"), changed={"h1": ["moved", "resized"]},
                     measured_mm=[0.05, 0.0], effect="worse"),
                 row("silk_overlap", changed={}, identity="unresolved", effect="uncertain"),
                 *(row("courtyards_overlap", ("Footprint U1", "f1"), ("Footprint U2", f"f{i}"), effect="uncertain",
                       changed={"f1": ["paste/mask only"]}) for i in range(95))]
        strict = {"baseline": "work/ (reports/strict-drc-work.json)", "since_start": None, "breakdown": {
            "by_type": {"new": {"lib_footprint_mismatch": 13}, "unchanged": {"silk_overlap": 4},
                        "recheck": {"courtyards_overlap": 95, "hole_clearance": 1, "silk_overlap": 1},
                        "resolved": {"hole_clearance": 14}}, "new": new, "recheck": known, "resolved": []}}

        def lines(strict):
            rep, shown = self.check(), io.StringIO()
            rep["acceptance"]["diagnostics"]["strict_drc"] = strict
            with mock.patch.object(sys, "stdout", shown):
                edit.print_edit_summary(self.krun, rep)
            return shown.getvalue().splitlines()
        shown = lines(strict)
        at = next(i for i, line in enumerate(shown) if line.startswith("strict DRC"))
        self.assertEqual(shown[at:at + 3], [
            "strict DRC, ignored checks only, this edit against work/ (reports/strict-drc-work.json): 110 to review: "
            "13 new, 96 known items touched by this edit, 1 known item not proved unchanged; 4 unchanged, 14 resolved",
            "  new: {'lib_footprint_mismatch': 13}", "    lib_footprint_mismatch: Footprint R0 [r0]"])
        self.assertIn("    ... 3 more in the report (acceptance.diagnostics.strict_drc.breakdown.new)", shown)
        self.assertIn("    hole_clearance, worse, 0.05 -> 0 mm: Pad of H1 [h1] moved, resized / Track [A] [t1]", shown)
        self.assertIn("    silk_overlap, uncertain: KiCad names no item", shown)
        self.assertIn("    ... 87 more in the report (acceptance.diagnostics.strict_drc.breakdown.recheck)", shown)
        self.assertIn("  resolved: {'hole_clearance': 14}", shown)
        self.assertFalse([line for line in shown if "since the run started" in line])
        strict["breakdown"] = {"by_type": {k: {} for k in ("new", "recheck", "unchanged", "resolved")},
                               "new": [], "recheck": [], "resolved": []}
        self.assertFalse([line for line in lines(strict) if line.startswith("strict DRC")])  # nothing to say
        strict.update(since_start_baseline="the unmodified copy (reports/strict-drc-baseline.json)", since_start={
            "new_by_type": {"lib_footprint_mismatch": 13}, "gone_by_type": {"hole_clearance": 14},
            "unconnected_before": 2, "unconnected_now": 1})
        self.assertIn("strict DRC, all checks, this copy since the run started, against the unmodified copy (reports/"
                      "strict-drc-baseline.json): new {'lib_footprint_mismatch': 13}, gone {'hole_clearance': 14}, "
                      "unconnected 2 -> 1", lines(strict))
        strict["since_start"]["not_compared"] = "schematic parity"
        self.assertTrue([line for line in lines(strict) if line.startswith(
            "strict DRC, all checks except schematic parity, this copy since the run started, against ")])

    def test_outside_files_snapshot_and_rollback(self):
        root = self.prepare()
        (root / "libs/l.kicad_sym").write_text("lib-edited")
        self.check()
        snap = Path(self.apply()["snapshot"])
        self.assertEqual((snap / "_outside/libs/l.kicad_sym").read_text(), "lib-work")
        RollbackTest.rollback(self, self.run_dir)
        self.assertEqual((self.work / "libs/l.kicad_sym").read_text(), "lib-work")

    def test_stale_work_file_changed(self):
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        self.check()
        (self.work / "proj/sheets/s.kicad_sch").write_text("sch-changed-later")
        self.assert_refused(self.apply)
        self.assertFalse((self.run_dir / "snapshots").exists())

    def test_stale_work_file_deleted(self):
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        self.check()
        (self.work / "libs/l.kicad_sym").unlink()
        self.assert_refused(self.apply)
        self.assertFalse((self.work / "libs/l.kicad_sym").exists())

    def test_missing_file_in_copy_refused(self):
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        (root / "libs/l.kicad_sym").unlink()
        self.assertEqual(self.check()["files"]["missing_in_copy"], ["libs/l.kicad_sym"])
        self.assert_refused(self.apply)

    def test_apply_needs_matching_check(self):
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        self.assert_refused(self.apply)  # never checked
        self.check()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited-again")
        self.assert_refused(self.apply)  # changed after the check
        self.assertEqual(self.meta()["accepted"], [])

    def test_prepare_force_replaces_copy(self):
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("junk")
        with self.assertRaises(SystemExit):
            self.prepare()
        edit.edit_prepare(self.krun, "e1", force=True)
        self.assertEqual((root / "proj/p.kicad_pcb").read_text(), "pcb-work")

    def _partial_failure(self, patcher):
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        (root / "libs/l.kicad_sym").write_text("lib-edited")
        (root / "proj/p.kicad_dru").write_text("dru-new")
        (root / "proj/newdir").mkdir()
        (root / "proj/newdir/n.txt").write_text("new")
        self.check()
        before = self.state()
        with patcher, self.assertRaises(SystemExit):
            self.apply()
        self.assertEqual(self.state(), before)
        self.assertFalse((self.work / "proj/p.kicad_dru").exists())
        self.assertFalse((self.work / "proj/newdir").exists())
        self.assertFalse((self.run_dir / "snapshots").exists())  # created by this failed first apply
        self.assertEqual(self.meta()["accepted"], [])
        self.assertEqual(list(self.work.rglob("*.kai-tmp")), [])

    def failing_once(self, target, attr, nth):
        real, calls = getattr(target, attr), []

        def fake(*a, **k):
            calls.append(1)
            if len(calls) == nth:
                raise PermissionError("simulated lock")
            return real(*a, **k)
        return mock.patch.object(target, attr, fake)

    def test_partial_failure_mid_copy_is_undone(self):
        # os.replace onto the added .kicad_dru always fails, whatever the copy order
        real, dest = os.replace, self.work / "proj/p.kicad_dru"

        def fake(src, dst, *a, **k):
            if Path(dst) == dest:
                raise PermissionError("simulated lock")
            return real(src, dst, *a, **k)
        self._partial_failure(mock.patch.object(edit.os, "replace", fake))

    def test_failed_apply_keeps_existing_snapshots_folder(self):
        (self.run_dir / "snapshots").mkdir()
        root = self.prepare()
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        self.check()
        with self.failing_once(Run, "save", 1), self.assertRaises(SystemExit):
            self.apply()
        self.assertEqual(list((self.run_dir / "snapshots").iterdir()), [])

    def test_applied_label_refuses_prepare_check_and_place(self):
        root = self.prepare("e1")
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        self.check("e1")
        self.apply("e1")
        report = self.run_dir / "reports/edit-e1.json"
        before = report.read_bytes()
        for label in ("e1", "E1"):
            self.assert_refused(self.check, label)
            self.assert_refused(lambda lb: edit.edit_prepare(self.krun, lb, force=True), label)
            spec = self.run_dir / "spec.json"
            spec.write_text('{"R1": [1, 2, 0, "F"]}')
            self.assert_refused(edit.cmd_place, argparse.Namespace(run=str(self.run_dir), label=label,
                                                                  spec=str(spec), force=True))
        self.assertEqual(report.read_bytes(), before)
        self.assertIn("applied", json.loads(before))
        self.assertTrue((root / "proj/p.kicad_pcb").exists())

    def test_plain_rollback_after_to_original_refused(self):
        self.two_edits()
        RollbackTest.rollback(self, self.run_dir, "original")
        self.assertEqual(self.meta()["rollbacks"][-1]["accepted_count"], 2)
        self.assert_refused(RollbackTest.rollback, self, self.run_dir)
        RollbackTest.rollback(self, self.run_dir, "001")  # explicit --to still works
        root = self.prepare("e3")
        (root / "proj/p.kicad_pcb").write_text("pcb-3")
        self.check("e3")
        self.apply("e3")
        RollbackTest.rollback(self, self.run_dir, "original")
        root = self.prepare("e4")
        (root / "proj/p.kicad_pcb").write_text("pcb-4")
        self.check("e4")
        self.apply("e4")
        RollbackTest.rollback(self, self.run_dir)  # something accepted since: allowed
        self.assertEqual(self.meta()["rollbacks"][-1]["snapshots"], ["004-before-manual-e4"])

    def test_failure_after_copy_is_undone(self):
        self._partial_failure(self.failing_once(Run, "save", 1))

    def test_cumulative_rollback_and_added_file_removal(self):
        before = self.state()
        r1 = self.prepare("e1")
        (r1 / "proj/p.kicad_pcb").write_text("pcb-1")
        (r1 / "proj/p.kicad_pro").write_text("pro-1")
        self.check("e1")
        self.apply("e1")
        after1 = self.state()
        r2 = self.prepare("e2")
        (r2 / "proj/p.kicad_pcb").write_text("pcb-2")
        (r2 / "proj/sheets/s.kicad_sch").write_text("sch-2")
        (r2 / "proj/p.kicad_dru").write_text("dru-2")
        self.check("e2")
        snap2 = Path(self.apply("e2")["snapshot"])
        self.assertEqual(json.loads(history.snapshot_sidecar(snap2).read_text())["added"], ["proj/p.kicad_dru"])
        self.assertNotEqual(self.state(), after1)
        RollbackTest.rollback(self, self.run_dir, "001")
        self.assertEqual(self.state(), before)
        rb = self.meta()["rollbacks"][-1]
        self.assertEqual(rb["snapshots"], ["002-before-manual-e2", "001-before-manual-e1"])
        self.assertEqual(rb["removed"], ["proj/p.kicad_dru"])
        self.assertEqual((rb["position"], rb["reverted"]), (0, [1, 0]))

    def two_edits(self):
        """e1 changes pcb/pro, e2 changes pcb/schematic; returns the states before, after e1, after e2."""
        states = [self.state()]
        for label, files in (("e1", {"proj/p.kicad_pcb": "pcb-1", "proj/p.kicad_pro": "pro-1"}),
                             ("e2", {"proj/p.kicad_pcb": "pcb-2", "proj/sheets/s.kicad_sch": "sch-2"})):
            root = self.prepare(label)
            for rel, text in files.items():
                (root / rel).write_text(text)
            self.check(label)
            self.apply(label)
            states.append(self.state())
        return states

    def test_plain_rollback_after_to_n_never_moves_forward(self):
        before, _, _ = self.two_edits()
        RollbackTest.rollback(self, self.run_dir, "001")
        self.assertEqual(self.state(), before)
        self.assert_refused(RollbackTest.rollback, self, self.run_dir)  # everything already reverted
        self.assert_refused(RollbackTest.rollback, self, self.run_dir, "002")
        self.assertEqual(len(self.meta()["rollbacks"]), 1)

    def test_plain_rollbacks_step_down_and_refuse_reverted(self):
        before, after1, _ = self.two_edits()
        RollbackTest.rollback(self, self.run_dir)
        self.assertEqual(self.state(), after1)
        self.assert_refused(RollbackTest.rollback, self, self.run_dir, "002")
        RollbackTest.rollback(self, self.run_dir)  # next one down, not e2 again
        self.assertEqual(self.state(), before)
        self.assertEqual([rb["reverted"] for rb in self.meta()["rollbacks"]], [[1], [0]])

    def test_rollback_skips_reverted_after_a_new_apply(self):
        before, _, _ = self.two_edits()
        RollbackTest.rollback(self, self.run_dir, "002")  # revert e2
        root = self.prepare("e3")
        (root / "proj/p.kicad_pcb").write_text("pcb-3")
        self.check("e3")
        self.apply("e3")
        self.assert_refused(RollbackTest.rollback, self, self.run_dir, "002")
        RollbackTest.rollback(self, self.run_dir, "001")  # e3 then e1; e2 skipped
        self.assertEqual(self.state(), before)
        self.assertEqual(self.meta()["rollbacks"][-1]["snapshots"], ["003-before-manual-e3", "001-before-manual-e1"])

    def test_legacy_rollback_record_keeps_old_behaviour_with_warning(self):
        _, after1, _ = self.two_edits()
        m = self.meta()
        m["rollbacks"] = [{"to": "x", "at": "t", "reason": "old"}]
        (self.run_dir / "run.json").write_text(json.dumps(m))
        RollbackTest.rollback(self, self.run_dir)  # last entry, as before
        self.assertEqual(self.state(), after1)
        self.assertIn("predate position tracking", self.meta()["rollbacks"][-1]["warnings"][0])

    def test_created_dirs_removed_on_rollback(self):
        root = self.prepare()
        (root / "proj/newlib/sub").mkdir(parents=True)
        (root / "proj/newlib/sub/x.kicad_mod").write_text("fp")
        self.check()
        snap = Path(self.apply()["snapshot"])
        self.assertEqual(json.loads(history.snapshot_sidecar(snap).read_text())["created_dirs"],
                         ["proj/newlib/sub", "proj/newlib"])
        RollbackTest.rollback(self, self.run_dir)
        self.assertFalse((self.work / "proj/newlib").exists())
        self.assertEqual(self.meta()["rollbacks"][-1]["removed_dirs"], ["proj/newlib/sub", "proj/newlib"])

    def failing_dest(self, dest, restore_only=()):
        """Patch _atomic_copy: copies onto dest always fail (a locked/read-only file); copies onto
        the restore_only files fail only when restoring from a snapshot."""
        real = edit._atomic_copy

        def fake(src, dst):
            from_snap = "snapshots" in Path(src).parts
            if Path(dst) == self.work / dest or (from_snap and Path(dst) in [self.work / r for r in restore_only]):
                raise PermissionError(f"simulated lock on {dst}")
            return real(src, dst)
        return mock.patch.object(edit, "_atomic_copy", fake)  # edit_apply's binding

    def test_locked_destination_undoes_only_replaced_files_and_retry_works(self):
        root = self.prepare()
        for rel in ("libs/l.kicad_sym", "proj/p.kicad_pcb", "proj/p.kicad_pro"):
            (root / rel).write_text(rel + "-edited")
        self.check()
        before = self.state()
        with self.failing_dest("proj/p.kicad_pro"), self.assertRaises(SystemExit) as cm:
            self.apply()  # order libs (outside), pcb, pro -> pro fails on every call
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(self.state(), before)
        self.assertFalse((self.run_dir / "snapshots").exists())
        self.assertEqual(self.meta()["accepted"], [])
        self.apply()  # lock released: the retry is not blocked by a leftover snapshot
        self.assertEqual((self.work / "proj/p.kicad_pro").read_text(), "proj/p.kicad_pro-edited")

    def test_failed_undo_keeps_snapshot_and_continues(self):
        root = self.prepare()
        for rel in ("libs/l.kicad_sym", "proj/p.kicad_pcb", "proj/p.kicad_pro"):
            (root / rel).write_text(rel + "-edited")
        self.check()
        err = io.StringIO()
        with self.failing_dest("proj/p.kicad_pro", ["libs/l.kicad_sym"]), \
                mock.patch.object(sys, "stderr", err), self.assertRaises(SystemExit) as cm:
            self.apply()
        self.assertEqual(cm.exception.code, 3)
        self.assertIn("libs/l.kicad_sym", err.getvalue())
        self.assertEqual((self.work / "proj/p.kicad_pcb").read_text(), "pcb-work")  # undo went on past libs
        self.assertEqual((self.work / "libs/l.kicad_sym").read_text(), "libs/l.kicad_sym-edited")
        snap = self.run_dir / "snapshots/001-before-manual-e1"
        self.assertTrue(snap.is_dir() and history.snapshot_sidecar(snap).is_file())
        self.assertEqual(self.meta()["accepted"], [])

    def test_labels_are_case_insensitive(self):
        root = self.prepare("e1")
        (root / "proj/p.kicad_pcb").write_text("pcb-edited")
        self.check("e1")
        self.apply("e1")
        self.assert_refused(self.apply, "E1")

    @unittest.skipUnless(sys.platform == "win32", "junctions are Windows-only")
    def test_scratch_junction_refused(self):
        import _winapi
        outside = Path(self.run_dir.parent, "elsewhere")
        outside.mkdir()
        _winapi.CreateJunction(str(outside), str(self.run_dir / "scratch"))
        with self.assertRaises(SystemExit):
            self.prepare()
        self.assertEqual(list(outside.iterdir()), [])

    @unittest.skipUnless(sys.platform == "win32", "junctions are Windows-only")
    def test_junction_in_copy_refused(self):
        import _winapi
        root = self.prepare()
        outside = Path(self.run_dir, "outside")
        outside.mkdir()
        (outside / "x.kicad_sym").write_text("x")
        _winapi.CreateJunction(str(outside), str(root / "libs" / "j"))
        with self.assertRaises(SystemExit):
            self.check()

    def test_place_continue_cli_rollback_and_job_sync_to_place_flow(self):
        from kai import cli, dispatch, job_runtime, job_schema, kicad_backend, pcb
        from kai.kicad_backend import BackendResult
        spec = self.run_dir / "placement.json"
        spec.write_text('{"R1": [5, 6, 90, "F"]}', encoding="utf-8")

        def stage_sync(ns, _r):
            root = self.prepare(ns.label)
            (root / "proj/p.kicad_pcb").write_text("pcb-after-sync", encoding="utf-8")
            (root / "kai-pcb-build/001").mkdir(parents=True)
            (root / "kai-pcb-build/001/result.json").write_text('{"ok": true}', encoding="utf-8")
            self.check(ns.label)
            nested = self.run_dir / "reports" / f"edit-{ns.label}"
            nested.mkdir(parents=True, exist_ok=True)
            (nested / "marker.txt").write_text("before-place", encoding="utf-8")
            return 0

        def fake_backend(*, fail=False):
            class FakeBackend:
                def place(self, board, sp, out, **_kw):
                    if fail:
                        return BackendResult(2, "", "unknown_refs: ['R9']", 0.0, None)
                    data = json.loads(Path(sp).read_text(encoding="utf-8"))
                    Path(out).write_text(f"{Path(board).read_text(encoding='utf-8')}+placed:{sorted(data)}",
                                         encoding="utf-8")
                    return BackendResult(0, "{}", "", 0.0, {"placed": len(data), "flipped": [], "locked_moved": []})
            return FakeBackend()

        # 1. job stage.sync creates the unapplied edit copy
        sync_req = job_schema.validate_request({
            "schema": job_schema.SCHEMA, "request_id": "a" * 32, "run_id": self.run_dir.name,
            "operation": "stage.sync", "parameters": {"label": "s1"},
        })
        with mock.patch.object(pcb, "cmd_sync", side_effect=stage_sync):
            job_runtime._preflight(sync_req, self.run_dir)
            self.assertEqual(dispatch.execute_request(sync_req, run_dir=self.run_dir), 0)

        root = self.run_dir / "scratch/edit/s1"
        pcb_path, report_path = root / "proj/p.kicad_pcb", self.run_dir / "reports/edit-s1.json"
        nested_marker = self.run_dir / "reports/edit-s1/marker.txt"
        before_pcb, before_rep = pcb_path.read_bytes(), report_path.read_bytes()

        # 2. --continue --force refused; backend failure leaves sync copy & report untouched
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err), self.assertRaises(SystemExit):
            cli.main(["place", str(self.run_dir), "s1", "--spec", str(spec), "--continue", "--force"])
        self.assertIn("--force", err.getvalue())
        err = io.StringIO()
        with mock.patch.object(kicad_backend, "get_backend", return_value=fake_backend(fail=True)), \
                mock.patch.object(sys, "stderr", err), self.assertRaises(SystemExit):
            cli.main(["place", str(self.run_dir), "s1", "--spec", str(spec), "--continue"])
        self.assertIn("unknown_refs", err.getvalue())
        self.assertEqual((pcb_path.read_bytes(), report_path.read_bytes()), (before_pcb, before_rep))
        self.assertFalse((root / "placement-spec.json").exists())
        self.assertEqual(nested_marker.read_text(encoding="utf-8"), "before-place")

        # 3. edit_check failure after replacement restores prior PCB, report, and nested report dir
        def fail_check(*_a, **_kw):
            nested_marker.write_text("corrupted", encoding="utf-8")
            raise RuntimeError("simulated check crash")

        with mock.patch.object(kicad_backend, "get_backend", return_value=fake_backend()), \
                mock.patch.object(edit, "edit_check", side_effect=fail_check), \
                self.assertRaisesRegex(RuntimeError, "simulated check crash"):
            cli.main(["place", str(self.run_dir), "s1", "--spec", str(spec), "--continue"])
        self.assertEqual((pcb_path.read_bytes(), report_path.read_bytes()), (before_pcb, before_rep))
        self.assertFalse((root / "placement-spec.json").exists())
        self.assertEqual(nested_marker.read_text(encoding="utf-8"), "before-place")

        # 4. job stage.place(continue_edit=True): submit preflight -> worker preflight -> handler preserves sync+place
        place_req = job_schema.validate_request({
            "schema": job_schema.SCHEMA, "request_id": "b" * 32, "run_id": self.run_dir.name,
            "operation": "stage.place", "parameters": {
                "label": "s1", "continue_edit": True,
                "placements": [{"ref": "R1", "x_mm": 5, "y_mm": 6, "rotation_deg": 90, "side": "F"}],
            },
        })
        job_runtime._preflight(place_req, self.run_dir)
        job_dir = self.run_dir / "scratch/jobs" / ("b" * 32)
        job_dir.mkdir(parents=True)
        prepared = job_runtime._preflight(place_req, self.run_dir, job_dir)
        self.gate_blocking = ["style violation (non-fatal to place)"]
        with mock.patch.object(kicad_backend, "get_backend", return_value=fake_backend()), \
                mock.patch.object(sys, "stdout", io.StringIO()):
            self.assertEqual(dispatch.execute_request(prepared, run_dir=self.run_dir), 0)
        self.assertEqual(pcb_path.read_text(encoding="utf-8"), "pcb-after-sync+placed:['R1']")
        self.assertTrue((root / "kai-pcb-build/001/result.json").is_file())
        saved = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["place"]["placed"], 1)
        self.assertEqual(saved["acceptance"]["blocking"], ["style violation (non-fatal to place)"])
        self.assertIn("refuses it", edit.apply_hint(Run(self.run_dir), "x", saved))
        self.assertIn("--apply --strict", edit.apply_hint(Run(self.run_dir), "x", {"acceptance": {"blocking": []},
                                                                                 "strict": {"enabled": True}}))


class PlacementSpecTest(unittest.TestCase):
    def test_missing_spec_is_not_found(self):
        with tempfile.TemporaryDirectory() as t, mock.patch.object(sys, "stderr", io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                edit.load_placement_spec(Path(t, "nope.json"))
        self.assertIn("not found", err.getvalue())


if __name__ == "__main__":
    unittest.main()
