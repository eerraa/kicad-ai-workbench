"""Read-only CLI guidance on synthetic projects, including stale and interrupted states."""
from unittest import mock, skipUnless

from test_lifecycle import Base, kai
from kai import check_inputs, core, export, guidance, lifecycle, project, schematic
from kai.run import Run
from kai.source_apply import work_snapshot


@skipUnless(core.KICAD_CLI.is_file() and core.KICAD_PY.is_file(), "KiCad 10 required")
class FinishedChecksTest(Base):
    def test_checking_an_unchanged_copy_asks_for_no_check_again(self):
        def ok(*argv):
            code, result, err = kai(*argv)
            self.assertEqual(code, 0, (argv, result, err))
            return result
        run = Run(ok("start", core.WORKBENCH / "examples/two-resistor/two_resistor.kicad_pro", "--name", "example",
                     "--profile", "default")["run"])
        for command in (("erc",), ("erc", "--strict"), ("netlist",), ("drc",)):
            ok(command[0], run.path, *command[1:])
        self.assertEqual(guidance.observe(run)["ready"], [])
        ok("edit", run.path, "same", "--prepare")
        for baseline in ("cold", "warm"):
            self.assertEqual((run.reports / "baseline-work.json").is_file(), baseline == "warm")
            ok("edit", run.path, "same", "--check")
            seen = guidance.observe(Run(run.path))
            self.assertEqual((seen["consistency"], seen["ready"]), ("stable", []), baseline)


