"""Project-revision bindings for routing unapplied edit copies."""
from __future__ import annotations

from . import core
from .pcb_contract import ContractError


def select(run, selector="work"):
    from . import edit, pcb_io
    from .pcb_route_spec import effective_policy, policy_sha256
    from .profiles import run_profile, run_style
    if selector != "work" and not (isinstance(selector, str) and selector.startswith("edit:")):
        raise ContractError("/board", "routing requires work or edit:<label>")
    board = pcb_io.resolve_board(run, selector)
    if selector == "work":
        return run.tree("work"), board, None
    label = selector[len("edit:"):]
    root = edit._edit_root(run, label)
    edit._refuse_applied(run, label)
    marker_path = pcb_io._safe(run, root / edit.EDIT_MARKER, required=True)
    marker = core.read_json(marker_path)
    if (not isinstance(marker, dict) or marker.get("label") != label or not marker.get("prepared")
            or not isinstance(marker.get("base_sha256"), dict) or not marker["base_sha256"]):
        raise ContractError("/board", "selected edit is not a prepared project copy")
    def hashes(base):
        files = edit.tree_files(base, run.meta["copied_dirs"])
        for path in files.values():
            pcb_io._safe(run, path, required=True)
        return edit.tree_hashes(files)
    current = hashes(run.tree("work"))
    if marker["base_sha256"] != current:
        raise ContractError("/board", "STALE selected edit: work changed since prepare; do not rebase routing")
    critical = pcb_io._safe(run, run.path / "critical-nets.json")
    revision = {"selector": selector, "base_sha256": current, "tree_sha256": hashes(root),
                "marker_sha256": core.sha256_file(marker_path),
                "input_hashes": pcb_io.input_hashes(run, board),
                "critical_nets_sha256": core.sha256_file(critical) if critical.exists() else None,
                "policy_sha256": policy_sha256(effective_policy(run_profile(run), run_style(run)))}
    return root, board, revision


def check(run, revision):
    if revision is None:
        return
    from .run import Run
    _, _, live = select(Run(run.path), revision["selector"])
    if live != revision:
        raise ContractError("/board", "STALE routing source: selected project, marker or policy changed")


def mirror(run, source_root, destination):
    from .run import _copy_tree
    for rel in run.meta["copied_dirs"]:
        _copy_tree(source_root / rel, destination / rel, extra_exclude=frozenset({"datasheets"}))
    base = destination / run.meta["project_rel_dir"]
    name = run.meta["project_name"]
    return {"dir": base, "pcb": base / f"{name}.kicad_pcb", "pro": base / f"{name}.kicad_pro"}


def check_project(run, root, revision, *, routed=False):
    from . import edit, pcb_io
    files = edit.tree_files(root, run.meta["copied_dirs"])
    for path in files.values():
        pcb_io._safe(run, path, required=True)
    actual = edit.tree_hashes(files)
    expected = dict(revision["tree_sha256"])
    if routed:
        board_rel = (run.project_files("work")["pcb"].relative_to(run.tree("work"))).as_posix()
        if board_rel not in actual:
            raise ContractError("/board", "routed project is missing its selected PCB")
        actual.pop(board_rel)
        expected.pop(board_rel)
    if actual != expected:
        raise ContractError("/board", "routed project context differs from the selected project revision")
    return edit.tree_hashes(files)


def derive(run, candidate_dir, record, revision):
    """Stage the routed full project with the source's original work base, never a new work snapshot."""
    from uuid import uuid4
    from . import edit
    from .run import _copy_tree
    check(run, revision)
    routed_hashes = check_project(run, candidate_dir / "project", revision, routed=True)
    label = "route-" + uuid4().hex
    root = edit._edit_root(run, label)
    edit._refuse_applied(run, label)
    root.mkdir(parents=True, exist_ok=False)
    record["derived_edit"] = label
    record["derived_edit_status"] = "checking"
    _copy_tree(candidate_dir / "project", root)
    core.write_json(root / edit.EDIT_MARKER,
                    {"label": label, "prepared": core.now(), "base_sha256": revision["base_sha256"],
                     "route_source": revision, "route_candidate": record["id"]})
    report = edit.edit_check(run, label)
    check(run, revision)
    if check_project(run, root, revision, routed=True) != routed_hashes:
        raise ContractError("/board", "derived edit changed while it was being checked")
    record["derived_edit_status"] = "checked"
    record["derived_edit_check"] = report
    return label


def refuse_board_adoption(candidate):
    if candidate.get("source_revision") or candidate.get("derived_edit"):
        label = candidate.get("derived_edit")
        instruction = (f"check/apply derived edit {label!r} through kai edit"
                       if label else "route again to create a checked derived edit, then use kai edit")
        core.die(f"edit-derived candidate cannot be adopted board-only into work; {instruction}; "
                 "routing is not approval to apply")
