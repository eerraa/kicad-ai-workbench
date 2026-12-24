"""Run-local PCB input selection and exclusive output allocation.

``scratch:`` takes a *run-relative* filename, including ``scratch/``.
Selectors only resolve/validate: original and candidate inputs are not safe
KiCad execution locations until P2 materializes them under work/scratch.
No subprocesses are launched here; execution must use core.run_cmd/tool_env.
Callers own the existing run lock. No selector trusts paths in marker JSON.
"""
from __future__ import annotations

import re
import os
import stat
from pathlib import Path
from uuid import uuid4

from . import core
from .edit import WIN_DEVICE_RE, _edit_root
from .pcb_contract import ContractError, validate_hashes
from .routing import candidate_paths
from .run import Run


class PCBIOError(ContractError):
    """Unsafe path, missing input, existing output, or stale input binding."""


def _relative(value: str, field: str) -> Path:
    if not isinstance(value, str) or not value:
        raise PCBIOError(field, "expected non-empty run-relative path")
    if "\0" in value:
        raise PCBIOError(field, "path contains NUL")
    if problem := core.path_hazard(value):
        raise PCBIOError(field, problem)
    parts = re.split(r"[\\/]", value)
    if Path(value).is_absolute() or any(p in ("", ".", "..") or ":" in p for p in parts):
        raise PCBIOError(field, "expected relative path of plain names, without escapes")
    return Path(*parts)


def _safe(run: Run, path: Path, *, field="/path", folder=False, required=False) -> Path:
    """Inspect from the run root down, before any realpath/containment lookup."""
    path = Path(path)
    if "\0" in str(path):
        raise PCBIOError(field, "path contains NUL")
    if problem := core.path_hazard(str(path)):
        raise PCBIOError(field, problem)
    try:
        relative = path.relative_to(run.path)
    except ValueError:
        raise PCBIOError(field, "path is outside run") from None
    if not relative.parts or any(p in (".", "..") for p in relative.parts):
        raise PCBIOError(field, "path must be strictly inside run")
    chain = [run.path] + [run.path.joinpath(*relative.parts[:i])
                         for i in range(1, len(relative.parts) + 1)]
    for entry in chain:
        try:
            linked = core.is_link(entry)
        except FileNotFoundError:
            break  # New output paths and absent optional sidecars are valid.
        except OSError as exc:
            raise PCBIOError(field, f"cannot inspect path: {exc}") from exc
        if linked:
            raise PCBIOError(field, "links and junctions are not allowed")
    if not core.inside(path, run.path) or not core.inside_unlinked(path, run.path):
        raise PCBIOError(field, "path escapes run or contains a link/junction")
    for parent in chain[:-1]:
        if problem := core.entry_problem(parent, folder=True):
            raise PCBIOError(field, problem)
    if problem := core.entry_problem(path, folder=folder):
        raise PCBIOError(field, problem)
    if required and not path.exists():
        raise PCBIOError(field, "input does not exist")
    return path


def _project(run: Run):
    if run.kind != "project":
        raise PCBIOError("/run", "PCB commands require a project run")


def _kind(run: Run, path: Path, field: str) -> bool | None:
    """Inspect the entry only after its parent chain has been checked."""
    if path.parent != run.path:
        _safe(run, path.parent, field=field, folder=True)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PCBIOError(field, f"cannot inspect path: {exc}") from exc
    if core.is_link(path):
        raise PCBIOError(field, "links and junctions are not allowed")
    return stat.S_ISDIR(st.st_mode)


def resolve_json_input(run: Run, value: str, *, field="/input") -> Path:
    """Resolve an existing run-local JSON path without following links.

    Absolute inputs must be inside the run. Relative inputs use an existing path
    from cwd when it lies inside the run, otherwise the run root. An output
    folder denotes its result.json. Callers retain responsibility for strict
    JSON decoding and for holding the run lock.
    """
    if hazard := core.path_hazard(value):
        raise PCBIOError(field, hazard)
    path = Path(value)
    if not path.is_absolute():
        here = Path(os.path.abspath(path))
        inside = here.is_relative_to(run.path) and here != run.path
        path = here if inside and _kind(run, here, field) is not None else run.path / path
    path = Path(os.path.abspath(path))
    folder = bool(_kind(run, path, field))
    _safe(run, path, field=field, folder=folder, required=True)
    if folder:
        path = path / "result.json"
        _safe(run, path, field=field, required=True)
    if not path.is_file():
        raise PCBIOError(field, "expected a JSON file or a kai pcb output folder")
    return path


