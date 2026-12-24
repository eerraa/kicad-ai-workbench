"""Windows-owned process trees. Recorded PIDs are observations, never kill targets."""
from __future__ import annotations

import contextlib
import ctypes
from dataclasses import dataclass
import errno
import hashlib
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes as w


DEFAULT_TIMEOUT_S = 600.0
_SEM_FAILCRITICALERRORS = 0x0001
_SEM_NOGPFAULTERRORBOX = 0x0002
_SUPPRESS_ERROR_DIALOGS = _SEM_FAILCRITICALERRORS | _SEM_NOGPFAULTERRORBOX
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_ERROR_MODE_LOCK = threading.Lock()


@dataclass(frozen=True)
class SupervisedResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    elapsed: float
    timed_out: bool = False
    cancelled: bool = False


class ProcessCleanupError(RuntimeError):
    """Tree termination could not be confirmed; never publish a terminal job outcome."""


def _api():
    if os.name != "nt":
        raise ValueError("durable kai execution requires Windows Job Object containment on this host")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CreateJobObjectW": (w.HANDLE, [w.LPVOID, w.LPCWSTR]),
        "CreateMutexW": (w.HANDLE, [w.LPVOID, w.BOOL, w.LPCWSTR]),
        "ReleaseMutex": (w.BOOL, [w.HANDLE]),
        "SetInformationJobObject": (w.BOOL, [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]),
        "QueryInformationJobObject": (w.BOOL, [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID]),
        "AssignProcessToJobObject": (w.BOOL, [w.HANDLE, w.HANDLE]),
        "IsProcessInJob": (w.BOOL, [w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)]),
        "TerminateJobObject": (w.BOOL, [w.HANDLE, w.UINT]),
        "CloseHandle": (w.BOOL, [w.HANDLE]),
        "ResumeThread": (w.DWORD, [w.HANDLE]),
        "TerminateProcess": (w.BOOL, [w.HANDLE, w.UINT]),
        "WaitForSingleObject": (w.DWORD, [w.HANDLE, w.DWORD]),
        "GetProcessTimes": (w.BOOL, [w.HANDLE] + [w.LPVOID] * 4),
        "GetExitCodeProcess": (w.BOOL, [w.HANDLE, ctypes.POINTER(w.DWORD)]),
        "GetCurrentProcess": (w.HANDLE, []),
        "OpenProcess": (w.HANDLE, [w.DWORD, w.BOOL, w.DWORD]),
        "SetErrorMode": (w.UINT, [w.UINT]),
    }
    for name, (result, arguments) in signatures.items():
        fn = getattr(api, name)
        fn.restype, fn.argtypes = result, arguments
    return api


@contextmanager
def _suppress_child_error_dialogs(api):
    """Set inherited process error mode around CreateProcess, restoring the caller's mode immediately.

    Windows CreateProcess inherits the process error mode (SetErrorMode), not SetThreadErrorMode.
    Guarded by a lock so concurrent launches do not clobber the restored parent mode.
    """
    with _ERROR_MODE_LOCK:
        previous = api.SetErrorMode(_SUPPRESS_ERROR_DIALOGS)
        api.SetErrorMode(previous | _SUPPRESS_ERROR_DIALOGS)
        try:
            yield
        finally:
            api.SetErrorMode(previous)


def _resolve_executable(program, env=None, cwd=None) -> str:
    prog = str(program)
    if not prog:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), prog)
    has_sep = (os.path.sep in prog or (os.path.altsep and os.path.altsep in prog)
               or bool(os.path.splitdrive(prog)[0]))
    if has_sep:
        candidate = prog if os.path.isabs(prog) or cwd is None else os.path.join(str(cwd), prog)
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
        if os.name == "nt" and not os.path.splitext(candidate)[1]:
            for ext in (".exe", ".com"):
                if os.path.isfile(candidate + ext):
                    return os.path.abspath(candidate + ext)
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), prog)
    path_var = None
    if env is not None:
        for k, v in env.items():
            if k.upper() == "PATH":
                path_var = str(v)
                break
    if path_var is None:
        path_var = os.environ.get("PATH")
    found = shutil.which(prog, path=path_var)
    if found is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), prog)
    return found


