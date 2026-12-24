"""Typed job submission and CLI registration, without KiCad or host configuration."""
import argparse
import copy
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import core, job_schema, dispatch, job_runtime, jobs, pcb, run as run_module
from pcb_fixture_support import make_run


class JobParserTest(unittest.TestCase):
    def test_job_status_is_available_through_the_real_cli_without_a_run_lock(self):
        from kai import cli
        with mock.patch.object(jobs, "cmd_job_status", return_value=0) as status, \
                mock.patch.object(cli, "run_lock") as lock, \
                mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(cli.main(["job", "status", "example", "a" * 32]), 0)
        self.assertEqual(status.call_args.args[0].run_id, "example")
        self.assertFalse(hasattr(status.call_args.args[0], "run"))
        lock.assert_not_called()

    def test_job_control_does_not_enter_cli_run_dispatch(self):
        parser = argparse.ArgumentParser()
        jobs.add_parser(parser.add_subparsers(dest="cmd", required=True))
        a = parser.parse_args(["job", "status", "example", "a" * 32])
        self.assertEqual((a.run_id, a.job_id), ("example", "a" * 32))
        self.assertFalse(hasattr(a, "run"))
        self.assertIs(a.fn, jobs.cmd_job_status)
        a = parser.parse_args(["job", "submit", "--request", "request.json"])
        self.assertIs(a.fn, jobs.cmd_job_submit)
        a = parser.parse_args(["job", "validate", "--request", "-"])
        self.assertIs(a.fn, jobs.cmd_job_validate)
        self.assertIsNot(a.fn, jobs.cmd_job_submit)


