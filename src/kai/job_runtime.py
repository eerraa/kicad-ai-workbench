"""Per-run persistent jobs. One detached supervisor owns one contained CLI execution."""
from __future__ import annotations

import copy
import json
import os
import time
import traceback
from pathlib import Path

from . import core, job_assessment, lifecycle, operation_context
from .job_schema import (BOUND_SCHEMA, FILE_FIELDS, TERMINAL, plain_id, relative_path,
                         start_namespace, validate_request, validate_result)
from .job_inputs import copy_inputs, digest
from .platform_support import require_jobs
from .run import Run

MAX_OUTPUT = 1024 * 1024  # command_output bytes; larger results stay in stdout.log and their reports


def _safe(path, root, *, folder=False, required=False):
    path, root = Path(path), Path(root)
    if core.path_hazard(str(path)) or (path != root and not core.inside_unlinked(path, root)):
        raise ValueError("unsafe job path")
    if problem := core.entry_problem(path, folder=folder):
        raise ValueError(f"unsafe job path: {problem}")
    if required and not path.exists():
        raise ValueError("job path does not exist")
    return path


def _run_dir(run_id):
    path = core.RUNS / plain_id(run_id)
    _safe(core.RUNS, core.RUNS, folder=True, required=True)
    return _safe(path, core.RUNS, folder=True, required=True)


def _job_dir(run_id, job_id):
    run = _run_dir(run_id)
    path = run / "scratch" / "jobs" / plain_id(job_id, job=True)
    for parent in (run / "scratch", run / "scratch" / "jobs", path):
        _safe(parent, run, folder=True, required=True)
    return path


def _read(directory, name):
    for wait in (0.02, 0.05, 0.1, 0.2, None):
        try:
            path = _safe(directory / name, directory, required=True)
            break
        except ValueError:  # Windows cannot resolve a file at the moment its writer replaces it
            if wait is None:
                raise
            time.sleep(wait)
    if os.name != "nt":
        return json.loads(path.read_text(encoding="utf-8"))
    import ctypes
    import msvcrt
    from ctypes import wintypes
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.restype = wintypes.HANDLE
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    # CRT read_text handles deny deletion on Windows, blocking the writer's atomic
    # replacement during status polling. Readers must share delete as well as read/write.
    handle = api.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        api.CloseHandle(handle)
        raise
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        return json.load(stream)


def _write(directory, name, value):
    path = _safe(directory / name, directory)
    def fill(fd, _temporary):
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=1, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
    core._publish_new(path, fill)


def _preflight(request, run_dir, job_dir=None, *, inspection=None):
    """Also runs under the CLI child's run lock; no external paths or input scripts."""
    if request["operation"] == "run.start":
        return copy.deepcopy(request)
    from . import dispatch
    run = Run(run_dir)
    operation = request["operation"]
    spec = dispatch.ACTIONS.get(operation)
    if spec is None:
        raise ValueError(f"unsupported typed operation: {operation!r}")
    dispatch.validate_run_kind(run, spec.run_kind, operation)
    if inspection is not None:
        inspection["run_kind"] = run.kind
    from . import pcb_io
    prepared = copy.deepcopy(request)
    p = prepared["parameters"]
    for field in FILE_FIELDS & p.keys():
        path = run_dir / relative_path(p[field])
        path = pcb_io.resolve_json_input(run, str(path), field="/" + field)
        json.loads(path.read_text(encoding="utf-8"), parse_constant=_invalid_constant)
        p[field] = str(path)
    if "board" in p:
        selector = p["board"]
        value = selector["kind"] if "ref" not in selector else selector["kind"] + ":" + selector["ref"]
        pcb_io.resolve_board(run, value)
    if operation.startswith("stage."):
        label = p["label"]
        pcb_io._label(label)
        if operation != "stage.route":
            target = pcb_io._safe(run, run_dir / "scratch" / "edit" / label, folder=True)
            if os.path.lexists(target) and not p.get("continue_edit"):
                raise ValueError("stage label already exists; overwriting is not exposed")
        if inspection is not None or request["schema"] == BOUND_SCHEMA:
            observed = copy_inputs(run, request, prepared)
            if request["schema"] == BOUND_SCHEMA and request["expected_inputs"] != observed:
                raise ValueError("stale_input: copy inputs changed; inspect the current revision again")
            if inspection is not None:
                inspection["bound_request"] = {**request, "schema": BOUND_SCHEMA, "expected_inputs": observed}
    if operation == "stage.place" and job_dir is not None:
        placements = {item["ref"]: [item["x_mm"], item["y_mm"], item["rotation_deg"], item["side"]]
                      for item in p["placements"]}
        _write(job_dir, "placement.json", placements)
        p["spec"] = str(job_dir / "placement.json")
    return prepared


