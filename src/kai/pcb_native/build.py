"""Build a reviewed native kernel with MSVC x64; never use historical executables.

Usage: python scripts/pcb_native/build.py [--operation geodesic|route] [--output DIRECTORY | --register]
--register (setup.ps1) keeps a registered kernel that still verifies, otherwise
builds one and registers it in tools/pcb-native/kernels.json (register()).
Each operation in OPERATIONS has its own source, executable, wire protocol and
compiled limits; every record has the same kai.pcb-native-build/2 structure.
The toolchain comes only from vswhere (an instance with COMPONENT below) and
that instance's vcvars64.bat; if either is unavailable the build fails with
MsvcUnavailable. No other compiler (PATH gcc included) is ever tried. Every
tool (vswhere, vcvars64, cl, link) runs through run_contained: output in
files, a timeout, and its whole process tree ended when it exits.
Default output is gitignored tools/pcb-native/<unique-build>/; stdout is JSON.
Every build gets a new directory, so existing binaries/provenance are untouched.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time


HERE = Path(__file__).resolve().parent
_CAND_ROOT = HERE.parents[2]
ROOT = Path(os.environ["KAI_WORKBENCH"]) if os.environ.get("KAI_WORKBENCH") else (
    _CAND_ROOT if (_CAND_ROOT / "pyproject.toml").is_file() or (_CAND_ROOT / "tools" / "lock.json").is_file()
    else HERE.parent
)
# The reviewed source, executable, wire protocol and the hard limits compiled
# into that source; the adapters accept a record only for their operation.
OPERATIONS = {
    "geodesic": {"source": HERE / "geo.c", "binary": "geo.exe", "protocol": "kai.geodesic-wire/1",
                 "limits": {"max_cells": 32_000_000, "max_queue": 1_000_000,
                            "max_bytes": 512 * 1024 * 1024}},
    "route": {"source": HERE / "route.c", "binary": "route.exe", "protocol": "kai.route-wire/2",
              "limits": {"max_layers": 32, "max_via_kinds": 8, "max_cells": 32_000_000,
                         "max_queue": 32_000_000, "max_path": 4_000_000, "max_labels": 32_000_000,
                         "max_bytes": 2 * 1024 ** 3, "max_cost": 1_000_000_000}},
}
COMPONENT = "Microsoft.VisualStudio.Component.VC.Tools.x86.x64"
# /D_CRT_SECURE_NO_WARNINGS keeps standard C fopen() legal under /WX (C4996);
# /Brepro makes rebuilds byte-identical, so reviewers can compare hashes.
FLAGS = ("/nologo", "/std:c11", "/TC", "/O2", "/fp:precise", "/W4", "/WX", "/MT",
         "/D_CRT_SECURE_NO_WARNINGS", "/Brepro")
LINK_FLAGS = ("/MACHINE:X64", "/Brepro")
TARGET = {"arch": "x64", "pe_machine": "0x8664"}
SCHEMA = "kai.pcb-native-build/2"
# cl/link take extra options from CL/_CL_/LINK/_LINK_, and vcvars64 extends
# inherited include/library paths, so none may leak into a recorded build.
INHERITED = ("CL", "_CL_", "LINK", "_LINK_", "INCLUDE", "LIB", "LIBPATH", "EXTERNAL_INCLUDE")


class MsvcUnavailable(RuntimeError):
    """vswhere/vcvars64 cannot provide MSVC x64; there is deliberately no fallback."""


class ToolTimeout(RuntimeError):
    """run_contained ended a tool at its timeout; its whole process tree has exited."""


def _unavailable(reason):
    return MsvcUnavailable(
        f"MSVC x64 unavailable: {reason}. Install Visual Studio Build Tools with "
        f"{COMPONENT}; no other compiler is used.")


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def pe_header(path):
    """Return (COFF machine, optional-header magic); x64 PE32+ is (0x8664, 0x20B)."""
    with Path(path).open("rb") as stream:
        head = stream.read(4096)
    offset = int.from_bytes(head[60:64], "little") if head[:2] == b"MZ" else len(head)
    if len(head) < offset + 26 or head[offset:offset + 4] != b"PE\0\0":
        raise ValueError(f"not a PE image: {path}")
    return (int.from_bytes(head[offset + 4:offset + 6], "little"),
            int.from_bytes(head[offset + 24:offset + 26], "little"))


def command(compiler, source, binary):
    """The exact cl.exe command line; NativeBackend recomputes it from a record."""
    binary = Path(binary)
    return [str(compiler), *FLAGS, f"/Fo{binary.with_suffix('.obj')}", f"/Fe{binary}",
            str(source), "/link", *LINK_FLAGS]


def _text(raw):
    return raw.decode("utf-8", errors="replace").strip()


class _Limits(ctypes.Structure):
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION with the basic limits inlined.
    _fields_ = [("user_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                ("flags", ctypes.c_uint32), ("min_ws", ctypes.c_size_t),
                ("max_ws", ctypes.c_size_t), ("processes", ctypes.c_uint32),
                ("affinity", ctypes.c_size_t), ("priority", ctypes.c_uint32),
                ("scheduling", ctypes.c_uint32), ("io", ctypes.c_uint64 * 6),
                ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]


class _Members(ctypes.Structure):
    # JOBOBJECT_BASIC_PROCESS_ID_LIST with room for 256 process IDs
    _fields_ = [("assigned", ctypes.c_uint32), ("listed", ctypes.c_uint32),
                ("pids", ctypes.c_size_t * 256)]


class _Thread(ctypes.Structure):
    # THREADENTRY32
    _fields_ = [("size", ctypes.c_uint32), ("usage", ctypes.c_uint32),
                ("thread", ctypes.c_uint32), ("owner", ctypes.c_uint32),
                ("base_priority", ctypes.c_int32), ("delta_priority", ctypes.c_int32),
                ("flags", ctypes.c_uint32)]


def _kernel32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword, flag = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    for name, arguments, result in (
            ("CreateJobObjectW", (handle, ctypes.c_wchar_p), handle),
            ("SetInformationJobObject", (handle, flag, handle, dword), flag),
            ("QueryInformationJobObject", (handle, flag, handle, dword, handle), flag),
            ("AssignProcessToJobObject", (handle, handle), flag),
            ("TerminateJobObject", (handle, dword), flag),
            ("CreateToolhelp32Snapshot", (dword, dword), handle),
            ("Thread32First", (handle, handle), flag),
            ("Thread32Next", (handle, handle), flag),
            ("OpenThread", (dword, flag, dword), handle),
            ("ResumeThread", (handle,), dword),
            ("OpenProcess", (dword, flag, dword), handle),
            ("IsProcessInJob", (handle, handle, handle), flag),
            ("WaitForSingleObject", (handle, dword), dword),
            ("CloseHandle", (handle,), flag)):
        function = getattr(k, name)
        function.argtypes, function.restype = arguments, result
    return k


def _check(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


def _resume(k, pid):
    """Resume a CREATE_SUSPENDED process; Popen keeps no handle to its thread."""
    snapshot = k.CreateToolhelp32Snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
    if snapshot in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    resumed = 0
    try:
        entry = _Thread(size=ctypes.sizeof(_Thread))
        more = k.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.owner == pid:
                thread = _check(k.OpenThread(0x2, False, entry.thread))  # THREAD_SUSPEND_RESUME
                try:
                    if k.ResumeThread(thread) == 0xFFFFFFFF:
                        raise ctypes.WinError(ctypes.get_last_error())
                finally:
                    k.CloseHandle(thread)
                resumed += 1
            more = k.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        k.CloseHandle(snapshot)
    if not resumed:
        raise RuntimeError(f"cannot resume suspended process {pid}")


def _end(k, job, process):
    """Kill the tool and every job member; return once each has fully exited.

    A terminated process leaves the job's member list before it releases its
    handles (measured: an output file stayed locked ~2 ms after the list was
    empty), so members are opened before TerminateJobObject and waited on.
    """
    process.kill()  # covers a failed assignment; a no-op once the tool exited
    process.wait(timeout=10)
    deadline = time.monotonic() + 10
    while True:
        members = _Members()
        _check(k.QueryInformationJobObject(job, 3, ctypes.byref(members),
                                           ctypes.sizeof(members), None))
        if not members.listed:
            return
        if time.monotonic() > deadline:
            raise RuntimeError("tool helper processes did not exit after termination")
        handles = []
        try:
            for pid in members.pids[:members.listed]:
                handle = k.OpenProcess(0x00101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED
                inside = ctypes.c_int()
                if handle and k.IsProcessInJob(handle, job, ctypes.byref(inside)) and inside.value:
                    handles.append(handle)
                elif handle:
                    k.CloseHandle(handle)  # that member was freed and its PID reused
            _check(k.TerminateJobObject(job, 1))
            for handle in handles:
                if k.WaitForSingleObject(handle, max(0, int((deadline - time.monotonic()) * 1000))):
                    raise RuntimeError("tool helper processes did not exit after termination")
        finally:
            for handle in handles:
                k.CloseHandle(handle)


def run_contained(command, *, name, folder, env, timeout):
    """Run a tool; return (returncode, stdout bytes, stderr bytes).

    cl.exe may start vctip.exe (telemetry), which outlives it and inherits its
    output handles, so captured pipes might never reach EOF. Output therefore
    goes to files in a private folder under folder (also the tool's TMP/TEMP,
    removed afterwards); the tool starts suspended inside a kill-on-close Job
    Object, so no descendant escapes it, and once the tool exits or exceeds
    timeout seconds (ToolTimeout) every member is terminated and waited for.
    """
    k = _kernel32()
    logs = Path(tempfile.mkdtemp(prefix="tool-", dir=folder))
    job = k.CreateJobObjectW(None, None)
    try:
        _check(job)
        limits = _Limits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        _check(k.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        environment = dict(os.environ if env is None else env, TMP=str(logs), TEMP=str(logs))
        with (logs / "stdout").open("xb") as out, (logs / "stderr").open("xb") as err:
            process = subprocess.Popen(command, cwd=folder, env=environment,
                                       stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                       creationflags=0x4)  # CREATE_SUSPENDED
        try:
            _check(k.AssignProcessToJobObject(job, int(process._handle)))
            _resume(k, process.pid)
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise ToolTimeout(f"{name} timed out after {timeout} s") from exc
        finally:
            _end(k, job, process)
        return returncode, (logs / "stdout").read_bytes(), (logs / "stderr").read_bytes()
    finally:
        if job:
            k.CloseHandle(job)
        shutil.rmtree(logs)


def find_msvc(folder):
    """Return (toolchain record, cl.exe, link.exe, environment) from vswhere + vcvars64.

    Tool output and TMP/TEMP files live briefly under the existing folder.
    """
    if os.name != "nt":
        raise _unavailable("builds require Windows")
    program_files = os.environ.get("ProgramFiles(x86)")
    if not program_files:
        raise _unavailable("ProgramFiles(x86) is unset, so vswhere.exe cannot be located")
    vswhere = Path(program_files) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if not vswhere.is_file():
        raise _unavailable(f"vswhere.exe not found at {vswhere}")
    code, out, err = run_contained(
        [str(vswhere), "-latest", "-products", "*", "-requires", COMPONENT, "-format", "json",
         "-utf8"], name="vswhere.exe", folder=folder, env=None, timeout=60)
    if code:
        raise _unavailable(f"vswhere failed ({code}): {_text(err)}")
    instances = json.loads(out.decode("utf-8"))
    if not instances:
        raise _unavailable(f"vswhere found no installation with {COMPONENT}")
    instance = instances[0]
    vcvars = Path(instance["installationPath"]) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
    if not vcvars.is_file():
        raise _unavailable(f"vcvars64.bat not found at {vcvars}")
    clean = {key: value for key, value in os.environ.items() if key.upper() not in INHERITED}
    clean["VSCMD_SKIP_SENDTELEMETRY"] = "1"
    shell = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
    dump = "import json,os,sys;sys.stdout.write(json.dumps(dict(os.environ)))"
    code, out, err = run_contained(
        f'"{shell}" /d /s /c "call "{vcvars}" 1>&2 && "{sys.executable}" -c "{dump}""',
        name="vcvars64.bat", folder=folder, env=clean, timeout=120)
    if code:
        raise _unavailable(f"vcvars64.bat failed ({code}): {_text(err)[-2000:]}")
    env = json.loads(out.decode("ascii"))
    bindir = (Path(env.get("VCTOOLSINSTALLDIR", "")) / "bin" / "Hostx64" / "x64").resolve()
    tools = [shutil.which(name, path=env.get("PATH", "")) for name in ("cl.exe", "link.exe")]
    if ((env.get("VSCMD_ARG_HOST_ARCH"), env.get("VSCMD_ARG_TGT_ARCH")) != ("x64", "x64")
            or None in tools or any(Path(tool).resolve().parent != bindir for tool in tools)):
        raise _unavailable(f"vcvars64.bat did not select x64-hosted x64 cl.exe/link.exe in {bindir}")
    toolchain = {
        "vswhere": str(vswhere), "vcvars": str(vcvars),
        "installation_path": instance["installationPath"],
        "installation_version": instance["installationVersion"],
        "product": instance["productId"], "vc_tools_version": env.get("VCTOOLSVERSION"),
        "windows_sdk_version": env.get("WINDOWSSDKVERSION", "").rstrip("\\"),
        "ucrt_version": env.get("UCRTVERSION"), "host_arch": "x64", "target_arch": "x64",
    }
    return toolchain, *(Path(tool).resolve() for tool in tools), env


def _banner(tool, env, folder):
    _, out, err = run_contained([str(tool)], name=tool.name, folder=folder, env=env, timeout=60)
    line = next((item.strip() for item in _text(err + out).splitlines() if item.strip()), "")
    version = re.search(r"\d+(?:\.\d+){2,3}", line)
    if not line.startswith("Microsoft") or version is None:
        raise RuntimeError(f"cannot read the {tool.name} version banner: {line!r}")
    return line, version.group()


def build(output=None, operation="geodesic"):
    if operation not in OPERATIONS:
        raise ValueError(f"unknown native operation {operation!r}; expected one of {sorted(OPERATIONS)}")
    base = Path(output) if output is not None else ROOT / "tools" / "pcb-native"
    base.mkdir(parents=True, exist_ok=True)
    stem = Path(OPERATIONS[operation]["binary"]).stem
    folder = Path(tempfile.mkdtemp(prefix=f"{stem}-", dir=base)).resolve()
    try:
        record = _compile(folder, OPERATIONS[operation])
    except BaseException as exc:
        # A failed build keeps nothing; the tool output is in the exception.
        try:
            shutil.rmtree(folder)
        except OSError as cleanup:
            exc.add_note(f"could not remove {folder}: {cleanup}")
        raise
    provenance = folder / "provenance.json"
    with provenance.open("x", encoding="utf-8") as stream:
        json.dump(record, stream, indent=2, allow_nan=False)
        stream.write("\n")
    return provenance


def _compile(folder, operation):
    toolchain, compiler, linker, env = find_msvc(folder)
    source, binary = operation["source"], folder / operation["binary"]
    hashes = {path: sha256(path) for path in (source, compiler, linker)}
    compiler_banner, compiler_version = _banner(compiler, env, folder)
    linker_banner, linker_version = _banner(linker, env, folder)
    cmd = command(compiler, source, binary)
    code, out, err = run_contained(cmd, name="cl.exe", folder=folder, env=env, timeout=300)
    messages = _text(out + err)
    if code:
        raise RuntimeError(f"MSVC build failed ({code}):\n{messages}")
    if any(sha256(path) != digest for path, digest in hashes.items()):
        raise RuntimeError("source or MSVC toolchain changed during compilation")
    if pe_header(binary) != (int(TARGET["pe_machine"], 16), 0x20B):
        raise RuntimeError("MSVC output is not an x64 PE32+ image")
    binary.with_suffix(".obj").unlink()
    record = {
        "schema": SCHEMA, "protocol": operation["protocol"],
        "built_at": datetime.now(timezone.utc).isoformat(),
        "source": {"path": str(source), "sha256": hashes[source]},
        "build_script": {"path": str(Path(__file__).resolve()),
                         "sha256": sha256(__file__)},
        "toolchain": toolchain,
        "compiler": {"kind": "msvc", "path": str(compiler), "banner": compiler_banner,
                     "version": compiler_version, "sha256": hashes[compiler]},
        "linker": {"path": str(linker), "banner": linker_banner,
                   "version": linker_version, "sha256": hashes[linker]},
        "flags": list(FLAGS), "link_flags": list(LINK_FLAGS), "command": cmd,
        "target": dict(TARGET),
        "binary": {"path": str(binary), "sha256": sha256(binary)},
        "limits": dict(operation["limits"]),
        "compiler_output": messages,
    }
    return record


class RegistrationError(RuntimeError):
    """The build record or the existing registration is unfit; the registration was not changed."""


def register(provenance, operation, registration=None):
    """Pin one verified build record of `operation` in kai's kernel registration and return its path.

    registration defaults to kailib.core.NATIVE_KERNELS (kai.pcb-native-kernels/1, the only place kai
    selects a native kernel from). The record must lie inside the registration's folder and verify as
    this operation's MSVC x64 build (kailib.pcb_native.BuildRecord, the check core.native_kernel repeats
    before every use) before anything is written. The other operations' entries are kept, also against a
    concurrent registration (the read-merge-swap holds <registration>.lock); an existing file that is not
    such a registration is never overwritten. The new registration is written to a
    temporary file in the same folder and swapped in with one os.replace, so readers see the old or the
    new file, never a partial one."""
    from kai import core
    from kai.pcb_geodesic import BackendError
    from kai.pcb_native import BuildRecord
    if operation not in OPERATIONS:
        raise RegistrationError(f"unknown native operation {operation!r}; expected one of {sorted(OPERATIONS)}")
    registration = Path(os.path.abspath(registration or core.NATIVE_KERNELS))
    folder = registration.parent
    record = Path(os.path.abspath(provenance))
    if not record.is_relative_to(folder):
        raise RegistrationError(f"the build record {record} must lie inside {folder}")
    digest = sha256(record)
    try:
        BuildRecord(record, record_sha256=digest, operation=operation)
    except BackendError as exc:
        raise RegistrationError(f"{record} is not a verified {operation} build: {exc}") from None
    with _registry_lock(registration):  # read, merge and swap as one step: no concurrent entry is lost
        registry = {"schema": core.NATIVE_KERNELS_SCHEMA, "kernels": {}}
        if registration.exists():
            try:
                registry = json.loads(registration.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RegistrationError(f"unreadable registration {registration} ({exc}); fix or remove it") \
                    from None
            if (not isinstance(registry, dict) or registry.get("schema") != core.NATIVE_KERNELS_SCHEMA
                    or not isinstance(registry.get("kernels"), dict)):
                raise RegistrationError(f"{registration} is not a {core.NATIVE_KERNELS_SCHEMA} registration; "
                                        "fix or remove it")
        registry["kernels"][operation] = {"build_record": record.relative_to(folder).as_posix(),
                                          "build_record_sha256": digest}
        fd, temporary = tempfile.mkstemp(prefix=".kernels-", suffix=".json", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(registry, stream, indent=1, allow_nan=False)
                stream.write("\n")
            os.replace(temporary, registration)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
    return registration


REGISTRY_LOCK_WAIT = 60.0  # seconds a registration waits for another one of the same file


@contextlib.contextmanager
def _registry_lock(registration):
    """Holds the OS lock of <registration>.lock (msvcrt; MSVC x64 builds are Windows-only). The OS drops it
    when the holding process dies, so a crashed registration never blocks the next one."""
    import msvcrt
    lock = registration.with_name(registration.name + ".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
    try:
        deadline = time.monotonic() + REGISTRY_LOCK_WAIT
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RegistrationError(f"another registration still holds {lock} after "
                                            f"{REGISTRY_LOCK_WAIT:.0f} s; try again") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def ensure(operation):
    """Keep a registered kernel of `operation` that still verifies (core.native_kernel); otherwise build one
    into the registration's folder and register it. Returns (record path, whether it was built now)."""
    from kai import core
    try:
        return Path(core.native_kernel(operation)["build_record"]), False
    except core.NativeKernelError:
        pass
    provenance = build(core.NATIVE_KERNELS.parent, operation)
    register(provenance, operation)
    return provenance, True


if __name__ == "__main__":
    src_dir = HERE.parents[1]
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation", choices=sorted(OPERATIONS), default="geodesic")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--register", action="store_true",
                        help="keep the registered kernel of --operation if it still verifies, otherwise build one "
                             "into tools/pcb-native/ and register it in tools/pcb-native/kernels.json (setup.ps1)")
    args = parser.parse_args()
    if args.register and args.output is not None:
        parser.error("--register builds into the registration's folder; --output does not apply")
    try:
        if args.register:
            provenance, built = ensure(args.operation)
        else:
            provenance, built = build(args.output, args.operation), True
    except (MsvcUnavailable, RegistrationError) as exc:
        sys.exit(f"build.py: {exc}")
    print(json.dumps({"operation": args.operation, "provenance": str(provenance), "built": built,
                      **({"registered": True} if args.register else {})}))
