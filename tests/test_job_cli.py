"""Restricted CLI discovery, advisory inspection, input pinning and worker evidence."""
import io
import json
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from jsonschema import Draft202012Validator
from test_lifecycle import Base, Capture, kai
from kai import core, dispatch, job_runtime, job_schema, jobs, lifecycle
from kai.job_inputs import digest


class DiscoveryTest(unittest.TestCase):
    def test_examples_cover_only_the_existing_typed_actions(self):
        rc, catalog, _ = kai("job", "schema")
        self.assertEqual(rc, 0)
        entries = catalog["operations"]
        self.assertEqual({e["effect"] for e in entries}, {"read", "report", "copy", "lifecycle"})
        self.assertEqual({e["operation"] for e in entries}, dispatch.ACTIONS.keys())
        self.assertEqual(len(entries), 27)
        for entry in entries:
            name = entry["operation"]
            with self.subTest(name=name):
                detail = jobs.catalog(name)
                schema = detail["request_schema"]
                Draft202012Validator.check_schema(schema)
                Draft202012Validator(schema).validate(detail["example"])
                request = job_schema.validate_request(detail["example"])
                params = request["parameters"]
                if name == "stage.place":  # materialized by the worker, not by schema inspection
                    params["spec"] = "placement.json"
                dispatch.ACTIONS[name].build_args(params, Path("demo"), 600)
        for name in ("stage.apply", "accept", "source-apply", "gate", "pcb.script", "close", "optimize"):
            self.assertEqual(kai("job", "schema", name)[0], 2)

    def test_rejects_untrusted_json_before_submitting(self):
        req = jobs.catalog("run.status")["example"]
        with mock.patch.object(job_runtime, "submit") as submit:
            for value in [b'{"operation":"a","operation":"b"}', b'{"a":{"b":0,"b":1}}',
                          b'{"a":NaN}', b'{"a":1e400}', b'\xff', br'{"a":"\ud800"}',
                          b'[]', b'{}{}', b'[' * 2000, json.dumps({**req, "cwd": "."}).encode()]:
                with self.subTest(value=value[:40]), mock.patch.object(sys, "stdin", io.BytesIO(value)):
                    rc, result, _ = kai("job", "submit", "--request", "-")
                    self.assertEqual(rc, 2)
                    self.assertIn("error", result)
            with mock.patch.object(jobs, "MAX_REQUEST_BYTES", 16), mock.patch.object(
                    sys, "stdin", io.StringIO(json.dumps(req))):
                self.assertIn("exceeds", kai("job", "submit", "--request", "-")[1]["error"])
            self.assertEqual(kai("job", "submit", "--request", "//invalid/test.json")[0], 2)
            submit.assert_not_called()