def _check(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


def submission_lock(data_root, job_id):
    """Serialize one identity across CLI processes and threads, without run mutation locks."""
    key = os.path.normcase(os.path.realpath(data_root)) + "\0" + job_id
    return machine_lock("kai-job-submit-" + hashlib.sha256(key.encode("utf-8")).hexdigest(),
                        "job identity publication is still in progress; retry the same request")


@contextmanager
def machine_lock(name, busy):
    """Hold the machine-wide mutex `name`; TimeoutError(`busy`) when another process keeps it for 10 s."""
    api = _api()
    handle = _check(api.CreateMutexW(None, False, "Global\\" + name))
    acquired = False
    try:
        result = api.WaitForSingleObject(handle, 10000)
        if result == 258:
            raise TimeoutError(busy)
        if result not in (0, 128):
            raise ctypes.WinError(ctypes.get_last_error())
        acquired = True
        # Abandoned ownership permits inspection, not replay: publication must still
        # refuse any partial or unknown-owner existing record.
        yield
    finally:
        try:
            if acquired:
                _check(api.ReleaseMutex(handle))
        finally:
            api.CloseHandle(handle)


def _created(api, handle):
    times = [ctypes.c_ulonglong() for _ in range(4)]
    _check(api.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)))
    return str(times[0].value)


def current_identity():
    api = _api()
    return {"pid": os.getpid(), "created": _created(api, api.GetCurrentProcess())}


def _open_identity(record):
    if (not isinstance(record, dict) or type(record.get("pid")) is not int or record["pid"] <= 0
            or not isinstance(record.get("created"), str) or not record["created"].isdigit()):
        raise ValueError("missing exact process creation identity")
    api = _api()
    handle = api.OpenProcess(0x1000 | 0x100000, False, record["pid"])
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # Process no longer exists.
            return api, None
        raise ctypes.WinError(error)
    try:
        matches = _created(api, handle) == record["created"]
    except BaseException:
        api.CloseHandle(handle)
        raise
    if not matches:
        api.CloseHandle(handle)
        return api, None
    return api, handle


def identity_alive(record):
    api, handle = _open_identity(record)
    if handle is None:
        return False
    try:
        result = api.WaitForSingleObject(handle, 0)
        if result not in (0, 258):
            raise ctypes.WinError(ctypes.get_last_error())
        return result == 258
    finally:
        api.CloseHandle(handle)


def wait_identity(record, timeout):
    api, handle = _open_identity(record)
    if handle is None:
        return
    try:
        if api.WaitForSingleObject(handle, int(timeout * 1000)) != 0:
            raise TimeoutError("owned supervisor has not exited")
    finally:
        api.CloseHandle(handle)


def launch_detached(argv, *, env, cwd, stdout, stderr):
    """Launch the durable supervisor, with no transport handles or parent-lifetime coupling."""
    import _winapi
    import msvcrt
    api = _api()
    with open(os.devnull, "rb") as stdin:
        handles = [msvcrt.get_osfhandle(stream.fileno()) for stream in (stdin, stdout, stderr)]
        info = subprocess.STARTUPINFO()
        info.dwFlags = subprocess.STARTF_USESTDHANDLES
        info.hStdInput, info.hStdOutput, info.hStdError = handles
        info.lpAttributeList = {"handle_list": handles}
        previous = [os.get_handle_inheritable(handle) for handle in handles]
        try:
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            exe = _resolve_executable(argv[0], env, cwd)
            cmdline = subprocess.list2cmdline([str(arg) for arg in argv])
            env_map = {str(k): str(v) for k, v in env.items()} if env is not None else None
            cwd_str = str(cwd) if cwd is not None else None
            base_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            broke_away = True
            with _suppress_child_error_dialogs(api):
                try:
                    process, thread, pid, _ = _winapi.CreateProcess(
                        exe, cmdline, None, None, True, base_flags | _CREATE_BREAKAWAY_FROM_JOB,
                        env_map, cwd_str, info)
                except PermissionError:
                    # Caller runs inside a non-breakaway Job Object (e.g. test harness / sandbox).
                    broke_away = False
                    process, thread, pid, _ = _winapi.CreateProcess(
                        exe, cmdline, None, None, True, base_flags, env_map, cwd_str, info)
        finally:
            for handle, inherited in zip(handles, previous):
                os.set_handle_inheritable(handle, inherited)
    try:
        return {"pid": pid, "created": _created(api, process), "detached_from_caller_job": broke_away}
    except BaseException:
        api.TerminateProcess(process, 1)
        api.WaitForSingleObject(process, 5000)
        raise
    finally:
        api.CloseHandle(thread)
        api.CloseHandle(process)


class _Limits(ctypes.Structure):
    _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                ("flags", w.DWORD), ("min_working", ctypes.c_size_t), ("max_working", ctypes.c_size_t),
                ("active_limit", w.DWORD), ("affinity", ctypes.c_size_t),
                ("priority", w.DWORD), ("scheduling", w.DWORD)]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [("basic", _Limits), ("io", ctypes.c_ulonglong * 6),
                ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]


class _Accounting(ctypes.Structure):
    _fields_ = [("times", ctypes.c_longlong * 4), ("faults", w.DWORD),
                ("total", w.DWORD), ("active", w.DWORD), ("terminated", w.DWORD)]


