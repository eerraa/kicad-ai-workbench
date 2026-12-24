"""Content bindings for CLI copy jobs. No lock acquisition or publication here."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import core, pcb_io
from .job_schema import FILE_FIELDS


def digest(value) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def copy_inputs(run, request, prepared) -> dict:
    """Bind project files including sheets, any selected edit, rules, policy and external specs."""
    from . import edit
    from .run import _walk

    def tree_hash(root):
        for rel in run.meta["copied_dirs"]:
            pcb_io._safe(run, root / rel, folder=True)
        files = edit.tree_files(root, run.meta["copied_dirs"])
        for path in files.values():
            pcb_io._safe(run, path, required=True)
        return digest(edit.tree_hashes(files))

    p = request["parameters"]
    root = run.tree()
    work_hash = tree_hash(root)
    selector = p.get("board", {})
    edit_label = p["label"] if p.get("continue_edit") else selector.get("ref")
    edit_hash = marker = None
    if edit_label:
        root = pcb_io._safe(run, run.path / "scratch" / "edit" / edit_label, folder=True, required=True)
        marker = core.sha256_file(pcb_io._safe(run, root / edit.EDIT_MARKER, required=True))
        edit_hash = tree_hash(root)

    board = root / run.project_files("work")["pcb"].relative_to(run.tree())
    pcb_io._safe(run, board, required=request["operation"] != "stage.prepare")
    if board.exists():
        hashes = pcb_io.input_hashes(run, board)
    else:  # Preparing an edit of a schematic-only project is supported.
        project = pcb_io._safe(run, board.with_suffix(".kicad_pro"), required=True)
        rules = pcb_io._safe(run, board.with_suffix(".kicad_dru"))
        hashes = {"board": None, "project": core.sha256_file(project),
                  "rules": core.sha256_file(rules) if rules.exists() else None}
    critical = pcb_io._safe(run, run.path / "critical-nets.json")
    baseline = pcb_io._safe(run, run.path / "rules-baseline", folder=True)
    skipped = []
    records = {file.relative_to(baseline).as_posix(): core.sha256_file(pcb_io._safe(run, file, required=True))
               for file in _walk(baseline, skipped)} if baseline.exists() else {}
    if skipped:
        raise ValueError("unsafe rule baseline entries")
    files = {field: core.sha256_file(Path(prepared["parameters"][field])) for field in FILE_FIELDS & p.keys()}
    return {**hashes, "work_tree_sha256": work_hash, "edit_tree_sha256": edit_hash,
            "edit_marker_sha256": marker, "files_sha256": digest(files),
            "parameters_sha256": digest([request["run_id"], request["operation"], p]),
            "policy_sha256": digest([run.meta.get("profile"), records,
                                     core.sha256_file(critical) if critical.exists() else None])}