def inspect_request(request):
    """Advisory inspection, never take a run lock, reserve scratch, submit or start a run."""
    from . import dispatch, project
    request = validate_request(request)
    spec = dispatch.ACTIONS[request["operation"]]
    result = {"schema": "kai.job-validation/1", "valid": True, "effect": spec.effect,
              "normalized_request": request, "reserved": False,
              "unchecked": ["submission_lock", "execution_time_inputs", "handler_specific_checks",
                            "backend", "acceptance"]}
    previous = core._active_run
    try:
        if request["operation"] == "run.start":
            args = start_namespace(request)
            source, kind, matches = lifecycle._start_plan(args)
            if args.new or not matches:
                project.check_target(source, "job source")
                if not source.exists():
                    raise ValueError("new run source does not exist")
            result["run_kind"] = kind
            result["unchecked"].append("start_reservation")
        else:
            directory = _run_dir(request["run_id"])
            if spec.needs_lock:
                lifecycle.refuse_if_closing(directory)
                if (lifecycle.read_lock(directory) or {}).get("live"):
                    raise ValueError("busy: inspection cannot bind inputs during another operation")
            _preflight(request, directory, inspection=result)
            if spec.needs_lock and (lifecycle.read_lock(directory) or {}).get("live"):
                raise ValueError("busy: run changed during inspection")
        result["checked_at"] = core.now()
        return result
    except SystemExit as exc:
        raise ValueError(f"job inspection refused by CLI validation (exit {exc.code})") from None
    finally:
        core.set_active_run(previous)


def _invalid_constant(value):
    raise ValueError(f"non-finite JSON value: {value}")


def _worker_argv(mode, run_id, job_id):
    return [str(core.VENV_PY), "-I", "-X", "utf8",
            "-m", "kai.job_worker", mode, run_id, job_id,
            str(core.WORKBENCH.resolve()), str(core.DATA_ROOT.resolve())]


def _environment(job_dir):
    allowed = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "APPDATA", "LOCALAPPDATA",
               "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "PROGRAMFILES", "PROGRAMFILES(X86)",
               "PROGRAMDATA", "USERNAME", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
               "ONEDRIVE", "ONEDRIVECOMMERCIAL", "ONEDRIVECONSUMER"}
    env = {key: value for key, value in os.environ.items()
           if key.upper() in allowed or key.upper().startswith("KICAD")}
    temp = _safe(job_dir / "tmp", job_dir, folder=True)
    temp.mkdir(exist_ok=True)
    env.update(KAI_DATA_ROOT=str(core.DATA_ROOT.resolve()), KAI_KICAD_BIN=str(core.KICAD_BIN),
               KAI_KICAD_PYTHON=str(core.KICAD_PY), PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp),
               KICAD_CONFIG_HOME=str(temp / "kicad-config"), KICAD_CACHE_HOME=str(temp / "kicad-cache"))
    if core.PORTABLE:
        from . import portable
        portable.pin_environment(env, core.PORTABLE, temp, worker=True)
    return env


def _find_start_job(job_id):
    found = []
    if core.RUNS.exists():
        for run in core.RUNS.iterdir():
            if core.is_link(run) or not run.is_dir():
                continue
            path = run / "scratch" / "jobs" / job_id
            if os.path.lexists(path):
                found.append(_job_dir(run.name, job_id))
    if len(found) > 1:
        raise ValueError("duplicate start job identity")
    return found[0] if found else None


def _existing(directory, request):
    if _read(directory, "request.json") != request:
        raise ValueError("job identity already belongs to different parameters")
    return directory.parents[2].name


def submit(request):
    try:
        return _submit(request)
    except SystemExit as exc:
        raise ValueError(f"kai job refused by CLI validation (exit {exc.code})") from None


def _submit(request):
    from .job_process import submission_lock
    require_jobs()
    request = validate_request(request)
    job_id = request["request_id"]
    with submission_lock(core.DATA_ROOT, job_id):
        run_id = _publish_submission(request)
    return _await_receipt(run_id, job_id)


