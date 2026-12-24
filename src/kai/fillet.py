"""`kai fillet`: tangent fillets on the 90-degree corners of a scratch edit copy, then the edit check."""
from __future__ import annotations

import sys
from collections import Counter, defaultdict
from pathlib import Path

from .core import FILLET_OPS, KICAD_PY, WORKBENCH, copy_file, die, fresh_output, give_result, last_json, \
    remove_tree, run_cmd, write_json
from .run import Run
from .board import critical_set
from .acceptance import strict_baseline, strict_drc, strict_findings, strict_raise
from .edit import _edit_root, apply_hint, edit_check, edit_prepare, edit_result, print_edit_summary
from .profiles import run_style

# FILLET_OPS imported from .core (inside kai.kicad_scripts).
REASONS = {"critical_net": "critical net (critical-nets.json)",
           "off_angle": "a leg off the style's angle grid (the arc would end off it)",
           "width_differs": "legs of different widths",
           "locked_track": "a leg is locked", "corner_on_via_or_pad": "via or pad of the net at the corner",
           "short_legs": "legs too short for the minimum radius",
           "arc_end_on_via_or_pad": "an arc end would lie on a via or pad of the net",
           "clearance": "the arc would come too close to copper of another net",
           "drc_violation": "the fillet made a new DRC violation, or a leg it shortens already had one in a check "
                            "the project ignores, which the edit gate counts as new once the leg changes (strict "
                            "DRC: board edge, hole, keepout, custom rule, ...)"}
# DRC rounds after filleting: each leaves the corners in new violations sharp and fillets again. The board of a
# pass after the last round is judged by the edit check's DRC only.
MAX_DRC_ROUNDS = 3


def _strict_drc(run: Run, root: Path, pcb: Path, out: Path, tag: str, checks: set) -> dict:
    """The edit gate's strict DRC of `pcb` (acceptance.strict_drc on a scratch copy of the edit copy's tree `root`:
    zones refilled, the checks `checks` raised to error, every error of each track). Its violations leave
    unconnected items out: their items are whichever copper lies nearest the missing link, so an arc can take a
    leg's place there with connectivity unchanged; the unconnected count is judged by the edit check."""
    return strict_drc(run, root, pcb, f"fillet-{tag}", out, raise_also=checks)


def _violation_key(v: dict) -> tuple:
    """Check and items (KIIDs), never the description: KiCad localises it."""
    return v.get("type", "?"), tuple(sorted(i.get("uuid") or "" for i in v.get("items", [])))


def _offenders(before: dict, after: dict, filleted: list) -> dict:
    """Corner key -> types of the new violations of `after` (strict DRC of the filleted copy, vs `before`, the copy
    before filleting) that involve the corner's arc or legs; a leg between two filleted corners belongs to both.
    For a check the strict runs raised (one the project ignores), new is what the edit gate blocks
    (acceptance.strict_findings): a violation on copper that involves an arc or a leg a fillet shortened (never a
    rigid move), so one the copy before filleting had on that leg too. For the other checks, a violation the copy
    before filleting has too (same check, same items) is old, as the normal DRC comparison counts it."""
    owners = defaultdict(set)
    for c in filleted:
        for i in c["ids"]:
            owners[i].add(tuple(c["corner"]))
    raised = set(after["raised"])
    new = list(strict_findings(before, after, set(owners))["new_blocking"])
    olds = Counter(_violation_key(v) for v in before["violations"] if v.get("type") not in raised)
    for v in after["violations"]:
        if v.get("type") in raised:
            continue
        key = _violation_key(v)
        if olds[key]:
            olds[key] -= 1
        else:
            new.append(v)
    hit = defaultdict(set)
    for v in new:
        for item in v.get("items", []):
            for corner in owners.get(item.get("uuid"), ()):
                hit[corner].add(v.get("type", "?"))
    return hit