class RequestContractTest(unittest.TestCase):
    def request(self):
        return {"schema": "kai.job-request/1", "request_id": "a" * 32,
                "run_id": "example", "operation": "check.erc", "parameters": {}}

    def test_normalized_request_has_a_finite_deadline_and_fixed_dispatch_mapping(self):
        request = job_schema.validate_request(self.request())
        self.assertGreater(request["timeout_seconds"], 0)
        ns = dispatch.ACTIONS["check.erc"].build_args(request["parameters"], Path("/run"), None)
        self.assertEqual((ns.target, ns.force, ns.strict, ns.limit), ("work", False, False, 40))
        self.assertEqual(job_schema.validate_request(request), request)
        equivalent = self.request()
        equivalent["parameters"] = {"target": "work", "refresh": False, "strict": False}
        self.assertEqual(job_schema.validate_request(equivalent), request)

    def test_a_job_gives_its_pcb_command_every_option_of_the_command_line(self):
        parser = argparse.ArgumentParser()
        commands = pcb.add_parser(parser.add_subparsers(dest="cmd"))
        choices = next(x for x in commands._actions if isinstance(x, argparse._SubParsersAction)).choices
        for operation, name, parameters in (
                ("stage.build", "build", {"label": "a", "spec": "d.json"}), ("stage.sync", "sync", {"label": "a"})):
            with self.subTest(operation=operation):
                ns = dispatch.ACTIONS[operation].build_args(parameters, Path("/run"), None)
                options = {x.dest for x in choices[name]._actions} - {"help", "wait_lock"}
                self.assertLessEqual(options, set(vars(ns)))

    def test_unsupported_fields_operations_and_unsafe_references_are_rejected(self):
        cases = []
        for field in ("argv", "cwd", "script"):
            value = self.request()
            value[field] = "untrusted"
            cases.append(value)
        value = self.request()
        value["parameters"]["allow_drc_regression"] = True
        cases.append(value)
        value = self.request()
        value["operation"] = "source-apply"
        cases.append(value)
        value = self.request()
        value["timeout_seconds"] = float("nan")
        cases.append(value)
        value = self.request()
        value["run_id"] = "../outside"
        cases.append(value)
        value = self.request()
        value.update(operation="stage.build", parameters={"label": "new", "spec": "../outside.json"})
        cases.append(value)
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                job_schema.validate_request(copy.deepcopy(value))

    def test_placement_is_typed_instead_of_arbitrary_python_or_command_text(self):
        value = self.request()
        value.update(operation="stage.place", parameters={
            "label": "placement", "placements": [
                {"ref": "R1", "x_mm": 1, "y_mm": 2, "rotation_deg": 90, "side": "F"}]})
        self.assertEqual(job_schema.validate_request(value)["parameters"]["placements"][0]["ref"], "R1")
        value["parameters"]["placements"][0]["script"] = "anything"
        with self.assertRaises(ValueError):
            job_schema.validate_request(value)

    def test_start_new_is_a_boolean_not_a_geometry_artifact_reference(self):
        value = self.request()
        del value["run_id"]
        value.update(operation="run.start", parameters={"source": str(Path(__file__).resolve()), "new": True})
        norm = job_schema.validate_request(value)
        self.assertTrue(norm["parameters"]["new"])
        ns = dispatch.ACTIONS["run.start"].build_args(norm["parameters"], None, None)
        self.assertTrue(ns.new)
        self.assertEqual(ns.project, norm["parameters"]["source"])

    def test_grid_staging_binds_a_job_file_and_selected_edit_without_arbitrary_options(self):
        value = self.request()
        value.update(operation="stage.route", parameters={
            "label": "route", "engine": "grid", "jobs": "scratch/route.json",
            "board": {"kind": "edit", "ref": "placed"}})
        norm = job_schema.validate_request(value)
        ns = dispatch.ACTIONS["stage.route"].build_args(norm["parameters"], Path("/run"), None)
        self.assertEqual((ns.engine, ns.label, ns.jobs, ns.board), ("grid", "route", "scratch/route.json", "edit:placed"))
        value["parameters"]["nets"] = ["A"]
        with self.assertRaises(ValueError):
            job_schema.validate_request(value)

    def test_delta_tools_keep_the_same_run_local_artifact_contract(self):
        for operation, parameters, fields in (
                ("pcb.delta", {"base": "scratch/base.json", "new": "scratch/new.json"}, ("base", "new")),
                ("pcb.rebase", {"spec": "scratch/delta.json", "onto": "scratch/onto.json"}, ("spec", "onto"))):
            with self.subTest(operation=operation):
                value = self.request()
                value.update(operation=operation, parameters=parameters)
                norm = job_schema.validate_request(value)
                ns = dispatch.ACTIONS[operation].build_args(norm["parameters"], Path("/run"), None)
                self.assertEqual(ns.pcb_cmd, operation.split(".")[1])
                self.assertTrue(all(getattr(ns, f).startswith("scratch/") for f in fields))

    def test_stage_sync_typed_contract_dispatch_and_continue_preflight(self):
        value = self.request()
        value.update(operation="stage.sync", parameters={"label": "s1"})
        norm = job_schema.validate_request(value)
        self.assertEqual(norm["parameters"], {"label": "s1"})
        ns1 = dispatch.ACTIONS["stage.sync"].build_args(norm["parameters"], Path("/run"), None)
        self.assertEqual((ns1.pcb_cmd, ns1.label, ns1.dry_run, ns1.continue_edit), ("sync", "s1", False, False))

        value2 = self.request()
        value2.update(operation="stage.sync", parameters={"label": "s2", "dry_run": True, "continue_edit": True})
        norm2 = job_schema.validate_request(value2)
        ns2 = dispatch.ACTIONS["stage.sync"].build_args(norm2["parameters"], Path("/run"), None)
        self.assertEqual((ns2.pcb_cmd, ns2.label, ns2.dry_run, ns2.continue_edit), ("sync", "s2", True, True))

        with tempfile.TemporaryDirectory() as tmp:
            self.addCleanup(core.set_active_run, core._active_run)
            with mock.patch.object(run_module, "RUNS", Path(tmp)):
                run_dir = make_run(Path(tmp) / "example")
                (run_dir / "scratch" / "edit" / "s2").mkdir(parents=True)
                prepared = job_runtime._preflight(norm2, run_dir)
                self.assertTrue(prepared["parameters"]["continue_edit"])
                fresh = self.request()
                fresh.update(operation="stage.sync", parameters={"label": "s2"})
                with self.assertRaisesRegex(ValueError, "already exists"):
                    job_runtime._preflight(job_schema.validate_request(fresh), run_dir)

        bad = self.request()
        bad.update(operation="stage.sync", parameters={"label": "../bad"})
        with self.assertRaises(ValueError):
            job_schema.validate_request(bad)

    def test_grid_intent_and_connect_staging_contract(self):
        # --connect mode with explicit local grid options
        v_conn = self.request()
        v_conn.update(operation="stage.route", parameters={
            "label": "r_conn", "engine": "grid",
            "connect": [["R1.1", "R2.1"], ["R3.1", "R4.1"]],
            "margin": 3.0, "pitch": 0.25, "layers": ["F.Cu", "B.Cu"], "via": 2, "width": 0.25,
        })
        ns = dispatch.ACTIONS["stage.route"].build_args(job_schema.validate_request(v_conn)["parameters"], Path("/run"), None)
        self.assertEqual((ns.engine, ns.label, ns.connect), ("grid", "r_conn", [["R1.1", "R2.1"], ["R3.1", "R4.1"]]))
        self.assertEqual((ns.margin, ns.pitch, ns.layers, ns.via, ns.width), (3.0, 0.25, ["F.Cu", "B.Cu"], 2, 0.25))

        # --intent mode
        v_int = self.request()
        v_int.update(operation="stage.route", parameters={
            "label": "r_int", "engine": "grid", "intent": "scratch/shared-intent.json",
        })
        ns_int = dispatch.ACTIONS["stage.route"].build_args(
            job_schema.validate_request(v_int)["parameters"], Path("/run"), None)
        self.assertEqual((ns_int.engine, ns_int.intent, ns_int.connect), ("grid", "scratch/shared-intent.json", None))

        # Mutual exclusion & engine restrictions
        invalid_params = [
            {"label": "x1", "engine": "grid", "jobs": "scratch/j.json", "connect": [["R1.1", "R2.1"]]},
            {"label": "x2", "engine": "grid", "jobs": "scratch/j.json", "intent": "scratch/i.json"},
            {"label": "x3", "engine": "grid", "connect": [["R1.1", "R2.1"]], "intent": "scratch/i.json"},
            {"label": "x4", "engine": "grid", "jobs": "scratch/j.json", "margin": 2.0},
            {"label": "x5", "engine": "grid"},
            {"label": "x6", "engine": "freerouting", "connect": [["R1.1", "R2.1"]]},
            {"label": "x7", "engine": "freerouting", "intent": "scratch/i.json"},
            {"label": "x8", "engine": "grid", "intent": "../outside.json"},
        ]
        for params in invalid_params:
            with self.subTest(params=params):
                bad = self.request()
                bad.update(operation="stage.route", parameters=params)
                with self.assertRaises(ValueError):
                    job_schema.validate_request(bad)

    def test_route_no_fanout_dispatches_to_freerouting_and_refuses_grid(self):
        from kai import cli, routing
        dsn_text = '(pcb b.dsn (unit um) (parser (string_quote ")) (structure (layer F.Cu (type signal))) (library) (placement) (network (net A (pins R1-1 R2-1)) (class kicad_default A (rule (width 250) (clearance 200)))))\n'
        with tempfile.TemporaryDirectory() as tmp:
            self.addCleanup(core.set_active_run, core._active_run)
            with mock.patch.object(run_module, "RUNS", Path(tmp)):
                run_dir = make_run(Path(tmp) / "example")
                (run_dir / "critical-nets.json").write_text('{"nets": {}}', encoding="utf-8")
                calls = []
                base_facts = {"tracks": [], "footprints": [], "vias": [], "zones": [], "nets": ["A"]}

                def fake_run_cmd(cmd, **_kw):
                    s = [str(c) for c in cmd]
                    calls.append(s)
                    if "prepare" in s:
                        Path(s[s.index("--dsn") + 1]).write_text(dsn_text, encoding="utf-8")
                        Path(s[s.index("--locks") + 1]).write_text(
                            '{"holes": {"minimum": 0.2, "keepouts": [], "pins": []}}', encoding="utf-8")
                    elif "-de" in s:
                        Path(s[s.index("-do") + 1]).write_text("(session b.ses)", encoding="utf-8")
                    return 0, "{}", "", 0.1

                with mock.patch.multiple(routing, run_cmd=fake_run_cmd,
                                         board_facts=lambda _p, _o: dict(base_facts),
                                         evaluate_candidate=lambda *a, **k: {"integrity": {"ok": True}}), \
                        mock.patch.object(sys, "stdout", io.TextIOWrapper(io.BytesIO(), encoding="utf-8")), \
                        mock.patch.object(sys, "stderr", io.StringIO()):
                    req = self.request()
                    req.update(operation="stage.route", parameters={"label": "nf", "no_fanout": True})
                    self.assertEqual(dispatch.execute_request(job_schema.validate_request(req), run_dir=run_dir), 0)
                    req_default = self.request()
                    req_default.update(operation="stage.route", parameters={"label": "df"})
                    self.assertEqual(dispatch.execute_request(job_schema.validate_request(req_default), run_dir=run_dir), 0)

                fr_cmds = [c for c in calls if "-de" in c]
                self.assertIn("--router.fanout.enabled=false", fr_cmds[0])
                self.assertFalse(any(arg.startswith("--router.fanout.enabled=") for arg in fr_cmds[1]))

                bad_grid = self.request()
                bad_grid.update(operation="stage.route", parameters={
                    "label": "g1", "engine": "grid", "jobs": "scratch/j.json", "no_fanout": True})
                with self.assertRaises(ValueError):
                    job_schema.validate_request(bad_grid)
                err = io.StringIO()
                with mock.patch.object(sys, "stderr", err), self.assertRaises(SystemExit):
                    cli.main(["route", str(run_dir), "--engine", "grid", "--jobs", "scratch/j.json", "--no-fanout"])
                self.assertIn("--no-fanout", err.getvalue())


if __name__ == "__main__":
    unittest.main()