def _publish_submission(request):
    from .job_process import launch_detached
    job_id = request["request_id"]
    if request["operation"] == "run.start":
        existing = _find_start_job(job_id)
        if existing:
            return _existing(existing, request)
        previous = core._active_run
        try:
            reservation = lifecycle.reserve_start(start_namespace(request), job_id)
        finally:
            core.set_active_run(previous)
        run_id = reservation["run_id"]
        directory = _job_dir(run_id, job_id)
    else:
        run_id = request["run_id"]
        run_dir = _run_dir(run_id)
        directory = run_dir / "scratch" / "jobs" / job_id
        if os.path.lexists(directory):
            return _existing(_job_dir(run_id, job_id), request)
        previous = core._active_run
        try:
            if request["operation"] == "run.status":
                _preflight(request, run_dir)
            else:
                with lifecycle.run_lock(run_dir, "kai job submit", wait_timeout=0):
                    lifecycle.refuse_if_closing(run_dir)
                    _preflight(request, run_dir)
        finally:
            core.set_active_run(previous)
        parent = _safe(directory.parent, run_dir, folder=True)
        parent.mkdir(exist_ok=True)
        _safe(directory, run_dir, folder=True).mkdir(exist_ok=False)
    created = time.time()
    state = {"schema": "kai.job/1", "run_id": run_id, "job_id": job_id,
             "request_sha256": digest(request),
             "operation": request["operation"], "state": "accepted", "created_at": core.now(),
             "deadline_at": created + request["timeout_seconds"], "supervisor": None, "child": None}
    with lifecycle.run_lock(directory, "kai job launch", wait_timeout=0):
        _write(directory, "request.json", request)
        _write(directory, "pins.json", {"workbench": str(core.WORKBENCH.resolve()),
                                      "data_root": str(core.DATA_ROOT.resolve()),
                                      "interpreter": str(core.VENV_PY)})
        _write(directory, "status.json", state)
        try:
            with (directory / "supervisor.stdout").open("xb") as out, (
                    directory / "supervisor.stderr").open("xb") as err:
                launcher = launch_detached(_worker_argv("--supervise", run_id, job_id),
                                           env=_environment(directory), cwd=core.WORKBENCH,
                                           stdout=out, stderr=err)
            _write(directory, "launcher.json", launcher)
        except Exception as exc:
            _finish(directory, state, "failed", None, str(exc))
            raise
    return run_id


def _await_receipt(run_id, job_id):
    # A receipt acknowledges supervisor ownership, not completion. Its job identity was durable first.
    end = time.monotonic() + 10
    while True:
        state = status(run_id, job_id)
        if state["state"] == "recovery_required":
            raise ValueError(f"job {run_id}/{job_id} requires recovery: {state['error']}")
        if state.get("supervisor") or state["state"] in TERMINAL:
            return state
        if time.monotonic() >= end:
            raise ValueError(f"job {run_id}/{job_id} persisted; supervisor ownership not confirmed; inspect it")
        time.sleep(0.02)


def status(run_id, job_id):
    directory = _job_dir(run_id, job_id)
    state = _read(directory, "status.json")
    if state.get("schema") != "kai.job/1" or state.get("run_id") != run_id or state.get("job_id") != job_id:
        raise ValueError("job status identity mismatch")
    state["cancel_requested"] = os.path.lexists(directory / "cancel.json")
    if state["state"] in TERMINAL:
        result = validate_result(_read(directory, "result.json"))
        if (result["run_id"], result["job_id"], result["state"]) != (run_id, job_id, state["state"]):
            raise ValueError("job result identity/outcome mismatch")
        state["result"] = result
    else:
        from .job_process import identity_alive
        owner = state.get("supervisor")
        if owner is None and (directory / "launcher.json").exists():
            owner = _read(directory, "launcher.json")
        if owner is None:
            lock = lifecycle.read_lock(directory)
            if not lock or not lock.get("live"):
                state["state"] = "recovery_required"
                state["error"] = "submission interrupted before supervisor ownership; do not replay"
        if owner:
            try:
                if not identity_alive(owner):
                    state["state"] = "recovery_required"
                    state["error"] = "supervisor exited without terminal publication; do not replay or kill by PID"
            except (OSError, ValueError):
                state["state"] = "recovery_required"
                state["error"] = "supervisor ownership cannot be verified"
    if (directory / "operation.json").exists():
        try:
            state["progress"] = _operation_receipt(directory, state)
        except (ValueError, OSError) as exc:
            state["progress_error"] = str(exc)  # Observational only; never changes cancellation ownership.
    if state["state"] in TERMINAL and state.get("assessment_sha256"):
        try:
            receipt = state.get("progress", {})
            ref = receipt["terminal"]["result"]["assessment"]
            if ref["sha256"] != state["assessment_sha256"]:
                raise ValueError("assessment changed after job completion")
            state["assessment"] = job_assessment.verify(
                directory, state, _read(directory, "request.json"), receipt, state["exit_code"])
        except (KeyError, TypeError, ValueError, OSError) as exc:
            state["assessment_error"] = f"assessment unavailable: {exc}"
    return state


