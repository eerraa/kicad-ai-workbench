"""Phase 1 regression tests: supervised process trees, hang/headless guards, typed dispatch, and narrow backend."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import (  # noqa: E402
    board,
    cli,
    core,
    dispatch,
    edit,
    job_process,
    job_schema,
    kicad_backend,
    operation_context,
    pcb,
    pcb_build,
    pcb_io,
    pcb_snapshot,
    report,
    run as run_module,
    schematic,
)
from kai.kicad_backend import BackendResult, KiCadBackend, SwigSubprocessBackend, swig_runtime  # noqa: E402
from kai.pcb_contract import ContractError, DELTA_SCHEMA  # noqa: E402
from kai.run import Run  # noqa: E402
from pcb_fixture_support import make_run, uid  # noqa: E402


_SPAWN_GRANDCHILD_SCRIPT = (
    "import json, os, subprocess, sys, time\n"
    "gc = subprocess.Popen(\n"
    "    [sys.executable, '-S', '-c', 'import time; time.sleep(60)'],\n"
    "    stdout=sys.stdout,\n"
    "    stderr=sys.stderr,\n"
    ")\n"
    "tmp = sys.argv[1] + '.tmp'\n"
    "with open(tmp, 'w', encoding='utf-8') as fh:\n"
    "    json.dump({'child': os.getpid(), 'grandchild': gc.pid}, fh)\n"
    "os.replace(tmp, sys.argv[1])\n"
    "sys.stdout.write('spawned\\n')\n"
    "sys.stdout.flush()\n"
    "time.sleep(60)\n"
)


def _pid_is_dead(pid: int) -> bool:
    """Confirm a Windows process is dead via OpenProcess(SYNCHRONIZE) + WaitForSingleObject(..., 0)."""
    SYNCHRONIZE = 0x00100000
    WAIT_OBJECT_0 = 0x00000000
    WAIT_TIMEOUT = 0x00000102
    ERROR_INVALID_PARAMETER = 87

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        err = ctypes.get_last_error()
        if err == ERROR_INVALID_PARAMETER:
            return True
        raise ctypes.WinError(err)
    try:
        wait_rc = kernel32.WaitForSingleObject(handle, 0)
        if wait_rc == WAIT_OBJECT_0:
            return True
        if wait_rc == WAIT_TIMEOUT:
            return False
        raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(handle)


def _make_library_run(path: Path) -> Path:
    """Populate a minimal synthetic library run under a caller-owned temporary runs directory."""
    work = path / "work" / "lib"
    original = path / "original" / "lib"
    work.mkdir(parents=True)
    original.mkdir(parents=True)
    for folder in (work, original):
        (folder / "parts.kicad_sym").write_text('(kicad_symbol_lib (version 20241209) (generator "test"))\n',
                                                encoding="utf-8")
    (path / "scratch").mkdir()
    (path / "run.json").write_text(json.dumps({
        "kind": "library",
        "source_library": str(original),
        "copied_dirs": ["lib"],
    }), encoding="utf-8")
    return path


class _FakeKiCadBackend:
    """Complete KiCadBackend protocol double (simulates a future KiCad 11 IPC backend)."""

    name = "fake-kicad11-ipc"

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

    def provenance_tag(self) -> str:
        return f"kicad_backend={self.name}"

    def _ok(self, op: str, *args, payload=None, **kwargs) -> BackendResult:
        self.calls.append((op, args, kwargs))
        return BackendResult(0, "", "", 0.01, payload)

    def version(self, *, timeout=120, runner=None) -> BackendResult:
        self.calls.append(("version", (), {"timeout": timeout, "runner": runner}))
        return BackendResult(0, "11.0.0-fake-ipc\n", "", 0.01, None)

    def facts(self, board_path, out, *, timeout=600, runner=None) -> BackendResult:
        self.calls.append(("facts", (Path(board_path), Path(out)), {"timeout": timeout, "runner": runner}))
        data = {
            "schema": board.FACTS_SCHEMA,
            "board": str(board_path),
            "footprints": [],
            "tracks": [],
            "vias": [],
            "zones": [],
            "copper_layers": ["F.Cu", "B.Cu"],
            "nets": ["GND"],
            "has_board_outline": True,
            "min_clearance": 0.2,
            "min_hole_clearance": 0.25,
        }
        core.write_json(Path(out), data)
        return BackendResult(0, json.dumps(data) + "\n", "", 0.01, data)

    def sync_meta(self, board_path, out, *, timeout=600, runner=None) -> BackendResult:
        self.calls.append(("sync_meta", (Path(board_path), Path(out)), {"timeout": timeout, "runner": runner}))
        data = {"schema": "kai.pcb-sync-meta/1", "kicad_version": "11.0.0-fake-ipc", "footprints": []}
        core.write_json(Path(out), data)
        return BackendResult(0, json.dumps(data) + "\n", "", 0.01, data)

    def check_footprint_aliases(self, board_path, spec, out, *, cwd=None, env=None, timeout=600,
                                log=None, runner=None) -> BackendResult:
        self.calls.append(("check_footprint_aliases", (Path(board_path), Path(spec), Path(out)),
                           {"cwd": cwd, "env": env, "timeout": timeout, "log": log, "runner": runner}))
        data = {"schema": "kai.fp-alias-check/1", "results": []}
        core.write_json(Path(out), data)
        return BackendResult(0, json.dumps(data) + "\n", "", 0.01, data)

    def template_pads(self, board_path, spec, out, *, timeout=600, log=None, runner=None) -> BackendResult:
        return self._ok("template_pads", board_path, spec, out, timeout=timeout, log=log, runner=runner)

    def extract_geometry(self, board_path, request, out, *, cwd=None, env=None, timeout=600,
                         log=None, runner=None) -> BackendResult:
        return self._ok("extract_geometry", board_path, request, out,
                        cwd=cwd, env=env, timeout=timeout, log=log, runner=runner)

    def extract_paste(self, board_path, out, *, cwd=None, env=None, timeout=600, runner=None) -> BackendResult:
        return self._ok("extract_paste", board_path, out, cwd=cwd, env=env, timeout=timeout, runner=runner)

    def apply_delta(self, board_path, source, request, out, geometry, result, *, meta_out=None,
                    cwd=None, env=None, timeout=600, log=None, runner=None) -> BackendResult:
        return self._ok("apply_delta", board_path, source, request, out, geometry, result,
                        meta_out=meta_out, cwd=cwd, env=env, timeout=timeout, log=log, runner=runner)

    def eval_rules(self, board_path, request, out, *, cwd=None, env=None, timeout=600,
                   log=None, runner=None) -> BackendResult:
        return self._ok("eval_rules", board_path, request, out,
                        cwd=cwd, env=env, timeout=timeout, log=log, runner=runner)

    def prepare_dsn(self, board_path, out_board, dsn, locks, *, ripup_nets="", lock_others=False,
                    timeout=600, log=None, runner=None) -> BackendResult:
        return self._ok("prepare_dsn", board_path, out_board, dsn, locks,
                        ripup_nets=ripup_nets, lock_others=lock_others, timeout=timeout, log=log, runner=runner)

    def import_ses(self, board_path, ses, out, *, locks=None, strip_new_copper_nets_file=None,
                   timeout=600, log=None, runner=None) -> BackendResult:
        return self._ok("import_ses", board_path, ses, out, locks=locks,
                        strip_new_copper_nets_file=strip_new_copper_nets_file,
                        timeout=timeout, log=log, runner=runner)

    def place(self, board_path, spec, out, *, timeout=600, log=None, runner=None) -> BackendResult:
        return self._ok("place", board_path, spec, out, timeout=timeout, log=log, runner=runner)

    def set_clearances(self, board_path, spec, out, *, timeout=600, log=None, runner=None) -> BackendResult:
        return self._ok("set_clearances", board_path, spec, out, timeout=timeout, log=log, runner=runner)

    def strip(self, board_path, out, *, timeout=600, log=None, runner=None) -> BackendResult:
        return self._ok("strip", board_path, out, timeout=timeout, log=log, runner=runner)

    def remove_items(self, board_path, out, uuids, protect, *, timeout=600, log=None,
                     runner=None) -> BackendResult:
        return self._ok("remove_items", board_path, out, uuids, protect,
                        timeout=timeout, log=log, runner=runner)

    def fillet(self, board_path, out, radius, min_radius, *, skip_nets=None, keep_sharp=None,
               angle=None, timeout=600, log=None, runner=None) -> BackendResult:
        return self._ok("fillet", board_path, out, radius, min_radius, skip_nets=skip_nets,
                        keep_sharp=keep_sharp, angle=angle, timeout=timeout, log=log, runner=runner)

    def run_script(self, board_path, script, out, *, cwd=None, env=None, timeout=600,
                   log=None, runner=None) -> BackendResult:
        return self._ok("run_script", board_path, script, out,
                        cwd=cwd, env=env, timeout=timeout, log=log, runner=runner)


class SupervisedTimeoutAndCancelTest(unittest.TestCase):
    """Items 1 & 2: Job Object timeout kill, grandchild cleanup, and cancellation propagation."""

    @unittest.skipUnless(os.name == "nt", "Windows Job Object process-tree tests require Windows")
    def test_timeout_force_kills_child_and_grandchild_without_pipe_hang(self):
        with tempfile.TemporaryDirectory() as folder:
            pid_file = Path(folder) / "pids.json"
            rc, _out, err, elapsed = core.run_cmd(
                [sys.executable, "-S", "-c", _SPAWN_GRANDCHILD_SCRIPT, str(pid_file)],
                timeout=1.2,
            )
            self.assertEqual(rc, 124)
            self.assertIn("[kai] TIMEOUT", err)
            self.assertLess(elapsed, 6.0)
            self.assertTrue(pid_file.exists(), "child did not write PID file before 1.2s timeout")
            pids = json.loads(pid_file.read_text(encoding="utf-8"))
            self.assertTrue(_pid_is_dead(pids["child"]), f"child PID {pids['child']} still alive")
            self.assertTrue(_pid_is_dead(pids["grandchild"]), f"grandchild PID {pids['grandchild']} still alive")

    def test_run_cmd_enforces_default_finite_timeout_when_none(self):
        fake_res = job_process.SupervisedResult(returncode=0, stdout=b"ok", stderr=b"", elapsed=0.01)
        with mock.patch.object(core, "tool_env", return_value={}), \
                mock.patch.object(job_process, "run_supervised", return_value=fake_res) as supervised:
            rc, out, _err, _elapsed = core.run_cmd(["dummy-tool"], timeout=None)
        self.assertEqual(rc, 0)
        self.assertEqual(out, "ok")
        supervised.assert_called_once()
        self.assertEqual(supervised.call_args.kwargs["timeout"], core.DEFAULT_CMD_TIMEOUT_S)
        self.assertGreater(core.DEFAULT_CMD_TIMEOUT_S, 0)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object process-tree tests require Windows")
    def test_cancel_check_kills_child_and_grandchild_mid_flight(self):
        with tempfile.TemporaryDirectory() as folder:
            pid_file = Path(folder) / "pids.json"
            rc, _out, err, elapsed = core.run_cmd(
                [sys.executable, "-S", "-c", _SPAWN_GRANDCHILD_SCRIPT, str(pid_file)],
                timeout=30,
                cancel_check=pid_file.exists,
            )
            self.assertEqual(rc, 130)
            self.assertIn("[kai] CANCELLED", err)
            self.assertLess(elapsed, 5.0)
            self.assertTrue(pid_file.exists(), "expected grandchild PID file before cancel triggered")
            pids = json.loads(pid_file.read_text(encoding="utf-8"))
            self.assertTrue(_pid_is_dead(pids["child"]), f"child PID {pids['child']} still alive")
            self.assertTrue(_pid_is_dead(pids["grandchild"]), f"grandchild PID {pids['grandchild']} still alive")

    def test_operation_scope_propagates_prespawn_cancellation(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(job_process, "run_supervised") as supervised:
            with operation_context.operation_scope(Path(folder), "pre-cancel", cancel_check=lambda: True):
                rc, out, err, _elapsed = core.run_cmd([sys.executable, "-S", "-c", "print('never')"], timeout=30)
        self.assertEqual(rc, 130)
        self.assertEqual(out, "")
        self.assertIn("[kai] CANCELLED", err)
        supervised.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows Job Object process-tree tests require Windows")
    def test_operation_scope_propagates_midflight_cancellation(self):
        with tempfile.TemporaryDirectory() as folder:
            pid_file = Path(folder) / "pids.json"
            with operation_context.operation_scope(Path(folder), "mid-cancel", cancel_check=pid_file.exists):
                rc, _out, err, elapsed = core.run_cmd(
                    [sys.executable, "-S", "-c", _SPAWN_GRANDCHILD_SCRIPT, str(pid_file)],
                    timeout=30,
                )
            self.assertEqual(rc, 130)
            self.assertIn("[kai] CANCELLED", err)
            self.assertLess(elapsed, 5.0)
            self.assertTrue(pid_file.exists())
            pids = json.loads(pid_file.read_text(encoding="utf-8"))
            self.assertTrue(_pid_is_dead(pids["child"]), f"child PID {pids['child']} still alive")
            self.assertTrue(_pid_is_dead(pids["grandchild"]), f"grandchild PID {pids['grandchild']} still alive")


class HangBlockingAndHeadlessGuardsTest(unittest.TestCase):
    """Item 3: EOF stdin, tool_env isolation, SWIG runtime guards, and live KiCad headless smoke test."""

    def test_child_stdin_read_receives_immediate_eof(self):
        rc, out, err, elapsed = core.run_cmd(
            [sys.executable, "-S", "-c", "import sys; print(repr(sys.stdin.read()))"],
            timeout=5,
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "''")
        self.assertLess(elapsed, 5.0)

    def test_tool_env_sets_wx_guard_and_isolates_config_cache_and_temp(self):
        self.addCleanup(core.set_active_run, core._active_run)
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WXSUPPRESS_SIZER_FLAGS_CHECK", None)
            run_dir = Path(folder) / "run-env"
            run_dir.mkdir()
            core.set_active_run(run_dir)
            env = core.tool_env()
        self.assertEqual(env["WXSUPPRESS_SIZER_FLAGS_CHECK"], "1")
        self.assertEqual(env["KICAD_CONFIG_HOME"], str(core.KICAD_CONFIG_HOME))
        self.assertEqual(env["KICAD_CACHE_HOME"], str(core.KICAD_CACHE_HOME))
        expected_tmp = str(run_dir / "tmp")
        self.assertEqual(env["TEMP"], expected_tmp)
        self.assertEqual(env["TMP"], expected_tmp)
        self.assertEqual(env["TMPDIR"], expected_tmp)

    def test_via_width_requires_explicit_layer_and_supports_blind_buried_vias(self):
        seen_layers: list[int] = []

        class BlindVia:
            def TopLayer(self):
                return 4  # In1.Cu (not F_Cu=0)

            def GetWidth(self, *args):
                if len(args) != 1:
                    raise AssertionError("zero-arg GetWidth() hangs KiCad 10 headless runs")
                seen_layers.append(args[0])
                return 600_000

        via = BlindVia()
        self.assertEqual(swig_runtime.via_width(via), 600_000)
        self.assertEqual(seen_layers, [4])

        self.assertEqual(swig_runtime.via_width(via, layer=6), 600_000)
        self.assertEqual(seen_layers, [4, 6])

        class LayerlessVia:
            def __init__(self):
                self.calls = []

            def GetWidth(self, *args):
                if len(args) != 1:
                    raise AssertionError("zero-arg GetWidth() must never be called")
                self.calls.append(args[0])
                return 450_000

        layerless = LayerlessVia()
        with self.assertRaises(ValueError):
            swig_runtime.via_width(layerless)
        self.assertEqual(layerless.calls, [])

        fake_pcbnew = types.SimpleNamespace(F_Cu=0)
        self.assertEqual(swig_runtime.via_width(layerless, pcbnew_mod=fake_pcbnew), 450_000)
        self.assertEqual(layerless.calls, [0])

        self.assertIsNone(swig_runtime.via_width(object()))

    def test_delete_item_uses_delete_and_never_remove_when_delete_exists(self):
        fake_board = mock.Mock(spec=["Delete", "Remove"])
        item = object()
        swig_runtime.delete_item(fake_board, item)
        fake_board.Delete.assert_called_once_with(item)
        fake_board.Remove.assert_not_called()

        legacy_board = mock.Mock(spec=["Remove"])
        swig_runtime.delete_item(legacy_board, item)
        legacy_board.Remove.assert_called_once_with(item)

    def test_save_board_defaults_to_skip_settings_true(self):
        fake_pcbnew = mock.Mock(spec=["SaveBoard"])
        fake_pcbnew.SaveBoard.return_value = True
        fake_board = object()
        ok = swig_runtime.save_board(fake_pcbnew, Path("board.kicad_pcb"), fake_board)
        self.assertTrue(ok)
        fake_pcbnew.SaveBoard.assert_called_once_with("board.kicad_pcb", fake_board, True)

        fake_pcbnew.SaveBoard.reset_mock()
        swig_runtime.save_board(fake_pcbnew, Path("board.kicad_pcb"), fake_board, skip_settings=False)
        fake_pcbnew.SaveBoard.assert_called_once_with("board.kicad_pcb", fake_board, False)

    def test_configure_headless_with_fake_wx_and_without_wx(self):
        fake_wx = types.ModuleType("wx")
        fake_wx.DisableAsserts = mock.Mock()
        fake_log = mock.Mock()
        fake_log.EnableLogging = mock.Mock()
        fake_wx.Log = fake_log

        with mock.patch.object(swig_runtime, "_HEADLESS_STATE", None), \
                mock.patch.dict(sys.modules, {"wx": fake_wx}), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WXSUPPRESS_SIZER_FLAGS_CHECK", None)
            state_with_wx = swig_runtime.configure_headless()
            self.assertEqual(os.environ.get("WXSUPPRESS_SIZER_FLAGS_CHECK"), "1")
        self.assertEqual(state_with_wx, {
            "wx_available": True,
            "asserts_disabled": True,
            "logging_disabled": True,
        })
        fake_wx.DisableAsserts.assert_called_once_with()
        fake_log.EnableLogging.assert_called_once_with(False)

        with mock.patch.object(swig_runtime, "_HEADLESS_STATE", None), \
                mock.patch.dict(sys.modules, {"wx": None}):
            state_without_wx = swig_runtime.configure_headless()
        self.assertEqual(state_without_wx, {
            "wx_available": False,
            "asserts_disabled": False,
            "logging_disabled": False,
        })

    @unittest.skipUnless(core.KICAD_PY.exists(), "KiCad 10 bundled Python is not installed")
    def test_live_kicad_version_and_headless_wx_configuration(self):
        self.addCleanup(kicad_backend.set_backend, None)
        kicad_backend.set_backend(None)
        res = kicad_backend.get_backend().version(timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(res.stdout.strip(), "expected non-empty KiCad version output")

        rc, out, err, _elapsed = core.run_cmd(
            [core.KICAD_PY, "-c",
             "import json; from kai.kicad_backend import swig_runtime; "
             "print(json.dumps(swig_runtime.configure_headless()))"],
            cwd=core.PACKAGE_ROOT.parent,
            env={"PYTHONPATH": str(core.PACKAGE_ROOT.parent)},
            timeout=60,
        )
        self.assertEqual(rc, 0, err)
        state = core.last_json(out)
        self.assertIsInstance(state, dict, out)
        self.assertEqual(set(state), {"wx_available", "asserts_disabled", "logging_disabled"})
        if state["wx_available"]:
            self.assertTrue(state["asserts_disabled"])
            self.assertTrue(state["logging_disabled"])


class TypedDispatchAlignmentTest(unittest.TestCase):
    """Item 4: CLI / job typed dispatch parity, direct handler invocation, and schema/kind validation."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        patch = mock.patch.object(run_module, "RUNS", self.root / "runs")
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(core.set_active_run, core._active_run)
        self.project_dir = make_run(self.root / "runs" / "proj-run")
        self.library_dir = _make_library_run(self.root / "runs" / "lib-run")

    def _req(self, operation: str, parameters: dict) -> dict:
        return {
            "schema": job_schema.SCHEMA,
            "request_id": "a" * 32,
            "run_id": "proj-run",
            "operation": operation,
            "parameters": parameters,
        }

    def test_dispatch_actions_and_job_schema_parameters_exact_parity(self):
        self.assertGreaterEqual(len(dispatch.ACTIONS), 25)
        self.assertEqual(set(dispatch.ACTIONS), set(job_schema.PARAMETERS))

    def test_execute_request_invokes_handlers_directly_without_cli_or_argv_roundtrip(self):
        with mock.patch.object(cli, "main") as cli_main, \
                mock.patch.object(report, "cmd_status", return_value=0) as cmd_status, \
                mock.patch.object(schematic, "cmd_erc", return_value=0) as cmd_erc, \
                mock.patch.object(pcb, "cmd_dump", return_value=0) as cmd_dump:
            rc_status = dispatch.execute_request(
                {"operation": "run.status", "parameters": {}},
                run_dir=self.project_dir,
            )
            rc_erc = dispatch.execute_request(
                {"operation": "check.erc", "parameters": {"target": "work", "refresh": True, "strict": True}},
                run_dir=self.project_dir,
            )
            rc_dump = dispatch.execute_request(
                {"operation": "pcb.dump", "parameters": {"fills": "both", "tolerance": 0.01}},
                run_dir=self.project_dir,
                timeout=123.0,
            )
            cli_main.assert_not_called()

        self.assertEqual((rc_status, rc_erc, rc_dump), (0, 0, 0))
        cmd_status.assert_called_once()
        cmd_erc.assert_called_once()
        erc_ns = cmd_erc.call_args.args[0]
        self.assertTrue(erc_ns.force)
        self.assertTrue(erc_ns.strict)
        cmd_dump.assert_called_once()
        dump_ns, dump_run = cmd_dump.call_args.args
        self.assertEqual(dump_ns.fills, "both")
        self.assertEqual(dump_ns.tolerance, 0.01)
        self.assertEqual(dump_ns.timeout, 123.0)
        self.assertEqual(dump_run.path, self.project_dir)

    def test_validate_request_window_fillet_radii_and_render_outline_kind(self):
        with self.assertRaisesRegex(ValueError, "window"):
            job_schema.validate_request(self._req(
                "pcb.query",
                {"geometry": "scratch/pcb/g.json", "window": [10, 0, 5, 10]},
            ))
        with self.assertRaisesRegex(ValueError, "window"):
            job_schema.validate_request(self._req(
                "pcb.render",
                {"geometry": "scratch/pcb/g.json", "window": [0, 10, 5, 5]},
            ))
        valid_query = job_schema.validate_request(self._req(
            "pcb.query",
            {"geometry": "scratch/pcb/g.json", "window": [0, 0, 5, 10]},
        ))
        self.assertEqual(valid_query["parameters"]["window"], [0, 0, 5, 10])

        with self.assertRaisesRegex(ValueError, "min_radius"):
            job_schema.validate_request(self._req(
                "stage.fillet",
                {"label": "f1", "radius": 0.2, "min_radius": 0.5},
            ))
        valid_fillet = job_schema.validate_request(self._req(
            "stage.fillet",
            {"label": "f1", "radius": 0.5, "min_radius": 0.2},
        ))
        self.assertEqual(valid_fillet["parameters"]["radius"], 0.5)
        self.assertEqual(valid_fillet["parameters"]["min_radius"], 0.2)

        valid_render = job_schema.validate_request(self._req(
            "pcb.render",
            {"geometry": "scratch/pcb/g.json", "kinds": ["outline", "tracks"]},
        ))
        self.assertIn("outline", valid_render["parameters"]["kinds"])

        with self.assertRaises(ValueError):
            job_schema.validate_request(self._req(
                "pcb.query",
                {"geometry": "scratch/pcb/g.json", "kinds": ["outline"]},
            ))

    def test_validate_run_kind_enforces_project_vs_library(self):
        proj = Run(self.project_dir)
        lib = Run(self.library_dir)

        dispatch.validate_run_kind(proj, "project", "check.erc")
        dispatch.validate_run_kind(lib, "library", "check.libcheck")
        for kind in ("any", "none"):
            dispatch.validate_run_kind(proj, kind, "run.status")
            dispatch.validate_run_kind(lib, kind, "run.status")

        with self.assertRaisesRegex(ValueError, "project run"):
            dispatch.validate_run_kind(lib, "project", "check.erc")
        with self.assertRaisesRegex(ValueError, "library run"):
            dispatch.validate_run_kind(proj, "library", "check.libcheck")

        with self.assertRaises(SystemExit):
            dispatch.validate_run_kind(lib, "project", "erc", use_die=True)
        with self.assertRaises(SystemExit):
            dispatch.validate_run_kind(proj, "library", "libcheck", use_die=True)

        with self.assertRaisesRegex(ValueError, "project run"):
            dispatch.execute_request({"operation": "check.erc", "parameters": {}}, run_dir=self.library_dir)
        with self.assertRaisesRegex(ValueError, "library run"):
            dispatch.execute_request({"operation": "check.libcheck", "parameters": {}}, run_dir=self.project_dir)


