"""Settings, tool and path constants, and small shared utilities (JSON, hashing, commands, KiCad config)."""
from __future__ import annotations

import contextlib
from contextvars import ContextVar
import datetime as dt
import errno
import functools
import hashlib
import json
import locale
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path


from . import portable

PACKAGE_ROOT = Path(__file__).resolve().parent
PORTABLE = portable.release_root(PACKAGE_ROOT)


def _default_user_data_root() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "kicad-ai-workbench"
        return Path.home() / "AppData" / "Local" / "kicad-ai-workbench"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "kicad-ai-workbench"
    xdg = os.environ.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "kicad-ai-workbench"


def _detect_workbench() -> Path:
    if PORTABLE:
        return PORTABLE
    override = os.environ.get("KAI_WORKBENCH")
    if override:
        return Path(os.path.abspath(os.path.expanduser(override)))
    # Editable checkout layout: <repo>/src/kai/core.py -> parents[2] == <repo>
    cand = PACKAGE_ROOT.parent.parent
    if (cand / "pyproject.toml").is_file() or (cand / "tools" / "lock.json").is_file():
        return cand
    return _default_user_data_root()


WORKBENCH = _detect_workbench()
TOOLS = WORKBENCH / "tools"
PROFILES = WORKBENCH / "profiles"
EXE = ".exe" if os.name == "nt" else ""