def list_jobs(run_id):
    run = _run_dir(run_id)
    parent = _safe(run / "scratch" / "jobs", run, folder=True)
    entries = []
    if parent.exists():
        for child in sorted(parent.iterdir()):
            plain_id(child.name, job=True)
            item = status(run_id, child.name)
            item.pop("result", None)
            item.pop("assessment", None)  # Keep any verification error, not the full evidence list.
            entries.append(item)
    return {"run_id": run_id, "jobs": entries}


def cancel(run_id, job_id):
    require_jobs()
    directory = _job_dir(run_id, job_id)
    state = status(run_id, job_id)
    if state["state"] in TERMINAL:
        return state
    if state["state"] == "recovery_required":
        raise ValueError(state["error"])
    _write(directory, "cancel.json", {"schema": "kai.job-cancel/1", "requested_at": core.now()})
    return status(run_id, job_id)


def _operation_receipt(directory, state):
    receipt = _read(directory, "operation.json")
    if (not isinstance(receipt, dict) or receipt.get("schema") != "kai.operation/1"
            or receipt.get("operation_id") != state["job_id"]
            or receipt.get("operation") != state["operation"]):
        raise ValueError("operation receipt identity mismatch")
    return receipt


def _publish_output(operation, directory, data):
    """output.json: the handler's structured result, for a stdout that is not one valid JSON value."""
    from .cli_result import json_safe
    if data is None:
        return None
    notes = []
    value = {"schema": "kai.job-output/1", "data": json_safe(data, notes), "notes": notes}
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8", errors="replace")
    if len(payload) > MAX_OUTPUT:
        return None
    return operation.publish_artifact(directory / "output.json", payload)


def _recorded_output(directory, state):
    """The published result, or None unless it still matches the hash in the terminal receipt."""
    try:
        ref = _operation_receipt(directory, state)["terminal"]["result"]["output"]
        path = _safe(directory / "output.json", directory, required=True)
        if path.stat().st_size > MAX_OUTPUT or core.sha256_file(path) != ref["sha256"]:
            return None
        return _read(directory, "output.json")["data"]
    except (KeyError, TypeError, ValueError, OSError):
        return None


