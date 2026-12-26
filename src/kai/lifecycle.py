"""Run lifecycle: start/resume, list, the per-run lock, and close (verified archive, then delete)."""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import itertools
import json
import math
import os
import stat
import sys
import time
from pathlib import Path

from .core import (
    ARCHIVE, RUNS, copy_file, die, entry_problem, inside_unlinked, is_link, now, path_hazard, print_json, read_json,
    remove_tree, set_active_run, sha256_file, write_bytes, write_json,
)
from .check_inputs import read_record
from .run import Run, _iter_tree, _walk, kind_errors, layout_errors, read_journal
from .profiles import profile_notes_warnings, run_profile, style_info
from .project import FORMATS_NOT_RECORDED, SOURCE_LISTING, format_warnings, init_run, resolve_project
from . import library, project

LOCK_NAME = ".kai-lock"
STALE_DAYS = 14
ROLLBACK_NOTE = ("closing ends rollback: snapshots/ and candidates/ are not archived; after closing, revert "
                 "changes applied to the source with the source's own git or backups")
# Journal events after `final` that change what final checked.
_CHANGING_EVENTS = {"accept", "optimize-accept", "manual-edit", "rollback", "bench-prep", "gate", "profile",
                    "rules-refresh"}


# --------------------------------------------------------------------------
# run lock: runs/<run>/.kai-lock held by every mutating command (taken in cli.main)
# --------------------------------------------------------------------------

def _process(pid: int) -> tuple[bool, float | None]:
    """(process exists, its creation time in epoch seconds where the OS reports it)."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False, None
        except PermissionError:
            return True, None
        return True, None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    k32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(ctypes.c_ulonglong),) * 4
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() == 5, None  # ERROR_ACCESS_DENIED: exists, owned by someone else
    try:
        code = wintypes.DWORD()
        if k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value != 259:  # STILL_ACTIVE
            return False, None
        t = [ctypes.c_ulonglong() for _ in range(4)]
        if not k32.GetProcessTimes(h, *(ctypes.byref(x) for x in t)):
            return True, None
        return True, t[0].value / 1e7 - 11644473600  # FILETIME (100 ns since 1601) -> epoch
    finally:
        k32.CloseHandle(h)


def _alive(rec: dict) -> bool:
    """The lock holder still runs: its pid exists and (where known) is the same process, not a reused pid."""
    pid = rec.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    exists, created = _process(pid)
    if not exists:
        return False
    held = rec.get("proc_created")
    return held is None or created is None or abs(created - held) < 1.0


# The lock is an OS lock on an open handle of <run>/.kai-lock (msvcrt.locking / fcntl.flock): only one
# handle can hold it, and the OS drops it when the holding process dies, so a crashed holder never blocks
# and two processes can never both take it. The file's JSON (pid, command, start time) is for display.
_held: dict[str, int] = {}  # run folder -> descriptor through which this process holds its lock
_LOCK_BYTE = 1 << 20  # Windows locks are mandatory: lock a byte past the record so readers can read it
_BINARY = getattr(os, "O_BINARY", 0)
_LOCK_WAIT = 3.0  # legacy settling budget for an incomplete or releasing lock record


def _key(run_dir: Path) -> str:
    return os.path.normcase(os.path.realpath(run_dir))


def _os_lock(fd: int) -> bool:
    """Take the OS lock through fd without waiting; False when another handle holds it."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, _LOCK_BYTE, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _os_unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, _LOCK_BYTE, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


def _probe(path: Path) -> bool | None:
    """True when some handle holds the OS lock on `path`, False when not, None when there is no file (or it is
    a link or hard link, which kai never opens: see acquire_lock)."""
    if entry_problem(path):
        return None
    for _ in range(10):
        try:
            fd = os.open(path, os.O_RDONLY | _BINARY)
        except FileNotFoundError:
            return None
        except PermissionError:  # Windows: the file is being deleted or replaced right now
            time.sleep(0.02)
            continue
        try:
            if not _os_lock(fd):
                return True
            _os_unlock(fd)
            return False
        finally:
            os.close(fd)
    return True  # still busy: report it held rather than guess it free


def _record(path: Path) -> dict | None:
    """The lock file's JSON record; None when the file is gone, {} when it is empty or unreadable."""
    if problem := entry_problem(path):
        return {"note": f"{LOCK_NAME} {problem}: not read"}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError):  # PermissionError while it is deleted/replaced, invalid UTF-8
        return {"note": "lock record unreadable right now"}
    if not text.strip():
        return {}
    try:
        rec = json.loads(text)
    except ValueError:
        return {"note": "lock record is not valid JSON (being written?)"}
    return rec if isinstance(rec, dict) else {"note": "lock record is not a JSON object"}


def holds_lock(run_dir: Path) -> bool:
    return _key(run_dir) in _held


def read_lock(run_dir: Path) -> dict | None:
    """The lock record with `live` (a process holds the run lock now) added, or None when the run is not
    locked. Never blocks or raises for a busy, half-written or malformed lock file."""
    path = Path(run_dir) / LOCK_NAME
    if not holds_lock(run_dir) and (problem := entry_problem(path)):
        return {"live": False, "note": f"{LOCK_NAME} {problem}: kai does not open it, and refuses the run until it "
                                       "is removed"}
    live = True if holds_lock(run_dir) else _probe(path)
    if live is None:
        return None
    rec = _record(path)
    if not live and not rec:
        return None  # a released lock's empty file (Windows keeps it while another process has it open)
    rec = dict(rec or {})
    rec["live"] = live
    return rec