class NextTest(Base):
    def setUp(self):
        super().setUp()
        self.run = Run(self.new_run())

    def observe(self, *extra):
        rc, result, err = kai("status", self.run.path, "--next", *extra)
        self.assertEqual(rc, 0, err)
        return result

    def test_a_project_file_erc_cannot_read_stops_with_its_name(self):
        pro = next(self.run.tree().rglob("*.kicad_pro"))
        good = pro.read_bytes()
        for bad in (b"\xef\xbb\xbf" + good, b"{,"):
            pro.write_bytes(bad)
            got = self.observe()
            self.assertEqual((got["blocked"][0]["reason"], got["ready"]), ("unreadable_evidence", []))
            self.assertIn(pro.name, got["blocked"][0]["detail"])
            for strict in ((), ("--strict",)):
                with mock.patch.object(schematic, "run_cmd", side_effect=AssertionError("KiCad started")):
                    code, _, err = kai("erc", self.run.path, *strict)
                self.assertEqual(code, 2)
                self.assertIn("is not readable JSON", err)
        original = self.run.project_files("original")["pro"]
        self.assertIn("repair it in work/", got["blocked"][0]["detail"])
        original.chmod(0o600)
        original.write_bytes(bad)
        self.assertIn("start a new run", self.observe()["blocked"][0]["detail"])
        err = kai("erc", self.run.path, "--target", "original")[2]
        self.assertIn("original/ must stay as it is", err)

    def test_consistent_start_and_read_only_status(self):
        run = self.run
        before = {p.relative_to(run.path): core.sha256_file(p) for p in run.path.rglob("*") if p.is_file()}
        nxt = self.observe()
        self.assertEqual(nxt["schema"], "kai.next/1")
        self.assertEqual(nxt["ready"][0]["operation"], "check.erc")
        self.assertIn("check.drc", [a["operation"] for a in nxt["ready"]])
        self.assertEqual(nxt["approval_required"], [])
        self.assertIn("never classified", nxt["notices"][0])
        self.assertEqual(self.observe("--focus", "routing")["ready"][0]["operation"], "check.drc")
        self.assertEqual(before, {p.relative_to(run.path): core.sha256_file(p)
                                  for p in run.path.rglob("*") if p.is_file()})
        _, ctx, _ = kai("start", self.pro)
        self.assertEqual(ctx["next"], nxt)
        self.assertNotIn("next", kai("status", run.path)[1])

    def test_a_missing_kicad_is_named(self):
        with mock.patch.object(check_inputs, "KICAD_CLI", self.root / "none.exe"):
            self.assertIn({"goal": "checks", "reason": "kicad_cli_not_found"}, self.observe()["blocked"])

    def test_a_truncated_drc_binding_asks_for_drc(self):
        self.run.reports.mkdir(exist_ok=True)
        (self.run.reports / "drc-work.inputs.json").write_text('{"schema": ')
        nxt = self.observe()
        self.assertEqual(nxt["consistency"], "stable")
        self.assertIn("check.drc", [a["operation"] for a in nxt["ready"]])

    def test_a_damaged_critical_nets_file_is_a_notice_and_blocks_nothing(self):
        ready = self.observe()["ready"]
        for damaged in ('{"nets": {},}', '["USB_DP"]'):
            (self.run.path / "critical-nets.json").write_text(damaged)
            nxt = self.observe()
            self.assertEqual((nxt["consistency"], nxt["ready"]), ("stable", ready))
            self.assertIn("critical-nets.json cannot be read", nxt["notices"][0])

    def test_the_strict_baseline_is_named_while_it_can_still_be_made(self):
        def named():
            return [n for n in self.observe().get("notices", ()) if "no strict DRC baseline" in n]
        self.assertEqual(len(named()), 1)
        path = self.run.reports / "strict-drc-baseline.json"
        core.write_json(path, {})
        self.assertEqual(named(), [])
        path.unlink()
        board = self.run.project_files()["pcb"]
        board.write_bytes(board.read_bytes() + b"\n")
        self.assertEqual(named(), [])

    def test_a_changed_source_and_unapplied_edit_copies_are_named(self):
        def source():
            return [n for n in self.observe().get("notices", ()) if "source" in n]
        self.assertEqual(source(), [])
        for label, day in (("early", 1), ("done", 2), ("left", 4)):
            core.write_json(self.run.path / f"scratch/edit/{label}/kai-edit.json",
                            {"prepared": f"2026-01-0{day}T00:00:00"})
        self.run.meta["accepted"] = [{"candidate": "manual:done", "at": "2026-01-03T00:00:00"}]
        self.run.save()
        self.assertIn("edit copies not applied: left (reports/edit-<label>.json)", self.observe()["notices"])
        rules, sheet = self.pro.read_bytes(), self.pro.with_suffix(".kicad_sch")
        self.pro.write_bytes(rules + b"\n")
        self.assertIn(f"(p.kicad_pro); for a rule change by the user run `kai rules refresh {self.run.path.name}`",
                      source()[0].replace("p/p", "p").replace("p\\p", "p"))
        sheet.write_bytes(sheet.read_bytes() + b"\n")
        self.assertIn("2 source file(s) changed", source()[0])
        self.assertIn("--new`", source()[0])
        self.assertEqual(kai("start", self.pro)[1]["next"], self.observe())
        with mock.patch.object(project, "verify_source", side_effect=PermissionError("in use")):  # never blocks
            self.assertEqual(source(), ["the source could not be checked: in use"])
            self.assertEqual(self.observe()["consistency"], "stable")

    def test_stale_pass_and_final_are_not_authority(self):
        run = self.run
        for rel in export.GATE_EVIDENCE_FILES:
            core.write_json(run.path / rel, {"test": 1})
        run.meta["gate"] = {"status": "PASS", "bound": export.gate_binding(run)}
        run.save()
        self.assertTrue(export.gate_integrity(run)["valid"])
        run.journal("final", verdict="PASS")
        core.write_json(run.reports / "final.json",
                        {"work_files": export.work_files(run), "source_apply_work_files": work_snapshot(run),
                                 "verdict": {"status": "PASS"}})
        run.project_files()["sch"].write_text("(kicad_sch (version 20260101))")
        result = self.observe()
        self.assertEqual(result["gate"]["effective"], "INVALIDATED")
        self.assertFalse(result["approval_required"])
        self.assertIn("verified_release", [b["goal"] for b in result["blocked"]])
        self.assertIn("check.erc", [r["operation"] for r in result["ready"]])
        self.assertNotIn("kai close", kai("start", self.pro)[1]["next_step"]["command"])

    def candidate(self, name, ok=True, **fields):
        folder = self.run.path / "candidates" / name
        board = self.run.project_files()["pcb"]
        core.write_bytes(folder / "project" / board.relative_to(self.run.tree()), b"candidate")
        core.write_json(folder / "candidate.json", {"id": name, "route": {"ok": ok}, **fields})
        self.run.journal("candidate", id=name, ok=ok)

    def test_comparison_hint_names_only_live_work_candidates(self):
        self.candidate("001-old")
        self.run.journal("manual-edit", candidate="manual:moved")
        self.candidate("002-failed", ok=False)
        self.candidate("003-derived", derived_edit="route-abc")
        self.candidate("004-edit", source_revision={"selector": "edit:a"})
        self.candidate("005-good")
        for rel in export.GATE_EVIDENCE_FILES:
            core.write_json(self.run.path / rel, {"test": 1})
        self.run.meta["gate"] = {"status": "PASS", "bound": export.gate_binding(self.run)}
        self.run.save()
        with mock.patch("kai.guidance._checks", return_value=[]):
            nxt = self.observe()
            self.assertEqual(nxt["hint"]["command"], f"kai compare {self.run.path.name} 005-good --explain")
            self.assertEqual(nxt["review_required"][0]["candidates"], ["005-good"])
            self.run.journal("accept", candidate="005-good")
            self.assertIn("kai final", self.observe()["hint"]["command"])
            self.candidate("006-failed", ok=False)
            self.assertIn("kai final", self.observe()["hint"]["command"])

    def test_final_progress_is_not_blocked_by_unused_or_failed_candidates(self):
        run = self.run
        for rel in export.GATE_EVIDENCE_FILES:
            core.write_json(run.path / rel, {"test": 1})
        run.meta["gate"] = {"status": "PASS", "bound": export.gate_binding(run)}
        run.save()
        self.candidate("001-leftover")
        self.candidate("002-failed", ok=False)
        self.candidate("003-derived", derived_edit="route-abc")
        with mock.patch("kai.guidance._checks", return_value=[]):
            for verdict in ("FAIL", "PASS"):
                run.journal("final", verdict=verdict)
                core.write_json(run.reports / "final.json",
                                {"work_files": export.work_files(run), "source_apply_work_files": work_snapshot(run),
                                 "verdict": {"status": verdict}})
                nxt = self.observe()
                self.assertIn("kai report", nxt["hint"]["command"])
                self.assertEqual([x["goal"] for x in nxt["approval_required"]], ["close"] if verdict == "PASS" else [])
                self.assertNotIn("candidates", [x["group"] for x in nxt["review_required"]])
                self.assertEqual(kai("start", self.pro)[1]["next"], nxt)
                if verdict == "FAIL":  # a repair after the failed final asks for a new one
                    with mock.patch.object(export, "release_status", return_value={
                            "release_reasons": ["changed after the latest final (manual-edit): run kai final again"]}):
                        self.assertIn("kai final", self.observe()["hint"]["command"])

    def test_interruptions_and_busy_readers_do_not_recommend_replay(self):
        with mock.patch.object(lifecycle, "read_lock", return_value={"live": True}):
            result = self.observe()
        self.assertEqual(result["consistency"], "busy")
        self.assertFalse(result["ready"])
        with mock.patch("kai.job_runtime.list_jobs", return_value={
                "jobs": [{"state": "recovery_required", "job_id": "b"*32}]}):
            (self.run.path / "scratch/jobs").mkdir()
            result = self.observe()
        self.assertFalse(result["ready"])
        self.assertEqual(result["blocked"][0]["reason"], "recovery_required")

    def test_old_report_or_event_does_not_suppress_check(self):
        run = self.run
        run.journal("erc", target="work")
        core.write_json(run.reports / "erc-work.json", {"by_severity": {}})
        self.assertEqual(self.observe()["ready"][0]["operation"], "check.erc")
        from kai import check_inputs, project
        key = check_inputs.key(check_inputs.run_manifest(run, "erc"), "erc-work")
        project.store(run, "erc-work", key, {"by_severity": {}})
        self.assertNotIn({"operation": "check.erc", "parameters": {"target": "work", "refresh": True}},
                         self.observe()["ready"])
        core.write_json(run.reports / "erc-work.json", {"changed": True})
        self.assertEqual(self.observe()["ready"][0]["operation"], "check.erc")
        self.assertIsNone(project.cached(run, "erc-work", key))

    def test_changed_during_read(self):
        original = export.work_files
        def drift(run):
            result = original(run)
            run.project_files()["pcb"].write_text("(kicad_pcb (changed))")
            return result
        with mock.patch.object(export, "work_files", side_effect=drift):
            result = self.observe()
        self.assertEqual(result["consistency"], "unstable")
        self.assertFalse(result["ready"])

    def test_changed_sibling_sheet_invalidates_project_cache(self):
        from kai import check_inputs, project
        run = self.run
        sheet = run.tree() / "shared/power.kicad_sch"
        sheet.parent.mkdir()
        sheet.write_text("(kicad_sch)")
        run.project_files()["sch"].write_text('(property "Sheetfile" "../shared/power.kicad_sch")')
        key = check_inputs.key(check_inputs.run_manifest(run, "erc"), "erc-work")
        project.store(run, "erc-work", key, {"by_severity": {}})
        self.assertTrue(self.observe()["ready"][0]["parameters"]["strict"])
        sheet.write_text("(kicad_sch (version 20260201))")
        self.assertFalse(self.observe()["ready"][0]["parameters"].get("strict"))

    def test_new_libcheck_failure_supersedes_old_final(self):
        from kai import library
        core.write_json(self.run.reports / "libcheck.json", {"clean": False, "work_digest": "same"})
        with mock.patch.object(library, "work_digest", return_value="same"):
            hint = library.next_step(self.run, {"work_digest": "same", "verdict": {"status": "PASS"}})
        self.assertNotIn("kai close", hint["command"])

    def test_completed_checks_lead_to_review_no_automatic_approval(self):
        with mock.patch("kai.guidance._checks", return_value=[]):
            nxt = self.observe()
            self.assertIn("kai happy", nxt["hint"]["command"])
            self.assertFalse(nxt["approval_required"])
            core.write_json(self.run.path / "analysis/manifest.json", {"current": "first"})
            core.write_json(self.run.path / "analysis/first/schematic.json", {})
            with mock.patch("kai.schematic.run_cmd", return_value=(0, "{}", "", 0)):
                self.assertEqual(kai("happy", self.run.path, "--no-pcb")[0], 0)
            nxt = self.observe()
            self.assertIn("kai review plan", nxt["hint"]["command"])
            self.assertFalse(nxt["ready"])
            self.assertFalse(nxt["approval_required"])
            self.run.project_files()["sch"].write_text("(kicad_sch (changed))")
            self.assertIn("kai happy", self.observe()["hint"]["command"])

    def test_history_does_not_disclose_arbitrary_arguments(self):
        self.run.journal("pcb-analysis", operation="inspect", state="incomplete", reason="private inputs")
        rc, history, err = kai("status", self.run.path, "--history", "1")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(history["events"]), 1)
        self.assertNotIn("private inputs", str(history))
        self.assertEqual(history["events"][0]["state"], "incomplete")
        self.assertEqual(kai("status", self.run.path, "--history", "-1")[0], 2)
