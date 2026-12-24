"""Durable job outcomes and owned process-tree cancellation, using only synthetic data."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from test_lifecycle import Base
from kai import core, job_runtime, job_schema, jobs, lifecycle


class DurableJobTest(Base):
    def test_zero_exit_without_terminal_operation_receipt_requires_recovery(self):
        from kai.job_runtime import _finish
        run = self.new_run()
        directory = run / "scratch" / "jobs" / ("7" * 32)
        directory.mkdir(parents=True)
        state = {"schema": "kai.job/1", "run_id": run.name, "job_id": "7" * 32,
                 "operation": "stage.build", "state": "running",
                 "operation_receipt": "operation.json"}
        _finish(directory, state, "completed", 0)
        persisted = core.read_json(directory / "status.json")
        self.assertEqual(persisted["state"], "recovery_required")
        self.assertFalse((directory / "result.json").exists())

    def test_invalid_start_leaves_no_run(self):
        import io
        from test_lifecycle import kai
        source = self.root / "README.md"
        source.write_text("not a KiCad project", encoding="utf-8")
        request = {"schema": "kai.job-request/1", "request_id": "1" * 32,
                   "operation": "run.start", "parameters": {"source": str(source)}}
        with mock.patch.object(core, "DATA_ROOT", self.root), mock.patch.object(core, "RUNS", self.runs), \
                mock.patch.object(sys, "stdin", io.BytesIO(json.dumps(request).encode())):
            self.assertEqual(kai("job", "submit", "--request", "-")[0], 2)
        self.assertFalse(self.runs.exists())

    def test_failed_initialization_retains_worker_exit_and_logs_as_failed(self):
        from kai.job_runtime import supervise
        from kai.job_schema import start_namespace
        request = job_schema.validate_request({
            "schema": "kai.job-request/1", "request_id": "2" * 32,
            "operation": "run.start", "parameters": {"source": str(self.pro)}})
        data_root = self.root / "data"
        runs = data_root / "runs"
        with mock.patch.object(core, "DATA_ROOT", data_root), mock.patch.object(core, "RUNS", runs), (
                mock.patch.object(lifecycle, "RUNS", runs)):
            reservation = lifecycle.reserve_start(start_namespace(request), request["request_id"])
            directory = runs / reservation["run_id"] / "scratch" / "jobs" / request["request_id"]
            core.write_json(directory / "request.json", request)
            core.write_json(directory / "pins.json", {
                "workbench": str(core.WORKBENCH.resolve()), "data_root": str(data_root.resolve()),
                "interpreter": str(core.VENV_PY)})
            core.write_json(directory / "status.json", {
                "schema": "kai.job/1", "run_id": reservation["run_id"], "job_id": request["request_id"],
                "operation": "run.start", "state": "accepted", "deadline_at": time.time() + 10,
                "supervisor": None, "child": None})
            self.pro.unlink()
            self.assertEqual(supervise(reservation["run_id"], request["request_id"]), 0)
            state = jobs.status(reservation["run_id"], request["request_id"])
        self.assertEqual(state["state"], "failed", state)
        self.assertEqual(state["result"]["exit_code"], 2)
        self.assertIn("2", state["result"]["error"])
        self.assertIn("not a KiCad project file", (directory / "stderr.log").read_text(encoding="utf-8"))
        self.assertTrue((directory / "stdout.log").is_file())
        self.assertFalse((runs / reservation["run_id"] / "run.json").exists())

    def test_a_record_being_replaced_is_read_again_and_a_link_stays_refused(self):
        folder = self.root / "record"
        folder.mkdir()
        job_runtime._write(folder, "status.json", {"n": 1})
        whole, answers = core.inside_unlinked, iter((False, False))
        with mock.patch.object(core, "inside_unlinked", lambda *a: next(answers, None) is None and whole(*a)):
            self.assertEqual(job_runtime._read(folder, "status.json"), {"n": 1})
        with mock.patch.object(core, "inside_unlinked", return_value=False), \
                self.assertRaisesRegex(ValueError, "unsafe job path"):
            job_runtime._read(folder, "status.json")

    def test_worker_dispatch_keeps_the_exact_run_when_another_id_contains_it(self):
        from kai.job_runtime import wait_terminal, wait_supervisor
        run = self.new_run()
        shutil.copytree(run, run.with_name(run.name + "-2"))
        job_id = "3" * 32
        request = {"schema": "kai.job-request/1", "request_id": job_id,
                   "run_id": run.name, "operation": "run.status", "parameters": {},
                   "timeout_seconds": 10}
        with mock.patch.object(core, "DATA_ROOT", self.root), mock.patch.object(core, "RUNS", self.runs):
            try:
                job_runtime.submit(request)
                state = wait_terminal(run.name, job_id, timeout=20)
                self.assertEqual(state["state"], "completed", state)
                self.assertEqual(state["result"]["command_output"]["run"], str(run))
            finally:
                state = jobs.cancel(run.name, job_id)
                wait_terminal(run.name, job_id, timeout=20)
                wait_supervisor(state, timeout=10)

    def test_concurrent_equivalent_submissions_publish_one_request_and_worker(self):
        from kai import job_process
        from kai.job_runtime import wait_terminal, wait_supervisor
        run = self.new_run()
        job_id = "4" * 32
        request = {"schema": "kai.job-request/1", "request_id": job_id,
                   "operation": "run.start", "parameters": {"source": str(self.pro)},
                   "timeout_seconds": 10}
        equivalent = {**request, "parameters": {**request["parameters"], "new": False}}
        publication_entered, release_publication, contender_progress = (
            threading.Event(), threading.Event(), threading.Event())
        threads = {}
        publish, api_factory = core._publish_new, job_process._api

        def paused_publish(path, *args, **kwargs):
            if Path(path).name == "request.json" and threading.get_ident() == threads.get("first"):
                publication_entered.set()
                if not release_publication.wait(10):
                    raise TimeoutError("test publisher was not released")
            return publish(path, *args, **kwargs)

        def observed_api():
            api = api_factory()
            wait = api.WaitForSingleObject
            def observed_wait(*args):
                if threading.get_ident() == threads.get("second"):
                    contender_progress.set()
                return wait(*args)
            api.WaitForSingleObject = observed_wait
            return api

        def submit(label, value):
            threads[label] = threading.get_ident()
            return job_runtime.submit(value)

        with mock.patch.object(core, "DATA_ROOT", self.root), mock.patch.object(core, "RUNS", self.runs), (
                mock.patch.object(core, "_publish_new", side_effect=paused_publish)), (
                mock.patch.object(job_process, "_api", side_effect=observed_api)), (
                mock.patch.object(job_process, "launch_detached", wraps=job_process.launch_detached)) as launch:
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    try:
                        first = pool.submit(submit, "first", request)
                        self.assertTrue(publication_entered.wait(10))
                        second = pool.submit(submit, "second", equivalent)
                        second.add_done_callback(lambda _: contender_progress.set())
                        self.assertTrue(contender_progress.wait(10))
                    finally:
                        release_publication.set()
                    receipts = [first.result(timeout=20), second.result(timeout=20)]
                self.assertEqual([(item["run_id"], item["job_id"]) for item in receipts],
                                 [(run.name, job_id), (run.name, job_id)])
                self.assertEqual(launch.call_count, 1)
                different = {**request, "parameters": {**request["parameters"], "new": True}}
                with self.assertRaisesRegex(ValueError, "different parameters"):
                    job_runtime.submit(different)
                self.assertEqual(wait_terminal(run.name, job_id, timeout=20)["state"], "completed")
            finally:
                release_publication.set()
                if (run / "scratch" / "jobs" / job_id / "status.json").exists():
                    state = jobs.cancel(run.name, job_id)
                    wait_terminal(run.name, job_id, timeout=20)
                    wait_supervisor(state, timeout=10)

    def test_submission_survives_client_and_retains_actual_command_result(self):
        run = self.new_run()
        request = {"schema": "kai.job-request/1", "request_id": "c" * 32,
                   "run_id": run.name, "operation": "run.status", "parameters": {},
                   "timeout_seconds": 10}
        with mock.patch.object(core, "DATA_ROOT", self.root), mock.patch.object(core, "RUNS", self.runs):
            receipt = job_runtime.submit(request)
            try:
                self.assertEqual(receipt["job_id"], "c" * 32)
                self.assertEqual(job_runtime.submit(request)["job_id"], receipt["job_id"])
                from kai.job_runtime import wait_terminal
                state = wait_terminal(run.name, receipt["job_id"], timeout=20)
                self.assertEqual(state["state"], "completed", state)
                self.assertEqual(state["result"]["exit_code"], 0)
                self.assertTrue((run / state["result"]["stdout_path"]).is_file())
                self.assertTrue((run / state["result"]["stderr_path"]).is_file())
                self.assertEqual(state["result"]["command_output"]["run"], str(run))
                altered = dict(request, operation="check.drc")
                with self.assertRaises(ValueError):
                    job_runtime.submit(altered)
            finally:
                state = jobs.cancel(run.name, receipt["job_id"])
                from kai.job_runtime import wait_terminal, wait_supervisor
                wait_terminal(run.name, receipt["job_id"], timeout=20)
                wait_supervisor(state, timeout=10)

    def test_pending_cancel_and_elapsed_deadline_prevent_command_dispatch(self):
        from kai.job_runtime import supervise
        from kai.job_process import current_identity
        run = self.new_run()
        with mock.patch.object(core, "RUNS", self.runs):
            for job_id, deadline, expected in (("d" * 32, time.time() + 20, "cancelled"),
                                               ("e" * 32, 0, "timed_out")):
                directory = run / "scratch" / "jobs" / job_id
                directory.mkdir(parents=True)
                request = job_schema.validate_request({
                    "schema": "kai.job-request/1", "request_id": job_id, "run_id": run.name,
                    "operation": "run.status", "parameters": {}})
                core.write_json(directory / "request.json", request)
                core.write_json(directory / "status.json", {
                    "schema": "kai.job/1", "run_id": run.name, "job_id": job_id,
                    "operation": "run.status", "state": "accepted", "deadline_at": deadline,
                    "supervisor": None, "child": None})
                core.write_json(directory / "launcher.json", current_identity())
                if expected == "cancelled":
                    self.assertTrue(jobs.cancel(run.name, job_id)["cancel_requested"])
                self.assertEqual(supervise(run.name, job_id), 0)
                result = jobs.status(run.name, job_id)
                self.assertEqual(result["state"], expected)
                self.assertIsNone(result["child"])
                self.assertIsNone(result["result"]["exit_code"])

    def test_interrupted_submission_does_not_stay_silently_accepted(self):
        run = self.new_run()
        job_id = "f" * 32
        directory = run / "scratch" / "jobs" / job_id
        directory.mkdir(parents=True)
        core.write_json(directory / "status.json", {
            "schema": "kai.job/1", "run_id": run.name, "job_id": job_id,
            "operation": "run.status", "state": "accepted", "deadline_at": time.time() + 10,
            "supervisor": None, "child": None})
        with mock.patch.object(core, "RUNS", self.runs):
            state = jobs.status(run.name, job_id)
            self.assertEqual(state["state"], "recovery_required")
            self.assertIsNone(state["child"])
            with self.assertRaises(ValueError):
                jobs.cancel(run.name, job_id)


class ProcessOwnershipTest(Base):
    def test_cancel_terminates_owned_descendants(self):
        from kai.job_process import OwnedProcessTree
        code = ("import subprocess,sys; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)']); "
                "print(p.pid,flush=True); import time; time.sleep(120)")
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as out, (
                self.root / "tree.stderr").open("wb") as err:
            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    with OwnedProcessTree([sys.executable, "-c", code], env=os.environ.copy(),
                                          cwd=self.root, stdout=out, stderr=err) as tree:
                        tree.resume()
                        descendant = int(pool.submit(reader.readline).result(timeout=10))
                        self.assertGreater(descendant, 0)
                        tree.terminate()
                        tree.wait_empty(10)
                        self.assertTrue(tree.empty())
                finally:
                    out.close()