def _locked_message(run_dir: Path, rec: dict) -> str:
    return (f"run {run_dir.name} is locked by `{rec.get('command', 'another kai process')}` (pid "
            f"{rec.get('pid', '?')}, since {rec.get('started', '?')}). Wait until it finishes and retry; read-only "
            f"commands (status, list) still work. A lock whose process has exited is released by the OS.")


def _fd_is_path(fd: int, path: Path) -> bool:
    """The path still names the opened file itself (not a link to it)."""
    try:
        return os.path.samestat(os.fstat(fd), os.lstat(path))
    except OSError:
        return False


def _refuse_lock_file(run_dir: Path, problem: str):
    die(f"run {Path(run_dir).name} refused: {LOCK_NAME} {problem}. kai does not open it (writing the lock record "
        "would write into the other file); check what it points to and remove it by hand.")


def acquire_lock(run_dir: Path, command: str, wait_timeout: float = 0) -> bool:
    """Take the run lock; False if already held by this process. Zero refuses a known live holder immediately,
    but allows up to 3 seconds for incomplete/releasing records to settle. A positive timeout bounds all waiting.
    Refuses contention with exit 3 and unsafe paths with exit 2. The timeout must be finite and nonnegative.
    """
    if not math.isfinite(wait_timeout) or wait_timeout < 0:
        raise ValueError("wait_timeout must be finite and nonnegative")
    if holds_lock(run_dir):
        return False
    path = Path(run_dir) / LOCK_NAME
    rec = {"pid": os.getpid(), "command": command, "started": now(), "proc_created": _process(os.getpid())[1]}
    deadline = time.monotonic() + (wait_timeout or _LOCK_WAIT)
    holder: dict | None = None
    first_attempt = True
    while True:
        if not first_attempt and time.monotonic() >= deadline:
            die(_locked_message(Path(run_dir), holder or {}), 3)
        first_attempt = False
        if problem := entry_problem(path):
            _refuse_lock_file(run_dir, problem)
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | _BINARY, 0o644)
        except PermissionError:  # Windows: a releasing holder is deleting the file
            fd = None
        if fd is not None:
            try:
                fst = os.fstat(fd)
                if os.name != "nt" and fst.st_nlink == 0:
                    # A releasing owner unlinked this inode after open(). Close it and retry within the deadline.
                    continue
                if fst.st_nlink != 1 or not stat.S_ISREG(fst.st_mode) or (problem := entry_problem(path)):
                    _refuse_lock_file(run_dir, problem or "was linked to another file while being opened")
                # A releasing holder may unlink this file; only write if the path still names our handle.
                if _os_lock(fd) and _fd_is_path(fd, path):
                    os.ftruncate(fd, 0)
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.write(fd, json.dumps(rec).encode("utf-8"))
                    _held[_key(run_dir)] = fd
                    fd = None  # ownership transfers only after the record has been written
                    return True
            finally:
                if fd is not None:
                    os.close(fd)  # also releases an acquired OS lock on errors or KeyboardInterrupt
        holder = _record(path)
        if wait_timeout == 0 and holder and holder.get("pid") != os.getpid() and _alive(holder):
            die(_locked_message(Path(run_dir), holder), 3)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            die(_locked_message(Path(run_dir), holder or {}), 3)
        time.sleep(min(0.05, remaining))


def _close_held(run_dir: Path, unlink: bool) -> None:
    fd = _held.pop(_key(run_dir), None)
    if fd is None:
        return
    path = Path(run_dir) / LOCK_NAME
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)  # a file left behind holds no record
    if unlink and os.name != "nt" and _fd_is_path(fd, path):
        with contextlib.suppress(OSError):
            os.unlink(path)  # while still locked: a waiter that opened this file sees the path changed
    with contextlib.suppress(OSError):
        _os_unlock(fd)
    os.close(fd)
    if unlink and os.name == "nt":
        with contextlib.suppress(OSError):
            os.unlink(path)  # fails harmlessly while another process has the file open


def release_lock(run_dir: Path) -> None:
    _close_held(run_dir, unlink=True)


@contextlib.contextmanager
def run_lock(run_dir: Path, command: str, wait_timeout: float = 0):
    owned = acquire_lock(run_dir, command, wait_timeout=wait_timeout)
    try:
        yield
    finally:
        if owned:
            release_lock(run_dir)


# --------------------------------------------------------------------------
# run facts shared by start and list
# --------------------------------------------------------------------------

def _scan(run_dir: Path) -> tuple[int, float]:
    """Total file size and newest mtime under the run folder (links and junctions not followed). Entries removed
    meanwhile (another kai command at work in the run, or `kai close` deleting it) are skipped."""
    try:
        size, newest = 0, run_dir.stat().st_mtime
    except FileNotFoundError:
        return 0, 0.0
    for p in _walk(run_dir, vanished_ok=True):
        try:
            st = os.lstat(p)
        except OSError:  # removed or locked meanwhile (another kai command at work in the run)
            continue
        size += st.st_size
        newest = max(newest, st.st_mtime)
    return size, newest


def _real_child(d: Path) -> bool:
    """A real folder directly in runs/ (not a link or junction to somewhere else)."""
    return d.is_dir() and not is_link(d)


