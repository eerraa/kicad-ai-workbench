"""Shared progress receipts use stderr and never reset an overall deadline."""
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import core, job_process, operation_context


class OperationContextTest(unittest.TestCase):
    def test_run_cmd_clamps_deadline_and_does_not_spawn_after_expiry(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(operation_context.time, "time", return_value=100), \
                mock.patch.object(operation_context.time, "monotonic", return_value=10) as clock, \
                mock.patch.object(core, "tool_env", return_value={}), \
                mock.patch.object(job_process, "run_supervised", return_value=job_process.SupervisedResult(
                    returncode=0, stdout=b"ok", stderr=b"", elapsed=0.01)) as spawn:
            with operation_context.operation_scope(Path(folder), "job", deadline_at=110):
                self.assertEqual(core.run_cmd(["tool"], timeout=600)[0], 0)
                self.assertEqual(spawn.call_args.kwargs["timeout"], 10)
                spawn.reset_mock()
                clock.return_value = 20
                code, _, error, _ = core.run_cmd(["tool"], timeout=600)
                self.assertEqual(code, 124)
                self.assertIn("TIMEOUT", error)
                spawn.assert_not_called()

    def test_stage_progress_is_stderr_and_receipt_identity_is_stable(self):
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(io.StringIO()) as err:
            root = Path(folder)
            with operation_context.operation_scope(root, "test") as (operation, owner):
                self.assertTrue(owner)
                operation.begin("extraction", per_stage_timeout_s=600)
                running = core.read_json(operation.path)
                self.assertIsNone(running["terminal"])
                operation.end()
                with operation_context.operation_scope(root, "nested") as (nested, nested_owner):
                    self.assertIs(nested, operation)
                    self.assertFalse(nested_owner)
                    nested.begin("publication")
                    nested.end()
                operation.finish()
            completed = core.read_json(operation.path)
            self.assertEqual(running["operation_id"], completed["operation_id"])
            self.assertEqual([stage["sequence"] for stage in completed["stages"]], [1, 2])
            self.assertEqual(completed["terminal"]["outcome"], "completed")
            self.assertEqual(out.getvalue(), "")
            self.assertIn("extraction: running", err.getvalue())
            self.assertIn("publication: completed", err.getvalue())
            self.assertIsNone(operation_context.current())

    def test_progress_does_not_extend_overall_deadline_or_direct_process_limits(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(operation_context.time, "time", return_value=100), \
                mock.patch.object(operation_context.time, "monotonic", return_value=10) as clock, \
                redirect_stderr(io.StringIO()):
            operation = operation_context.Operation(Path(folder), "job", deadline_at=110)
            self.assertEqual(operation.allowance(600), 10)
            clock.return_value = 14
            operation.begin("verification", per_stage_timeout_s=600)
            operation.end()
            self.assertEqual(operation.allowance(600), 6)
            self.assertEqual(core.read_json(operation.path)["deadline_at"], 110)
            clock.return_value = 20
            with self.assertRaises(TimeoutError):
                operation.allowance(600)
            direct = operation_context.Operation(Path(folder), "direct")
            self.assertEqual(direct.allowance(600), 600)
