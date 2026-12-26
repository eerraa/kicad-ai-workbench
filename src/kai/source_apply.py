"""Explicit, recorded writes to a run's source."""
from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from ctypes import wintypes
from pathlib import Path

from .core import entry_problem, now, path_hazard, print_json, read_json, sha256_file, write_json
from .platform_support import PUBLICATION_REQUIRES_WINDOWS
from .run import Run, _plain_rel, _walk


def _name(path) -> str:
    return os.path.normcase(os.path.normpath(str(path).removeprefix("\\\\?\\")))


def _exact_long_name(path: Path) -> None:
    if os.name != "nt":
        return
    existing = path
    while not os.path.lexists(existing):
        if existing == existing.parent:
            raise ValueError(f"no existing source ancestor: {path}")
        existing = existing.parent
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    expand = api.GetLongPathNameW
    expand.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    expand.restype = wintypes.DWORD
    size = expand(str(existing), None, 0)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_unicode_buffer(size)
    count = expand(str(existing), buffer, size)
    if not count or count >= size:
        raise ValueError(f"cannot establish exact long name: {existing}")
    if _name(buffer.value) != _name(existing):
        raise ValueError(f"short-name alias is not an exact long-name path: {existing} -> {buffer.value}")


def safe_path(path: Path, *, folder: bool = False) -> Path:
    """Inspect the lexical path, including every ancestor (not just its resolved target)."""
    if (path_hazard(str(path)) or not path.is_absolute() or ".." in path.parts
            or any(c in str(path) for c in "*?[]")):
        raise ValueError(f"unsafe absolute path: {path}")
    for p in reversed((path, *path.parents)):
        if problem := entry_problem(p, folder=folder or p != path):
            raise ValueError(f"{p} {problem}")
    _exact_long_name(path)
    return path


class _FileInfo(ctypes.Structure):
    _fields_ = [("attributes", wintypes.DWORD), ("created", wintypes.FILETIME),
                ("accessed", wintypes.FILETIME), ("written", wintypes.FILETIME),
                ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD), ("size_low", wintypes.DWORD),
                ("links", wintypes.DWORD), ("id_high", wintypes.DWORD), ("id_low", wintypes.DWORD)]


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("maximum", ctypes.c_ushort), ("buffer", ctypes.c_wchar_p)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [("length", wintypes.ULONG), ("root", wintypes.HANDLE), ("name", ctypes.POINTER(_UnicodeString)),
                ("attributes", wintypes.ULONG), ("security", ctypes.c_void_p), ("qos", ctypes.c_void_p)]


class _IoStatus(ctypes.Structure):
    _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]


# NtCreateFile access, share, disposition and option bits.
_LIST, _READ_ATTRIBUTES, _DELETE, _SYNCHRONIZE = 0x1, 0x80, 0x10000, 0x100000
_READ, _WRITE = 0x80000000, 0x40000000
_SHARE_READ, _SHARE_WRITE, _SHARE_ALL = 1, 2, 7
_OPEN, _CREATE = 1, 2
_FOLDER, _FOLDER_OPTIONS = _LIST | _READ_ATTRIBUTES | _SYNCHRONIZE, 0x1 | 0x20 | 0x200000  # dir, sync, no reparse
_FILE_OPTIONS = 0x40 | 0x20 | 0x200000  # non-directory, synchronous, open a reparse point itself