def _load_json_quiet(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _settings_file() -> Path:
    if PORTABLE:
        return PORTABLE / "kai.settings.json"
    override = os.environ.get("KAI_SETTINGS_FILE")
    if override:
        return Path(os.path.abspath(os.path.expanduser(override)))
    local = WORKBENCH / "kai.settings.json"
    if local.is_file():
        return local
    if os.name == "nt" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "kicad-ai-workbench" / "settings.json"
    return local


SETTINGS_FILE = _settings_file()
# Machine-local settings (written by setup.ps1, never committed) and pinned tool
# versions (tools/lock.json, committed). Environment variables override both.
SETTINGS = _load_json_quiet(SETTINGS_FILE)
LOCK = _load_json_quiet(TOOLS / "lock.json")


def _data_root(env, settings: dict, *, workbench: Path | None = None) -> tuple[Path, str]:
    """(folder holding runs/, archive/, datasheets cache, isolated KiCad config/tmp, where it was set):
    KAI_DATA_ROOT, else kai.settings.json data_root, else legacy checkout if in-repo runs/ or archive/ exists,
    else the OS user data directory (%LOCALAPPDATA%\\kicad-ai-workbench on Windows).

    A folder inside the workbench (other than the workbench itself, whose runs/ and archive/ are
    git-ignored) is refused: git would see the private design data kept there."""
    if PORTABLE and workbench is None:
        return PORTABLE, "portable release"
    wb_path = WORKBENCH if workbench is None else Path(workbench)
    wb_real = os.path.normcase(os.path.realpath(wb_path))
    for value, origin in ((env.get("KAI_DATA_ROOT"), "KAI_DATA_ROOT"),
                          (settings.get("data_root"), "kai.settings.json data_root")):
        if value:
            root = Path(os.path.abspath(wb_path / os.path.expanduser(str(value))))
            real = os.path.normcase(os.path.realpath(root))
            if real != wb_real and real.startswith(wb_real.rstrip(os.sep) + os.sep):
                raise SystemExit(f"kai: {origin} = {value!r} lies inside the workbench ({root}), where git would "
                                 "see the runs and archives (private design data). Leave it unset or choose a "
                                 "folder outside the checkout.")
            return root, origin
    user_default = _default_user_data_root()
    if os.path.normcase(os.path.realpath(user_default)) != wb_real:
        if (wb_path / "runs").is_dir() or (wb_path / "archive").is_dir():
            return wb_path, "legacy checkout (in-repo runs/archive detected)"
    return user_default, "default (user data directory)"


# Mutable runtime state lives under DATA_ROOT (runs, archive, datasheet cache, KiCad config/tmp, private shims).
DATA_ROOT, DATA_ROOT_FROM = _data_root(os.environ, SETTINGS)
RUNS = DATA_ROOT / "runs"
ARCHIVE = DATA_ROOT / "archive"
STATE_ROOT = DATA_ROOT / ".kai-state" if PORTABLE else DATA_ROOT
DS_CACHE = STATE_ROOT / "datasheets"
SEED_DS_SOURCES = WORKBENCH / "datasheets" / "sources.json"


def data_root_info() -> dict:
    in_checkout = os.path.normcase(os.path.realpath(DATA_ROOT)) == os.path.normcase(os.path.realpath(WORKBENCH))
    return {
        "path": str(DATA_ROOT), "from": DATA_ROOT_FROM, "exists": DATA_ROOT.is_dir(),
        "portable": bool(PORTABLE), "private": str(STATE_ROOT),
        "in_checkout": in_checkout and not PORTABLE,
        "runs": str(RUNS), "archive": str(ARCHIVE), "datasheets": str(DS_CACHE),
        "kicad_config": str(KICAD_CONFIG_HOME), "tmp": str(TMP_ROOT), "shims": str(SHIMS_DIR),
    }


def _default_kicad_bin() -> str:
    if os.name == "nt":
        return r"C:\Program Files\KiCad\10.0\bin"
    if sys.platform == "darwin":
        return "/Applications/KiCad/KiCad.app/Contents/MacOS"
    return "/usr/bin"


KICAD_BIN = Path(os.environ.get("KAI_KICAD_BIN") or SETTINGS.get("kicad_bin") or _default_kicad_bin())
KICAD_CLI = KICAD_BIN / f"kicad-cli{EXE}"
# A Python that can `import pcbnew`: KiCad's bundled interpreter on Windows.
_DEFAULT_KICAD_PY = Path("/usr/bin/python3") if sys.platform == "linux" else KICAD_BIN / f"python{EXE}"
KICAD_PY = Path(os.environ.get("KAI_KICAD_PYTHON") or SETTINGS.get("kicad_python") or _DEFAULT_KICAD_PY)
_LOCAL_VENV_SCRIPTS = WORKBENCH / ".venv" / ("Scripts" if os.name == "nt" else "bin")
VENV_SCRIPTS = _LOCAL_VENV_SCRIPTS if (_LOCAL_VENV_SCRIPTS / f"python{EXE}").is_file() else Path(sys.executable).resolve().parent
VENV_PY = VENV_SCRIPTS / f"python{EXE}"
if not VENV_PY.is_file():
    VENV_PY = Path(sys.executable).resolve()
KCT = VENV_SCRIPTS / f"kct{EXE}"
# Freerouting 2.5.0's native CLI (GraalVM) crashes on real boards (missing
# serialization config for ComponentOutline/ObstacleArea) and then hangs, so the
# JAR runs on a portable Temurin JRE kept inside tools/ (no system install).
FREEROUTING_JAR = TOOLS / LOCK.get("freerouting", {}).get("file", "freerouting/freerouting-2.5.0.jar")
JAVA = next(iter(sorted((TOOLS / "jre").rglob(f"bin/java{EXE}"))), Path(shutil.which("java") or "java"))
FREEROUTING = [JAVA, f"-Xmx{SETTINGS.get('freerouting_xmx', '6g')}", "-Djava.awt.headless=true",
               "-jar", FREEROUTING_JAR]
FREEROUTING_HOME = STATE_ROOT / "freerouting" if PORTABLE else TOOLS / "freerouting" / "userdata"
# Never send usage data; keep settings/logs in the workbench. (Freerouting still
# GETs api.github.com/repos/freerouting/freerouting/releases/latest at start-up;
# no design data is included and there is no switch for it.)
FREEROUTING_PRIVACY = ["-da", "--usage_and_diagnostic_data.disable_analytics=true", "--gui.enabled=false",
                       "--api_server.enabled=false", "--mcp_server.enabled=false"]
HAPPY = TOOLS / "kicad-happy"
HAPPY_SCRIPTS = HAPPY / "skills" / "kicad" / "scripts"
OPS = PACKAGE_ROOT / "kicad_scripts" / "kicad_ops.py"
FILLET_OPS = PACKAGE_ROOT / "kicad_scripts" / "fillet_ops.py"
# Native PCB kernels are machine-local MSVC x64 builds (kai.pcb_native.build): their records hold this
# machine's paths, so the pin is this git-ignored registration of one build record per operation, never a
# search of tools/pcb-native/. native_kernel() is the only way kai selects one.
NATIVE_KERNELS = TOOLS / "pcb-native" / "kernels.json"
NATIVE_KERNELS_SCHEMA = "kai.pcb-native-kernels/1"


class NativeKernelError(Exception):
    """No usable registered native kernel; the message says how to build and register one."""


def native_kernel(operation: str) -> dict:
    """The registered native kernel of `operation` (a kai.pcb_native.build OPERATIONS name: route or
    geodesic) as the backend spec {"name": "native", "build_record", "build_record_sha256"} that
    pcb_route_native.route and pcb_geodesic accept, its record rechecked (pcb_native.BuildRecord).

    NATIVE_KERNELS = {"schema": "kai.pcb-native-kernels/1", "kernels": {operation: {"build_record": path of
    a provenance.json relative to the registration's folder, "build_record_sha256": SHA-256 of its bytes}}}.
    A missing file, entry or field, a path leaving that folder, or a record that does not verify raises
    NativeKernelError."""
    from kai.pcb_native.build import OPERATIONS
    from .pcb_geodesic import BackendError
    from .pcb_native import BuildRecord
    folder = NATIVE_KERNELS.parent
    how = (f"build it with `{VENV_PY} -m kai.pcb_native.build --operation {operation} "
           f"--register` (MSVC x64 Build Tools; `setup.ps1 -WithNative` runs it too), which builds a verified "
           f"kernel and registers it in {NATIVE_KERNELS}; do not edit that file by hand")
    if operation not in OPERATIONS:
        raise NativeKernelError(f"unknown native operation {operation!r}; expected one of {sorted(OPERATIONS)}")
    if os.name != "nt":
        raise NativeKernelError(
            f"native {operation} requires Windows MSVC x64. In the Windows workbench venv, "
            f"build it with `python -m kai.pcb_native.build --operation {operation} --register` "
            "or run `setup.ps1 -WithNative`."
        )
    try:
        with open(NATIVE_KERNELS, encoding="utf-8") as fh:
            registry = json.load(fh)
    except FileNotFoundError:
        raise NativeKernelError(f"no native kernel registration ({NATIVE_KERNELS} is missing): {how}") from None
    except (OSError, ValueError) as exc:
        raise NativeKernelError(f"unreadable native kernel registration {NATIVE_KERNELS} ({exc}): {how}") from None
    if (not isinstance(registry, dict) or registry.get("schema") != NATIVE_KERNELS_SCHEMA
            or not isinstance(registry.get("kernels"), dict)):
        raise NativeKernelError(f"{NATIVE_KERNELS} is not a {NATIVE_KERNELS_SCHEMA} registration: {how}")
    entry = registry["kernels"].get(operation)
    if (not isinstance(entry, dict) or set(entry) != {"build_record", "build_record_sha256"}
            or not isinstance(entry["build_record"], str) or not entry["build_record"]
            or not isinstance(entry["build_record_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", entry["build_record_sha256"])):
        raise NativeKernelError(f"no valid {operation!r} entry in {NATIVE_KERNELS}: {how}")
    record = Path(os.path.abspath(folder / entry["build_record"]))
    if Path(entry["build_record"]).is_absolute() or not _abs_below(record, folder):
        raise NativeKernelError(f"the {operation} build record in {NATIVE_KERNELS} must lie inside {folder}: {how}")
    try:
        BuildRecord(record, record_sha256=entry["build_record_sha256"], operation=operation)
    except BackendError as exc:
        raise NativeKernelError(f"the registered {operation} kernel {record} does not verify ({exc}); rebuild: "
                                f"{how}") from None
    return {"name": "native", "build_record": str(record), "build_record_sha256": entry["build_record_sha256"]}

COPY_EXCLUDE_DIRS = {"__pycache__", ".git", ".history", "analysis"}
COPY_EXCLUDE_SUFFIX = (".lck", "fp-info-cache")
EXCLUDE_CLASS_PREFIX = "KAI_EXCLUDE"
UNROUTED_PATTERN = re.compile(r"\[([^\]]+)\]")
# Edit labels and profile names: no separators or '..', so a name stays a single file name.
LABEL_RE = re.compile(r"[A-Za-z0-9_-](?:[A-Za-z0-9_.-]*[A-Za-z0-9_-])?")


# --------------------------------------------------------------------------
# small utilities
# --------------------------------------------------------------------------

def now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        # A check hashes thousands of small library files, and allocating 1 MiB for each took most of that time.
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def last_json(out: str, default=None):
    """The result object a helper script printed last on stdout. KiCad's SWIG layer printf()s "swig/python
    detected a memory leak ..." to the same stdout, block-buffered, so the noise can run into the result line
    on either side. Lines are scanned from the end; each is parsed from its first "{" (trailing text ignored),
    and the first JSON object that parses is returned."""
    decoder = json.JSONDecoder()
    for ln in reversed((out or "").splitlines()):
        i = ln.find("{")
        if i < 0:
            continue
        try:
            obj, _end = decoder.raw_decode(ln, i)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return default


def _publish_new(path: Path, fill, replace=None) -> None:
    """Make `path` a new file: `fill(fd, tmp)` writes a fresh temp file (mkstemp, O_EXCL) in the same folder,
    which then replaces the name `path` (replace_file: atomic, a read-only target too; or `replace`, e.g.
    os.replace, which refuses a read-only target). A link, junction or hard link planted at `path` is replaced as
    a name, never written through; its other names keep their content."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        fill(fd, tmp)
        (replace or replace_file)(Path(tmp), path)
    except BaseException:
        with contextlib.suppress(OSError):
            remove_file(Path(tmp))
        raise


def write_text(path: Path, text: str, errors: str = "strict") -> None:
    """Write `path` as a new file (see _publish_new), UTF-8, with the platform's newlines like Path.write_text."""
    def fill(fd, _tmp):
        with os.fdopen(fd, "w", encoding="utf-8", errors=errors) as fh:
            fh.write(text)
    _publish_new(path, fill)


def write_bytes(path: Path, data: bytes) -> None:
    """Write `path` as a new file (see _publish_new)."""
    def fill(fd, _tmp):
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    _publish_new(path, fill)


def write_json(path: Path, data) -> None:
    write_text(path, json.dumps(data, indent=1, ensure_ascii=False))


def copy_file(src: Path, dst: Path, writable: bool = True, replace=None) -> None:
    """Copy `src` to `dst` like shutil.copy2 (content, times, mode), but as a new file (see _publish_new): a link
    or hard link planted at `dst` is replaced, never written through. The copy is made writable unless
    `writable` is False (then it keeps src's mode, e.g. read-only)."""
    def fill(fd, tmp):
        os.close(fd)
        shutil.copyfile(src, tmp)
        shutil.copystat(src, tmp)
        if writable:
            os.chmod(tmp, os.stat(tmp).st_mode | stat.S_IWRITE)
    _publish_new(dst, fill, replace)


def _abs_below(path: Path, root: Path) -> bool:
    return os.path.normcase(os.path.abspath(path)).startswith(os.path.normcase(os.path.abspath(root)) + os.sep)


def fresh_output(path: Path, root: Path | None = None, keep: bool = False) -> Path:
    """`path`, made ready for a tool that writes it by name (kicad_ops, kicad-cli, Freerouting): its folder must
    be `root` itself (then not a link or junction) or lie below it with no link or junction on the way (refused,
    exit 2, otherwise), and an entry already there (a file, a link, a hard link) is removed as a name first, so
    the tool creates a new file instead of writing through it. With `keep` (a board the tool rewrites in place,
    or a copy kai just made that must stay if the tool fails), an existing entry is kept but must be a plain file
    with no other name. `root` defaults to the active run (registered by Run) when `path` lies in it, else to
    `path`'s own folder."""
    p = Path(os.path.abspath(path))
    parent = p.parent
    if root is None:
        root = _active_run if _active_run is not None and _abs_below(p, _active_run) else parent
    if os.path.normcase(str(parent)) == os.path.normcase(os.path.abspath(root)):
        if problem := entry_problem(parent, folder=True):
            die(f"output folder {parent} {problem}; nothing was written")
    elif not inside_unlinked(parent, root):
        die(f"output {p} is not inside {root} without a link or junction on the way; nothing was written")
    parent.mkdir(parents=True, exist_ok=True)
    if keep:
        if problem := entry_problem(p):
            die(f"output {p} {problem}; nothing was written")
    elif os.path.lexists(p):
        try:
            remove_file(p)
        except IsADirectoryError:
            die(f"output {p} is a folder; nothing was written")
    return p


def entry_problem(path: Path, folder: bool = False) -> str | None:
    """Why kai must not write through `path` (None when it is missing, or a plain entry of the wanted type):
    a link or junction, the wrong type, or (for a file) a hard link shared with another name."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"cannot be inspected ({exc.strerror or exc})"
    if _is_link_stat(st):
        return "is a link or junction"
    if folder:
        return None if stat.S_ISDIR(st.st_mode) else "is not a folder"
    if not stat.S_ISREG(st.st_mode):
        return "is not a regular file"
    if st.st_nlink > 1:
        return f"is a hard link shared with {st.st_nlink - 1} other name(s)"
    return None


def append_text(path: Path, text: str) -> None:
    """Append to `path` only when it is (or is created as) a plain file with no other name; raises OSError
    otherwise, before writing anything, and when not all of the text was written. A line that a crash cut short is
    ended first."""
    if problem := entry_problem(path):
        raise OSError(f"{path} {problem}: not appended to")
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
    try:
        fst = os.fstat(fd)
        if (entry_problem(path) or fst.st_nlink != 1 or not stat.S_ISREG(fst.st_mode)
                or not os.path.samestat(fst, os.lstat(path))):
            raise OSError(f"{path} changed into a link or hard link while opened: not appended to")
        data = text.encode("utf-8")
        if fst.st_size:
            os.lseek(fd, -1, os.SEEK_END)
            if os.read(fd, 1) != b"\n":
                data = b"\n" + data
        if os.write(fd, data) != len(data):
            raise OSError(f"{path}: the disk took only a part of the new line")
    finally:
        os.close(fd)


def path_hazard(s: str) -> str | None:
    """Why a path string must not be touched at all (no stat, no open), else None: a UNC or device path (an
    SMB request would send the user's credentials), a drive-relative or (Windows) root-relative path, whose
    meaning depends on the current folder, or an alternate data stream."""
    s = str(s)
    if s.startswith(("\\\\", "//", "\\/", "/\\")):
        return "UNC or device path"
    drive, rest = os.path.splitdrive(s)
    if os.name == "nt":
        if drive and not rest.startswith(("\\", "/")):
            return "drive-relative path"
        if not drive and rest.startswith(("\\", "/")):
            return "root-relative path (no drive)"
    else:
        # A project copied from Windows must not rebind a drive- or root-relative
        # reference to a same-named entry in the Linux caller's working directory.
        if s.startswith("\\"):
            return "root-relative path (no drive)"
        if re.match(r"^[A-Za-z]:(?![/\\])", s):
            return "drive-relative path"
    if ":" in rest:
        return "alternate data stream or invalid path"
    return None


def inside(path: Path, root: Path) -> bool:
    """True when `path` lies within `root` after resolving symlinks and junctions. False, untouched, for a path
    path_hazard refuses (UNC, device, drive-relative, root-relative, stream)."""
    if path_hazard(str(path)):
        return False
    p, r = Path(os.path.realpath(path)), Path(os.path.realpath(root))
    return p == r or r in p.parents


def inside_unlinked(path: Path, root: Path) -> bool:
    """True when `path` lies strictly below `root` and no symlink or junction sits between them.

    `path` itself is included; it need not exist (its existing ancestors are checked).
    `root` may itself be reached through a link: `path` may be given below either form.
    False for an alternate data stream (':' after the drive, e.g. `dir/file:stream`) and whenever the
    file system cannot answer (any OSError), e.g. a stream name below a junction (WinError 267). False, without
    touching it, for any path path_hazard refuses (a UNC path would make realpath contact its host).
    """
    if path_hazard(str(path)) or ":" in os.path.splitdrive(os.path.abspath(path))[1]:
        return False
    try:
        return _inside_unlinked(path, root)
    except OSError:
        return False


def _inside_unlinked(path: Path, root: Path) -> bool:
    real_root = os.path.realpath(root)
    for base in (os.path.abspath(root), real_root):
        try:
            rel = os.path.relpath(os.path.abspath(path), base)
        except ValueError:  # another drive
            continue
        if rel == os.curdir or rel == os.pardir or rel.startswith(os.pardir + os.sep):
            continue
        return os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.join(real_root, rel))
    return False


# --------------------------------------------------------------------------
# deleting and replacing names without touching a file's other hard links
# --------------------------------------------------------------------------
# On Windows the read-only attribute belongs to the file, not to a name: clearing
# it through one hard link (a run's datasheet) clears it for every other link
# (the datasheet cache, other runs, archives). These helpers therefore delete and
# replace names with the attribute ignored instead of cleared. Links and junctions
# are always handled as entries of their own and never followed. Other reparse
# points (cloud placeholders, deduplicated files, AppExecLinks) are ordinary files
# and directories. Every handle these helpers open uses FILE_FLAG_OPEN_REPARSE_POINT,
# so deleting or renaming never makes a reparse point's filter act: no cloud
# download, HSM recall or dedup read.

_READONLY = stat.FILE_ATTRIBUTE_READONLY
_REPARSE = stat.FILE_ATTRIBUTE_REPARSE_POINT
_NAME_SURROGATE = 0x20000000  # reparse tag bit: the reparse point names another entry (IsReparseTagNameSurrogate)
# Win32 errors meaning "this volume does not support the extended call" (FAT, some shares).
_NO_EX = (1, 50, 87)  # ERROR_INVALID_FUNCTION, ERROR_NOT_SUPPORTED, ERROR_INVALID_PARAMETER


def _is_link_stat(st: os.stat_result) -> bool:
    """os.lstat result of a link: a symlink, a junction (mount point) or another name-surrogate reparse point.

    Python's lstat leaves a name surrogate unopened and reports its tag. Any other reparse
    point is reported either opened through its filter (tag 0) or, with no filter, with
    its own tag, which lacks the name-surrogate bit.
    """
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & _REPARSE and getattr(st, "st_reparse_tag", 0) & _NAME_SURROGATE)


def is_link(path: Path) -> bool:
    """A symlink, junction or other name-surrogate reparse point: an entry kai never traverses.

    Other reparse points (OneDrive placeholders, deduplicated files, AppExecLinks) are not links.
    """
    return _is_link_stat(os.lstat(path))


def _real_dir(st: os.stat_result) -> bool:
    return stat.S_ISDIR(st.st_mode) and not _is_link_stat(st)


@functools.cache
def _k32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    k.SetFileInformationByHandle.restype = wintypes.BOOL
    k.SetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    k.GetFileAttributesW.restype = wintypes.DWORD
    k.GetFileAttributesW.argtypes = (wintypes.LPCWSTR,)
    k.SetFileAttributesW.restype = wintypes.BOOL
    k.SetFileAttributesW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
    k.GetVolumePathNameW.restype = wintypes.BOOL
    k.GetVolumePathNameW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    k.FindFirstFileNameW.restype = wintypes.HANDLE
    k.FindFirstFileNameW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                     wintypes.LPWSTR)
    k.FindNextFileNameW.restype = wintypes.BOOL
    k.FindNextFileNameW.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR)
    k.FindClose.argtypes = (wintypes.HANDLE,)
    return k


def _win_error(err: int, path) -> OSError:
    import ctypes
    return OSError(None, ctypes.FormatError(err).strip(), str(path), err)  # winerror picks the subclass


def _win_call(path: str, info_class: int, info) -> int:
    """Open the entry `path` itself for DELETE, apply one SetFileInformationByHandle call; the Win32 error or 0."""
    import ctypes
    k = _k32()
    h = k.CreateFileW(path, 0x00010000, 7, None, 3,  # DELETE, share all, OPEN_EXISTING
                      0x00200000 | 0x02000000, None)  # FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS
    if h is None or h == ctypes.c_void_p(-1).value:
        raise _win_error(ctypes.get_last_error(), path)
    try:
        if k.SetFileInformationByHandle(h, info_class, ctypes.byref(info), ctypes.sizeof(info)):
            return 0
        return ctypes.get_last_error()
    finally:
        k.CloseHandle(h)


def _win_mark_delete(path: str, ex: bool) -> int:
    """Delete the entry: FileDispositionInfoEx (POSIX semantics, read-only ignored) or the plain disposition."""
    import ctypes
    if ex:  # FILE_DISPOSITION_FLAG_DELETE | POSIX_SEMANTICS | IGNORE_READONLY_ATTRIBUTE
        return _win_call(path, 21, ctypes.c_ulong(0x1 | 0x2 | 0x10))
    return _win_call(path, 4, ctypes.c_ubyte(1))  # FILE_DISPOSITION_INFO.DeleteFile = TRUE


def _win_rename(src: str, dst: str) -> int:
    """FileRenameInfoEx: replace dst atomically (POSIX semantics, dst's read-only attribute ignored)."""
    import ctypes
    from ctypes import wintypes

    class RenameInfo(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("RootDirectory", wintypes.HANDLE),
                    ("FileNameLength", wintypes.DWORD), ("FileName", wintypes.WCHAR * (len(dst) + 1))]

    # FILE_RENAME_FLAG_REPLACE_IF_EXISTS | POSIX_SEMANTICS | FILE_RENAME_IGNORE_READONLY_ATTRIBUTE
    info = RenameInfo(0x1 | 0x2 | 0x40, None, len(dst) * 2, dst)
    return _win_call(src, 22, info)


def _win_set_readonly(path: str, on: bool) -> bool:
    k = _k32()
    attrs = k.GetFileAttributesW(path)
    if attrs == 0xFFFFFFFF:
        return False
    return bool(k.SetFileAttributesW(path, attrs | _READONLY if on else attrs & ~_READONLY))


def _win_other_names(path: str) -> list[str]:
    """The file's other hard-link names (FindFirstFileNameW lists them relative to the volume)."""
    import ctypes
    from ctypes import wintypes
    k = _k32()
    vol, buf = ctypes.create_unicode_buffer(32768), ctypes.create_unicode_buffer(32768)
    if not k.GetVolumePathNameW(path, vol, len(vol)):
        raise _win_error(ctypes.get_last_error(), path)
    size = wintypes.DWORD(len(buf))
    h = k.FindFirstFileNameW(path, 0, ctypes.byref(size), buf)
    if h is None or h == ctypes.c_void_p(-1).value:
        raise _win_error(ctypes.get_last_error(), path)
    names = []
    try:
        while True:
            names.append(vol.value.rstrip("\\") + buf.value)
            size = wintypes.DWORD(len(buf))
            if not k.FindNextFileNameW(h, ctypes.byref(size), buf):
                err = ctypes.get_last_error()
                if err == 38:  # ERROR_HANDLE_EOF
                    break
                raise _win_error(err, path)
    finally:
        k.FindClose(h)
    return [n for n in names if os.path.normcase(n) != os.path.normcase(path)]


def _win_without_readonly(path: str, change) -> None:
    """Fallback for volumes without the extended calls: clear read-only on `path`, run `change`
    (which removes that name), then set read-only again through one of the file's remaining names."""
    st = os.lstat(path)
    readonly = st.st_file_attributes & _READONLY
    shared = readonly and st.st_nlink > 1 and not _is_link_stat(st) and not stat.S_ISDIR(st.st_mode)
    others = _win_other_names(path) if shared else []
    if readonly and not _win_set_readonly(path, False):
        import ctypes
        raise _win_error(ctypes.get_last_error(), path)
    try:
        change()
    except BaseException:
        if readonly:
            _win_set_readonly(path, True)
        raise
    if shared and not any(_win_set_readonly(o, True) for o in others):
        raise OSError(f"{path} was removed, but read-only could not be set again on its other links {others}")


def _remove_entry(path: str, st: os.stat_result) -> None:
    """Remove one entry (file, link, junction or empty real directory) without following it."""
    if os.name != "nt":
        (os.rmdir if _real_dir(st) else os.unlink)(path)
        return
    err = _win_mark_delete(path, True)
    if not err:
        return
    if err not in _NO_EX:
        raise _win_error(err, path)

    def plain_delete():
        if e := _win_mark_delete(path, False):
            raise _win_error(e, path)

    _win_without_readonly(path, plain_delete)


def remove_file(path: Path) -> None:
    """Delete the entry `path` (a file, symlink or junction) without following it.

    A read-only file goes without its attribute being cleared, so the file's other
    hard links stay read-only. A real directory is refused (use remove_tree).
    """
    p = os.path.abspath(path)
    st = os.lstat(p)
    if _real_dir(st):
        raise IsADirectoryError(errno.EISDIR, "a directory, not a file or link", p)
    _remove_entry(p, st)


def _remove_any(path: str) -> None:
    st = os.lstat(path)
    if _real_dir(st):
        with os.scandir(path) as it:
            entries = [e.path for e in it]
        for e in entries:
            _remove_any(e)
    _remove_entry(path, st)


def remove_tree(path: Path, root: Path, last=()) -> None:
    """Delete the real directory `path`, which must lie strictly inside `root` with no link on the way.

    Symlinks and junctions inside are removed as entries, never traversed; files go
    through remove_file's rules. Errors are raised. The direct children named in
    `last` are removed after everything else, then `path` itself.
    """
    p = os.path.abspath(path)
    if not _real_dir(os.lstat(p)):
        raise ValueError(f"{p} is not a real directory (a file, link or junction); not removed")
    if not inside_unlinked(p, root):
        raise ValueError(f"{p} is not inside {root} without links on the way; not removed")
    last = list(last)
    for name in last:
        if not name or os.path.basename(name) != name or name in (os.curdir, os.pardir):
            raise ValueError(f"`last` takes names of direct children, got {name!r}")
    with os.scandir(p) as it:
        entries = [e.path for e in it if e.name not in last]
    for e in entries:
        _remove_any(e)
    for name in last:
        if os.path.lexists(q := os.path.join(p, name)):
            _remove_any(q)
    _remove_entry(p, os.lstat(p))


def replace_file(src: Path, dst: Path) -> None:
    """Move `src` onto `dst` atomically where the platform allows, even when `dst` is read-only.

    `dst` may be a hard link: only that name changes, the file's other links keep
    their content and read-only attribute. `src` keeps its own attributes.
    """
    s, d = os.path.abspath(src), os.path.abspath(dst)
    if os.name != "nt":
        os.replace(s, d)
        return
    err = _win_rename(s, d)
    if not err:
        return
    if err not in _NO_EX:
        raise _win_error(err, d)
    if not os.path.lexists(d):
        os.replace(s, d)
        return
    _win_without_readonly(d, lambda: os.replace(s, d))


# KiCad saves its common settings on every CLI/Python run (it overwrote the
# user's system.working_dir once). All KiCad processes started by kai therefore
# use a workbench-private config home seeded with copies of the user's global
# library tables, so results match the user's KiCad and their settings are
# never written.
KICAD_CONFIG_HOME = STATE_ROOT / (".kicad-config" if STATE_ROOT == WORKBENCH else "kicad-config")
KICAD_SETTINGS_VERSION = "10.0" if PORTABLE else SETTINGS.get("kicad_settings_version", "10.0")


def _default_user_kicad_config() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", "")) / "kicad" / KICAD_SETTINGS_VERSION
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Preferences" / "kicad" / KICAD_SETTINGS_VERSION
    return Path.home() / ".config" / "kicad" / KICAD_SETTINGS_VERSION


USER_KICAD_CONFIG = Path(SETTINGS.get("user_kicad_config") or _default_user_kicad_config())


def _same_bytes(a: Path, b: Path) -> bool:
    return b.is_file() and a.stat().st_size == b.stat().st_size and a.read_bytes() == b.read_bytes()


def _refresh_kicad_variables(common: Path, private: Path) -> None:
    """Carry the user's current path variables (environment.vars) into the private kicad_common.json, which KiCad
    itself rewrites. Unreadable JSON on either side leaves the private file as it is."""
    try:
        theirs, ours = read_json(common), read_json(private)
    except (OSError, ValueError):
        return
    if not isinstance(theirs, dict) or not isinstance(ours, dict):
        return
    env = theirs.get("environment")
    want = env.get("vars") if isinstance(env, dict) else None
    mine = ours.get("environment") if isinstance(ours.get("environment"), dict) else {}
    if mine.get("vars") != want:
        ours["environment"] = {**mine, "vars": want}
        write_json(private, ours)


def ensure_kicad_config() -> Path:
    dst = KICAD_CONFIG_HOME / KICAD_SETTINGS_VERSION
    if PORTABLE:
        portable.ensure_private_dir(PORTABLE, dst)
        for name in ("sym-lib-table", "fp-lib-table", "design-block-lib-table", "kicad_common.json"):
            if problem := entry_problem(dst / name):
                die(f"unsafe KiCad configuration: {dst / name} {problem}")
    try:
        dst.mkdir(parents=True, exist_ok=True)
        for name in ("sym-lib-table", "fp-lib-table", "design-block-lib-table"):
            # By content, not by date: a table restored from a backup is older than the copy it must replace.
            src = USER_KICAD_CONFIG / name
            if src.exists() and not (_same_bytes(src, dst / name)):
                shutil.copy2(src, dst / name)
            elif not src.exists() and USER_KICAD_CONFIG.is_dir():  # the user removed the table
                (dst / name).unlink(missing_ok=True)
        common, private = USER_KICAD_CONFIG / "kicad_common.json", dst / "kicad_common.json"
        if common.exists() and not private.exists():
            # So ${VAR} definitions (e.g. ONEDRIVE) resolve the same way.
            shutil.copy2(common, private)
        elif common.exists():
            _refresh_kicad_variables(common, private)
    except PermissionError as exc:
        # E.g. an agent sandbox running as its own account (Codex's Windows sandbox user), which may not read
        # the user's KiCad settings. Going on without their library tables would change ERC/DRC results.
        die(f"access denied: {exc.filename or exc}. kai copies KiCad's library tables from {USER_KICAD_CONFIG} "
            f"to {dst}, so it needs read access there and write access here. Run kai as the user who owns those "
            "KiCad settings, outside the agent's sandbox (in Codex: approve running it without the sandbox, "
            "or give the session full access)")
    return KICAD_CONFIG_HOME


# Every tool kai starts (kicad-cli, KiCad Python, Java/Freerouting including its
# hsperfdata, kicad-happy, pdfshim) gets TEMP/TMP/TMPDIR inside the workbench:
# <run>/tmp/ for the run a command works on (registered by Run), else .tmp/.
# KiCad's cache home (3D model cache etc.; default %LOCALAPPDATA%\KiCad\<version>)
# moves into .tmp/ as well; it only holds regenerable data.
TMP_ROOT = STATE_ROOT / (".tmp" if STATE_ROOT == WORKBENCH else "tmp")
if PORTABLE:
    FREEROUTING.insert(1, f"-Duser.home={STATE_ROOT}")
KICAD_CACHE_HOME = TMP_ROOT / "kicad-cache"
SHIMS_DIR = TMP_ROOT / "shims"
_active_run: Path | None = None


def set_active_run(path: Path | None) -> None:
    global _active_run
    _active_run = path


def temp_dir() -> Path:
    d = _active_run / "tmp" if _active_run else TMP_ROOT
    if PORTABLE:
        portable.ensure_private_dir(PORTABLE, d)
    d.mkdir(parents=True, exist_ok=True)
    return d


DEFAULT_CMD_TIMEOUT_S = 600.0


def tool_env(extra: dict | None = None) -> dict:
    from .pdfshim import ensure_shims
    env = os.environ.copy()
    path_parts = [str(KICAD_BIN)]
    if PORTABLE:
        portable.ensure_private_dir(PORTABLE, SHIMS_DIR)
        portable.ensure_private_dir(PORTABLE, KICAD_CACHE_HOME)
    with contextlib.suppress(OSError):
        path_parts.append(str(ensure_shims(SHIMS_DIR, VENV_PY)))
    path_parts.extend([str(VENV_SCRIPTS), env.get("PATH", "")])
    env["PATH"] = os.pathsep.join(path_parts)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["KAI_PDFTEXT_CACHE"] = str(DS_CACHE / ".pdftext-cache")
    env["KICAD_CONFIG_HOME"] = str(ensure_kicad_config())
    env["KICAD_CACHE_HOME"] = str(KICAD_CACHE_HOME)
    env.setdefault("WXSUPPRESS_SIZER_FLAGS_CHECK", "1")
    tmp = str(temp_dir())
    env.update(TEMP=tmp, TMP=tmp, TMPDIR=tmp)
    env.update(extra or {})
    if PORTABLE:
        portable.pin_environment(env, PORTABLE, Path(tmp))
    return env


def _decode(data: bytes) -> str:
    """UTF-8, else the system ANSI code page: kicad-cli on Windows writes its translated messages in the
    ANSI code page (e.g. cp949), which UTF-8 decoding would turn into replacement characters."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(locale.getencoding(), errors="replace")


def run_cmd(cmd: list, *, cwd: Path | None = None, timeout: float | None = None,
            log: Path | None = None, env: dict | None = None,
            cancel_check=None) -> tuple[int, str, str, float]:
    """Run a command inside a supervised process tree; capture UTF-8 output; optionally log it."""
    from .job_process import run_supervised
    from .operation_context import current

    t0 = time.monotonic()
    effective_timeout = DEFAULT_CMD_TIMEOUT_S if timeout is None else timeout
    operation = current()
    if operation is not None:
        if cancel_check is None and operation.cancel_check is not None:
            cancel_check = operation.cancel_check
        if cancel_check is not None and cancel_check():
            rc, out, err = 130, b"", b"\n[kai] CANCELLED"
            elapsed = time.monotonic() - t0
            out_s, err_s = _decode(out), _decode(err)
            if log:
                write_text(Path(log), f"$ {' '.join(map(str, cmd))}\n# rc={rc} elapsed={elapsed:.1f}s\n"
                                      "## stdout\n" + out_s + "\n## stderr\n" + err_s, errors="replace")
            return rc, out_s, err_s, elapsed
        try:
            effective_timeout = operation.allowance(effective_timeout)
        except TimeoutError:
            rc, out, err = 124, b"", b"\n[kai] TIMEOUT"
            elapsed = time.monotonic() - t0
            out_s, err_s = _decode(out), _decode(err)
            if log:
                write_text(Path(log), f"$ {' '.join(map(str, cmd))}\n# rc={rc} elapsed={elapsed:.1f}s\n"
                                      "## stdout\n" + out_s + "\n## stderr\n" + err_s, errors="replace")
            return rc, out_s, err_s, elapsed
    capture_dir = operation.temp_dir if (operation is not None and operation.temp_dir is not None) else temp_dir()
    if cmd and Path(cmd[0]) == Path(JAVA) and (PORTABLE or sys.platform == "linux"):
        # HotSpot on Linux uses /tmp/hsperfdata_* regardless of TMPDIR.
        cmd = [cmd[0], "-XX:-UsePerfData", f"-Djava.io.tmpdir={temp_dir()}", *cmd[1:]]
    try:
        child_env = tool_env(env)
        kicad_child = PORTABLE and cmd and Path(cmd[0]) in (KICAD_CLI, KICAD_PY)
        context = portable.kicad_environment(child_env) if kicad_child else contextlib.nullcontext(child_env)
        with context as pinned:
            res = run_supervised(
                [str(c) for c in cmd], cwd=cwd, env=pinned,
                timeout=effective_timeout, cancel_check=cancel_check, temp_dir=capture_dir,
            )
        if res.cancelled:
            rc, out, err = 130, res.stdout, res.stderr + b"\n[kai] CANCELLED"
        elif res.timed_out:
            rc, out, err = 124, res.stdout, res.stderr + b"\n[kai] TIMEOUT"
        else:
            rc, out, err = res.returncode, res.stdout, res.stderr
    except subprocess.TimeoutExpired as exc:
        rc, out, err = 124, exc.stdout or b"", (exc.stderr or b"") + b"\n[kai] TIMEOUT"
    elapsed = time.monotonic() - t0
    out_s, err_s = _decode(out), _decode(err)
    if log:
        write_text(Path(log), f"$ {' '.join(map(str, cmd))}\n# rc={rc} elapsed={elapsed:.1f}s\n"
                              "## stdout\n" + out_s + "\n## stderr\n" + err_s, errors="replace")
    return rc, out_s, err_s, elapsed


def die(msg: str, code: int = 2):
    print(f"kai: {msg}", file=sys.stderr)
    stop = SystemExit(code)
    stop.message = msg  # for `kai --json`; the exception type and code stay what receipts and callers record
    try:
        raise stop
    finally:
        del stop  # no traceback cycle: it would keep callers' file handles open until a garbage collection


def require_supported_platform() -> None:
    """Reject unsupported hosts before creating any state."""
    if os.name != "nt" and sys.platform != "linux":
        die("unsupported platform: KiCad AI Workbench requires Windows 10/11 x64 or Linux")


_JSON_OBSERVER = ContextVar("kai_json_observer", default=(None, False))


@contextlib.contextmanager
def observe_json(observer, *, silent=False):
    """Hand structured results to `observer` before CLI formatting; `silent` also keeps them off stdout."""
    token = _JSON_OBSERVER.set((observer, silent))
    try:
        yield
    finally:
        _JSON_OBSERVER.reset(token)


def give_result(data) -> bool:
    """Give a text command's structured result to jobs and `kai --json`; prints nothing. True: stay silent."""
    observer, silent = _JSON_OBSERVER.get()
    if observer:
        observer(data)
    return silent


def visible(text: str) -> str:
    """`text` with control, line-separator and bidirectional characters as escapes: a name read from a board must not
    add a line to what the user approves, or steer the terminal."""
    return re.sub("[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]",
                  lambda m: m[0].encode("unicode_escape").decode(), text)


def brief(value):
    """`value` for printing: a list or map of more than 20 entries becomes its count and first five entries.

    A map of numbers per kind stays whole. Only for output that names a file with the whole value."""
    if not isinstance(value, (list, dict)) or isinstance(value, dict) and all(type(v) is int for v in value.values()):
        return value
    long = len(value) > 20
    if isinstance(value, dict):
        shown = {k: brief(v) for k, v in list(value.items())[:5 if long else None]}
    else:
        shown = [brief(v) for v in value[:5 if long else None]]
    return {"count": len(value), "first": shown} if long else shown


def print_json(data, ascii: bool = False) -> None:
    if give_result(data):
        return
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(json.dumps(data, indent=1, ensure_ascii=ascii))
