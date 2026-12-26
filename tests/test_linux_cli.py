"""Linux command boundaries. No installed KiCad, host credentials or user project needed."""
import io
import json
import os
import select
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import cli, core, job_process, job_runtime, job_worker, jobs, portable, run, source_apply
from kai.platform_support import kicad_10_0
from pcb_fixture_support import make_run


def invoke(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(["--json", *args])
    result = json.loads(out.getvalue())
    assert result["exit_code"] == code
    return result


@unittest.skipUnless(sys.platform == "linux", "Linux command boundary")
class LinuxCommands(unittest.TestCase):
    def test_refusal_precedes_state_access_even_with_a_legacy_override(self):
        for args in (
            ("source-apply", "r", "p/a", "--approval", "test"),
            ("source-apply", "r", "p/a", "--approval", "test", "--dry-run"),
            ("job", "submit", "--request", "-"), ("job", "cancel", "r", "a" * 32),
            ("job", "list", "r"), ("job", "status", "r", "a" * 32),
            ("integrate", "install", "path"), ("integrate", "uninstall", "path"),
            ("route", "r", "--engine", "grid", "--jobs", "scratch/jobs.json"),
            ("pcb", "geodesic", "r", "--geometry", "g", "--queries", "q", "--backend", "native"),
        ):
            with self.subTest(args=args), mock.patch.dict(os.environ, {"KAI_ALLOW_UNSUPPORTED_PLATFORM": "1"}), \
                    mock.patch.object(core, "PORTABLE", core.WORKBENCH), mock.patch.object(portable, "prepare") as prep, \
                    mock.patch.object(cli.Run, "resolve") as resolve, mock.patch.object(cli, "run_lock") as lock, \
                    mock.patch.object(jobs, "load_document") as load, mock.patch.object(core, "run_cmd") as launch:
                result = invoke(*args)
                self.assertEqual(result["execution"], "refused", result)
                self.assertEqual(result["error"]["type"], "refused")
                self.assertIn("Windows", result["error"]["message"])
                for call in (prep, resolve, lock, load, launch):
                    call.assert_not_called()

    def test_worker_and_runtime_cannot_create_or_update_state(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(job_runtime, "_job_dir") as lookup:
            for mode in ("--execute", "--supervise"):
                argv = ["worker", mode, "r", "a" * 32, str(core.WORKBENCH), root]
                with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ), \
                        redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
                    job_worker.main()
                self.assertEqual(stop.exception.code, 2)
            for call in (job_runtime.cancel, job_runtime.supervise, job_runtime.execute):
                with self.assertRaisesRegex(ValueError, "Windows Job Object"):
                    call("r", "a" * 32)
            with self.assertRaisesRegex(ValueError, "Windows Job Object"):
                job_runtime.submit({})
            lookup.assert_not_called()
            with self.assertRaisesRegex(ValueError, "Windows"):
                source_apply.execute_apply(mock.Mock(path=Path(root)), {})
            self.assertEqual(list(Path(root).iterdir()), [])

    def test_schema_and_validation_need_neither_a_worker_nor_kicad(self):
        with mock.patch.object(core, "run_cmd") as launch, mock.patch.object(job_runtime, "submit") as submit:
            result = invoke("job", "schema", "run.start")
            self.assertEqual(result["execution"], "completed")
            with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(result["data"]["example"]))):
                validation = invoke("job", "validate", "--request", "-")
            self.assertEqual(validation["execution"], "completed", validation)
            self.assertFalse(validation["data"]["reserved"])
            launch.assert_not_called()
            submit.assert_not_called()

    def test_checks_refuse_missing_wrong_or_timed_out_kicad(self):
        for cmd in ("erc", "netlist", "drc"):
            for response in ((0, "9.0.2", "", 0), (0, "10.1.1", "", 0), (124, "", "", 60),
                             FileNotFoundError("no CLI")):
                with self.subTest(cmd=cmd, response=response), tempfile.TemporaryDirectory() as folder, \
                        mock.patch.object(core, "run_cmd", side_effect=[response]) as launch, \
                        mock.patch.object(run, "RUNS", Path(folder)), mock.patch.object(core, "_active_run", None):
                    path = make_run(Path(folder) / "r")
                    before = sorted(path.rglob("*"))
                    result = invoke(cmd, str(path))
                    self.assertEqual(result["execution"], "refused", result)
                    self.assertIn("10.0.x", result["error"]["message"])
                    launch.assert_called_once_with([core.KICAD_CLI, "version"], timeout=60)
                    self.assertEqual(sorted(path.rglob("*")), before)

    def test_native_build_refused_before_creating_output(self):
        from kai.pcb_native import build
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output"
            with mock.patch.object(core, "NATIVE_KERNELS", output / "kernels.json"), \
                    self.assertRaisesRegex(build.MsvcUnavailable, "Windows"):
                build.ensure("route")
            self.assertFalse(output.exists())

    def test_doctor_reports_unavailable_windows_features(self):
        data = invoke("doctor", "--quick")["data"]
        self.assertEqual(data["platform"], {"system": "linux", "durable_jobs": False,
                                           "source_apply": False, "native_kernels": False, "user_path": False})
        self.assertIn("job validate", data["linux_baseline_commands"])

    def test_supported_cli_patch_releases(self):
        for version in ("10.0.0", "10.0.9\n", "10.0.10+dfsg-1"):
            self.assertTrue(kicad_10_0(version))
        for version in (None, "", "9.0.0", "10.0", "10.1.0", "11.0.0", "bad\n10.0.0"):
            self.assertFalse(kicad_10_0(version))


@unittest.skipUnless(sys.platform == "linux" and hasattr(os, "pidfd_open"), "requires Linux pidfd support")
class LinuxSupervision(unittest.TestCase):
    def test_descendants_exit_on_timeout_cancel_and_normal_return(self):
        # A sleeping descendant inherits both file descriptors. Observe its exit via pidfd, never signal a PID.
        program = """
import os, pathlib, subprocess, sys, time
descendant = subprocess.Popen([sys.executable, "-S", "-c", "import time; time.sleep(30)"])
pathlib.Path("pid.tmp").write_text(str(descendant.pid))
os.replace("pid.tmp", "pid")
while not pathlib.Path("finish").exists():
    time.sleep(0.01)
"""
        for mode, code in (("timeout", 124), ("cancel", 130), ("normal", 0)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                handles = []

                def observe():
                    if not handles and (root / "pid").exists():
                        handles.append(os.pidfd_open(int((root / "pid").read_text())))
                        self.addCleanup(os.close, handles[0])
                        if mode == "normal":
                            (root / "finish").touch()
                    return bool(handles) and mode == "cancel"

                result = job_process.run_supervised(
                    [sys.executable, "-S", "-c", program], cwd=root, env=os.environ.copy(),
                    temp_dir=root, timeout=1.5 if mode == "timeout" else 5, cancel_check=observe)
                self.assertEqual(result.returncode, code, result)
                self.assertEqual(result.timed_out, mode == "timeout")
                self.assertEqual(result.cancelled, mode == "cancel")
                self.assertTrue(handles, result)
                self.assertEqual(select.select(handles, [], [], 2)[0], handles)
                self.assertFalse(list(root.glob("kai-proc-*")))