def run_info(run_dir: Path, stale_days: int = STALE_DAYS, size: bool = False) -> dict:
    if not _real_child(run_dir):
        return {"name": run_dir.name, "path": str(run_dir), "managed": False, "stale": False, "lock": None,
                "note": "a link or junction, not a run folder: not followed (kai never deletes it)"}
    try:
        meta = read_json(run_dir / "run.json")
    except (OSError, ValueError):
        meta = None
    meta = meta if isinstance(meta, dict) else None
    times = [dt.datetime.fromisoformat(e["at"]) for e in read_journal(run_dir) if e.get("at")] if meta else []
    total, newest = _scan(run_dir) if size or not times else (None, None)
    last = max(times) if times else dt.datetime.fromtimestamp(newest)
    info = {"name": run_dir.name, "path": str(run_dir), "managed": meta is not None}
    if size:
        info["size_bytes"] = total
    info["last_activity"] = last.isoformat(timespec="seconds")
    info["stale"] = dt.datetime.now() - last > dt.timedelta(days=stale_days)
    info["lock"] = read_lock(run_dir)
    if meta is None:
        info["note"] = "unmanaged: no run.json (not created by kai init)"
        return info
    final = read_json(run_dir / "reports" / "final.json") or {}
    kind = meta.get("kind", "project")
    source = _source(meta)
    hazard = path_hazard(source) if isinstance(source, str) else "not a path"
    info.update({"kind": kind, "created": meta.get("created"), f"source_{kind}": source,
                 # a UNC/device/stream path recorded in run.json is never touched (an SMB request sends credentials)
                 "source_exists": None if source and hazard else bool(source) and Path(source).exists(),
                 "gate": (meta.get("gate") or {}).get("status", "UNSET") if kind == "project" else None,
                 "final_verdict": (final.get("verdict") or {}).get("status")})
    if meta.get("closing"):
        info["closing"] = meta["closing"]
    if isinstance(meta.get("predecessor"), dict):
        info["predecessor"] = meta["predecessor"].get("run")
    return info


def list_runs(stale_days: int = STALE_DAYS) -> dict:
    """Every folder in runs/ (run_info with sizes) and the stale, source-missing and unmanaged ones."""
    entries = [run_info(d, stale_days, size=True) for d in sorted(RUNS.iterdir()) if d.is_dir() or is_link(d)] \
        if RUNS.exists() else []
    return {"runs_dir": str(RUNS), "stale_days": stale_days, "count": len(entries),
            "stale": [e["name"] for e in entries if e["stale"]],
            "source_missing": [e["name"] for e in entries if e.get("source_exists") is False],
            "unmanaged": [e["name"] for e in entries if not e["managed"]],
            "runs": entries}


def cmd_list(a) -> int:
    print_json({**list_runs(a.stale_days),
                "note": "kai list never deletes anything; ask the user, then `kai close <run> --status ...`."})
    return 0


# --------------------------------------------------------------------------
# start: resume the newest run of a project or create one through init
# --------------------------------------------------------------------------

def _source(meta: dict) -> str | None:
    """The run's source: the .kicad_pro of a project run, the library folder/file of a library run."""
    return meta.get("source_library") if meta.get("kind") == "library" else meta.get("source_project")


def _same_file(a: str | Path, b: str | Path) -> bool:
    """Same path after resolving links; a UNC/device/stream path is compared as written, never resolved."""
    if path_hazard(str(a)) or path_hazard(str(b)):
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def next_step(run: Run, events: list[dict], final: dict) -> dict:
    r = run.path.name
    names = [e.get("event") for e in events]
    gate = (run.meta.get("gate") or {}).get("status", "UNSET")
    if run.meta.get("closing"):
        return {"command": f"kai close {r} --status {run.meta['closing'].get('status', 'done')}",
                "why": f"archive {run.meta['closing'].get('archive')} is verified, but deleting the run stopped "
                       "part-way; close finishes against that archive"}
    if run.kind == "library":
        return library.next_step(run, final)
    if "final" in names:
        after = names[len(names) - 1 - names[::-1].index("final") + 1:]
        if any(n in _CHANGING_EVENTS for n in after):
            return {"command": f"kai final {r}", "why": "the run changed after the last final check"}
        v = (final.get("verdict") or {}).get("status")
        if v == "PASS":
            return {"command": f"kai report {r}; then, after the user confirms, kai close {r} --status done",
                    "why": "final verdict PASS"}
        if v == "FAIL":
            return {"command": f"fix the verdict reasons in work/, then kai final {r} "
                               f"(or, with the user's decision, kai close {r} --status blocked)",
                    "why": "final verdict FAIL: " + "; ".join(final["verdict"].get("reasons", []))}
        return {"command": f"kai final {r}", "why": "the last final check recorded no verdict"}
    erc_done = (run.reports / "erc-work.json").exists() or any(
        e.get("event") == "erc" and e.get("target") == "work" and not e.get("strict") for e in events)
    if not erc_done:
        return {"command": f"kai erc {r}; kai erc {r} --strict; kai netlist {r}", "why": "no ERC on the work copy yet"}
    if gate == "UNSET":
        for event, cmd in (("datasheets", f"kai datasheets {r}"), ("happy", f"kai happy {r}"),
                           ("review-merge", f"write the deep-review parts, then kai review-merge {r}")):
            if event not in names:
                return {"command": cmd, "why": "schematic gate unset: deep review not finished"}
        return {"command": f"kai gate {r} --status PASS|CONDITIONAL|BLOCKED --reason ...",
                "why": "deep review merged, schematic gate unset"}
    if gate == "BLOCKED":
        return {"command": f"fix the schematic in work/, re-run kai erc {r} --force and kai gate {r} ... "
                           f"(or, with the user's decision, kai close {r} --status blocked)",
                "why": "schematic gate BLOCKED"}
    decided = {e.get("candidate") for e in run.meta.get("accepted", []) + run.meta.get("rejected", [])}
    cdir = run.path / "candidates"
    pending = sorted(d.name for d in cdir.iterdir() if d.is_dir() and d.name not in decided) if cdir.exists() else []
    if pending:
        return {"command": f"kai compare {r}; then kai accept {r} <candidate> --reason ...",
                "why": f"candidates not accepted yet: {', '.join(pending)}"}
    return {"command": f"kai final {r} (or continue placement/routing per skills/kicad-verify-route/references/pcb-layout.md)",
            "why": f"schematic gate {gate}, no pending candidates"}