class _Publication:
    """Windows namespace guard; no pathname-only publication fallback on other platforms.

    While held, every folder from the volume root down to each destination's parent is open with
    FILE_LIST_DIRECTORY (an access that takes part in share checks) and without FILE_SHARE_DELETE, so no other
    open can rename, move or delete it; read and write sharing stay allowed, so other programs can still create
    and rename files inside. Each folder is opened by its bare name relative to the held folder above it, never
    following a reparse point; a staged file is created relative to the held destination folder and published by
    a same-folder rename, so no step resolves a path by name after pinning. Every handle is closed on exit, and
    folders the guard created are removed through their own handles when the apply fails."""

    def __init__(self, root: Path):
        if os.name != "nt":
            raise ValueError("guarded source publication requires Windows")
        self.root, self.folders, self.handles, self.created = root, {}, [], []
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.nt = ctypes.WinDLL("ntdll")
        signatures = {
            "CloseHandle": (wintypes.BOOL, (wintypes.HANDLE,)),
            "GetFileInformationByHandle": (wintypes.BOOL, (wintypes.HANDLE, ctypes.POINTER(_FileInfo))),
            "GetFinalPathNameByHandleW": (wintypes.DWORD, (wintypes.HANDLE, wintypes.LPWSTR,
                                                        wintypes.DWORD, wintypes.DWORD)),
            "SetFileInformationByHandle": (wintypes.BOOL, (wintypes.HANDLE, ctypes.c_int,
                                                        wintypes.LPVOID, wintypes.DWORD)),
            "SetFilePointerEx": (wintypes.BOOL, (wintypes.HANDLE, ctypes.c_longlong, wintypes.LPVOID,
                                               wintypes.DWORD)),
            "ReadFile": (wintypes.BOOL, (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                       ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID)),
            "WriteFile": (wintypes.BOOL, (wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID)),
            "FlushFileBuffers": (wintypes.BOOL, (wintypes.HANDLE,)),
        }
        nt_signatures = {
            "NtCreateFile": (ctypes.c_long, (ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
                             ctypes.POINTER(_ObjectAttributes), ctypes.POINTER(_IoStatus), ctypes.c_void_p,
                             wintypes.ULONG, wintypes.ULONG, wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p,
                             wintypes.ULONG)),
            "NtSetInformationFile": (ctypes.c_long, (wintypes.HANDLE, ctypes.POINTER(_IoStatus), ctypes.c_void_p,
                                                     wintypes.ULONG, ctypes.c_int)),
            "RtlNtStatusToDosError": (wintypes.ULONG, (ctypes.c_long,)),
        }
        for dll, table in ((self.api, signatures), (self.nt, nt_signatures)):
            for name, (result, args) in table.items():
                fn = getattr(dll, name)
                fn.restype, fn.argtypes = result, args

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *exc):
        try:
            if exc_type is not None:
                self.discard_created()
        finally:
            while self.handles:
                self.api.CloseHandle(self.handles.pop())
        return False

    @staticmethod
    def _check(ok):
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    def _identity(self, handle, folder=False):
        info = _FileInfo()
        self._check(self.api.GetFileInformationByHandle(handle, ctypes.byref(info)))
        if info.attributes & 0x400 or bool(info.attributes & 0x10) != folder:
            raise ValueError("guarded handle is a reparse point or has the wrong file type")
        if not folder and info.links != 1:
            raise ValueError("guarded file is a hard link")
        return [info.volume, info.id_high, info.id_low]

    def _path(self, handle):
        size = self.api.GetFinalPathNameByHandleW(handle, None, 0, 0)
        self._check(size)
        buffer = ctypes.create_unicode_buffer(size + 1)
        count = self.api.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        self._check(count)
        if count >= len(buffer):
            raise ValueError("guarded handle name changed during inspection")
        return _name(buffer.value)

    def _error(self, status, name):
        code = self.nt.RtlNtStatusToDosError(status)
        return ctypes.WinError(code, f"{ctypes.FormatError(code).strip()} "
                                     f"(NTSTATUS 0x{status & 0xFFFFFFFF:08X}): {name}")

    def _open(self, root, name, access, share, disposition, options):
        """NtCreateFile of one bare name relative to a held folder (or of an absolute NT name with no root)."""
        size = len(name.encode("utf-16-le"))
        text = _UnicodeString(size, size, name)
        attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), root, ctypes.pointer(text),
                                       0x40, None, None)  # OBJ_CASE_INSENSITIVE, as Win32 opens
        handle = wintypes.HANDLE()
        status = self.nt.NtCreateFile(ctypes.byref(handle), access, ctypes.byref(attributes),
                                      ctypes.byref(_IoStatus()), None, 0x80, share, disposition, options, None, 0)
        if status < 0:
            raise self._error(status, name)
        return handle.value

    def pin(self, destinations):
        """Hold every folder from the volume root down to each destination's parent, top-down."""
        for destination in destinations:
            above = None
            for path in reversed((destination.parent, *destination.parent.parents)):
                key = _name(path)
                if key not in self.folders:
                    self.folders[key] = self._hold(path, above)
                above = self.folders[key]

    def _hold(self, path, above):
        share = _SHARE_READ | _SHARE_WRITE  # no FILE_SHARE_DELETE: no other open may rename, move or delete it
        try:
            handle = (self._open(None, "\\??\\" + path.anchor, _FOLDER, share, _OPEN, _FOLDER_OPTIONS)
                      if above is None else self._open(above, path.name, _FOLDER, share, _OPEN, _FOLDER_OPTIONS))
            created = False
        except FileNotFoundError:
            if above is None or path == self.root or not path.is_relative_to(self.root):
                raise ValueError(f"source ancestor disappeared: {path}") from None
            # A folder for a new file, with DELETE so a failed apply can remove it through this handle.
            handle = self._open(above, path.name, _FOLDER | _DELETE, share, _CREATE, _FOLDER_OPTIONS)
            created = True
        self.handles.append(handle)
        if created:
            self.created.append((path, handle))
        self._identity(handle, folder=True)
        if self._path(handle) != _name(path):
            raise ValueError(f"guarded folder is not the exact long-name path: {path}")
        return handle

    def _folder(self, destination):
        handle = self.folders.get(_name(destination.parent))
        if handle is None:
            raise ValueError(f"destination folder is not held by the guard: {destination.parent}")
        return handle

    def _parents_unchanged(self):
        for path, handle in self.folders.items():
            self._identity(handle, folder=True)
            if self._path(handle) != path:
                raise ValueError("guarded source directory changed identity/name")

    def _hash(self, handle):
        self._check(self.api.SetFilePointerEx(handle, 0, None, 0))
        digest, buffer, count = hashlib.sha256(), ctypes.create_string_buffer(1 << 20), wintypes.DWORD()
        while True:
            self._check(self.api.ReadFile(handle, buffer, len(buffer), ctypes.byref(count), None))
            if not count.value:
                return digest.hexdigest()
            digest.update(buffer.raw[:count.value])

    def _delete(self, handle):
        delete = wintypes.BOOL(True)
        self._check(self.api.SetFileInformationByHandle(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)))

    def _rename(self, handle, name, replace):
        # FileRenameInformation with a bare name and no RootDirectory renames inside the folder that holds the file.
        encoded = name.encode("utf-16-le")

        class Rename(ctypes.Structure):
            _fields_ = [("replace", wintypes.BOOLEAN), ("root", wintypes.HANDLE), ("length", wintypes.ULONG),
                        ("name", ctypes.c_char * len(encoded))]
        info = Rename(replace, None, len(encoded))
        ctypes.memmove(ctypes.addressof(info) + Rename.name.offset, encoded, len(encoded))
        status = self.nt.NtSetInformationFile(handle, ctypes.byref(_IoStatus()), ctypes.byref(info),
                                              ctypes.sizeof(info), 10)
        if status < 0:
            raise self._error(status, name)

    def publish(self, source, destination, digest, check, *, new=False, published=lambda identity: None):
        folder = self._folder(destination)
        temp = f".{destination.name}.kai-{uuid.uuid4().hex}.tmp"
        # Created relative to the held folder: an entry already at the name (a planted link too) is a collision, a
        # folder turned into a junction in place fails the create, and no other open may write, rename or delete it.
        handle = self._open(folder, temp, _READ | _WRITE | _DELETE | _SYNCHRONIZE, _SHARE_READ, _CREATE,
                            _FILE_OPTIONS)
        moved = False
        try:
            identity = self._identity(handle)
            if self._path(handle) != _name(destination.parent / temp):
                raise ValueError(f"staged file is not in the held destination folder: {destination.parent / temp}")
            with open(safe_path(source), "rb") as src:
                for chunk in iter(lambda: src.read(1 << 20), b""):
                    count = wintypes.DWORD()
                    self._check(self.api.WriteFile(handle, chunk, len(chunk), ctypes.byref(count), None))
                    if count.value != len(chunk):
                        raise OSError("short write preparing source publication")
            self._check(self.api.FlushFileBuffers(handle))
            if self._hash(handle) != digest:
                raise ValueError(f"copy changed while staging: {source}")
            check()
            self._parents_unchanged()
            self._rename(handle, destination.name, not new)
            moved = True
            published(identity)
            if self._path(handle) != _name(destination):
                raise ValueError("published file handle has an unexpected destination")
            current = self._open(folder, destination.name, _READ | _SYNCHRONIZE, _SHARE_ALL, _OPEN, _FILE_OPTIONS)
            try:
                if self._identity(current) != identity or self._hash(current) != digest:
                    raise ValueError("published destination identity/hash verification failed")
            finally:
                self.api.CloseHandle(current)
            return identity
        except BaseException as exc:
            if not moved:
                try:
                    self._delete(handle)
                except OSError as err:
                    raise OSError(f"{exc}; staged file {destination.parent / temp} not removed: {err}") from exc
            raise
        finally:
            self.api.CloseHandle(handle)

    def remove_new(self, destination, digest, identity):
        self._parents_unchanged()
        handle = self._open(self._folder(destination), destination.name, _READ | _DELETE | _SYNCHRONIZE,
                            _SHARE_READ, _OPEN, _FILE_OPTIONS)
        try:
            if self._identity(handle) != identity or self._hash(handle) != digest:
                raise ValueError("new destination changed before removal")
            self._delete(handle)
        finally:
            self.api.CloseHandle(handle)

    def discard_created(self) -> list:
        """Remove the folders this guard created, deepest first, each through its own handle (closed at once, so the
        folder above can become empty); a folder that is not empty stays. Returns the errors."""
        errors = []
        while self.created:
            path, handle = self.created.pop()
            try:
                self._delete(handle)
            except OSError as exc:
                errors.append(f"created folder not removed: {path} ({exc})")
            finally:
                self.folders.pop(_name(path), None)
                self.handles.remove(handle)
                self.api.CloseHandle(handle)
        return errors


