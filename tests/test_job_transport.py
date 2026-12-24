"""Exercise the installed CLI job catalog on synthetic inputs.

Stop at the durable submit boundary: no designer files, host registration, network or KiCad.
"""
import io
import json
import sys
from unittest import mock

from jsonschema import Draft202012Validator
from test_lifecycle import Base, kai
from kai import core, job_schema, job_process, job_runtime, jobs


class JobTransportTest(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(core, "RUNS", self.runs))
        self.enterContext(mock.patch.object(core, "DATA_ROOT", self.root))

    @staticmethod
    def cli_submit(request):
        with mock.patch.object(sys, "stdin", io.BytesIO(json.dumps(request).encode("utf-8"))):
            return kai("job", "submit", "--request", "-")[:2]

    def test_all_advertised_v1_inputs_and_normalized_requests_match(self):
        seen = set()
        with mock.patch.object(job_runtime, "submit", return_value={"state": "accepted"}) as submit:
            for item in jobs.catalog()["operations"]:
                operation = item["operation"]
                with self.subTest(operation=operation):
                    self.assertNotIn(operation, seen)
                    seen.add(operation)
                    cli = jobs.catalog(operation)
                    variant = cli["request_schema"]["oneOf"][0]
                    req = cli["example"]
                    for key, field in variant["properties"]["parameters"]["properties"].items():
                        if "default" in field:
                            req["parameters"][key] = field["default"]
                    Draft202012Validator(cli["request_schema"]).validate(req)
                    submit.reset_mock()
                    self.assertEqual(self.cli_submit(req), (0, {"state": "accepted"}))
                    submit.assert_called_once_with(job_schema.validate_request(req))
                    self.assertIn("timeout_seconds", submit.call_args.args[0])
                    bad = {**req, "parameters": {**req["parameters"], "apply": True}}
                    self.assertEqual(self.cli_submit(bad)[0], 2)
                    submit.assert_called_once()
        self.assertEqual(seen, {item["operation"] for item in jobs.catalog()["operations"]})
        self.assertFalse(self.runs.exists())

    def test_semantic_refusals_and_bound_copy_submission(self):
        run = self.new_run()
        with mock.patch.object(job_runtime, "submit", return_value={"state": "accepted"}) as submit:
            for operation, change in (("stage.place", {"label": "CON"}),
                                      ("stage.fillet", {"radius": 0.01}),
                                      ("pcb.query", {"window": [0, 2, 1, 1]}),
                                      ("pcb.dump", {"board": {"kind": "scratch", "ref": "work/p.kicad_pcb"}})):
                req = jobs.catalog(operation)["example"]
                req["parameters"].update(change)
                with self.subTest(operation=operation):
                    self.assertEqual(self.cli_submit(req)[0], 2)
            req = dict(jobs.catalog("stage.prepare")["example"], run_id=run.name)
            bound = job_runtime.inspect_request(req)["bound_request"]
            submit.assert_not_called()
            self.assertEqual(self.cli_submit(bound), (0, {"state": "accepted"}))
            submit.assert_called_once_with(bound)

    def test_control_list_status_cancel_and_lost_supervisor_are_consistent(self):
        run = self.new_run()
        jid = "1" * 32
        directory = run / "scratch/jobs" / jid
        directory.mkdir(parents=True)
        status = {"schema": "kai.job/1", "run_id": run.name, "job_id": jid, "operation": "check.erc",
                  "state": "running", "supervisor": job_process.current_identity()}
        core.write_json(directory / "status.json", status)

        def control(action):
            positional = [] if action == "list" else [jid]
            rc, result, _ = kai("job", action, run.name, *positional)
            self.assertEqual(rc, 0)
            return result

        self.assertFalse(control("status")["cancel_requested"])
        self.assertTrue(control("cancel")["cancel_requested"])
        self.assertTrue(control("list")["jobs"][0]["cancel_requested"])
        core.write_json(directory / "status.json", dict(status, supervisor=None))
        self.assertEqual(control("status")["state"], "recovery_required")
        self.assertEqual(control("list")["jobs"][0]["state"], "recovery_required")
        self.assertEqual(kai("job", "cancel", run.name, jid)[0], 2)