def _event_brief(e: dict) -> dict:
    out = {}
    for k, v in e.items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v[:160] if isinstance(v, str) else v
    return out


def _current_source_git(run: Run) -> dict | None:
    src = _source(run.meta)
    if not src:
        return None
    p = Path(src)
    if not p.exists():
        return None
    query_dir = p if (run.kind == "library" and p.is_dir()) else p.parent
    return project.source_git_state(query_dir) if query_dir.is_dir() else None


def _source_git_drift_warnings(action: str, recorded: dict | None, current: dict | None) -> list[str]:
    if action != "resumed" or not isinstance(recorded, dict) or not isinstance(current, dict):
        return []
    rec_branch, cur_branch = recorded.get("branch") or "(detached)", current.get("branch") or "(detached)"
    rec_commit, cur_commit = recorded.get("commit") or "", current.get("commit") or ""
    if rec_branch != cur_branch or rec_commit != cur_commit:
        return [f"source git moved since run creation: {rec_branch}@{rec_commit[:8]} -> "
                f"{cur_branch}@{cur_commit[:8]} (if copied board files changed, start a fresh run with --new)"]
    return []


def start_context(run: Run, action: str, others: list[dict], notes: list[str], *,
                  source_git_current: dict | None = None, extra_warnings: list[str] | None = None) -> dict:
    from .guidance import observe
    prof = run_profile(run)
    events = read_journal(run.path)
    info = run_info(run.path)
    final = read_json(run.reports / "final.json") or {}
    lib = run.kind == "library"
    base_warnings = library.library_warnings(run.meta.get("file_formats") or {}) if lib else format_warnings(run.meta)
    warnings = list(base_warnings) + list(extra_warnings or ())
    guidance = observe(run)
    ctx = {
        "action": action, "run": str(run.path), "kind": run.kind, "created": run.meta.get("created"),
        "profile": prof.get("_chain"), "design_policy": prof.get("design_policy"),
        "style": None if lib else style_info(prof),
        "profile_notes": str(run.path / "profile-notes.md"),
        "gate": None if lib else run.meta.get("gate"), "final_verdict": final.get("verdict"),
        "recent_events": [_event_brief(e) for e in events[-5:]],
        "next_step": guidance["hint"], "next": guidance,
        "last_activity": info["last_activity"], "stale": info["stale"], "stale_days": STALE_DAYS,
        f"source_{run.kind}": _source(run.meta), "source_exists": info["source_exists"],
        "source_git": run.meta.get("source_git"), "source_git_current": source_git_current,
        "lock": info["lock"], "file_formats": run.meta.get("file_formats"),
        "warnings": warnings,
        "predecessor": run.meta.get("predecessor"),
        "other_runs": [{k: o.get(k) for k in ("path", "created", "last_activity", "gate", "final_verdict",
                                              "predecessor")}
                       for o in others],
        "notes": notes,
    }
    if lib:
        ctx.update(inventory=run.meta.get("inventory"), models_copied=run.meta.get("models_copied"),
                   library_flow=library.LIBRARY_FLOW)
    return ctx


def _start_arguments(a) -> dict:
    """What binds a start job's reservation to its request. The successor fields are present only when used, so a
    reservation accepted before they existed stays valid."""
    out = {key: getattr(a, key, None) for key in ("project", "name", "profile", "new", "with_3d")}
    return out | {key: value for key in ("successor_of", "reason") if (value := getattr(a, key, None)) is not None}


def _predecessor(a, src: Path, kind: str) -> dict | None:
    """What a `--successor-of` run records about the run it follows, or None without one. The successor starts from
    the current source with nothing inherited, so this refuses when that source holds a change no validated
    publication record accounts for, or when the predecessor holds its own unpublished edit of such a changed file.
    The predecessor is only read."""
    from . import impact, source_apply
    ref, reason = getattr(a, "successor_of", None), (getattr(a, "reason", None) or "").strip()
    if not ref:
        if reason:
            die("--reason belongs to --successor-of")
        return None
    if not a.new or not reason:
        die("--successor-of needs --new and --reason TEXT")
    try:
        if hazard := path_hazard(ref):
            raise ValueError(f"{ref} is a {hazard}")
        old = impact.open_run(Path(ref) if os.path.isabs(ref) else RUNS / ref)
        run_json = sha256_file(old.meta_path)
        if old.kind != kind or not _same_file(_source(old.meta) or "", src):
            raise ValueError(f"it is a run of {_source(old.meta)}, not of {src}")
        source = project.verify_source(old, publish=False)
        if (source["source_root_problem"] or source["manifest_problems"] or not source["original_unchanged"]):
            raise ValueError("its source manifest or original/ is not intact")
        if changes := source_apply.unexplained_changes(source):
            unread = [f"{e['input']}: {e['reason']}" for e in source.get("external_runs_unread", [])]
            raise ValueError(f"source changes without a validated publication record: {'; '.join(changes)}"
                             + (f" (not read: {'; '.join(unread)})" if unread else ""))
        shared = {e["path"]: {k: e[k] for k in ("path", "sha256", "run", "record", "record_sha256")}
                  for e in source.get("explained_external_applies", [])}
        unpublished = impact.unpublished_work(old)
        root, published = Path(old.meta["source_root"]), set(map(Path, shared))
        if lost := [rel for rel in unpublished if root / rel in published]:
            raise ValueError(f"its work/ holds other, unpublished edits of files published since: {', '.join(lost)}")
        if sha256_file(impact.open_run(old.path).meta_path) != run_json:
            raise ValueError("it changed while it was read")
    except (OSError, ValueError) as exc:
        die(f"--successor-of {ref} refused: {exc}")
    return {"run": old.path.name, "run_json_sha256": run_json,
            "manifest_sha256": sha256_file(old.path / "source-manifest.json"), "reason": reason,
            "shared_changes": [shared[p] for p in sorted(shared)], "unpublished_work": unpublished}