class BackendSwappabilityAndStaleHashTest(unittest.TestCase):
    """Item 5: Narrow KiCadBackend swappability and stale hash rejection before KiCad/mutation."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        patch = mock.patch.object(run_module, "RUNS", self.root / "runs")
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(core.set_active_run, core._active_run)
        self.addCleanup(kicad_backend.set_backend, None)
        run_path = make_run(self.root / "runs" / "fixture")
        meta = json.loads((run_path / "run.json").read_text(encoding="utf-8"))
        meta.setdefault("accepted", [])
        (run_path / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        self.fixture_run = Run(run_path)

    def test_set_backend_swaps_board_facts_restores_default_and_rejects_invalid(self):
        fake = _FakeKiCadBackend()
        self.assertIsInstance(fake, KiCadBackend)

        self.assertIs(kicad_backend.set_backend(fake), fake)
        self.assertIs(kicad_backend.get_backend(), fake)

        pcb_path = self.fixture_run.project_files()["pcb"]
        out_path = self.fixture_run.path / "scratch" / "facts-fake.json"
        with mock.patch.object(core, "run_cmd", side_effect=AssertionError("SWIG subprocess must not run")):
            facts = board.board_facts(pcb_path, out_path)

        self.assertEqual(facts["schema"], board.FACTS_SCHEMA)
        self.assertEqual(facts["board"], str(pcb_path))
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][0], "facts")
        self.assertEqual(fake.calls[0][1], (pcb_path, out_path))

        restored = kicad_backend.set_backend(None)
        self.assertIsInstance(restored, SwigSubprocessBackend)
        self.assertIsInstance(kicad_backend.get_backend(), SwigSubprocessBackend)

        for invalid in (object(), "not-a-backend", 123, types.SimpleNamespace(name="incomplete")):
            with self.subTest(invalid=invalid), self.assertRaises(TypeError):
                kicad_backend.set_backend(invalid)  # type: ignore[arg-type]
        self.assertIsInstance(kicad_backend.get_backend(), SwigSubprocessBackend)

    def test_snapshot_rejects_stale_expected_hashes_before_spawning_kicad(self):
        actual = pcb_io.input_hashes(self.fixture_run, self.fixture_run.project_files()["pcb"])
        stale = dict(actual, board="0" * 64)
        with mock.patch.object(core, "run_cmd") as launch:
            with self.assertRaises(ContractError) as raised:
                pcb_snapshot.snapshot(self.fixture_run, expected_hashes=stale)
            launch.assert_not_called()
        self.assertEqual(raised.exception.path, "/input_hashes/board")

    def test_build_refuses_stale_input_hashes_before_mutating_edit_copy(self):
        # Fresh build: refuses before creating scratch/edit/<label> or invoking KiCad.
        fresh_spec = {
            "schema": DELTA_SCHEMA,
            "input_hashes": {"board": "0" * 64, "project": None, "rules": None},
            "new_nets": [],
            "operations": [{"op": "remove", "id": uid(10)}],
        }
        with mock.patch.object(core, "run_cmd") as launch:
            with self.assertRaises(ContractError) as raised:
                pcb_build.build(self.fixture_run, "stale-fresh", fresh_spec)
            launch.assert_not_called()
        self.assertEqual(raised.exception.path, "/input_hashes/board")
        self.assertFalse((self.fixture_run.path / "scratch" / "edit" / "stale-fresh").exists())

        # Continued build: refuses stale hashes without mutating the existing edit copy.
        edit.edit_prepare(self.fixture_run, "stale-cont")
        copy_board = pcb_io.resolve_board(self.fixture_run, "edit:stale-cont")
        before_bytes = copy_board.read_bytes()
        copy_hashes = pcb_io.input_hashes(self.fixture_run, copy_board)
        cont_spec = {
            "schema": DELTA_SCHEMA,
            "input_hashes": dict(copy_hashes, board="f" * 64),
            "new_nets": [],
            "operations": [{"op": "remove", "id": uid(10)}],
        }
        with mock.patch.object(core, "run_cmd") as launch:
            with self.assertRaises(ContractError) as raised:
                pcb_build.build(self.fixture_run, "stale-cont", cont_spec, continue_edit=True)
            launch.assert_not_called()
        self.assertEqual(raised.exception.path, "/input_hashes/board")
        self.assertEqual(copy_board.read_bytes(), before_bytes)


class Phase1ReviewRegressionTest(unittest.TestCase):
    """Regressions locked from Phase 1 cross-family review findings."""

    @unittest.skipUnless(os.name == "nt", "Windows error mode inheritance requires Windows")
    def test_child_inherits_suppressed_error_mode_and_parent_is_restored(self):
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetErrorMode.restype = ctypes.c_uint
        before = k32.GetErrorMode()
        probe = "import ctypes; k=ctypes.WinDLL('kernel32'); k.GetErrorMode.restype=ctypes.c_uint; print(k.GetErrorMode())"
        rc, out, err, _ = core.run_cmd([sys.executable, "-S", "-c", probe], timeout=10)
        self.assertEqual(rc, 0, err)
        child_mode = int(out.strip())
        self.assertEqual(child_mode & 3, 3, f"expected SEM_FAILCRITICALERRORS|SEM_NOGPFAULTERRORBOX, got {child_mode:#x}")
        self.assertEqual(k32.GetErrorMode(), before)

    def test_interrupted_drc_is_refused_even_when_partial_raw_json_exists(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pcb = root / "b.kicad_pcb"
            pcb.write_text("(kicad_pcb)", encoding="utf-8")
            for rc in (124, 130, 1):
                def fake_drc(cmd, **_kw):
                    raw = Path(cmd[cmd.index("--output") + 1])
                    raw.write_text(json.dumps({"violations": [], "unconnected_items": [], "schematic_parity": []}),
                                   encoding="utf-8")
                    return rc, "", "interrupted", 0.1

                with self.subTest(rc=rc), mock.patch.object(board, "run_cmd", fake_drc):
                    with self.assertRaises(SystemExit) as raised:
                        board.run_drc(pcb, root, f"t{rc}")
                    self.assertEqual(raised.exception.code, 2)

    def test_fillet_validation_rejects_implicit_min_radius_conflict_and_non_finite_cli(self):
        from kai import fillet
        req = {
            "schema": job_schema.SCHEMA,
            "request_id": "a" * 32,
            "run_id": "demo-run",
            "operation": "stage.fillet",
            "parameters": {"label": "f1", "radius": 0.01},
        }
        with self.assertRaisesRegex(ValueError, "min_radius"):
            job_schema.validate_request(req)
        with self.assertRaisesRegex(ValueError, "finite"):
            dispatch.validate_fillet_radii(float("inf"), 0.05)
        with tempfile.TemporaryDirectory() as folder:
            run_dir = Path(folder) / "runs" / "demo"
            (run_dir / "work" / "proj").mkdir(parents=True)
            (run_dir / "run.json").write_text(json.dumps({
                "kind": "project", "project_rel_dir": "proj", "project_name": "p",
                "copied_dirs": ["proj"], "profile": {},
            }), encoding="utf-8")
            with mock.patch.object(run_module, "RUNS", Path(folder) / "runs"), \
                    self.assertRaises(SystemExit) as raised:
                fillet.cmd_fillet(types.SimpleNamespace(
                    run=str(run_dir), label="f1", radius=float("inf"), min_radius=0.05, force=False))
            self.assertEqual(raised.exception.code, 2)

    def test_extractor_provenance_tracks_backend_and_swig_runtime(self):
        from kai import pcb_patch
        tag = kicad_backend.get_backend().provenance_tag()
        self.assertIn("kicad_backend=kicad10-swig-subprocess", tag)
        self.assertIn("swig_runtime sha256=", tag)
        tool = (f"kai.pcb-snapshot/1; kicad_ops sha256={'a' * 64}; "
                f"pcb_geometry_ops sha256={'b' * 64}; {tag}")
        extracted = pcb_patch._extractors(tool)
        self.assertEqual(extracted["kicad_backend"], "kicad10-swig-subprocess")
        self.assertEqual(len(extracted["swig_runtime.py"]), 64)

    def test_cleanup_stranded_captures_removes_only_kai_proc_dirs(self):
        from kai.job_runtime import _cleanup_stranded_captures
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            stranded = tmp / "kai-proc-abc123"
            stranded.mkdir()
            (stranded / "stdout.bin").write_bytes(b"data")
            keep = tmp / "other-dir"
            keep.mkdir()
            (keep / "keep.txt").write_text("ok", encoding="utf-8")
            _cleanup_stranded_captures(tmp)
            self.assertFalse(stranded.exists())
            self.assertTrue((keep / "keep.txt").is_file())


if __name__ == "__main__":
    unittest.main()
