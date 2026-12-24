"""kai campaign derives the state of several runs of one change and changes nothing, on synthetic projects."""
import ast
import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

from test_library import symbol, symbol_lib, tree_state
from test_lifecycle import kai
from test_successor import SharedBase
from kai import campaign, check_inputs, core, job_assessment, job_schema, library, lifecycle, report, source_apply

NEW = symbol_lib(symbol("A"), symbol("B"))


def start_request(source, digit="a", **parameters):
    return {"schema": "kai.job-request/1", "request_id": digit * 32, "operation": "run.start",
            "parameters": {"source": str(source), "new": True, **parameters}}


class CampaignTest(SharedBase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(core, "RUNS", self.runs))
        self.enterContext(mock.patch.object(core, "DATA_ROOT", self.root))

    def status(self, *units, code=0):
        file = self.root / "campaign.json"
        file.write_text(json.dumps({"schema": "kai.campaign/1", "purpose": "one change", "units": list(units)}),
                        encoding="utf-8")
        before = tree_state(self.root)
        got, out, err = kai("campaign", file)
        self.assertEqual(tree_state(self.root), before)
        self.assertEqual(got, code, (out, err))
        return out if code else (out["complete"], {u["id"]: u for u in out["units"]})

    def states(self, *units):
        complete, rows = self.status(*units)
        return complete, {i: u["state"] for i, u in rows.items()}

    def board(self, name):
        run = self.project_run(name)
        return run, {"id": name, "run": run.path.name, "publish": [f"{name}/{name}.kicad_sch"]}

    def finish(self, run, rel, text="(kicad_sch changed)"):
        self.edit(run, rel, text)
        self.publish(run, rel)
        self.checked(run)

    def test_boards_then_library_ends_complete_although_the_library_came_last(self):
        (one, u1), (two, u2) = self.board("One"), self.board("Two")
        lib = self.start(self.lib.parent, "--name", "lib")
        ul = {"id": "lib", "run": lib.path.name, "publish": ["Lib/a.kicad_sym"], "needs": ["One", "Two"]}
        units = (ul, u1, u2)
        self.edit(lib, "Lib/a.kicad_sym", NEW)
        self.assertEqual(self.states(*units), (False, {"lib": "waiting", "One": "in_progress", "Two": "in_progress"}))
        self.edit(one, "One/One.kicad_sch", "(kicad_sch changed)")
        _, rows = self.status(*units)
        self.assertEqual(rows["One"]["state"], "approval_required")
        self.assertIn("--dry-run", rows["One"]["next"]["command"])
        self.publish(one, "One/One.kicad_sch")
        _, rows = self.status(*units)
        self.assertEqual((rows["One"]["state"], rows["One"]["next"]["command"]),
                         ("in_progress", f"kai final {one.path.name}"))
        self.checked(one)
        self.finish(two, "Two/Two.kicad_sch")
        self.assertEqual(self.states(*units), (False, {"lib": "approval_required", "One": "completed",
                                                       "Two": "completed"}))
        self.publish(lib, "Lib/a.kicad_sym")
        self.checked(lib)
        superseded = "completed_then_superseded"
        self.assertEqual(self.states(*units), (True, {"lib": "completed", "One": superseded, "Two": superseded}))
        self.assertEqual(self.states(u1)[1], {"One": "successor_required"})  # the library is no unit of this one
        (one.tree() / "One/One.kicad_sch").write_text("(kicad_sch later)")  # its own evidence no longer holds
        self.assertEqual(self.states(*units)[1]["One"], "successor_required")

    def test_closing_the_publishing_run_first_turns_no_finished_unit_into_a_conflict(self):
        (one, u1), (two, u2) = self.board("One"), self.board("Two")
        first = symbol_lib(symbol("A"), symbol("C"))
        u1["publish"].append("Lib/a.kicad_sym")  # One published an earlier version of the shared file itself
        (one.tree() / "Lib/a.kicad_sym").write_text(first, encoding="utf-8")
        self.edit(one, "One/One.kicad_sch", "(kicad_sch changed)")
        self.publish(one, *u1["publish"])
        self.checked(one)
        self.checked(two)
        u2["publish"] = []
        lib = self.start(self.lib.parent, "--name", "lib")
        ul = {"id": "lib", "run": lib.path.name, "publish": ["Lib/a.kicad_sym"], "needs": ["One"]}
        self.finish(lib, "Lib/a.kicad_sym", NEW)
        self.assertEqual(self.states(u1, ul), (True, {"One": "completed_then_superseded", "lib": "completed"}))
        self.assertEqual(kai("close", lib.path, "--status", "done")[0], 0)
        complete, rows = self.status(u1, u2, ul)
        self.assertEqual((complete, {i: u["state"] for i, u in rows.items()}),
                         (False, {"One": "unavailable", "Two": "unavailable", "lib": "closed"}))
        for row in rows["One"], rows["Two"]:
            self.assertEqual(len(row["reasons"]), 1)
            self.assertIn(f"published by closed run {lib.path.name}", row["reasons"][0])
        self.assertEqual([(p["state"], p.get("by")) for p in rows["One"]["publish"]],
                         [("published", None), ("superseded_unverified", lib.path.name)])
        sch = self.src / "One/One.kicad_sch"
        published = sch.read_bytes()
        sch.write_text("(kicad_sch by hand)")  # a change of another file still is one
        self.assertEqual(self.states(u1)[1], {"One": "conflict"})
        sch.write_bytes(published)
        self.lib.write_text(symbol_lib(symbol("Owner")), encoding="utf-8")
        self.assertEqual(self.states(u1, u2)[1], {"One": "conflict", "Two": "conflict"})

    def test_an_earlier_version_of_a_closed_run_put_back_by_hand_is_a_conflict(self):
        early, u0 = self.board("Two")  # copied before both publications
        u0["publish"] = []
        self.checked(early)
        older = symbol_lib(symbol("A"), symbol("C"))
        for name, text in ("first", older), ("second", NEW):
            lib = self.start(self.lib.parent, "--name", name)
            self.finish(lib, "Lib/a.kicad_sym", text)
            self.assertEqual(kai("close", lib.path, "--status", "done")[0], 0)
        one, u1 = self.board("One")
        self.finish(one, "One/One.kicad_sch")
        self.assertEqual(self.states(u0, u1)[1], {"Two": "unavailable", "One": "completed"})
        self.lib.write_text(older, encoding="utf-8")
        self.assertEqual(self.states(u0, u1)[1], {"Two": "conflict", "One": "conflict"})
        self.assertNotIn("archived_unverified_applies", kai("verify-source", one.path)[1])

    def test_an_earlier_version_of_a_closed_run_is_no_later_change_of_a_live_publication(self):
        first = self.start(self.lib.parent, "--name", "first")
        older = symbol_lib(symbol("A"), symbol("C"))
        one, u1 = self.board("One")
        u1["publish"] = []
        self.checked(one)
        self.finish(first, "Lib/a.kicad_sym", older)
        self.assertEqual(kai("close", first.path, "--status", "done")[0], 0)
        second = self.start(self.lib.parent, "--name", "second")
        self.finish(second, "Lib/a.kicad_sym", NEW)
        self.lib.write_text(older, encoding="utf-8")
        self.assertEqual(self.states(u1)[1], {"One": "conflict"})

    def test_a_publication_that_overtakes_an_unfinished_unit_asks_for_a_successor(self):
        (one, u1), (two, u2) = self.board("One"), self.board("Two")
        u1["publish"].append("Lib/a.kicad_sym")
        (one.tree() / "Lib/a.kicad_sym").write_text(NEW, encoding="utf-8")
        self.edit(one, "One/One.kicad_sch", "(kicad_sch changed)")
        self.publish(one, *u1["publish"])
        self.checked(one)
        _, rows = self.status(u1, u2)
        self.assertEqual({i: u["state"] for i, u in rows.items()}, {"One": "completed", "Two": "successor_required"})
        self.assertIn(f"--new --successor-of {two.path.name}", rows["Two"]["next"]["command"])

    def test_only_a_recorded_library_outside_the_run_can_make_a_final_stale(self):
        one, u1 = self.board("One")
        self.finish(one, "One/One.kicad_sch")
        path = one.reports / "final.json"
        final = core.read_json(path)
        for before, state in (({"sym:X": {"path": "C:/x", "sha256": "0"}}, "in_progress"), (None, "completed")):
            core.write_json(path, {**final, "external_libraries": before})
            row = self.status(u1)[1]["One"]
            self.assertEqual(row["state"], state)
            if before:
                self.assertEqual((row["reasons"], row["next"]["command"]),
                                 (["a library outside the run changed"], f"kai final {one.path.name}"))
        del final["external_libraries"]  # a final of an older kai
        core.write_json(path, final)
        with mock.patch.object(check_inputs, "external_libraries", return_value={"sym:X": {"path": "C:/x"}}):
            self.assertEqual(self.states(u1), (True, {"One": "completed"}))

    def test_a_publication_killed_before_it_replaced_a_file_can_be_completed(self):
        one, u1 = self.board("One")
        rel = "One/One.kicad_sch"
        self.edit(one, rel, "(kicad_sch changed)")
        with mock.patch.object(source_apply, "_recheck", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            kai("source-apply", one.path, rel, "--approval", "Publish these synthetic files")
        record = next((one.path / "scratch/source-apply").glob("*/record.json"))
        self.assertEqual(core.read_json(record)["status"], "backed-up")
        self.assertEqual(self.states(u1)[1], {"One": "interrupted"})
        self.checked(one)
        self.assertEqual(self.states(u1)[1], {"One": "approval_required"})
        whole = record.read_bytes()
        record.write_bytes(whole.replace(b'"state": "planned"', b'"state": "published"'))  # it did replace the file
        self.assertEqual(self.states(u1)[1], {"One": "interrupted"})
        record.write_bytes(whole)
        self.publish(one, rel)
        self.checked(one)
        self.assertEqual(self.states(u1), (True, {"One": "completed"}))

    def test_a_killed_attempt_stays_over_when_the_library_is_published_later(self):
        one, u1 = self.board("One")
        files = u1["publish"] = ["One/One.kicad_sch", "Lib/a.kicad_sym"]
        lib = self.start(self.lib.parent, "--name", "lib")
        ul = {"id": "lib", "run": lib.path.name, "publish": ["Lib/a.kicad_sym"], "needs": ["One"]}
        (one.tree() / files[1]).write_text(NEW, encoding="utf-8")
        self.edit(one, files[0], "(kicad_sch changed)")
        with mock.patch.object(source_apply, "_recheck", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            kai("source-apply", one.path, *files, "--approval", "Publish these synthetic files")
        self.checked(one)
        self.publish(one, *files)
        self.checked(one)
        self.assertEqual(self.states(u1), (True, {"One": "completed"}))
        lib = self.start(self.lib.parent, "--new", "--name", "lib2")  # sees what One published
        ul["run"] = lib.path.name
        self.edit(lib, files[1], symbol_lib(symbol("A"), symbol("B"), symbol("C")))
        self.publish(lib, files[1])
        self.checked(lib)
        self.assertEqual(self.states(u1, ul), (True, {"One": "completed_then_superseded", "lib": "completed"}))

    def test_a_file_replaced_by_a_killed_attempt_stays_named_after_a_later_publication(self):
        one, u1 = self.board("One")
        rel = "Lib/a.kicad_sym"
        u1["publish"] = [rel]
        self.edit(one, rel, NEW)
        self.publish(one, rel)
        self.edit(one, rel, symbol_lib(symbol("A"), symbol("C")))
        with mock.patch.object(source_apply, "_recheck", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            kai("source-apply", one.path, rel, "--approval", "Publish these synthetic files")
        self.assertIn("then run kai final", self.status(u1)[1]["One"]["reasons"][0])
        shutil.copyfile(one.tree() / rel, self.lib)  # killed after the file was replaced, before that was recorded
        self.checked(one, "FAIL")
        lib = self.start(self.lib.parent, "--new", "--name", "lib")
        self.edit(lib, rel, symbol_lib(symbol("A"), symbol("D")))
        self.publish(lib, rel)
        row = self.status(u1)[1]["One"]
        self.assertEqual(row["state"], "interrupted")
        self.assertNotIn("kai final", row["reasons"][0])

    def test_an_owner_revert_is_a_conflict_that_is_never_offered_again(self):
        (one, u1), (two, u2) = self.board("One"), self.board("Two")
        path = self.src / "One/One.kicad_sch"
        old = path.read_bytes()
        self.finish(one, "One/One.kicad_sch")
        path.write_bytes(old)
        self.finish(two, "Two/Two.kicad_sch")
        _, rows = self.status({**u1}, u2, {"id": "x", "run": "none", "needs": ["One"]})
        self.assertEqual({i: u["state"] for i, u in rows.items()},
                         {"One": "conflict", "Two": "completed", "x": "unavailable"})
        self.assertNotIn("source-apply", rows["One"]["next"]["command"])

    def test_only_the_last_publication_counts_and_a_later_edit_is_offered_again(self):
        one, u1 = self.board("One")
        rel, path = "One/One.kicad_sch", self.src / "One/One.kicad_sch"
        self.finish(one, rel, "(kicad_sch v0)")
        for n in range(1, 4):  # record folders have random names: the order must come from the records
            self.edit(one, rel, f"(kicad_sch v{n})")
            row = self.status(u1)[1]["One"]
            self.assertEqual((row["state"], row["final"], row["publish"]),
                             ("approval_required", "PASS", [{"file": rel, "state": "pending"}]))
            self.publish(one, rel)
            self.checked(one)
            self.assertEqual(self.states(u1), (True, {"One": "completed"}))
        for n in range(3):
            path.write_text(f"(kicad_sch v{n})", encoding="utf-8")  # an earlier publication, put back by its owner
            self.checked(one)
            self.assertEqual(self.states(u1), (False, {"One": "conflict"}))

    def test_the_next_commands_of_a_library_unit_fit_its_kind(self):
        lib = self.start(self.lib.parent, "--name", "lib")
        unit = {"id": "lib", "run": lib.path.name, "publish": ["Lib/a.kicad_sym"]}
        row = self.status(unit)[1]["lib"]
        self.assertEqual((row["state"], row["next"]["command"]), ("in_progress", f"kai libcheck {lib.path.name}"))
        self.edit(lib, "Lib/a.kicad_sym", NEW)
        self.checked(lib, "FAIL")
        row = self.status(unit)[1]["lib"]
        self.assertEqual((row["state"], row["next"]["command"]), ("final_failed", f"kai status {lib.path.name}"))

    def test_a_change_that_a_locked_run_may_have_published_is_unavailable_not_a_conflict(self):
        one, u1 = self.board("One")
        self.checked(one)
        lib = self.start(self.lib.parent, "--name", "lib")
        self.edit(lib, "Lib/a.kicad_sym", NEW)
        self.publish(lib, "Lib/a.kicad_sym")
        self.status({**u1, "publish": []})
        with lifecycle.run_lock(lib.path, "kai drc"), mock.patch.object(lifecycle, "_held", {}):
            unit = kai("campaign", self.root / "campaign.json")[1]["units"][0]
        self.assertEqual(unit["state"], "unavailable")
        self.assertTrue(any(lib.path.name in r and "locked" in r for r in unit["reasons"]), unit)

    def test_interrupted_locked_failed_and_stale_units_are_not_complete(self):
        one, u1 = self.board("One")
        self.finish(one, "One/One.kicad_sch")
        _, rows = self.status(u1)
        self.assertEqual((rows["One"]["state"], rows["One"]["gate"]), ("completed", "UNSET"))
        record = next((one.path / "scratch/source-apply").glob("*/record.json"))
        whole = record.read_bytes()
        record.write_bytes(whole.replace(b'"status": "applied"', b'"status": "backed-up"'))
        self.assertEqual(self.states(u1)[1], {"One": "interrupted"})
        record.write_bytes(whole)
        with lifecycle.run_lock(one.path, "kai route"), mock.patch.object(lifecycle, "_held", {}):
            unit = kai("campaign", self.root / "campaign.json")[1]["units"][0]
        self.assertEqual(unit["state"], "unavailable")
        self.assertIn("unstable", unit["reasons"][0])
        one.journal("gate", status="BLOCKED")
        self.assertEqual(self.states(u1)[1], {"One": "in_progress"})
        self.checked(one, "FAIL")
        self.assertEqual(self.states(u1)[1], {"One": "final_failed"})

    def test_a_start_unit_prints_its_request_and_checks_the_run_it_returned(self):
        source = self.src / "One/One.kicad_pro"
        request = start_request(source)
        first = {"id": "One", "start": request}
        then = {"id": "Two", "start": start_request(self.src / "Two/Two.kicad_pro", "b"), "needs": ["One"]}
        _, rows = self.status(first, then)
        self.assertEqual({i: u["state"] for i, u in rows.items()}, {"One": "start_required", "Two": "waiting"})
        self.assertEqual(rows["One"]["next"]["request"]["request_id"], "a" * 32)
        self.assertEqual(rows["One"]["run"], f"start-{'a' * 32}")
        run = self.project_run("One")  # the request ID used in a run the campaign did not expect
        job = run.path / "scratch/jobs" / ("a" * 32)
        core.write_json(job / "request.json", job_schema.validate_request(request))
        self.assertEqual(self.states(first)[1], {"One": "conflict"})
        shutil.rmtree(job)
        core.write_json(self.archive / f"start-{'a' * 32}" / "close.json", {"status": "done"})
        self.assertEqual(self.states(first, then)[1], {"One": "closed", "Two": "waiting"})

    def test_invalid_specs_are_refused(self):
        run = {"id": "a", "run": "r"}
        resumable = start_request(self.pro)
        del resumable["parameters"]["new"]
        for units, message in (
                ([{"id": "a"}], "invalid campaign"), ([{**run, "start": start_request(self.pro)}], "invalid campaign"),
                ([{"id": "a", "start": resumable}], "new: true"), ([run, {"id": "b", "run": "R"}], "same run"),
                ([{**run, "needs": ["z"]}], "no unit"), ([{**run, "publish": ["../x"]}], "run-relative"),
                ([{**run, "needs": ["b"]}, {"id": "b", "run": "s", "needs": ["a"]}], "cycle"),
                ([{**run, "approval": "yes"}], "invalid campaign")):
            with self.subTest(message=message):
                self.assertIn(message, self.status(*units, code=2)["error"])


class BoundaryTest(unittest.TestCase):
    def test_the_campaign_has_no_call_that_changes_a_run_or_a_source(self):
        tree = ast.parse(Path(campaign.__file__).read_text(encoding="utf-8"))
        used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {
            n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        self.assertFalse(used & {"execute_apply", "plan_apply", "cmd_source_apply", "submit", "reserve_start", "cancel",
                                 "cmd_start", "cmd_close", "cmd_gate", "cmd_accept", "cmd_edit", "cmd_export",
                                 "cmd_final", "save", "journal", "write_json", "write_text", "write_bytes", "open"})


class FinalJobTest(SharedBase):
    def test_check_final_records_the_verdict_and_keeps_a_fail_verdict_complete(self):
        run = self.project_run("One")
        operation = mock.Mock(root=run.path, identity="f" * 32, directory=run.path / "scratch")
        operation.artifact.side_effect = lambda path: path.name
        operation.publish_artifact.side_effect = lambda path, payload: json.loads(payload)
        for status, at, coverage in (("FAIL", "t1", "complete"), ("PASS", "t1", "complete"),
                                     ("PASS", "t0", "unavailable")):
            final = {"at": "t1", "verdict": {"status": status}, "source_acceptable": True}
            core.write_json(run.reports / "final.json", final)
            assessment = job_assessment.Assessment(operation, {"operation": "check.final", "parameters": {}})
            assessment.observe({**final, "at": at})
            out = assessment.publish(0 if status == "PASS" else 1)
            self.assertEqual((out["coverage"], out["adoption"]), (coverage, "not_evaluated"))
            self.assertEqual(out["evidence"], ["final.json"] if at == "t1" else [])
            self.assertEqual(out["findings"], {"verdict": status, "source_acceptable": True} if at == "t1" else {})

    def test_check_final_runs_the_final_of_the_run_kind(self):
        from kai import dispatch
        request = {"operation": "check.final", "parameters": {}}
        for run, module in ((self.project_run("One"), report), (self.start(self.lib), library)):
            with mock.patch.object(module, "cmd_final", return_value=1) as final:
                self.assertEqual(dispatch.execute_request(request, run_dir=run.path), 1)
            self.assertEqual(final.call_args.args[0].run, str(run.path))