def _start_plan(a):
    p = Path(a.project)
    lib = library.library_target(a.project)
    kind = "library" if lib is not None else "project"
    # A moved/deleted project can still resume its run (e.g. to close it); creating one needs the file.
    src = lib if lib is not None else p.resolve() if p.suffix == ".kicad_pro" and not p.exists() \
        else resolve_project(a.project)
    matches = []
    if RUNS.exists():
        for d in sorted(RUNS.iterdir()):
            try:
                meta = read_json(d / "run.json") if _real_child(d) else None
            except (OSError, ValueError):
                meta = None
            if isinstance(meta, dict) and meta.get("kind", "project") == kind and _source(meta) \
                    and _same_file(_source(meta), src):
                matches.append(run_info(d))
    matches.sort(key=lambda i: (i["last_activity"], i.get("created") or "", i["name"]))
    _predecessor(a, src, kind)  # refused before anything is created
    return src, kind, matches


def _start_selected(a, src, kind, matches) -> int:
    with_3d = getattr(a, "with_3d", False)
    notes = []
    predecessor = _predecessor(a, src, kind)
    if matches and not a.new:
        run, others, action = Run(Path(matches[-1]["path"])), matches[:-1], "resumed"
        if a.name or a.profile or with_3d:
            notes.append("--name/--profile/--with-3d apply only to a new run (use --new, or `kai profile` to change "
                         "the profile)")
        if others:
            notes.append(f"{len(others)} other run(s) of this {kind} exist; resumed the most recently active")
        if successors := [o["name"] for o in others if o.get("predecessor") == run.path.name]:
            notes.append(f"this run has a successor started from a newer source: {', '.join(successors)}")
        if kind == "project" and "file_formats" not in run.meta:
            notes.append(FORMATS_NOT_RECORDED)
        warnings = library.library_warnings(run.meta.get("file_formats") or {}) if kind == "library" \
            else format_warnings(run.meta)
        source_git_current = _current_source_git(run)
        extra_warnings = _source_git_drift_warnings(action, run.meta.get("source_git"), source_git_current) + \
            profile_notes_warnings(run.path)
        for w in warnings + extra_warnings:  # a new run's warnings were printed by init
            print(f"kai: warning: {w}", file=sys.stderr)
    elif kind == "library":
        run, summary = library.init_library_run(src, a.name, a.profile, with_3d)
        others, action = matches, "created"
        notes += summary["notes"]
        source_git_current = run.meta.get("source_git")
        extra_warnings = profile_notes_warnings(run.path)
    else:
        if with_3d:
            notes.append("--with-3d applies to library runs only; ignored")
        run, _summary = init_run(a.project, a.name, a.profile)
        others, action = matches, "created"
        source_git_current = run.meta.get("source_git")
        extra_warnings = profile_notes_warnings(run.path)
    if predecessor:
        if _predecessor(a, src, kind) != predecessor:
            die(f"the source or {predecessor['run']} changed while the run was copied: {run.path.name} was created, "
                "but is no successor", 1)
        run.meta["predecessor"] = predecessor
        run.save()
        run.journal("successor", of=predecessor["run"], reason=predecessor["reason"])
        if predecessor["unpublished_work"]:
            notes.append(f"{predecessor['run']} holds unpublished work that was not copied: "
                         f"{', '.join(predecessor['unpublished_work'])}; redo what is still wanted as an edit here")
    print_json(start_context(run, action, others, notes,
                             source_git_current=source_git_current, extra_warnings=extra_warnings))
    return 0


def cmd_start(a) -> int:
    return _start_selected(a, *_start_plan(a))


def _closed_with(request_id: str) -> Path | None:
    """The archive whose close.json names this job request: as its run (start-<request_id>), among its `jobs` or in
    a kept path."""
    for path in sorted(ARCHIVE.glob("*/close.json")):
        if is_link(path.parent) or is_link(path) or request_id.encode() not in path.read_bytes():
            continue
        record = read_record(path)  # a damaged one that holds the ID counts; the free text of a reason does not
        if (not isinstance(record, dict) or record.get("run") == f"start-{request_id}"
                or any(request_id in str(v) for k in ("jobs", "kept") for v in record.get(k) or [])):
            return path.parent
    return None


def reserve_start(a, request_id: str) -> dict:
    """Bind current resume selection, or reserve scratch before running the existing initializer."""
    from . import core, project
    from .job_schema import plain_id
    plain_id(request_id, job=True)
    if archive := _closed_with(request_id):
        raise ValueError(f"request {request_id} was already used by a run that is closed now ({archive}); "
                         "another run needs a new request_id")
    src, kind, matches = _start_plan(a)
    resumed = bool(matches and not a.new)
    if resumed:
        run_dir = Run(Path(matches[-1]["path"])).path
    else:
        project.check_target(src, "job source")
        if not src.exists():
            raise ValueError("new run source does not exist")
        RUNS.mkdir(parents=True, exist_ok=True)
        run_dir = RUNS / ("start-" + request_id)
        if not core.inside_unlinked(run_dir, RUNS):
            raise ValueError("unsafe start reservation")
        run_dir.mkdir(exist_ok=False)
        (run_dir / "scratch").mkdir()
    job_dir = run_dir / "scratch" / "jobs"
    if not core.inside_unlinked(job_dir, run_dir):
        raise ValueError("unsafe reservation job directory")
    job_dir.mkdir(exist_ok=True)
    job_dir = job_dir / request_id
    job_dir.mkdir(exist_ok=False)
    reservation = {
        "schema": "kai.start-reservation/1", "request_id": request_id, "run_id": run_dir.name,
        "action": "resumed" if resumed else "created", "source": str(src), "kind": kind,
        "matches": matches, "name": a.name or src.stem,
        "arguments": _start_arguments(a),
    }
    write_json(job_dir / "reservation.json", reservation)
    return reservation