def _under(path: Path, root: Path) -> str:
    rel = path.relative_to(root).as_posix()
    if not _plain_rel(rel):
        raise ValueError(f"not a file below {root}: {path}")
    return rel


def _scope(run: Run, rel: str) -> bool:
    return any(rel == d or rel.startswith(d + "/") for d in run.meta["copied_dirs"])


def work_snapshot(run: Run) -> dict:
    """All regular work files, including library tables/models omitted by export's design digest."""
    skipped = []
    result = {p.relative_to(run.tree()).as_posix(): sha256_file(p)
              for p in _walk(run.tree(), skipped)}
    if skipped:
        raise ValueError(f"work contains links: {skipped}")
    return result


def work_stable(before: dict, after: dict) -> bool:
    from .project import _WATCH_SKIP_PREFIX, _WATCH_SKIP_SUFFIX

    def design(files):
        return {rel: value for rel, value in files.items()
                if not Path(rel).name.endswith(_WATCH_SKIP_SUFFIX)
                and not Path(rel).name.startswith(_WATCH_SKIP_PREFIX)}
    # ERC legitimately creates local UI state (.kicad_prl); the final after-snapshot still hashes it.
    return design(before) == design(after)


def work_file(run: Run, name: str) -> tuple[Path, str]:
    """(path, work-relative path) of a file named exactly, relative to work/ or absolute below it."""
    p = Path(name)
    if not p.is_absolute():
        if not _plain_rel(name):
            raise ValueError(f"expected an exact work-relative file: {name}")
        p = run.tree() / p
    rel = _under(p, run.tree())
    if not _scope(run, rel):
        raise ValueError(f"not a checked file in the copied source scope: {name}")
    return p, rel


def _hash(path: Path) -> str | None:
    safe_path(path)
    return sha256_file(path) if path.exists() else None