def _finish(directory, state, terminal, exit_code, error=None):
    if terminal == "completed" and state.get("operation_receipt"):
        try:
            receipt = _operation_receipt(directory, state)
            if not isinstance(receipt.get("terminal"), dict) or receipt["terminal"].get("outcome") != "completed":
                raise ValueError("operation has no completed terminal receipt")
        except (OSError, ValueError) as exc:
            state.update(state="recovery_required", error=f"{exc}; do not replay")
            _write(directory, "status.json", state)
            return
    if (terminal in ("completed", "failed") and state.get("operation_receipt")
            and state.get("request_sha256")):
        receipt = {}
        try:
            receipt = _operation_receipt(directory, state)
            job_assessment.verify(directory, state, _read(directory, "request.json"), receipt, exit_code)
            state["assessment_sha256"] = receipt["terminal"]["result"]["assessment"]["sha256"]
        except (KeyError, TypeError, ValueError, OSError) as exc:
            # A refusal or interrupted dispatch may have no assessment. Never convert that into success.
            if terminal == "completed":
                state.update(state="recovery_required", error=f"assessment unavailable: {exc}; do not replay")
                _write(directory, "status.json", state)
                return
            state["assessment_error"] = f"assessment unavailable: {exc}"
            if "stale_input" in str((receipt.get("terminal") or {}).get("error")):
                error = "stale_input: inspect the current revision again"
    run_dir = directory.parents[2]
    output = None
    stdout = directory / "stdout.log"
    for name in ("stdout.log", "stderr.log"):
        path = _safe(directory / name, directory)
        if not path.exists():
            path.open("xb").close()
    if stdout.exists() and stdout.stat().st_size <= MAX_OUTPUT:
        try:
            output = json.loads(stdout.read_text(encoding="utf-8"), parse_constant=_invalid_constant)
        except (ValueError, UnicodeError):
            pass  # Raw stdout is retained; never infer a verdict from partial text.
    if output is None:
        output = _recorded_output(directory, state)
    result = {"schema": "kai.job-result/1", "run_id": state["run_id"], "job_id": state["job_id"],
              "state": terminal, "exit_code": exit_code, "error": error, "command_output": output,
              "stdout_path": stdout.relative_to(run_dir).as_posix(),
              "stderr_path": (directory / "stderr.log").relative_to(run_dir).as_posix(),
              "artifacts": [{"kind": kind, "path": (directory / name).relative_to(run_dir).as_posix()}
                            for kind, name in (("stdout", "stdout.log"), ("stderr", "stderr.log"),
                                               ("result", "result.json"))]}
    if (directory / "operation.json").exists():
        result["artifacts"].append({"kind": "operation", "path":
                                    (directory / "operation.json").relative_to(run_dir).as_posix()})
    if state.get("assessment_sha256"):
        result["artifacts"].append({"kind": "assessment", "path":
                                    (directory / "assessment.json").relative_to(run_dir).as_posix()})
    if (directory / "output.json").exists():
        result["artifacts"].append({"kind": "output", "path":
                                    (directory / "output.json").relative_to(run_dir).as_posix()})
    _write(directory, "result.json", validate_result(result))
    state.update(state=terminal, finished_at=core.now(), exit_code=exit_code, error=error)
    _write(directory, "status.json", state)


def supervise(run_id, job_id):
    require_jobs()
    from .job_process import OwnedProcessTree, ProcessCleanupError, current_identity
    directory = _job_dir(run_id, job_id)
    with lifecycle.run_lock(directory, "kai job supervisor", wait_timeout=10):
        state = _read(directory, "status.json")
        if state["state"] != "accepted":
            return 2  # Never replay a started or terminal job.
        request = validate_request(_read(directory, "request.json"))
        state["supervisor"] = current_identity()
        state["operation_receipt"] = "operation.json"
        _write(directory, "status.json", state)
        remaining = max(0, state["deadline_at"] - time.time())
        deadline = time.monotonic() + remaining
        terminal, code, error = "failed", None, None
        with (directory / "stdout.log").open("xb") as out, (directory / "stderr.log").open("xb") as err:
            try:
                if (directory / "cancel.json").exists():
                    terminal = "cancelled"
                elif remaining <= 0:
                    terminal = "timed_out"
                else:
                    with OwnedProcessTree(_worker_argv("--execute", run_id, job_id),
                                          env=_environment(directory), cwd=core.WORKBENCH,
                                          stdout=out, stderr=err) as tree:
                        state.update(state="running", started_at=core.now(), child=tree.identity)
                        _write(directory, "status.json", state)
                        tree.resume()
                        while True:
                            if (directory / "cancel.json").exists():
                                terminal = "cancelled"
                                break
                            if time.monotonic() >= deadline:
                                terminal = "timed_out"
                                break
                            code = tree.wait(min(0.1, max(0, deadline - time.monotonic())))
                            if code is not None:
                                if code != 0 and (directory / "cancel.json").exists():
                                    terminal = "cancelled"
                                elif code != 0 and time.monotonic() >= deadline:
                                    terminal = "timed_out"
                                elif code == 0:
                                    terminal = "completed"
                                else:
                                    terminal = "failed"
                                    error = f"CLI worker exited with code {code}; see retained stdout/stderr"
                                break
                        if not tree.empty():
                            tree.terminate()
                        tree.wait_empty(5)
                        if code is None:
                            code = tree.wait(5)
            except ProcessCleanupError as exc:
                state.update(state="recovery_required", error=str(exc))
                _write(directory, "status.json", state)
                err.write(traceback.format_exc().encode("utf-8"))
                return 2
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                err.write(traceback.format_exc().encode("utf-8"))
                terminal = "failed"
        _cleanup_stranded_captures(directory / "tmp")
        _finish(directory, state, terminal, code, error)
    return 0