def start_into_reservation(a, reservation: dict) -> int:
    from argparse import Namespace
    from . import core, project
    from .job_schema import plain_id
    run_id = plain_id(reservation["run_id"])
    request_id = plain_id(reservation["request_id"], job=True)
    run_dir = RUNS / run_id
    record = run_dir / "scratch" / "jobs" / request_id / "reservation.json"
    if (not core.inside_unlinked(record, RUNS) or core.entry_problem(record)
            or read_json(record) != reservation):
        raise ValueError("unsafe or mismatched start reservation")
    if reservation.get("schema") != "kai.start-reservation/1" or _start_arguments(a) != reservation["arguments"]:
        raise ValueError("start request does not match reservation")
    src, kind, matches = Path(reservation["source"]), reservation["kind"], reservation["matches"]
    if reservation["action"] == "resumed":
        if not matches or Path(matches[-1]["path"]) != run_dir:
            raise ValueError("resume selection does not match reservation")
        return _start_selected(a, src, kind, matches)
    if reservation["action"] != "created":
        raise ValueError("unknown reservation action")
    create_args = Namespace(**vars(a))
    create_args.new = True
    with project.reserved_run_destination(run_dir, reservation["name"]):
        return _start_selected(create_args, src, kind, matches)


# --------------------------------------------------------------------------
# close: archive package -> re-hash -> delete the run only when everything matches
# --------------------------------------------------------------------------

def _copy_file(src: Path, dst: Path) -> None:
    copy_file(src, dst, writable=False)  # like copy2, as a new file: never written through a name planted at dst