def _digest(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError("missing or invalid SHA-256")
    return value.lower()


def _approved_records_meta(run: Run, pending: dict | None = None) -> tuple[dict, list]:
    """Validate native records and the two documented manual record formats, without trusting paths. A native
    record approves only when complete (status applied, post-apply evidence naming each destination, its after-hash
    and the record) and when each path claim matches its own layout and evidence; missing evidence is a
    contradiction. `pending` is the record execute_apply is completing: it is checked in place of its unfinished
    file, for that apply's own post-publication check."""
    root = Path(run.meta["source_root"])
    base = run.path / "scratch" / "source-apply"
    approved, rejected = {}, []
    safe_path(base, folder=True)
    if not base.exists():
        return approved, rejected
    live_key = _name(pending["record"]) if pending else None
    # The pending record first, so its check names it even if an older record approved the same bytes.
    for record_path in sorted(base.glob("*/record.json"), key=lambda p: (_name(p) != live_key, str(p))):
        try:
            safe_path(record_path)
            live = _name(record_path) == live_key
            data = pending if live else read_json(record_path)
            native = data.get("schema") == "kai-source-apply-v1"
            auth = data.get("approval") if native else data.get("authorization", {})
            post = None
            rb_seq = 0
            if native:
                if data.get("run") != str(run.path) or data.get("source_root") != str(root):
                    raise ValueError("record belongs to another run or source root")
                if not live:
                    if data.get("status") != "applied":
                        raise ValueError(f"record status is {data.get('status')!r}, not 'applied': "
                                         "an incomplete record grants no approval")
                    post = data.get("checks_after", {}).get("approved_source_applies")
                    if not isinstance(post, list):
                        raise ValueError("record has no post-apply evidence (checks_after.approved_source_applies)")
                src_before = (data.get("checks_before") or {}).get("source")
                raw_seq = src_before.get("rules_baseline_seq", 0) if isinstance(src_before, dict) else 0
                rb_seq = raw_seq if type(raw_seq) is int and raw_seq >= 0 else 0
                entries = data["files"]
            elif "source" in data and "apply" in data:
                auth = auth.get("user_answer")
                entries = [{
                    "destination": data["source"], "copy": data["copy"], "backup": data["backup"],
                    "before_sha256": data["source_before_sha256"], "backup_sha256": data["backup_sha256"],
                    "after_sha256": data["apply"]["destination_after_sha256"],
                    "copy_sha256": data["copy_sha256"],
                }]
                if data["apply"].get("matches_copy") is not True:
                    raise ValueError("manual library apply not verified")
            else:
                auth = auth.get("user_message")
                if data.get("apply", {}).get("complete") is not True:
                    raise ValueError("manual project apply not complete")
                entries = [{**e, "before_sha256": e.get("destination_before_sha256"),
                            "after_sha256": e.get("destination_after_sha256")} for e in data["files"]]
            if not isinstance(auth, str) or not auth.strip() or not data.get("checks_before"):
                raise ValueError("approval text or pre-apply checks missing")
            accepted = {}
            for e in entries:
                if native and e.get("state") != "applied":
                    continue
                destination = safe_path(Path(e["destination"]))
                rel = _under(destination, root)
                if not _scope(run, rel):
                    raise ValueError(f"destination outside copied source scope: {rel}")
                copy = Path(e["copy"])
                copy_root = run.tree() if native else run.path
                _under(copy, copy_root)
                safe_path(copy)
                if native and _under(copy, run.tree()) != rel:
                    raise ValueError("work/source mapping differs")
                if not native and not (copy.is_relative_to(run.tree()) or
                                       copy.is_relative_to(run.path / "scratch")):
                    raise ValueError("manual copy is not in work/ or scratch/")
                after = _digest(e["after_sha256"])
                if after != _digest(e["copy_sha256"]):
                    raise ValueError("after hash differs from reviewed copy hash")
                checked = data["checks_before"].get("final")
                if not isinstance(checked, dict) or checked.get("source_apply_work_stable") is not True:
                    raise ValueError("record has no stable checked-final snapshot; approval is unverifiable")
                if after != _digest(checked["source_apply_work_files"].get(rel)):
                    raise ValueError("claimed after/copy hash contradicts the record's checked-final snapshot")
                layout = record_path.parent / "backup" / rel  # where execute_apply backs this destination up
                if native:
                    if e.get("rel") != rel:
                        raise ValueError("record entry differs from checked work/source mapping")
                    verified = e.get("verified_after_sha256")
                    if verified is None or _digest(verified) != after:
                        raise ValueError("verified apply evidence is missing or contradicts the checked-final snapshot")
                    if post is not None and not any(
                            _name(r.get("path")) == _name(destination) and _name(r.get("record")) == _name(record_path)
                            and _digest(r.get("sha256")) == after for r in post):
                        raise ValueError(f"post-apply evidence does not approve {rel} with this after-hash and record")
                before = e.get("before_sha256")
                before_norm = None
                if before is None:
                    if not native and e.get("destination_before") != "absent (new file)":
                        raise ValueError("new-file absence not recorded")
                    if e.get("backup") or e.get("backup_sha256") or (native and os.path.lexists(layout)):
                        raise ValueError("new file has inconsistent backup")
                else:
                    backup = safe_path(Path(e["backup"]))
                    if native and _name(backup) != _name(layout):
                        raise ValueError(f"backup is not this record's backup of {rel}: {backup}")
                    _under(backup, record_path.parent / "backup")
                    before_norm = _digest(before)
                    if before_norm != _digest(e["backup_sha256"]) or _hash(backup) != before_norm:
                        raise ValueError(f"backup does not verify: {backup}")
                accepted.setdefault(rel, []).append({
                    "public": {"path": str(destination), "sha256": after, "record": str(record_path)},
                    "before_sha256": before_norm, "sha256": after, "record": str(record_path), "native": native,
                    "order": (str(data.get("completed_at") or data.get("at")), record_path.stat().st_mtime_ns),
                    "rules_baseline_seq": rb_seq,
                })
            for rel, entries_for_path in accepted.items():
                approved.setdefault(rel, []).extend(entries_for_path)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            rejected.append({"record": str(record_path), "reason": str(exc)})
    return approved, rejected


def approved_records(run: Run, pending: dict | None = None) -> tuple[dict, list]:
    meta, rejected = _approved_records_meta(run, pending)
    return {rel: [item["public"] for item in items] for rel, items in meta.items()}, rejected


def post_refresh_applies(run: Run, min_seq: int, base_hashes: dict[str, str | None],
                         pending: dict | None = None) -> dict[str, list[dict]]:
    """Verified native source-apply entries created at/after rules-baseline `min_seq` and chained from `base_hashes`."""
    meta, _ = _approved_records_meta(run, pending)
    out: dict[str, list[dict]] = {}
    for rel, base_hash in base_hashes.items():
        eligible = [item for item in meta.get(rel, []) if item["rules_baseline_seq"] >= min_seq]
        reachable = {base_hash}
        chained: list[dict] = []
        seen: set[tuple[str, str]] = set()
        changed = True
        while changed:
            changed = False
            for item in eligible:
                key = (_name(item["record"]), item["sha256"])
                if item["before_sha256"] in reachable and key not in seen:
                    seen.add(key)
                    chained.append(item["public"])
                    reachable.add(item["sha256"])
                    changed = True
        if chained:
            out[rel] = chained
    return out


def _claimed(record: str) -> set | None:
    """Destinations a record without validity names; None when it cannot be read, so that it may name any file."""
    try:
        data = read_json(safe_path(Path(record)))
        return {_name(e["destination"]) for e in data["files"]} if "files" in data else {_name(data["source"])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _undecided(drifted: dict, unapproved: list, rejected: list) -> set:
    """The unapproved changes that an invalid record may account for: whether they were approved cannot be told."""
    if not drifted or not rejected:
        return set()
    claims = [_claimed(r["record"]) for r in rejected if reached_source(Path(r["record"]))]
    files = {p for p in drifted if any(c is None or _name(p) in c for c in claims)}
    folders = {str(parent) for p in files for parent in Path(p).parents}  # a new folder is listed beside its files
    return files | (folders & set(unapproved))


def classify_source(run: Run, source: dict, pending: dict | None = None) -> dict:
    """Keep source_unchanged literal; source_acceptable admits only verified, recorded after-hashes.

    source_state names the reason. Acceptable: `identical` or `approved_changes` (recorded source applies and adopted
    rule refreshes only). Otherwise `drift`, a change no record of this run accounts for, also beside approved ones, or
    `unverifiable`: the source root, manifest, listing or original/ is unusable, or an invalid record names each of
    the unapproved changes."""
    from .project import SOURCE_LISTING, _manifest, source_listing
    from .rules import RuleSourceDrift, load_rules_baseline

    matched, unapproved, refreshed_matched, drifted = [], [], [], {}
    unjudged, differs = set(), not source.get("source_unchanged")  # unjudged: entries of unapproved kai cannot read
    rule_drift = None  # (its entry of unapproved, the path of the rule file)
    records, rejected = {}, []
    baseline = None
    if not source.get("source_root_problem"):
        try:
            records, rejected = approved_records(run, pending)
            try:
                baseline = load_rules_baseline(run, pending_apply=pending)
            except RuleSourceDrift as exc:  # the other changes are listed and judged all the same
                unapproved.append(str(exc))
                rule_drift = str(exc), str(Path(run.meta["source_root"]) / exc.rel)
                baseline = load_rules_baseline(run, verify_source=False)
            refreshed_rels = baseline["refreshed_rels"] if baseline is not None else {}
            chained = (post_refresh_applies(run, baseline["seq"], refreshed_rels, pending=pending)
                       if baseline is not None else {})
            root = safe_path(Path(run.meta["source_root"]), folder=True)
            manifest, _ = _manifest(run)
            listing = read_json(run.path / SOURCE_LISTING)
            if not isinstance(listing, dict) or not isinstance(listing.get("paths"), list):
                raise ValueError("init-time source listing missing or malformed; additions cannot be verified")
            known = set(listing["paths"]) if isinstance(listing, dict) and isinstance(listing.get("paths"), list) else set()
            current = set(source_listing(root, run.meta["copied_dirs"]))
            added = current - known if listing is not None else set()
            removed = known - current
            candidates = (set(manifest) | set(records) | set(refreshed_rels)
                          | {p for p in added | removed if not p.endswith("/")})
            pending_key = _name(pending["record"]) if pending else None
            for rel in sorted(candidates):
                p = root / rel
                try:
                    digest = _hash(p)
                    rel_applies = chained.get(rel, []) if rel in refreshed_rels else records.get(rel, [])
                    if pending_key is not None and digest is not None:
                        pending_hit = next(
                            (r for r in rel_applies
                             if r["sha256"] == digest and _name(r["record"]) == pending_key),
                            None,
                        )
                        if pending_hit:
                            matched.append(pending_hit)
                            differs |= digest != manifest.get(rel)
                            continue
                    if rel in refreshed_rels:
                        # Never admit a refreshed rule file solely because it matches the initial manifest.
                        if digest == refreshed_rels[rel]:
                            refreshed_matched.append({"rel": rel, "path": str(p), "sha256": digest,
                                                      "seq": baseline["seq"]})
                            differs |= digest != manifest.get(rel)
                            continue
                    elif digest is not None and digest == manifest.get(rel):
                        continue
                    hit = next((r for r in rel_applies if digest is not None and r["sha256"] == digest), None)
                    if hit:
                        matched.append(hit)
                        differs |= digest != manifest.get(rel)
                    else:
                        unapproved.append(str(p))
                        if digest is not None:
                            drifted[str(p)] = rel, digest
                except (OSError, ValueError) as exc:
                    unapproved.append(f"{p}: {exc}")
                    unjudged.add(unapproved[-1])
            approved_paths = {Path(r["path"]).relative_to(root).as_posix() for r in matched}
            for rel in sorted(p for p in added | removed if p.endswith("/")):
                safe_path(root / rel, folder=True)
                if rel in removed or not any(p.startswith(rel) for p in approved_paths):
                    unapproved.append(str(root / rel))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            unapproved.append(str(exc))
            unjudged.add(unapproved[-1])
    usable = (not source.get("source_root_problem") and not source.get("manifest_problems")
              and source.get("original_unchanged") is True)
    ok = usable and not unapproved
    unjudged |= _undecided(drifted, unapproved, rejected)
    if rule_drift and rule_drift[1] in unjudged:
        unjudged.add(rule_drift[0])
    state = (("approved_changes" if differs else "identical") if ok else
             "unverifiable" if not usable or set(unapproved) <= unjudged else "drift")
    out = {"source_acceptable": ok, "source_state": state, "approved_source_applies": matched,
           "unapproved_source_changes": unapproved, "source_apply_record_errors": rejected}
    if drifted:  # who published it is information only: the change stays unapproved in this run
        from .impact import external_applies
        try:
            explained, archived, unread = external_applies(run, drifted)
        except (OSError, ValueError) as exc:
            explained, archived, unread = [], [], [{"input": "publication records", "reason": str(exc)}]
        out["explained_external_applies"] = explained
        if archived:
            out["archived_unverified_applies"] = archived
        if unread:  # an unexplained change may be the publication of one of these
            out["external_runs_unread"] = unread
    if baseline is not None:
        out["rules_baseline_seq"] = baseline["seq"]
        out["approved_rules_refreshes"] = refreshed_matched
    return out


def unexplained_changes(source: dict) -> list[str]:
    """The unapproved source changes no other run's validated publication record accounts for."""
    explained = {Path(e["path"]) for e in source.get("explained_external_applies", [])}
    folders = {parent for p in explained for parent in p.parents}  # a new folder is listed beside its files
    return [c for c in source.get("unapproved_source_changes", []) if Path(c) not in explained | folders]


def _locks(run: Run, destination: Path) -> None:
    locks = {destination.with_name(f"~{destination.stem}.lck"),
             destination.with_name(f"~{destination.name}.lck")}
    if run.kind == "project":
        pro = (Path(run.meta["source_root"]) / run.meta["project_rel_dir"]
               / f"{run.meta['project_name']}.kicad_pro")
        locks.add(pro.with_name(f"~{pro.name}.lck"))
        locks.add(pro.with_name(f"~{pro.stem}.lck"))
    for lock in locks:
        if os.path.lexists(lock):
            raise ValueError(f"KiCad lock exists; finish saving and close KiCad: {lock}")


def plan_hash(record: dict) -> str:
    """Deterministic SHA-256 binding a source-apply plan to exact run, final, pre/post file hashes and the user's
    approval text."""
    return _canonical_hash({**_publication(record), "approval": record.get("approval"),
                            "accept_final_fail": record.get("accept_final_fail")})


def _publication(record: dict) -> dict:
    """What a plan writes and the final it rests on, whatever approval text it carries."""
    return {
        "schema": record.get("schema"),
        "run": record.get("run"),
        "source_root": record.get("source_root"),
        "final_sha256": (record.get("checks_before") or {}).get("final_sha256"),
        "files": [
            {
                "rel": e.get("rel"),
                "destination": e.get("destination"),
                "before_sha256": e.get("before_sha256"),
                "after_sha256": e.get("after_sha256"),
            }
            for e in (record.get("files") or [])
        ],
    }


def _reached(record: dict) -> bool:
    """Whether an attempt left, or may have left, new bytes in the source (False: it was rolled back completely)."""
    if record.get("status") == "preparing":  # written before the first file is replaced
        return False
    # An attempt that was killed keeps its last status: a file may have been replaced before its state was written.
    return (record.get("status") != "failed" or any(e.get("restore_error") for e in record["files"])
            or bool({"published", "applied"} & {e["state"] for e in record["files"]}))


def reached_source(path: Path) -> bool:
    """_reached for a record file; one that cannot be read may have."""
    try:
        return _reached(read_json(safe_path(path)))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return True


def final_since(run: Run, path: Path) -> bool:
    """Whether `kai final` ran after the attempt of a native record; without it _refuse_replay refuses the plan."""
    try:
        return (sha256_file(safe_path(run.reports / "final.json"))
                != read_json(safe_path(path))["checks_before"]["final_sha256"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def ended_untouched(run: Run, path: Path, records: dict) -> bool:
    """Whether an unfinished native attempt is over and changed nothing: `kai final` ran since, no file is recorded as
    replaced, and each destination still holds what it held then or a later validated record of this run (`records`,
    _approved_records_meta) started from that. Bytes of any other origin prove nothing: a killed attempt may have
    replaced a file before it recorded that."""
    try:
        old = read_json(safe_path(path))
        order = str(old["at"]), path.stat().st_mtime_ns

        def untouched(e):
            return _hash(safe_path(Path(e["destination"]))) == e["before_sha256"] or any(
                r["native"] and r["order"] > order and r["before_sha256"] == e["before_sha256"]
                for r in records.get(e["rel"], ()))
        return (old["schema"] == "kai-source-apply-v1" and final_since(run, path)
                and all(e["state"] == "planned" and not e.get("restore_error") and untouched(e) for e in old["files"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def _refuse_replay(run: Run, record: dict) -> None:
    """A file is published once per final. Without this, a source the owner put back would make the used plan valid
    again, whole, reordered or in part. An attempt that was rolled back completely may be repeated; the two manual
    record formats carry no plan and are left to _approved_records_meta."""
    def written(doc):
        plan = _publication(doc)
        return {(json.dumps({k: v for k, v in plan.items() if k != "files"}, sort_keys=True), e["destination"],
                 e["before_sha256"], e["after_sha256"]) for e in plan["files"]}
    for path in sorted((run.path / "scratch" / "source-apply").glob("*/record.json")):
        try:
            old = read_json(safe_path(path))
            if isinstance(old, dict) and old.get("schema") != "kai-source-apply-v1":
                continue
            same = written(old) & written(record)
            states, reached = {e["rel"]: e["state"] for e in old["files"]}, _reached(old)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"publication record cannot be read, so an earlier use of this plan is unknown: {path}: "
                             f"{exc}") from exc
        if same and reached:
            raise ValueError(f"this plan was used by {path} (status {old.get('status')!r}, files {states}); to publish "
                             "again, inspect the source, then run kai final and a new --dry-run")


def _canonical_hash(canonical: dict) -> str:
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def plan_apply(run: Run, files: list[str], approval: str, accept_final_fail: str | None = None) -> dict:
    from .project import source_root_problem, verify_source

    if os.name != "nt":
        raise ValueError(PUBLICATION_REQUIRES_WINDOWS)
    if not approval.strip():
        raise ValueError("--approval must contain the user's explicit authorization")
    if problem := source_root_problem(run.meta):
        raise ValueError(problem)
    root = safe_path(Path(run.meta["source_root"]), folder=True)
    if root == root.parent:
        raise ValueError("a filesystem root cannot be a source-apply root")
    from .core import WORKBENCH, inside
    if inside(root, WORKBENCH):
        raise ValueError(f"refusing to source-apply into the workbench repository ({WORKBENCH})")
    final_path = safe_path(run.reports / "final.json")
    final = read_json(final_path) or {}
    snapshot = work_snapshot(run)
    if not snapshot or final.get("source_apply_work_files") != snapshot or not final.get("source_apply_work_stable"):
        raise ValueError("work files are not those checked by the latest final; run kai final first")
    verdict = final.get("verdict", {}).get("status")
    if verdict not in ("PASS", "FAIL"):
        raise ValueError("latest final has no verdict")
    rules = final.get("rule_changes_vs_original") or {}
    effects = final.get("rule_effect_vs_original") or {}
    if rules.get("errors") or rules.get("relaxed") or effects.get("errors") or effects.get("relaxed"):
        raise ValueError("rule relaxation or unverifiable rule comparison cannot be approved")
    if final.get("work_pcb_changed_outside_kai") or final.get("work_pcb_missing"):
        raise ValueError("unjournaled or missing work PCB cannot be applied")
    if verdict != "PASS" and not (accept_final_fail and accept_final_fail.strip()):
        raise ValueError("final is FAIL; resolve it or supply --accept-final-fail with the user's risk decision")
    # verify_source writes a report; the dry-run plan must not. Reuse the same checks without publishing.
    source = verify_source(run, publish=False)
    if not source.get("source_acceptable"):
        unfinished = [f"{e['record']}: {e['reason']}" for e in source.get("source_apply_record_errors", [])]
        external = [f"{e['path']}: {e['run']}" for e in source.get("explained_external_applies", [])]
        raise ValueError("source or original/ has unapproved changes: "
                         + "; ".join(source.get("unapproved_source_changes", []))
                         + (f". Published by another run, which approves nothing here: {'; '.join(external)}"
                            if external else "")
                         + (f". Publication records that approve nothing: {'; '.join(unfinished)}" if unfinished else ""))
    if run.kind == "library":
        check = read_json(run.reports / "libcheck.json") or {}
        refs = check.get("references") or {}
        if not check.get("clean") or refs.get("unchecked") or refs.get("unreadable"):
            raise ValueError("library load/references are failed or unchecked; run libcheck/final and resolve them")
    entries, seen = [], set()
    for name in files:
        p, rel = work_file(run, name)
        if rel not in snapshot:
            raise ValueError(f"not a checked file in the copied source scope: {name}")
        safe_path(p)  # final can read shared datasheet evidence; source-apply cannot publish shared files
        if rel in seen:
            raise ValueError(f"duplicate work file: {name}")
        seen.add(rel)
        destination = safe_path(root / rel)
        _locks(run, destination)
        before = _hash(destination)
        if before == snapshot[rel]:
            raise ValueError(f"no change to apply: {destination}")
        entries.append({"rel": rel, "copy": str(p), "destination": str(destination),
                        "before_sha256": before, "copy_sha256": snapshot[rel], "after_sha256": snapshot[rel],
                        "backup": None, "backup_sha256": None, "state": "planned"})
    if not entries:
        raise ValueError("name at least one work file")
    record = {"schema": "kai-source-apply-v1", "at": now(), "run": str(run.path), "source_root": str(root),
              "approval": approval, "accept_final_fail": accept_final_fail, "status": "planned", "files": entries,
              "checks_before": {"final": final, "final_sha256": sha256_file(final_path), "source": source}}
    record["plan_sha256"] = plan_hash(record)
    _refuse_replay(run, record)
    return record


def _exclusive_copy(source: Path, destination: Path) -> None:
    safe_path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    safe_path(destination)
    with open(source, "rb") as src, open(destination, "xb") as dst:
        shutil.copyfileobj(src, dst)
        dst.flush()
        os.fsync(dst.fileno())


def _recheck(run: Run, record: dict) -> None:
    if sha256_file(safe_path(run.reports / "final.json")) != record["checks_before"]["final_sha256"]:
        raise ValueError("final changed after planning")
    if work_snapshot(run) != record["checks_before"]["final"]["source_apply_work_files"]:
        raise ValueError("work changed after planning")
    for e in record["files"]:
        destination = Path(e["destination"])
        _locks(run, destination)
        expected = e["after_sha256"] if e["state"] == "applied" else e["before_sha256"]
        if _hash(destination) != expected:
            raise ValueError(f"source changed after backup/planning: {destination}")
        if e["backup"] and _hash(Path(e["backup"])) != e["before_sha256"]:
            raise ValueError(f"backup changed: {e['backup']}")


def execute_apply(run: Run, record: dict) -> dict:
    if os.name != "nt":
        raise ValueError(PUBLICATION_REQUIRES_WINDOWS)
    base = safe_path(run.path / "scratch" / "source-apply", folder=True)
    base.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="apply-", dir=base))
    record_path = folder / "record.json"
    record["record"] = str(record_path)
    record["status"] = "preparing"
    write_json(record_path, record)
    attempted = []
    with _Publication(Path(record["source_root"])) as guard:
        try:
            for e in record["files"]:
                if e["before_sha256"] is not None:
                    backup = folder / "backup" / e["rel"]
                    _exclusive_copy(Path(e["destination"]), backup)
                    e["backup"], e["backup_sha256"] = str(backup), _hash(backup)
                    if e["backup_sha256"] != e["before_sha256"]:
                        raise ValueError(f"source changed during backup: {e['destination']}")
            record["status"] = "backed-up"
            write_json(record_path, record)
            guard.pin([Path(e["destination"]) for e in record["files"]])
            _recheck(run, record)
            for e in record["files"]:
                destination = Path(e["destination"])
                def published(identity):
                    e["destination_identity"] = identity
                    e["state"] = "published"
                    attempted.append(e)
                e["destination_identity"] = guard.publish(
                    Path(e["copy"]), destination, e["after_sha256"], lambda: _recheck(run, record),
                    new=e["before_sha256"] is None, published=published)
                e["verified_after_sha256"], e["state"] = e["after_sha256"], "applied"
                write_json(record_path, record)
            from .project import verify_source
            checks = verify_source(run, publish=False)
            # This record's file is unfinished (no post-apply evidence yet), so it is classified as the pending one.
            checks.update(classify_source(run, checks, pending=record))
            write_json(run.reports / "source-check.json", checks)
            record["checks_after"] = checks
            post_applies = checks.get("approved_source_applies") or []
            covered = all(
                any(
                    _name(r.get("path")) == _name(e["destination"])
                    and _name(r.get("record")) == _name(record_path)
                    and r.get("sha256") == e["after_sha256"]
                    for r in post_applies
                )
                for e in record["files"] if e.get("state") == "applied"
            )
            if not checks["source_acceptable"] or not covered:
                raise ValueError("source verification failed after publication")
            record["status"], record["completed_at"] = "applied", now()
            write_json(record_path, record)
            run.journal("source-apply", record=str(record_path), files=[e["rel"] for e in record["files"]])
        except (OSError, ValueError) as exc:
            record["status"], record["error"] = "failed", str(exc)
            for e in reversed(attempted):
                destination = Path(e["destination"])
                try:
                    current = _hash(destination)
                    if current == e["before_sha256"]:
                        e["state"] = "not-applied"
                        continue
                    if current != e["after_sha256"]:
                        raise ValueError("externally changed destination; not restored")

                    def rollback_check():
                        _locks(run, destination)
                        if _hash(destination) != e["after_sha256"]:
                            raise ValueError("destination changed before restore")
                        if e["backup"] and _hash(Path(e["backup"])) != e["before_sha256"]:
                            raise ValueError("backup changed before restore")

                    rollback_check()
                    if e["before_sha256"] is None:
                        guard.remove_new(destination, e["after_sha256"], e.get("destination_identity"))
                    else:
                        guard.publish(Path(e["backup"]), destination, e["before_sha256"], rollback_check)
                    if _hash(destination) != e["before_sha256"]:
                        raise ValueError("restored destination verification failed")
                    e["state"] = "restored"
                except (OSError, ValueError) as restore_error:
                    e["restore_error"] = str(restore_error)
            if folder_errors := guard.discard_created():
                record["created_folder_errors"] = folder_errors
            try:
                write_json(record_path, record)
            except OSError as record_error:
                record["record_write_error"] = str(record_error)
    return record


def _impact(run: Run, record: dict) -> dict:
    """What the plan reaches beyond this run, printed beside it. It is not part of the plan or its hash, and a failed
    preview is reported as unchecked."""
    from .impact import SCHEMA, preview
    try:
        return preview(run, [e["rel"] for e in record["files"]])
    except (Exception, SystemExit) as exc:
        return {"schema": SCHEMA, "complete": False,
                "unchecked": [{"input": "impact preview", "reason": f"{type(exc).__name__}: {exc}"}]}


def _printed(run: Run, record: dict) -> dict:
    """The record for stdout, with the verdict and path of the final it embeds instead of all of it."""
    if record.get("record_write_error"):
        return record  # no file holds the whole record
    before = record["checks_before"]
    return {**record, "checks_before": {
        **before, "final": {k: before["final"].get(k) for k in ("at", "verdict", "source_acceptable")},
        "final_file": str(run.reports / "final.json")}}


def cmd_source_apply(a) -> int:
    from .job_process import machine_lock
    from .lifecycle import refuse_if_closing, run_lock

    plan_only = bool(getattr(a, "plan_only", False) or os.environ.get("KAI_PLAN_ONLY") == "1")
    expected_plan = getattr(a, "plan", None)
    try:
        if os.name != "nt":
            raise ValueError(PUBLICATION_REQUIRES_WINDOWS)
        run = Run.resolve(a.run)
        if plan_only and not a.dry_run:
            raise ValueError("plan-only mode (KAI_PLAN_ONLY=1 / --plan-only) blocks source publication; use --dry-run")
        guard = contextlib.nullcontext() if a.dry_run else run_lock(run.path, "kai source-apply")
        # Runs of different projects can share a library, so the run lock alone does not serialize its writers.
        machine = contextlib.nullcontext() if a.dry_run else machine_lock(
            "kai-source-apply", "another kai source-apply is publishing; retry when it has finished")
        with guard, machine:
            refuse_if_closing(run.path)
            record = plan_apply(run, a.files, a.approval, a.accept_final_fail)
            if a.dry_run:
                print_json({**_printed(run, record), "dry_run": True, "impact": _impact(run, record)})
                return 0
            if expected_plan is not None:
                want = str(expected_plan).strip().lower()
                if record["plan_sha256"] != want:
                    raise ValueError(
                        f"--plan hash mismatch: planned {record['plan_sha256']}, expected {want}; "
                        "re-run --dry-run and review the updated plan"
                    )
            record = execute_apply(run, record)
            print_json(_printed(run, record))
            return 0 if record["status"] == "applied" else 1
    except (OSError, ValueError) as exc:
        print_json({"status": "refused", "error": str(exc), "dry_run": a.dry_run})
        return 1