def _cleanup_stranded_captures(tmp_dir: Path) -> None:
    """Remove any kai-proc-* capture dirs left behind if the worker was forcibly terminated."""
    from .job_process import _cleanup_dir
    if not tmp_dir.is_dir():
        return
    for entry in tmp_dir.iterdir():
        if entry.name.startswith("kai-proc-") and not core.is_link(entry) and entry.is_dir():
            try:
                _cleanup_dir(entry)
            except OSError:
                pass


def execute(run_id, job_id):
    require_jobs()
    directory = _job_dir(run_id, job_id)
    state = _read(directory, "status.json")
    request = validate_request(_read(directory, "request.json"))
    with operation_context.operation_scope(
            directory.parents[2], request["operation"], directory=directory, operation_id=job_id,
            deadline_at=state["deadline_at"],
            cancel_check=lambda: os.path.lexists(directory / "cancel.json"),
            temp_dir=directory / "tmp") as (operation, _owner):
        operation.begin("dispatch")
        return _execute(run_id, job_id, operation)


def _execute(run_id, job_id, operation):
    directory = _job_dir(run_id, job_id)
    request = validate_request(_read(directory, "request.json"))
    pins = _read(directory, "pins.json")
    if pins != {"workbench": str(core.WORKBENCH.resolve()), "data_root": str(core.DATA_ROOT.resolve()),
                "interpreter": str(core.VENV_PY)}:
        raise ValueError("worker checkout/data root/interpreter pins changed")
    if request["request_id"] != job_id or request.get("run_id", run_id) != run_id:
        raise ValueError("worker request identity mismatch")
    state = _read(directory, "status.json")
    if state.get("request_sha256") and digest(request) != state["request_sha256"]:
        raise ValueError("worker request changed after submission")
    temp = directory / "tmp"
    core.KICAD_CONFIG_HOME = temp / "kicad-config"
    core.KICAD_CACHE_HOME = temp / "kicad-cache"
    from . import dispatch
    run_dir = directory.parents[2]

    def invoke(prepared, **kwargs):
        operation.end()
        assessment = job_assessment.Assessment(operation, request)
        with core.observe_json(assessment.observe):
            code = dispatch.execute_request(prepared, **kwargs)
        artifact = assessment.publish(code)
        output = _publish_output(operation, directory, assessment.output)
        operation.finish("completed" if code == 0 else "failed",
                         result={"exit_code": code, "assessment": artifact, "output": output})
        return code

    if request["operation"] == "run.status":
        prepared = _preflight(request, run_dir, directory)
        return invoke(prepared, run_dir=run_dir)
    remaining = _read(directory, "status.json")["deadline_at"] - time.time()
    if remaining <= 0:
        raise ValueError("job deadline elapsed before dispatch")
    with lifecycle.run_lock(run_dir, "kai job " + job_id, wait_timeout=min(5, remaining)):
        if request["operation"] == "run.start":
            reservation = _read(directory, "reservation.json")
            return invoke(request, reservation=reservation)
        lifecycle.refuse_if_closing(run_dir)
        prepared = _preflight(request, run_dir, directory)
        dispatch_timeout = None
        if dispatch.ACTIONS[request["operation"]].accepts_timeout:
            dispatch_timeout = operation.allowance(request["timeout_seconds"])
            if request["operation"] == "stage.route":
                # The route CLI accepts integer seconds; never round up its allowance.
                if dispatch_timeout < 1:
                    raise TimeoutError("remaining job deadline is below route CLI timeout granularity")
                dispatch_timeout = int(dispatch_timeout)
        return invoke(prepared, run_dir=run_dir, timeout=dispatch_timeout)


def wait_terminal(run_id, job_id, *, timeout):
    end = time.monotonic() + timeout
    while True:
        state = status(run_id, job_id)
        if state["state"] in TERMINAL:
            return state
        if state["state"] == "recovery_required":
            raise ValueError(state["error"])
        if time.monotonic() >= end:
            raise TimeoutError("job has not reached a terminal state")
        time.sleep(0.02)


def wait_supervisor(state, *, timeout):
    from .job_process import wait_identity
    if state.get("supervisor"):
        wait_identity(state["supervisor"], timeout)
    # On Windows venvs (e.g. uv), the launched venv python.exe trampoline can still hold
    # inherited supervisor.stdout/stderr handles briefly after the inner interpreter exits.
    try:
        directory = _job_dir(state["run_id"], state["job_id"])
        if (directory / "launcher.json").exists():
            launcher = _read(directory, "launcher.json")
            if launcher and launcher != state.get("supervisor"):
                wait_identity(launcher, timeout)
    except Exception:
        pass