def _link_or_copy(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:  # e.g. archive on another volume
        _copy_file(src, dst)


def _keep_path(run: Run, ref: str) -> Path:
    """The --keep path as given (absolute, not resolved); it must lie inside the run with no link or junction
    on the way (itself included)."""
    p = Path(ref)
    if not p.is_absolute() and not os.path.lexists(p):
        p = run.path / p
    if not os.path.lexists(p):
        die(f"--keep path not found: {ref}")
    if os.path.normcase(os.path.realpath(p)) == os.path.normcase(str(run.path)):
        die("--keep names the run folder itself; name files or folders inside it")
    if not inside_unlinked(p, run.path):
        die(f"--keep path is outside the run, or reached through a link or junction: {ref}")
    return Path(os.path.abspath(p))


def _unique_archive(name: str) -> Path:
    """A new folder in archive/ (mkdir with exist_ok=False): a name already there, a link or junction included,
    is skipped, so close never writes into an existing folder."""
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    for i in itertools.count(1):
        d = ARCHIVE / (name if i == 1 else f"{name}-{i}")
        try:
            d.mkdir()
            return d
        except FileExistsError:
            continue


RECORD_FILES = ("run.json", "journal.jsonl", "source-manifest.json", SOURCE_LISTING, "critical-nets.json",
                "profile-notes.md", "review-notes.md")
RECORD_TREES = ("reports", "review", "analysis", "rules-baseline")
EXPORTS = "exports"  # <run>/exports/<label>/... (kai export), archived as exports/


def _tree_hashes(base: Path) -> dict:
    return {s.relative_to(base).as_posix(): sha256_file(s) for s in _iter_tree(base)}


def _datasheets(run: Run) -> Path | None:
    return run.project_files("work")["dir"] / "datasheets" if run.kind == "project" else None


def _tree_prefix(run: Run) -> str:
    """Archive folder of the work tree: project/ (an openable KiCad project) or library/ (the libraries)."""
    return run.kind


def _job_ids(run: Run) -> list[str]:
    jobs = run.path / "scratch" / "jobs"
    return sorted(p.name for p in jobs.iterdir()) if inside_unlinked(jobs, run.path) and jobs.is_dir() else []


def _build_archive(run: Run, dest: Path, keeps: list[Path]) -> tuple[dict, list[str]]:
    """Fill dest; returns ({archive-relative path: SHA-256 of what was archived}, links/junctions skipped)."""
    hashes: dict = {}
    skipped: list = []

    def put(src: Path, rel: str, link: bool = False) -> None:
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        hashes[rel] = sha256_file(src)
        (_link_or_copy if link else _copy_file)(src, dst)

    def put_tree(base: Path, prefix: str, link=lambda s: False) -> None:
        for s in _walk(base, skipped):
            put(s, f"{prefix}/{s.relative_to(base).as_posix()}", link(s))

    work, ds, prefix = run.tree("work"), _datasheets(run), _tree_prefix(run)
    for s in _iter_tree(work, skipped=skipped):
        if ds is None or ds not in s.parents:
            put(s, f"{prefix}/{s.relative_to(work).as_posix()}")
    for name in RECORD_FILES:
        p = run.path / name
        if os.path.lexists(p) and is_link(p):
            skipped.append(p)
        elif p.is_file():
            put(p, f"records/{name}")
    for name in RECORD_TREES:
        put_tree(run.path / name, f"records/{name}")
    put_tree(run.path / EXPORTS, EXPORTS)
    if ds is not None:
        put_tree(ds, "evidence/datasheets", lambda s: s.suffix.lower() == ".pdf")
    for k in keeps:
        if not inside_unlinked(k, run.path):  # reached through a link or junction: not followed
            skipped.append(k)
        elif k.is_dir():
            put_tree(k, f"kept/{Path(os.path.relpath(k, run.path)).as_posix()}")
        else:
            put(k, f"kept/{Path(os.path.relpath(k, run.path)).as_posix()}")
    work_h, orig_h = _tree_hashes(work), _tree_hashes(run.tree("original"))
    changes = {"basis": "SHA-256 of work/ vs original/ (kai copy exclusions applied, links not followed)",
               "added": sorted(set(work_h) - set(orig_h)), "deleted": sorted(set(orig_h) - set(work_h)),
               "changed": sorted(k for k in set(work_h) & set(orig_h) if work_h[k] != orig_h[k])}
    data = json.dumps(changes, indent=1, ensure_ascii=False).encode("utf-8")
    write_bytes(dest / "changes.json", data)
    hashes["changes.json"] = hashlib.sha256(data).hexdigest()
    return hashes, sorted({Path(os.path.relpath(p, run.path)).as_posix() for p in skipped})


def _completeness_errors(run: Run, hashes: dict) -> list[str]:
    """Checked against work/ itself, not run.json's copied_dirs: every work file (kai copy exclusions aside)
    is archived with the same SHA-256, project datasheets under evidence/datasheets/, the rest under project/."""
    work, ds, prefix = run.tree("work"), _datasheets(run), _tree_prefix(run)
    expected = {f"{prefix}/{s.relative_to(work).as_posix()}": s for s in _iter_tree(work)
                if ds is None or ds not in s.parents}
    if ds is not None:
        expected.update({f"evidence/datasheets/{s.relative_to(ds).as_posix()}": s for s in _walk(ds)})
    errors = []
    for rel, s in expected.items():
        name = s.relative_to(run.path).as_posix()
        if rel not in hashes:
            errors.append(f"work file not in the archive: {name}")
        elif sha256_file(s) != hashes[rel]:
            errors.append(f"work file differs from its archived copy: {name}")
    # run.json's kind must match what init copied (a project's kind flipped to library would skip the project
    # check below), and the archive must hold what that kind needs.
    errors += kind_errors(run.path, run.meta)
    if run.kind == "project":
        pro = run.project_files("work")["pro"]
        if f"project/{pro.relative_to(work).as_posix()}" not in hashes:
            errors.append(f"project file {pro.name} is not in the archive: project/ would not open in KiCad")
    else:
        libs = library.libraries(work, run.meta["copied_dirs"])
        files = list(libs["sym"].values()) + [p for fp in libs["fp"].values() for p in fp.values()]
        archived = [r for r in hashes if r.startswith("library/") and r.lower().endswith((".kicad_sym", ".kicad_mod"))]
        if not files:
            errors.append("work/ holds no symbol or footprint library: library/ in the archive would be empty")
        elif len(archived) < len(files):
            errors.append(f"library/ in the archive holds {len(archived)} library file(s), work/ {len(files)}")
        errors += [f"work/{rel} is missing: its libraries would not be archived" for rel in run.meta["copied_dirs"]
                   if not os.path.lexists(work / rel)]
    return errors


def _verify_archive(dest: Path, hashes: dict, record: dict) -> list[str]:
    errors, found = [], set()
    for root, _dirs, files in os.walk(dest):
        for name in files:
            p = Path(root) / name
            rel = p.relative_to(dest).as_posix()
            if rel == "close.json":
                continue
            found.add(rel)
            if rel not in hashes:
                errors.append(f"unexpected file in archive: {rel}")
            elif sha256_file(p) != hashes[rel]:
                errors.append(f"hash mismatch: {rel}")
    errors += [f"missing from archive: {rel}" for rel in sorted(set(hashes) - found)]
    if read_json(dest / "close.json") != record:
        errors.append("close.json does not read back as written")
    return errors


def _delete_run(path: Path) -> str | None:
    """Delete the run folder; run.json and the lock file go last, so an interrupted delete stays closeable."""
    try:
        remove_tree(path, RUNS, last=("run.json", LOCK_NAME))
    except (OSError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def refuse_if_closing(run_dir: Path) -> None:
    """For commands other than close, after taking the lock: a run whose archive close already verified (and
    whose deletion may have stopped part-way) takes no further changes."""
    try:
        meta = read_json(Path(run_dir) / "run.json")
    except (OSError, ValueError):
        meta = None
    if not isinstance(meta, dict):
        die(f"run {Path(run_dir).name} has no readable run.json (closed meanwhile?)", 3)
    if meta.get("closing"):
        die(f"run {Path(run_dir).name} is being closed: archive {meta['closing'].get('archive')} is verified and "
            f"deleting the run stopped part-way. Finish with `kai close {Path(run_dir).name} --status "
            f"{meta['closing'].get('status', 'done')}`; `kai status` and `kai list` still work.", 3)


def _close_failed(run: Run, dest: Path | None, errors: list[str]) -> int:
    if dest is not None:
        with contextlib.suppress(OSError):
            write_json(dest / "close-failed.json", {"at": now(), "errors": errors})
    run.journal("close-failed", archive=str(dest) if dest else None, errors=errors[:20])
    print_json({"closed": False, "run_kept": str(run.path), "archive": str(dest) if dest else None,
                "errors": errors[:50], "error_count": len(errors),
                "note": "the run was not deleted; " + ("the incomplete archive is marked by close-failed.json"
                                                        if dest else "no archive was started")})
    return 1


def _delete_verified(run: Run, dest: Path, record: dict, warnings: list[str]) -> int:
    not_archived = sorted(p.name for p in run.path.iterdir()
                          if p.name not in set(RECORD_FILES) | set(RECORD_TREES) | {"work", EXPORTS, LOCK_NAME})
    # Close this process's lock handle (Windows cannot delete an open file); run.json's `closing` record,
    # checked by every command after it takes the lock, keeps other commands out until the folder is gone.
    _close_held(run.path, unlink=False)
    err = _delete_run(run.path)
    set_active_run(None)  # nothing may recreate <run>/tmp/
    out = {"closed": err is None, "status": record.get("status"), "archive": str(dest),
           "files_archived": len(record["files"]), "verified": True, "run_deleted": err is None,
           "run": str(run.path), "kept": record.get("kept", []), "links_skipped": record.get("links_skipped", []),
           "not_archived": not_archived, "rollback": ROLLBACK_NOTE, "warnings": warnings}
    if err:
        out["delete_error"] = (f"archive verified, but deleting the run stopped part-way: {err}. Run `kai close "
                               f"{run.path.name} --status {record.get('status')}` again: it re-verifies this "
                               f"archive and finishes the deletion")
    print_json(out)
    return 0 if err is None else 1


def _resume_close(run: Run, a) -> int:
    """A previous close verified its archive and recorded it in run.json, then deleting stopped part-way:
    re-verify that same archive and finish deleting (no second archive)."""
    closing = run.meta["closing"]
    dest = Path(str(closing.get("archive", "")))
    errors, record = [], None
    try:
        if not (dest.is_dir() and not is_link(dest)
                and os.path.normcase(os.path.realpath(dest.parent)) == os.path.normcase(os.path.realpath(ARCHIVE))):
            errors.append(f"recorded archive is not a folder directly under {ARCHIVE}: {dest}")
        elif sha256_file(dest / "close.json") != closing.get("close_sha256"):
            errors.append("close.json changed since the archive was verified")
        else:
            record = read_json(dest / "close.json")
            if not isinstance(record, dict) or record.get("run") != run.path.name \
                    or not isinstance(record.get("files"), dict):
                errors.append("close.json does not describe this run")
            else:
                errors += _verify_archive(dest, record["files"], record)
    except Exception as exc:  # report, keep what is left of the run
        errors.append(f"{type(exc).__name__}: {exc}")
    if errors:
        print_json({"closed": False, "run_kept": str(run.path), "archive": str(dest), "errors": errors[:50],
                    "error_count": len(errors),
                    "note": "the archive recorded by the interrupted close no longer verifies; nothing more was "
                            "deleted. Inspect the archive and what is left of the run before deciding."})
        return 1
    warnings = ["finishing an interrupted close against its verified archive"]
    if a.status != record.get("status"):
        warnings.append(f"status {record.get('status')!r} of the verified archive kept (asked: {a.status!r})")
    if a.keep or a.reason:
        warnings.append("--keep/--reason ignored: the archive was verified before")
    return _delete_verified(run, dest, record, warnings)


def cmd_close(a) -> int:
    run = Run.resolve(a.run)  # Run admits only real folders directly under runs/
    lock = read_lock(run.path)
    if lock and lock["live"] and not holds_lock(run.path):
        die(_locked_message(run.path, lock), 3)
    if run.meta.get("closing"):
        return _resume_close(run, a)
    keeps = list({os.path.normcase(str(k)): k for k in (_keep_path(run, k) for k in a.keep or [])}.values())
    source_apply = run.path / "scratch" / "source-apply"
    if os.path.lexists(source_apply) and not any(k == source_apply or k in source_apply.parents for k in keeps):
        keeps.append(_keep_path(run, str(source_apply)))
    # Run refused a tampered copied_dirs/project_rel_dir/project_name (run.layout_errors); an archive also
    # needs work/ itself. Checked before any archive folder exists.
    errors = layout_errors(run.path, run.meta) + ([] if run.tree("work").is_dir() else ["work/ is missing"])
    if errors:
        return _close_failed(run, None, errors)
    final = read_json(run.reports / "final.json") or {}
    verdict = final.get("verdict")
    prof = run_profile(run)
    dest = _unique_archive(run.path.name)
    record = None
    try:
        hashes, links = _build_archive(run, dest, keeps)
        record = {"run": run.path.name, "kind": run.kind, f"source_{run.kind}": _source(run.meta),
                  "status": a.status, "reason": a.reason or "", "at": now(),
                  "gate": run.meta.get("gate"), "final_verdict": verdict,
                  "profile": prof.get("_chain"), "design_policy": prof.get("design_policy"),
                  "rollback": ROLLBACK_NOTE, "kept": [str(k) for k in keeps], "links_skipped": links,
                  "jobs": _job_ids(run), "files": hashes}
        write_json(dest / "close.json", record)
        errors = _verify_archive(dest, hashes, record) + _completeness_errors(run, hashes)
    except Exception as exc:  # any failure must leave the run in place and be reported
        errors = [f"{type(exc).__name__}: {exc}"]
    if errors:
        return _close_failed(run, dest, errors)
    warnings = []
    if a.status == "done" and (verdict or {}).get("status") != "PASS":
        warnings.append(f"closed as done with final verdict {(verdict or {}).get('status', 'none')}")
    try:  # recorded before deleting: an interrupted delete is finished by the next close, same archive
        run.meta["closing"] = {"archive": str(dest), "close_sha256": sha256_file(dest / "close.json"),
                               "status": a.status, "at": now()}
        run.save()
    except OSError as exc:
        run.meta.pop("closing", None)
        return _close_failed(run, dest, [f"could not record the verified archive in run.json: {exc}"])
    return _delete_verified(run, dest, record, warnings)