def cmd_fillet(a) -> int:
    """Prepare scratch/edit/<label>/, fillet its board with scripts/fillet_ops.py, leave sharp the corners whose
    fillet makes a new violation of the edit gate's strict DRC (up to MAX_DRC_ROUNDS runs against the copy before
    filleting) and run `kai edit --check`; work/ changes only with `kai edit <run> <label> --apply` after the
    user approves."""
    run = Run.resolve(a.run)
    from .dispatch import validate_fillet_radii
    style = run_style(run)
    radius = a.radius if a.radius is not None else (style or {}).get("fillet_radius_mm")
    if radius is None:
        die("give --radius (the run profile's style sets no fillet_radius_mm)")
    try:
        validate_fillet_radii(radius, a.min_radius)
    except ValueError as exc:
        die(str(exc).replace("min_radius", "--min-radius"))
    if not (run.path / "critical-nets.json").exists():
        die("run `kai classify <run>` and review critical-nets.json first: critical nets are never filleted")
    if not run.project_files("work")["pcb"].exists():
        die("the work project has no PCB")
    copy = edit_prepare(run, a.label, a.force)
    root = _edit_root(run, a.label)
    pcb, before_pcb, drc_dir = Path(copy["pcb"]), root / "fillet-before.kicad_pcb", root / "fillet-drc"
    copy_file(pcb, before_pcb)  # outside the copied project dirs: never part of the edit
    skip, keep_file = root / "fillet-skip-nets.json", root / "fillet-keep-sharp.json"
    write_json(skip, sorted(critical_set(run)))
    angle = (style or {}).get("angle")
    keep: dict = {}  # corner key -> types of the new DRC violations its fillet made

    def fillet_pass(n: int) -> dict:
        from .kicad_backend import get_backend
        write_json(keep_file, sorted(keep))
        fresh_output(pcb, run.path, keep=True)  # rewritten in place: a plain file of the copy, with no other name
        backend_res = get_backend().fillet(
            pcb, pcb, radius, a.min_radius,
            skip_nets=skip, keep_sharp=keep_file, angle=angle,
            timeout=600, log=root / f"fillet-{n}.log", runner=run_cmd,
        )
        res = backend_res.payload
        if backend_res.returncode != 0 or res is None:
            remove_tree(root, run.path)  # created above by this command; nothing else lives there
            die(f"fillet failed (rc={backend_res.returncode}): {(backend_res.stderr or backend_res.stdout).strip()[-800:]}")
        return res

    # the checks the gate raises (edit_check judges the copy with its own rule files); the fresh copy is work, so
    # its strict DRC before filleting is the gate's cached work baseline
    checks = strict_raise(run, root)
    before = strict_baseline(run, checks)
    result, rounds, verified = fillet_pass(1), 0, True
    while result["filleted"]:
        if rounds == MAX_DRC_ROUNDS:
            verified = False
            break
        rounds += 1
        hit = _offenders(before, _strict_drc(run, root, pcb, drc_dir, f"round{rounds}", checks),
                         result["filleted_corners"])
        if not hit:
            break
        print(f"[kai] fillet DRC round {rounds}: {len(hit)} fillet(s) made new DRC violations "
              f"{sorted(set().union(*hit.values()))}; leaving those corners sharp and filleting again", file=sys.stderr)
        for k, types in hit.items():
            keep.setdefault(k, set()).update(types)
        copy_file(before_pcb, pcb)
        result = fillet_pass(rounds + 1)
    result.pop("filleted_corners")
    result["drc"] = {"rounds": rounds, "verified": verified,
                     "left_sharp": [{"net": k[0], "layer": k[1], "at_mm": [k[2] / 1e6, k[3] / 1e6],
                                     "types": sorted(t)} for k, t in sorted(keep.items())]}
    rep = edit_check(run, a.label)
    rep["fillet"] = {"radius_from": "--radius" if a.radius is not None else "profile style", "angle": angle, **result}
    write_json(run.reports / f"edit-{a.label}.json", rep)
    give_result(edit_result(run, a.label, "kai fillet", rep))
    print_edit_summary(run, rep)
    sharp = result["left_sharp"]
    shrunk = (f" ({result['radius_shrunk']} with a smaller radius, the smallest {result['smallest_radius_mm']:g} mm)"
              if result["radius_shrunk"] else "")
    print(f"fillet r={result['radius_mm']:g} mm (min {result['min_radius_mm']:g}): {result['corners_90']} corners "
          f"of 90°, {result['filleted']} filleted{shrunk}, {result['left_sharp_total']} left sharp"
          + (": " + ", ".join(f"{n} {REASONS[k]}" for k, n in sharp.items()) if sharp else ""))
    print(f"fillet DRC: {rounds} round(s) of the edit gate's strict DRC against the copy before filleting"
          + ("" if verified else f"; the last pass came after the {MAX_DRC_ROUNDS}th round and is judged only by "
                                 "the edit check's DRC above"))
    print(apply_hint(run, a.label, rep))
    return 0