class OwnedProcessTree:
    """Create suspended, contain before execution, retain handles until every descendant exits."""

    def __init__(self, argv, *, env, cwd, stdout, stderr, stdin=None):
        import _winapi
        import msvcrt
        self.api = _api()
        self.job = self.process = self.thread = None
        self.members = {}
        exe = _resolve_executable(argv[0], env, cwd)
        env_map = {str(k): str(v) for k, v in env.items()} if env is not None else None
        cwd_str = str(cwd) if cwd is not None else None
        self.job = _check(self.api.CreateJobObjectW(None, None))
        try:
            limits = _ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; no breakaway.
            _check(self.api.SetInformationJobObject(self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
            stdin_ctx = contextlib.nullcontext(stdin) if stdin is not None else open(os.devnull, "rb")
            with stdin_ctx as stdin_stream:
                info = subprocess.STARTUPINFO()
                handles = [msvcrt.get_osfhandle(stream.fileno()) for stream in (stdin_stream, stdout, stderr)]
                unique_handles = list(dict.fromkeys(handles))
                info.dwFlags = subprocess.STARTF_USESTDHANDLES
                info.hStdInput, info.hStdOutput, info.hStdError = handles
                info.lpAttributeList = {"handle_list": unique_handles}
                previous = [os.get_handle_inheritable(handle) for handle in unique_handles]
                try:
                    for handle in unique_handles:
                        os.set_handle_inheritable(handle, True)
                    with _suppress_child_error_dialogs(self.api):
                        self.process, self.thread, self.pid, _ = _winapi.CreateProcess(
                            exe, subprocess.list2cmdline([str(arg) for arg in argv]),
                            None, None, True, 0x4 | subprocess.CREATE_NO_WINDOW,
                            env_map, cwd_str, info)
                finally:
                    for handle, inherited in zip(unique_handles, previous):
                        os.set_handle_inheritable(handle, inherited)
            # Failure here never releases an uncontained runnable process.
            _check(self.api.AssignProcessToJobObject(self.job, self.process))
            self.identity = {"pid": self.pid, "created": _created(self.api, self.process)}
        except BaseException:
            if self.process:
                self.api.TerminateProcess(self.process, 1)
                self.api.WaitForSingleObject(self.process, 5000)
            self.close()
            raise

    def resume(self):
        if self.thread is None:
            raise ValueError("process was already resumed")
        if self.api.ResumeThread(self.thread) == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        self.api.CloseHandle(self.thread)
        self.thread = None

    def wait(self, timeout):
        result = self.api.WaitForSingleObject(self.process, max(0, int(timeout * 1000)))
        if result == 258:
            return None
        if result != 0:
            raise ctypes.WinError(ctypes.get_last_error())
        code = w.DWORD()
        _check(self.api.GetExitCodeProcess(self.process, ctypes.byref(code)))
        return code.value

    def empty(self):
        accounting = _Accounting()
        _check(self.api.QueryInformationJobObject(
            self.job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None))
        return accounting.active == 0

    def terminate(self):
        # Retain waitable handles before termination: ActiveProcesses can reach zero
        # before a descendant has finished releasing its inherited file handles.
        class ProcessList(ctypes.Structure):
            _fields_ = [("assigned", w.DWORD), ("count", w.DWORD),
                        ("pids", ctypes.c_size_t * 65536)]
        processes = ProcessList()
        _check(self.api.QueryInformationJobObject(
            self.job, 3, ctypes.byref(processes), ctypes.sizeof(processes), None))
        for pid in processes.pids[:processes.count]:
            if pid in self.members:
                continue
            handle = self.api.OpenProcess(0x1000 | 0x100000, False, pid)
            if not handle:
                if ctypes.get_last_error() == 87:
                    continue
                raise ctypes.WinError(ctypes.get_last_error())
            owned = w.BOOL()
            try:
                _check(self.api.IsProcessInJob(handle, self.job, ctypes.byref(owned)))
                if owned.value:
                    self.members[pid] = handle
                    handle = None
            finally:
                if handle:
                    self.api.CloseHandle(handle)
        _check(self.api.TerminateJobObject(self.job, 1))

    def wait_empty(self, timeout):
        deadline = time.monotonic() + timeout
        while not self.empty():
            if time.monotonic() >= deadline:
                raise TimeoutError("owned process tree has not terminated")
            time.sleep(0.01)
        for handle in [self.process, *self.members.values()]:
            if handle and self.api.WaitForSingleObject(
                    handle, max(0, int((deadline - time.monotonic()) * 1000))) != 0:
                raise TimeoutError("owned process has not finished exiting")

    def close(self):
        try:
            if self.job:
                self.terminate()
                self.wait_empty(5)
        except Exception as exc:
            raise ProcessCleanupError("owned process tree cleanup could not be confirmed") from exc
        finally:
            for handle in self.members.values():
                self.api.CloseHandle(handle)
            self.members.clear()
            for name in ("thread", "process", "job"):
                handle = getattr(self, name, None)
                if handle:
                    self.api.CloseHandle(handle)
                    setattr(self, name, None)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def _cleanup_dir(folder: Path) -> None:
    deadline = time.monotonic() + 1.0
    while True:
        try:
            for name in ("stdin.bin", "stdout.bin", "stderr.bin"):
                target = folder / name
                if os.path.lexists(target):
                    os.unlink(target)
            if os.path.lexists(folder):
                os.rmdir(folder)
            return
        except FileNotFoundError:
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def run_supervised(cmd, *, cwd=None, env=None, timeout: float | None = DEFAULT_TIMEOUT_S,
                   cancel_check=None, stdin_bytes: bytes | None = None,
                   temp_dir: Path | str | None = None) -> SupervisedResult:
    """Run `cmd` inside an owned process tree with finite timeout, cancellation and tree kill.

    Uses file-backed stdout/stderr under `temp_dir` so lingering descendants cannot deadlock pipes,
    and kills the entire Windows Job Object (or POSIX process group) before returning.
    """
    argv = [str(c) for c in cmd]
    if not argv:
        raise ValueError("command must not be empty")
    effective_timeout = DEFAULT_TIMEOUT_S if timeout is None else timeout
    if (isinstance(effective_timeout, bool) or not isinstance(effective_timeout, (int, float))
            or not math.isfinite(effective_timeout)):
        raise ValueError(f"expected finite timeout seconds, got {timeout!r}")
    t0 = time.monotonic()
    if cancel_check is not None and cancel_check():
        return SupervisedResult(130, b"", b"", time.monotonic() - t0, cancelled=True)
    if effective_timeout <= 0:
        return SupervisedResult(124, b"", b"", time.monotonic() - t0, timed_out=True)

    exe = _resolve_executable(argv[0], env, cwd)
    base_tmp = Path(temp_dir) if temp_dir is not None else None
    if base_tmp is not None:
        base_tmp.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="kai-proc-", dir=str(base_tmp) if base_tmp else None))
    deadline = t0 + effective_timeout
    timed_out = cancelled = False
    code: int | None = None
    try:
        out_path, err_path = scratch / "stdout.bin", scratch / "stderr.bin"
        in_path = scratch / "stdin.bin"
        if stdin_bytes is not None:
            in_path.write_bytes(stdin_bytes)
        if cancel_check is not None and cancel_check():
            return SupervisedResult(130, b"", b"", time.monotonic() - t0, cancelled=True)
        if time.monotonic() >= deadline:
            return SupervisedResult(124, b"", b"", time.monotonic() - t0, timed_out=True)
        in_ctx = in_path.open("rb") if stdin_bytes is not None else contextlib.nullcontext(None)
        if os.name == "nt":
            with in_ctx as in_f, out_path.open("wb") as out_f, err_path.open("wb") as err_f:
                with OwnedProcessTree([exe, *argv[1:]], env=env, cwd=cwd,
                                      stdout=out_f, stderr=err_f, stdin=in_f) as tree:
                    if cancel_check is not None and cancel_check():
                        cancelled = True
                    elif time.monotonic() >= deadline:
                        timed_out = True
                    else:
                        tree.resume()
                        while True:
                            if cancel_check is not None and cancel_check():
                                cancelled = True
                                break
                            left = deadline - time.monotonic()
                            if left <= 0:
                                timed_out = True
                                break
                            code = tree.wait(min(0.05, left))
                            if code is not None:
                                break
                    if cancelled or timed_out or not tree.empty():
                        tree.terminate()
                    tree.wait_empty(5)
        else:
            with in_ctx as in_f, out_path.open("wb") as out_f, err_path.open("wb") as err_f:
                proc = subprocess.Popen(
                    [exe, *argv[1:]], cwd=str(cwd) if cwd is not None else None, env=env,
                    stdin=in_f if in_f is not None else subprocess.DEVNULL,
                    stdout=out_f, stderr=err_f, start_new_session=True,
                )
                try:
                    while True:
                        if cancel_check is not None and cancel_check():
                            cancelled = True
                            break
                        left = deadline - time.monotonic()
                        if left <= 0:
                            timed_out = True
                            break
                        try:
                            code = proc.wait(timeout=min(0.05, left))
                            break
                        except subprocess.TimeoutExpired:
                            continue
                finally:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait(timeout=5)
        out_bytes = out_path.read_bytes() if out_path.exists() else b""
        err_bytes = err_path.read_bytes() if err_path.exists() else b""
    finally:
        _cleanup_dir(scratch)
    final_rc = 130 if cancelled else 124 if timed_out else (code if code is not None else 1)
    return SupervisedResult(final_rc, out_bytes, err_bytes, time.monotonic() - t0,
                            timed_out=timed_out, cancelled=cancelled)
