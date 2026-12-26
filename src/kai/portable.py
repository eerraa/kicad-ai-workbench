"""Storage for extracted releases. All decisions start at the loaded package, never cwd."""
from __future__ import annotations

import contextlib
import os
import sys
import tempfile
from pathlib import Path


def release_root(package: Path) -> Path | None:
    """Only a development Git checkout may honor host storage overrides."""
    root = package.parent.parent
    if (package.parent.name != "src" or str(root).startswith(("//", "\\\\"))
            or not (root / "pyproject.toml").is_file()):
        raise SystemExit("kai: cannot locate the release root. Extract the complete release and run setup.")
    if not os.path.lexists(root / ".kai-portable") and (root / ".git").exists():
        return None
    # Disable tempfile's implicit search of OS temp directories even before CLI dispatch.
    tempfile.tempdir = str(root / ".kai-state" / "tmp")
    return root


def _check_dir(path: Path) -> None:
    from . import core
    if problem := core.entry_problem(path, folder=True):
        core.die(f"unsafe portable storage: {path} {problem}")
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    except OSError as exc:
        core.die(f"cannot inspect portable storage: {exc}")
    if not os.access(path, os.W_OK | os.X_OK) or (os.name != "nt" and not mode & 0o222):
        core.die(f"portable storage is not writable: {path}")


def ensure_private_dir(root: Path, path: Path, *, read_only: bool = False) -> None:
    """Validate each component before descending. Never resolve a planted junction."""
    from . import core
    if core.path_hazard(str(path)) or not path.is_relative_to(root) or ".." in path.parts:
        core.die(f"unsafe portable storage path: {path}")
    parts = path.relative_to(root).parts
    if not parts or parts[0] not in {"runs", "archive", ".kai-state"}:
        core.die(f"unsafe portable storage path: {path}")
    parent = root
    for part in parts:
        parent /= part
        _check_dir(parent)
        if not read_only:
            try:
                parent.mkdir(mode=0o700, exist_ok=True)
            except OSError as exc:
                core.die(f"cannot create portable storage: {exc}")
            _check_dir(parent)


def _probe(path: Path) -> None:
    from . import core
    try:
        with tempfile.NamedTemporaryFile(dir=path, prefix=".kai-write-"):
            pass
    except OSError as exc:
        core.die(f"portable storage is not writable at {path}: {exc}")


def prepare(root: Path, *, read_only: bool = False) -> None:
    """Validate storage before dispatch. Quick diagnostics and inspection stay read-only."""
    from . import core
    if core.path_hazard(str(root)) or not root.is_absolute():
        core.die(f"unsafe portable release root: {root}")
    _check_dir(root)
    state = root / ".kai-state"
    folders = (root / "runs", root / "archive", state, core.TMP_ROOT, core.SHIMS_DIR,
               core.DS_CACHE, core.DS_CACHE / ".pdftext-cache", core.FREEROUTING_HOME,
               core.KICAD_CACHE_HOME, core.KICAD_CONFIG_HOME)
    for folder in folders:
        ensure_private_dir(root, folder, read_only=True)
    config = core.KICAD_CONFIG_HOME / core.KICAD_SETTINGS_VERSION
    ensure_private_dir(root, config, read_only=True)
    # The shared PDF cache intentionally hard-links immutable copies into runs.
    # External tools may choose their own filenames under the other private directories.
    if state.is_dir():
        from .run import tree_link_errors
        if errors := tree_link_errors(state, core.DS_CACHE):
            core.die(f"unsafe portable storage in {state}: {errors[0]}")
    if read_only:
        return
    for folder in (root, *folders, config):
        if folder.is_dir():
            _probe(folder)
    for folder in (root / "runs", root / "archive", core.TMP_ROOT):
        ensure_private_dir(root, folder)
    tempfile.tempdir = str(core.TMP_ROOT)


def pin_environment(env: dict, root: Path, tmp: Path, *, worker: bool = False) -> None:
    """Apply after caller overrides. Workers still read the user's original library tables."""
    from . import core
    # Native kernels and analyzers may request a narrower directory inside their run.
    requested = Path(env.get("TMPDIR") or tmp)
    if (not worker and tmp.parent.parent == root / "runs" and requested.is_relative_to(tmp.parent)
            and ".." not in requested.parts):
        tmp = requested
    ensure_private_dir(root, tmp)
    env.update(KAI_WORKBENCH=str(root), KAI_DATA_ROOT=str(root),
               KAI_SETTINGS_FILE=str(root / "kai.settings.json"),
               KAI_PDFTEXT_CACHE=str(core.DS_CACHE / ".pdftext-cache"),
               TEMP=str(tmp), TMP=str(tmp), TMPDIR=str(tmp), PYTHONDONTWRITEBYTECODE="1")
    if not worker:
        env.update(KICAD_CONFIG_HOME=str(core.KICAD_CONFIG_HOME),
                   KICAD_CACHE_HOME=str(core.KICAD_CACHE_HOME),
                   XDG_CACHE_HOME=str(tmp / "cache"), XDG_CONFIG_HOME=str(tmp / "config"),
                   XDG_DATA_HOME=str(tmp / "data"), XDG_STATE_HOME=str(tmp / "state"),
                   APPDATA=str(tmp / "appdata"), LOCALAPPDATA=str(tmp / "local"))


@contextlib.contextmanager
def kicad_environment(env):
    """Keep non-ASCII Linux paths usable even during KiCad's pre-locale startup.

    KiCad 10.0 can read non-ASCII environment paths as empty and create kicad/
    in the caller's directory. Refer to already verified directories through the
    supervisor's open handles until its entire supervised command has finished.
    No inherited descriptors, filesystem aliases or fallback directories.
    """
    if sys.platform != "linux":
        yield env
        return
    child = env.copy()
    with contextlib.ExitStack() as stack:
        for key in ("KICAD_CONFIG_HOME", "KICAD_CACHE_HOME", "TMPDIR"):
            directory = Path(env[key])
            if str(directory).isascii():
                continue
            fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH)
            stack.callback(os.close, fd)
            alias = Path(f"/proc/{os.getpid()}/fd/{fd}")
            if not alias.samefile(directory):
                raise OSError(f"cannot pin KiCad directory: {directory}")
            for name in (key, "TMP", "TEMP", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
                         "XDG_DATA_HOME", "XDG_STATE_HOME", "APPDATA", "LOCALAPPDATA"):
                path = Path(env[name]) if name in env else None
                if path is not None and path.is_relative_to(directory):
                    child[name] = str(alias / path.relative_to(directory))
        yield child