def input_hashes(run: Run, board: Path) -> dict:
    """Hash selected PCB and adjacent .kicad_pro/.kicad_dru; absent files -> null.

    All three paths are inspected for links/hard links before opening any input.
    This never follows sidecar paths from a candidate or edit marker.
    """
    _project(run)
    paths = {"board": Path(board), "project": Path(board).with_suffix(".kicad_pro"),
             "rules": Path(board).with_suffix(".kicad_dru")}
    for key, path in paths.items():
        _safe(run, path, field="/input_hashes/" + key, required=key == "board")
    return {key: core.sha256_file(path) if path.exists() else None for key, path in paths.items()}


def check_input_hashes(run: Run, board: Path, expected: dict) -> dict:
    """Return current hashes or refuse any stale board/project/rules binding."""
    validate_hashes(expected)
    actual = input_hashes(run, board)
    for key, digest in expected.items():
        if (digest.lower() if digest else None) != actual[key]:
            raise PCBIOError("/input_hashes/" + key, "stale input hash")
    return actual


def resolve_board(run: Run, selector: str = "work", *, expected_hashes: dict | None = None) -> Path:
    """Resolve only the five documented selectors; never accept external paths."""
    _project(run)
    if not isinstance(selector, str):
        raise PCBIOError("/selector", "expected board selector")
    if selector in ("work", "original"):
        board = run.project_files(selector)["pcb"]
    elif selector.startswith("scratch:"):
        rel = _relative(selector[len("scratch:"):], "/selector")
        if rel.parts[0] != "scratch":
            raise PCBIOError("/selector", "scratch selector must name a path under scratch/")
        board = run.path / rel
    elif selector.startswith("edit:"):
        label = selector[len("edit:"):]
        # Use the same label and copy layout as kai edit, not marker paths.
        _label(label)
        _safe(run, run.path / "scratch" / "edit" / label, folder=True)
        try:
            root = _edit_root(run, label)
        except SystemExit:
            raise PCBIOError("/selector", "invalid edit label or linked edit folder") from None
        board = root / run.meta["project_rel_dir"] / (run.meta["project_name"] + ".kicad_pcb")
    elif selector.startswith("candidate:"):
        try:
            _, board = candidate_paths(run, {"id": selector[len("candidate:"):]})
        except SystemExit:
            raise PCBIOError("/selector", "invalid candidate id or unsafe/missing candidate") from None
    else:
        raise PCBIOError("/selector", "expected work, original, edit:<label>, candidate:<id>, or scratch:<run-relative-path>")
    _safe(run, board, field="/selector", required=True)
    if board.suffix != ".kicad_pcb":
        raise PCBIOError("/selector", "input must be a .kicad_pcb file")
    if expected_hashes is not None:
        check_input_hashes(run, board, expected_hashes)
    return board


def _label(label: str):
    if not isinstance(label, str) or not core.LABEL_RE.fullmatch(label):
        raise PCBIOError("/label", f"label must match {core.LABEL_RE.pattern}")
    if WIN_DEVICE_RE.fullmatch(label):
        raise PCBIOError("/label", "reserved Windows device name")


def _allocate(run: Run, base: Path, label: str) -> Path:
    _project(run)
    _label(label)
    _safe(run, base, folder=True)
    base.mkdir(parents=True, exist_ok=True)
    target = base / f"{label}-{uuid4().hex}"
    _safe(run, target, folder=True)
    try:
        target.mkdir(exist_ok=False)
    except FileExistsError:
        raise PCBIOError("/path", "output target already exists") from None
    return target


def allocate_output(run: Run, label: str) -> Path:
    """Exclusively create scratch/pcb/<label>-<unique-id>/; never reuse a target."""
    return _allocate(run, run.path / "scratch" / "pcb", label)


def allocate_temp(run: Run, label: str = "pcb") -> Path:
    """Exclusively create tmp/<label>-<unique-id>/ for native/grid intermediates."""
    return _allocate(run, run.path / "tmp", label)


def fresh_scratch_file(run: Run, relative_path: str) -> Path:
    """Reserve a new scratch file; reject existing entries before fresh_output.

    The returned empty plain file is command-owned. core.fresh_output alone
    permits writes elsewhere in a run and removes existing targets, so it is
    deliberately called only after containment and exclusive creation.
    """
    _project(run)
    rel = _relative(relative_path, "/path")
    if rel.parts[0] != "scratch" or len(rel.parts) < 2:
        raise PCBIOError("/path", "output file must be strictly under scratch/")
    path = _safe(run, run.path / rel)
    if not core.inside(path, run.path / "scratch"):
        raise PCBIOError("/path", "output file is outside scratch/")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb"):
            pass
    except FileExistsError:
        raise PCBIOError("/path", "output target already exists") from None
    return core.fresh_output(path, run.path / "scratch", keep=True)