class CliJobTest(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(core, "RUNS", self.runs))
        self.enterContext(mock.patch.object(core, "DATA_ROOT", self.root))

    def inspect(self, request, code=0):
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(request))):
            rc, result, err = kai("job", "validate", "--request", "-")
        self.assertEqual(rc, code, (result, err))
        return result

    def test_route_summary_obeys_the_derived_edit_check(self):
        from kai.job_assessment import Assessment
        from kai.run import Run
        run = Run(self.new_run())
        op = mock.Mock(root=run.path, identity="trial", directory=run.path / "scratch")
        op.artifact.side_effect = lambda path: str(path)
        op.publish_artifact.side_effect = lambda path, payload: json.loads(payload)
        assessment = Assessment(op, {"operation": "stage.route", "parameters": {}})
        data = {"id": "001-grid-trial", "route": {"ok": True}, "evaluation": {"integrity": {"ok": True}},
                "source_revision": {"selector": "edit:a"}, "derived_edit": "route-b", "derived_edit_status": "checked"}
        folder = run.path / "candidates" / data["id"] / "project"
        core.write_bytes(folder / run.project_files()["pcb"].relative_to(run.tree()), b"candidate")
        for blockers, expected in [(["outline changed"], "blocked"), (None, "blocked"), ([], "needs_review")]:
            with self.subTest(blockers=blockers):
                data["derived_edit_check"] = ({"acceptance": {"blocking": blockers}, "drc": {}}
                                              if blockers is not None else {})
                assessment.observe(data)
                result = assessment.publish(0)
                self.assertEqual(result["adoption"], expected)
                if blockers is None:
                    self.assertEqual(result["coverage"], "partial")
                else:
                    self.assertEqual(result["findings"]["blocking_count"], len(blockers))

    def test_inspection_does_not_reserve_or_create_a_run_or_submit(self):
        req = jobs.catalog("run.start")["example"]
        req["parameters"]["source"] = str(self.pro)
        with mock.patch.object(lifecycle, "reserve_start") as reserve:
            data = self.inspect(req)
            self.assertEqual(data["run_kind"], "project")
            self.assertFalse(data["reserved"])
            reserve.assert_not_called()
            self.assertFalse(self.runs.exists())
        file = self.root / "req.json"
        file.write_text(json.dumps(req), encoding="utf-8")
        rc, result, _ = kai("job", "validate", "--request", file)
        self.assertEqual(rc, 0)
        with mock.patch.object(sys, "stdin", io.BytesIO(file.read_bytes())), mock.patch.object(
                job_runtime, "submit", return_value={"accepted": True}) as submit:
            self.assertEqual(kai("job", "submit", "--request", "-")[0], 0)
            submit.assert_called_once_with(result["normalized_request"])
        self.assertFalse(self.runs.exists())

    def test_run_kind_restrictions_busy_and_request_semantics(self):
        run = self.new_run()
        req = dict(jobs.catalog("check.libcheck")["example"], run_id=run.name)
        self.inspect(req, 2)
        req = dict(jobs.catalog("stage.fillet")["example"], run_id=run.name)
        with lifecycle.run_lock(run, "test"):
            self.assertIn("busy", self.inspect(req, 2)["error"])
        req["parameters"]["radius"] = 0.01
        self.assertIn("min_radius", self.inspect(req, 2)["error"])
        self.assertFalse((run / "scratch/jobs").exists())

    def test_validate_stage_and_bind_copy_then_refuse_stale_inputs(self):
        run = self.new_run()
        req = dict(jobs.catalog("stage.place")["example"], run_id=run.name)
        before = set(run.rglob("*"))
        data = self.inspect(req)
        self.assertEqual(set(run.rglob("*")), before)
        bound = data["bound_request"]
        self.assertEqual(self.inspect(bound)["normalized_request"], bound)
        self.assertEqual(job_schema.validate_request(bound), bound)
        with self.assertRaises(ValueError):
            job_schema.validate_request({**bound, "schema": job_schema.SCHEMA})
        with self.assertRaises(ValueError):
            job_schema.validate_request({**bound, "operation": "run.status", "parameters": {}})
        job = run / "scratch/jobs" / req["request_id"]
        job.mkdir(parents=True)
        prepared = job_runtime._preflight(bound, run, job)
        self.assertEqual(core.read_json(Path(prepared["parameters"]["spec"])), {"R1": [10, 15, 90, "F"]})
        for path in [next((run / "work").rglob("*.kicad_sch")), next((run / "work").rglob("*.kicad_pcb")),
                     next((run / "work").rglob("*.kicad_pro")), run / "critical-nets.json"]:
            with self.subTest(path=path):
                old = path.read_bytes() if path.exists() else None
                path.write_bytes(b"{}" if old is None else old + b"\n")
                with self.assertRaisesRegex(ValueError, "stale_input"):
                    job_runtime._preflight(bound, run, job)
                if old is not None:
                    path.write_bytes(old)

    def test_spec_policy_and_parameters_cannot_drift(self):
        run = self.new_run()
        spec = run / "scratch/spec.json"
        spec.write_text("{}", encoding="utf-8")
        req = dict(jobs.catalog("stage.build")["example"], run_id=run.name)
        bound = self.inspect(req)["bound_request"]
        spec.write_text('{"changed":true}', encoding="utf-8")
        self.assertIn("stale_input", self.inspect(bound, 2)["error"])
        spec.write_text("{}", encoding="utf-8")
        self.assertIn("stale_input", self.inspect(dict(bound, parameters={**bound["parameters"], "label": "other"}),
                                                  2)["error"])
        meta = core.read_json(run / "run.json")
        meta["profile"]["context_skip_refs"] = ["R1"]
        core.write_json(run / "run.json", meta)
        self.assertIn("stale_input", self.inspect(bound, 2)["error"])

    def test_bound_prepare_real_worker_and_idempotent_resubmission(self):
        run = self.new_run()
        req = dict(jobs.catalog("stage.prepare")["example"], run_id=run.name)
        bound = self.inspect(req)["bound_request"]
        job_id = req["request_id"]
        try:
            with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(bound))):
                rc, receipt, err = kai("job", "submit", "--request", "-")
                self.assertEqual(rc, 0, (receipt, err))
            result = job_runtime.wait_terminal(run.name, job_id, timeout=20)
            self.assertEqual(result["state"], "completed", result)
            self.assertEqual(result["assessment"]["expected_inputs"], bound["expected_inputs"])
            self.assertEqual(result["assessment"]["adoption"], "not_evaluated")
            self.assertEqual(job_runtime.submit(bound)["job_id"], job_id)
        finally:
            job_runtime.wait_supervisor(jobs.status(run.name, job_id), timeout=10)

    def test_large_output_has_a_verified_assessment_independent_of_logs(self):
        run = self.new_run()
        request = job_schema.validate_request(dict(jobs.catalog("check.erc")["example"], run_id=run.name))
        jid = request["request_id"]
        directory = run / "scratch/jobs" / jid
        directory.mkdir(parents=True)
        state = {"schema": "kai.job/1", "run_id": run.name, "job_id": jid, "operation": "check.erc",
                 "operation_receipt": "operation.json", "request_sha256": digest(request), "state": "running",
                 "deadline_at": time.time() + 10}
        core.write_json(directory / "status.json", state)
        core.write_json(directory / "request.json", request)
        core.write_json(directory / "pins.json", {"workbench": str(core.WORKBENCH.resolve()),
                        "data_root": str(core.DATA_ROOT.resolve()), "interpreter": str(core.VENV_PY)})
        report = run / "reports/erc-work.json"
        core.write_json(report, {"by_severity": {"error": 3}})

        def execute(*args, **kwargs):
            core.print_json({"report": str(report), "by_severity": {"error": 3}, "details": "x" * 1_100_000})
            return 0

        with mock.patch.object(dispatch, "execute_request", execute), redirect_stderr(Capture()), (
                directory / "stdout.log").open("w", encoding="utf-8") as out, redirect_stdout(out), (
                mock.patch.multiple(core, KICAD_CONFIG_HOME=None, KICAD_CACHE_HOME=None)):
            self.assertEqual(job_runtime.execute(run.name, jid), 0)
        job_runtime._finish(directory, state, "completed", 0)
        result = jobs.status(run.name, jid)
        self.assertIsNone(result["result"]["command_output"])
        self.assertIn("assessment", {a["kind"] for a in result["result"]["artifacts"]})
        self.assertEqual(result["assessment"]["findings"]["by_severity"]["error"], 3)
        self.assertEqual(result["assessment"]["adoption"], "not_evaluated")
        self.assertEqual(result["assessment"]["evidence"][0]["sha256"], core.sha256_file(report))
        report.write_text("{}", encoding="utf-8")
        self.assertIn("assessment_error", jobs.status(run.name, jid))
        self.assertNotIn("assessment", jobs.status(run.name, jid))
        self.assertIn("assessment_error", jobs.list_jobs(run.name)["jobs"][0])
        job_runtime._finish(directory, state, "completed", 0)
        self.assertEqual(core.read_json(directory / "status.json")["state"], "recovery_required")
