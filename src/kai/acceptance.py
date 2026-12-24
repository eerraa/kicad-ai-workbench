"""The acceptance gate: the one check every path that adopts a board change goes through.

`kai accept`, the automatic accept of `kai optimize`, `kai edit --apply` (and a later `kai fillet`)
call `acceptance_gate`. It returns `blocking` reasons, which no flag or user approval overrides,
the DRC `regressions` of `drc_regressions` (each path decides about those: accept needs
--allow-drc-regression, optimize rolls back, edit records them with the user's approval) and
`diagnostics`.

Blocking:
- integrity issues of a routed candidate (board.integrity, computed when the candidate was made);
- project rules the candidate's own project files relax against the original project's (AGENTS.md
  rule 3), for changes that bring project files (edit copies): by text (rules.rule_relaxations), by
  the clearance settings of its board file (pad and footprint overrides, zone clearances) whose enforced
  clearance went down against the original board, and by effect on the candidate board (rule_effect:
  violations its rule files or board clearance settings hide);
- routing style violations on added or changed copper, in runs whose profile defines a style
  (style.gate_check);
- new or changed copper (tracks, arcs, vias, filled zone polygons) that is not entirely inside the
  board outline: kicad_ops facts measures each item's copper outside Edge.Cuts with width and
  diameter included, cutouts counting as outside, except where it lies on a pad of its own net (that
  copper is the pad's: a footprint placed on the edge); unchanged copper counts too when the change
  made more of it stick out (a moved outline);
- new violations of the DRC checks the original project, work or the candidate ignores ("strict DRC":
  DRC of scratch copies of the work board and of the candidate, both with all of those checks raised
  to error, as `kai erc --strict` does for ERC, so no rule change takes a check out of it) that involve
  copper the candidate added or changed; a violation the current board has too stays old only while
  its items are unchanged or all moved as one rigid body; silkscreen, text, courtyard and footprint
  checks only report; checks KiCad still ignores in the strict run block too (they cannot be judged);
- violations under a DRC exclusion (KiCad matches it by check, items and marker position, not by the geometry it
  was given for) that the current board does not have excluded, or whose items did not stay in place or move as one
  rigid body (excluded_changes): for a manual edit a finding the user approves by name;
- arcs of the current board lost on nets the candidate was not asked to re-route (KiCad's DSN
  export turns every arc into a straight chord);
- the run's routing policy (kailib.pcb_route_checks, from its profile's "routing"): a check it asks for that
  cannot be completed, and a grid candidate's changes beyond its resolved job file. Its findings - new
  crossings of declared sensitive groups and ground returns that regressed - block a change adopted
  automatically (routing candidates: kai accept, kai optimize); for a change that brings its project files
  (edit copies, which `kai edit --apply` applies only with the user's explicit approval) they are returned as
  `route_findings`, shown by the edit check and recorded with that approval, never dropped.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

from .core import (KICAD_CLI, KICAD_PY, OPS, copy_file, die, fresh_output, inside_unlinked, read_json,
                   remove_tree, run_cmd, sha256_file, write_json)
from .run import Run, _copy_tree
from .artwork import artwork_changes
from .board import FACTS_SCHEMA, board_facts, completed_drc_report, compute_metrics, run_drc
from .board_findings import board_changes
from .profiles import run_style
from .check_inputs import digest, key as check_key, manifest, read_record, run_manifest, same_inputs
from .pcb_motion import _motion, _place
from .project import cached, store_checked
from .routing import baseline_drc, baseline_record
from .rules import (KICAD10_DEFAULTS, RULES_BASELINE_DIR, SEVERITY_RANK, RuleBaselineError, _anchor,
                    _exclusion_entries, rule_baseline, rule_relaxations)
from .schematic import _make_writable
from .style import gate_check as style_gate_check

# kicad_ops facts already ignores copper within KiCad's polygon tolerance of the outline; more than
# this (mm^2) outside is copper off the board.
OUTSIDE_EPS_MM2 = 1e-6
# Distances (mm) and turns (degrees) closer than this count as equal when judging a rigid move: KiCad keeps
# integer nm, and the pads of a rotated footprint round to the nm.
RIGID_TOL_MM = 1e-5
TURN_TOL_DEG = 1e-2
# Measured numbers in DRC descriptions (mm, four decimals) that differ by no more than this are equal.
MEASURED_TOL = 2e-4
# The limit and what KiCad measured in a DRC description, "(... 0.25 mm; actual 0.05 mm)" in any language: KiCad
# writes 0,25 in German and 0/25 in Persian. Texts with more numbers (length and skew checks) do not match: which of
# them is the limit differs per check.
_NUMBER = r"\d+(?:[.,/]\d+)?"
_MEASURED = re.compile(rf"\([^;()]*?(-?{_NUMBER}) mm; [^;()]*?(-?{_NUMBER}) mm\)")
# The item change (item_changes) that a differing field of the board facts stands for.
_FIELD_CHANGES = {
    "pos": "moved", "rot": "turned", "side": "flipped", "net": "net", "layer": "layer", "layers": "layer",
    "width": "resized", "size": "resized", "drill": "resized", "kind": "reshaped", "type": "reshaped",
    "shape": "reshaped", "drill_shape": "reshaped", "angle": "reshaped", "geometry": "reshaped",
    "outline_sha1": "reshaped", "priority": "settings", "keepout": "settings", "rules": "settings",
    "clearance": "settings", "fill": "refilled", "ref": "renamed", "name": "renamed", "number": "renumbered",
    "fpid": "library", "attributes": "attributes"}
# The item changes that a rigid move of its parts explains.
_PLACEMENT = {"moved", "turned", "flipped"}
# The strict DRC results the gate and kai drc --strict compare with, as their output names them.
WORK_RESULT = "work/ (reports/{}.json)"
START_RESULT = "the unmodified copy (reports/strict-drc-baseline.json)"
# How the refusals name the status of a strict violation (strict_findings, manual_strict_findings).
STATUS_WORDS = {"new": "new", "recheck": "known to recheck", "uncertain": "new or known"}
# Part of every cache key of strict runs; bumped when their results change meaning (v2: not_raised lists every
# check KiCad still ignores, excluded violations kept; v3: every error of each track; v4: unconnected items kept,
# rule_effect judges one refill under both rule sets with the checks either side ignores raised, keeps
# re-anchored exclusions of rigidly moved items and compares clearance overrides; v5: the gate's runs of work and
# of the candidate raise every check the original project, work or the candidate ignores; v6: rule_effect also
# judges the board's clearance overrides and zone clearances, by effect with the original's restored; v7: the KiCad
# version and excluded parity entries are kept), so results of an older kai are not reused.
STRICT_CACHE = "strict-drc:v7"
MANUAL_DRC_EVIDENCE = "kai.complete-parity-drc/1"
# A custom rule constraint on a copper clearance: KiCad applies it instead of net class and zone clearances.
_CLEARANCE_RULE = re.compile(r"\(\s*constraint\s+(?:clearance|hole_clearance)\b")
_NIL_UUID = "00000000-0000-0000-0000-000000000000"
# Strict findings of these checks concern silkscreen, text, courtyards or footprint/library data;
# a pad or via in them is only the other party, so they are reported but never block.
NON_COPPER_CHECKS = re.compile(r"silk|text|courtyard|footprint")
EVAL_KEYS = ("by_severity", "by_type", "unconnected_count", "parity_count")


def drc_regressions(base_ev: dict, cand_ev: dict) -> list[str]:
    """Reasons a candidate is worse than the current board (empty list = not worse)."""
    bd, cd, reasons = base_ev["drc"], cand_ev["drc"], []
    if (cd["unconnected_count"] or 0) > (bd["unconnected_count"] or 0):
        reasons.append(f"unconnected {bd['unconnected_count']} -> {cd['unconnected_count']}")
    be, ce = bd["by_severity"].get("error", 0), cd["by_severity"].get("error", 0)
    if ce > be:
        reasons.append(f"DRC errors {be} -> {ce}")
    worse_types = sorted(t for t, n in cd["by_type"].items()
                         if t.startswith("error:") and n > bd["by_type"].get(t, 0))
    if worse_types:
        reasons.append(f"DRC error types increased: {worse_types}")
    if (cd["parity_count"] or 0) > (bd["parity_count"] or 0):
        reasons.append("schematic parity regressed")
    if cand_ev.get("width_semantics") != "preferred-width/1" and cand_ev.get("netclass_width_violations", 0):
        reasons.append("legacy netclass width evaluation requires reevaluation; not proof of a hard-rule violation")
    return reasons


# --------------------------------------------------------------------------
# what the candidate changed, and whether it stays on the board
# --------------------------------------------------------------------------

def _track_sig(t: dict) -> tuple:
    return (t.get("kind", "segment"), t["net"], t["layer"], tuple(t["start"]), tuple(t.get("mid") or ()),
            tuple(t["end"]), t["width"])


def _via_sig(v: dict) -> tuple:
    return (v["net"], tuple(v["pos"]), v.get("width"), v.get("drill"), tuple(v.get("layers") or ()))


def _pad_form(p: dict) -> tuple:
    """A pad's copper and hole in its own frame (kicad_ops facts: type, shape, size, drill, angle in its footprint
    and the identity of its whole geometry): the same for a pad that only moved or turned with its footprint, not
    for a resized pad or drill."""
    return (p.get("type"), p.get("shape"), tuple(p.get("size") or ()), tuple(p.get("drill") or ()),
            p.get("drill_shape"), p.get("angle"), p.get("geometry"))


def _pad_sigs(facts: dict) -> list:
    """(KIID, where and what it is: footprint, side, rotation, position, net, layers, form) of each pad."""
    return [(p["id"], (f["ref"], f["fpid"], f["layer"], f["rot"], p["number"], tuple(p["pos"]), p["net"],
                       tuple(p.get("layers") or ()), _pad_form(p)))
            for f in facts["footprints"] for p in f["pads"]]


def _zone_sig(z: dict) -> str:
    """A zone's outline, net, layers and settings (its clearance among them), not its stored fill or its net
    class clearance (a rule file setting)."""
    return json.dumps({k: v for k, v in z.items() if k not in ("fill", "netclass_clearance")}, sort_keys=True)


def _fp_pads(f: dict) -> tuple:
    return tuple(sorted(((p["id"], _pad_form(p)) for p in f["pads"]), key=lambda x: x[0]))


def _fp_sig(f: dict) -> tuple:
    return f["ref"], f["fpid"], f["layer"], f["rot"], tuple(f["pos"]), _fp_pads(f)


def _track_points(t: dict) -> list:
    return [t["start"], *([t["mid"]] if t.get("mid") else []), t["end"]]


def _direction(a, b) -> float:
    """Direction from point a to point b in degrees, counted as KiCad counts orientations (counter-clockwise on a
    board whose y axis points down), so that turning an item by KiCad's angle w adds w to it."""
    return math.degrees(math.atan2(a[1] - b[1], b[0] - a[0]))


def _heading(t: dict) -> float:
    return _direction(t["start"], t["end"])


def _turn(before: float, after: float) -> float:
    return (after - before) % 360.0


def _angle_gap(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _rigid(pairs: list, motions: list) -> bool:
    """Whether one rigid motion takes the `before` point of each pair [(before, after)] to its `after` point, given
    the motion of each item (`motions`: (angle, flipped) from _motion, or None for an item without a direction,
    such as a via). Items with a direction must have turned and flipped alike; the rotation is measured from the
    points (the one farthest from the first, for precision) and must agree with theirs; then every point must land
    where that rotation and the first point's translation put it. Distances alone would not do: one item can swing
    around another at the same distance."""
    dirs = [m for m in motions if m is not None]
    if any(m[1] != dirs[0][1] or _angle_gap(m[0], dirs[0][0]) > TURN_TOL_DEG for m in dirs[1:]):
        return False
    if not pairs:
        return True
    flipped = bool(dirs) and dirs[0][1]
    p0, q0 = pairs[0]
    p_far, q_far = max(pairs, key=lambda pq: math.dist(pq[0], p0))
    if math.dist(p_far, p0) <= RIGID_TOL_MM:  # all at one point: only the translation to check
        angle = dirs[0][0] if dirs else 0.0
    else:
        angle = _direction(q0, q_far) - _direction((0.0, 0.0), _place((p_far[0] - p0[0], p_far[1] - p0[1]), 0.0,
                                                                      flipped))
        if dirs and _angle_gap(angle, dirs[0][0]) > TURN_TOL_DEG:
            return False
    return all(math.dist(_place((p[0] - p0[0], p[1] - p0[1]), angle, flipped), (q[0] - q0[0], q[1] - q0[1]))
               <= RIGID_TOL_MM for p, q in pairs)


def _moves(base: dict, cand: dict, tracks: list, vias: list, pads: list, fps: list) -> dict:
    """KIID -> (angle, flipped) of the rigid motion (_motion), or None for a via (round: no direction), of every
    changed item whose change is only a move: the same item (KIID) with the same shape, size, net and layers (the
    other side's, for a flipped footprint), its pads of the same form (_pad_form), at another position, angle or
    side. Reshaped or resized items, resized pads or drills, refilled zones and pads that share a KIID are not moves."""
    moves = {}
    btracks = {t["id"]: t for t in base["tracks"]}
    for t in tracks:
        b = btracks.get(t["id"])
        if (b is not None and (b.get("kind", "segment"), b["net"], b["layer"], b["width"])
                == (t.get("kind", "segment"), t["net"], t["layer"], t["width"])
                and _rigid(list(zip(_track_points(b), _track_points(t))), [None])):
            moves[t["id"]] = (_turn(_heading(b), _heading(t)), False)
    bvias = {v["id"]: v for v in base["vias"]}
    for v in vias:
        b = bvias.get(v["id"])
        if b is not None and _via_sig(b)[2:] + (b["net"],) == _via_sig(v)[2:] + (v["net"],):
            moves[v["id"]] = None
    bpads, cpads = defaultdict(list), defaultdict(list)
    for index, facts in ((bpads, base), (cpads, cand)):
        for f in facts["footprints"]:
            for p in f["pads"]:
                index[p["id"]].append((f, p))
    for pid in pads:
        if len(bpads[pid]) == len(cpads[pid]) == 1:
            ((bf, bp),), ((cf, cp),) = bpads[pid], cpads[pid]
            flipped = bf["layer"] != cf["layer"]
            if ((bf["ref"], bf["fpid"], bp["number"], bp["net"], _pad_form(bp))
                    == (cf["ref"], cf["fpid"], cp["number"], cp["net"], _pad_form(cp))
                    and (flipped or bp.get("layers") == cp.get("layers"))):
                moves[pid] = _motion(bf["rot"], cf["rot"], flipped)
    bfps = {f["id"]: f for f in base["footprints"]}
    for f in cand["footprints"]:
        b = bfps.get(f["id"])
        if (f["id"] in fps and b is not None
                and (b["ref"], b["fpid"], _fp_pads(b)) == (f["ref"], f["fpid"], _fp_pads(f))):
            moves[f["id"]] = _motion(b["rot"], f["rot"], b["layer"] != f["layer"])
    return moves


def item_changes(base: dict, cand: dict, moves: dict) -> dict:
    """KIID -> how the item differs between two boards, for every item of `cand` that does (_FIELD_CHANGES; `pads` of a
    footprint: their form, place, number, layers or clearance). `paste/mask only`: nothing but apertures without
    copper or hole differs. `unknown`: `base` does not have the item, or several items share the KIID and differ.
    Changes of artwork (artwork_changes) are kept apart."""
    def aperture(p):
        return not p.get("layers") and not p.get("drill")

    def by_id(facts):
        found = defaultdict(list)
        for f in facts["footprints"]:
            pose = {"rot": f["rot"], "side": f["layer"]}
            found[f["id"]].append({**{k: f.get(k) for k in ("pos", "ref", "fpid", "attributes", "clearance", "pads")},
                                    **pose})
            for p in f["pads"]:
                found[p["id"]].append({**p, **pose, "ref": f["ref"], "fpid": f["fpid"]})
        for item in facts["tracks"] + facts["vias"] + facts["zones"]:
            found[item["id"]].append(item)
        return found

    def kinds(uid, old, new):
        out = dict.fromkeys(name for k, name in _FIELD_CHANGES.items() if old.get(k) != new.get(k))
        if any(old.get(k) != new.get(k) for k in ("start", "mid", "end")):
            out["moved" if uid in moves else "reshaped"] = None
        if "flipped" in out:  # the other side's layers
            out.pop("layer", None)
        if "resized" in out and (old.get("shape"), old.get("type")) == (new.get("shape"), new.get("type")):
            out.pop("reshaped", None)  # another size is another geometry
        if "pads" in new:
            placed = not _PLACEMENT & out.keys()  # in the same place, so its pads' positions compare
            sigs = [Counter((p["id"], aperture(p), _pad_form(p), p["number"], p.get("clearance"),
                             None if "flipped" in out else tuple(p.get("layers") or ()),
                             tuple(p["pos"]) if placed else None) for p in f["pads"]) for f in (old, new)]
            if differ := (sigs[0] - sigs[1]) + (sigs[1] - sigs[0]):
                out["paste/mask only" if not out and all(k[1] for k in differ) else "pads"] = None
        elif out and "number" in new and aperture(old) and aperture(new) and not _PLACEMENT & out.keys():
            out = {"paste/mask only": None}
        return list(out)

    def plain(item):  # KiCad sorts the pads of a footprint when it saves the board
        return repr({**item, "pads": sorted(map(repr, item["pads"]))} if "pads" in item else item)

    before, changed = by_id(base), {}
    for uid, news in by_id(cand).items():
        olds = before.get(uid, [])
        if not uid or uid == _NIL_UUID:
            continue
        if len(olds) == len(news) == 1:
            found = kinds(uid, olds[0], news[0])
        else:
            found = [] if sorted(map(plain, olds)) == sorted(map(plain, news)) else ["unknown"]
        if found:
            changed[uid] = found
    return changed


def copper_changes(base: dict, cand: dict) -> dict:
    """Copper of `cand` that `base` does not have in the same place and form (geometry, not KIIDs).

    tracks/vias/fills: new or changed items, plus unchanged ones with more copper outside the
    outline than before (the outline moved); pads: KIIDs of moved or altered pads; ids: KIIDs of
    every added or changed copper item (tracks, arcs, vias, pads, zones); footprints: KIIDs of
    added, moved, turned or flipped footprints, and of those that share a KIID; moves: those changed items
    whose change is only a move (_moves); how: what changed about each item (item_changes); artwork: what changed
    about the apertures and drawings of each part (artwork_changes). how and artwork are for review_classes alone:
    they decide nothing.
    """
    def more_outside(item: dict, before: dict | None) -> bool:
        return (item.get("outside_mm2") or 0) > ((before or {}).get("outside_mm2") or 0) + OUTSIDE_EPS_MM2

    btracks = {_track_sig(t): t for t in base["tracks"]}
    bvias = {_via_sig(v): v for v in base["vias"]}
    tracks = [t for t in cand["tracks"] if _track_sig(t) not in btracks]
    vias = [v for v in cand["vias"] if _via_sig(v) not in bvias]
    moved_out = ([t for t in cand["tracks"] if _track_sig(t) in btracks and more_outside(t, btracks[_track_sig(t)])]
                 + [v for v in cand["vias"] if _via_sig(v) in bvias and more_outside(v, bvias[_via_sig(v)])])
    bpads = {sig for _, sig in _pad_sigs(base)}
    pads = sorted({pid for pid, sig in _pad_sigs(cand) if sig not in bpads})
    bzones = {z["id"]: z for z in base["zones"]}
    fills, zones = [], []
    for z in cand["zones"]:
        if z["keepout"]:
            continue
        old = bzones.get(z["id"])
        refilled = False
        for layer, f in (z.get("fill") or {}).items():
            before = ((old or {}).get("fill") or {}).get(layer)
            if before is None or before["sha1"] != f["sha1"]:
                fills.append((z, layer, f))
                refilled = True
            elif more_outside(f, before):  # same fill, but the outline moved
                fills.append((z, layer, f))
        if refilled or old is None or _zone_sig(old) != _zone_sig(z):
            zones.append(z["id"])
    ids = {t["id"] for t in tracks} | {v["id"] for v in vias} | set(pads) | set(zones)
    bfps = {f["id"]: f for f in base["footprints"]}
    fps = [f["id"] for f in cand["footprints"] if f["id"] not in bfps or _fp_sig(bfps[f["id"]]) != _fp_sig(f)]
    moves = _moves(base, cand, tracks, vias, pads, fps)
    return {"tracks": tracks, "vias": vias, "pads": pads, "fills": fills, "zones": zones, "ids": ids,
            "moved_out": moved_out, "footprints": fps, "moves": moves, "how": item_changes(base, cand, moves),
            "artwork": artwork_changes(base, cand)}


def _where(item: dict) -> str:
    net = item["net"] or "<no net>"
    if "pos" in item:
        return f"via {net} at ({item['pos'][0]:g}, {item['pos'][1]:g})"
    return (f"{item.get('kind', 'segment')} {net} {item['layer']} ({item['start'][0]:g}, {item['start'][1]:g})"
            f"-({item['end'][0]:g}, {item['end'][1]:g})")


def containment(cand: dict, changes: dict) -> dict:
    """New or changed copper of `cand` (and copper the change pushed off the board) outside the outline."""
    outside, unknown = [], 0
    for it in changes["tracks"] + changes["vias"] + changes["moved_out"]:
        area = it.get("outside_mm2")
        if area is None:
            unknown += 1
        elif area > OUTSIDE_EPS_MM2:
            outside.append({"what": _where(it), "id": it["id"], "net": it["net"], "outside_mm2": area})
    for z, layer, fill in changes["fills"]:
        area = fill.get("outside_mm2")
        if area is None:
            unknown += 1
        elif area > OUTSIDE_EPS_MM2:
            outside.append({"what": f"zone fill {z['net'] or z['name'] or z['id']} on {layer}", "id": z["id"],
                            "net": z["net"], "outside_mm2": area})
    return {"checked": len(changes["tracks"]) + len(changes["vias"]) + len(changes["fills"]),
            "outside": outside, "unverifiable": unknown, "has_board_outline": cand.get("has_board_outline")}


def _arc_sig(t: dict) -> tuple:
    return (t["net"], t["layer"], tuple(t["start"]), tuple(t.get("mid") or ()), tuple(t["end"]), t["width"])


def lost_arcs(base: dict, cand: dict) -> dict:
    """net -> number of `base` arcs that `cand` no longer has in exactly the same form."""
    def arcs(facts):
        return Counter(_arc_sig(t) for t in facts["tracks"] if t.get("kind") == "arc")
    return dict(sorted(Counter(sig[0] for sig in (arcs(base) - arcs(cand)).elements()).items()))


def _rule_files(run: Run, root: Path) -> tuple[Path, Path]:
    """(.kicad_pro, .kicad_dru) of the project in the run tree `root`."""
    proj, name = root / run.meta["project_rel_dir"], run.meta["project_name"]
    return proj / f"{name}.kicad_pro", proj / f"{name}.kicad_dru"


def project_rule_changes(run: Run, cand_root: Path) -> dict:
    """rules.rule_relaxations of the project files in `cand_root` (a copy of the run tree) against the active
    rule baseline (latest verified refresh, else original/): AGENTS.md rule 3 and `kai final` judge rules against
    that baseline, so reverting an earlier tightening is no relaxation."""
    try:
        base_rules = rule_baseline(run)
    except RuleBaselineError as exc:
        msg = str(exc)
        return {"relaxed": [msg], "changed": [], "errors": [msg]}
    return rule_relaxations(*base_rules, *_rule_files(run, cand_root))


# --------------------------------------------------------------------------
# strict DRC: ignored checks raised to error on scratch copies
# --------------------------------------------------------------------------

def _section(parent: dict, key: str) -> dict:
    """parent[key] as an object: null or any other non-object counts as empty, as an absent one does."""
    if not isinstance(parent.get(key), dict):
        parent[key] = {}
    return parent[key]


def _project_data(path: Path) -> dict:
    """A .kicad_pro as an object; missing, unreadable or not an object counts as empty (KiCad's defaults)."""
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError):  # UnicodeDecodeError is a ValueError
        return {}
    return data if isinstance(data, dict) else {}


def _brief(v: dict) -> dict:
    return {"type": v.get("type", "?"), "severity": v.get("severity"), "description": v.get("description", ""),
            "items": [{"uuid": i.get("uuid"), "description": i.get("description", ""), "pos": i.get("pos")}
                      for i in v.get("items", [])]}


def _severities(data: dict) -> dict:
    """board.design_settings.rule_severities of project data (created empty where null or not an object)."""
    return _section(_section(_section(data, "board"), "design_settings"), "rule_severities")


def ignored_checks(pro: Path) -> set:
    """DRC checks a .kicad_pro ignores: set to "ignore", or left out where KiCad 10's default is "ignore"."""
    return {k for k, v in {**KICAD10_DEFAULTS["drc_severities"], **_severities(_project_data(pro))}.items()
            if v == "ignore"}


def strict_raise(run: Run, cand_root: Path | None = None) -> set:
    """The checks the gate's strict runs raise to error, in the work baseline and in the candidate alike: every
    check the active rule baseline, work or the candidate's project files ignore (cand_root: the run tree copy whose
    project files come with the candidate, as edit copies do; None: work's rules apply). So no rule change takes a
    check out of strict DRC: one the baseline ignores and an edit sets to warning stays raised, in that edit's gate
    and in the gates of later candidates (AGENTS.md rule 3)."""
    try:
        base_pro = rule_baseline(run)[0]
    except RuleBaselineError as exc:
        die(f"rules baseline invalid: {exc}")
    pros = [base_pro, _rule_files(run, run.tree("work"))[0],
            *([_rule_files(run, cand_root)[0]] if cand_root is not None else [])]
    return set().union(*(ignored_checks(p) for p in pros))


def _scratch_tree(run: Run, src_root: Path, tag: str) -> Path:
    """A fresh copy of the project dirs of the run tree `src_root` in <run>/scratch/strict-drc/<tag>/ (DRC never
    reads datasheets); returns the project folder in it."""
    scratch = run.path / "scratch" / "strict-drc" / tag
    try:  # a link or junction on the way would make the delete and copy below act outside the run
        if not inside_unlinked(scratch, run.path):
            raise ValueError(f"{scratch} leads through a symlink or junction")
        if os.path.lexists(scratch):
            remove_tree(scratch, run.path)
    except ValueError as exc:
        die(f"strict DRC copy refused: {exc}; remove it by hand")
    scratch.mkdir(parents=True)
    for rel in run.meta["copied_dirs"]:
        _copy_tree(src_root / rel, scratch / rel, extra_exclude=frozenset({"datasheets"}))
    _make_writable(scratch)
    return scratch / run.meta["project_rel_dir"]


def strict_drc(run: Run, src_root: Path, pcb: Path, tag: str, out: Path, *, rules: tuple | None = None,
               refill: bool = True, raise_also=frozenset(), strict_evidence: bool = False) -> dict:
    """DRC of `pcb` in a scratch copy of the run tree `src_root` whose ignored DRC checks are raised to error.

    Diagnostic, like `kai erc --strict`: the copy is <run>/scratch/strict-drc/<tag>/, and work/, candidates
    and the project's own rule files are never changed. A check counts as ignored when the project sets it to
    "ignore" or leaves it out and KiCad 10's default is "ignore" (rules.KICAD10_DEFAULTS); a null or
    non-object section of the project file counts as empty, at every level.
    rules: the (.kicad_pro, .kicad_dru) to judge the board under instead of the tree's own (a missing file
        counts as empty); refill: refill zones first, as the normal DRC does, else judge the stored fills;
    raise_also: checks to raise to error as well, whatever their severity here (rule_effect raises in both of its
        runs every check either side ignores).
    Every error of each track is reported (--all-track-errors): by default KiCad stops at a track's first
    violation, so a hole_clearance behind a clearance violation of the same track would never show, and two
    runs could report different violations of one track.
    Returns the raised checks, `not_raised` (every check KiCad still reports as ignored in this run: it cannot
    be judged), the violations, the `unconnected` items and, apart, the `excluded` ones of both.
    strict_evidence: also request raised schematic parity and validate successful, complete raw evidence;
        legacy diagnostic callers keep their existing report and execution contract.
    """
    base, name = _scratch_tree(run, src_root, tag), run.meta["project_name"]
    spcb, spro, sdru = (base / f"{name}{ext}" for ext in (".kicad_pcb", ".kicad_pro", ".kicad_dru"))
    copy_file(pcb, spcb)
    data = _project_data(rules[0] if rules is not None else spro)
    if rules is not None:
        sdru.unlink(missing_ok=True)
        if rules[1].is_file():
            copy_file(rules[1], sdru)
    sev = _severities(data)
    raised = sorted({k for k, v in {**KICAD10_DEFAULTS["drc_severities"], **sev}.items() if v == "ignore"}
                    | set(raise_also))
    for k in raised:
        sev[k] = "error"
    write_json(spro, data)
    raw = fresh_output(out / f"strict-drc-{tag}.raw.json", run.path)
    rc, _, err, secs = run_cmd(
        [KICAD_CLI, "pcb", "drc", "--format", "json", "--severity-all", "--severity-exclusions", "--all-track-errors",
         *(["--schematic-parity"] if strict_evidence else []),
         *(["--refill-zones"] if refill else []), "--units", "mm", "--output", raw, spcb],
        timeout=1800, log=out / f"strict-drc-{tag}.log")
    if not raw.exists() or (not strict_evidence and rc != 0):
        die(f"strict DRC failed (rc={rc}): {err.strip()[:400]}")
    rep = completed_drc_report(raw, rc) if strict_evidence else read_json(raw)
    found, unconnected = rep.get("violations", []), rep.get("unconnected_items", [])
    ignored = {c.get("key") for c in rep.get("ignored_checks", []) if isinstance(c, dict)}
    res = {"kicad_version": rep.get("kicad_version"), "raised": raised,
            "not_raised": sorted(k for k in ignored if k),
            "violations": [_brief(v) for v in found if not v.get("excluded")],
            "unconnected": [_brief(v) for v in unconnected if not v.get("excluded")],
            "excluded": [_brief(v) for v in found + unconnected if v.get("excluded")],
            "refilled": refill, "seconds": round(secs, 1)}
    if strict_evidence:
        res.update(evidence=MANUAL_DRC_EVIDENCE,
                   parity=[_brief(v) for v in rep["schematic_parity"] if not v.get("excluded")],
                   parity_excluded=[_brief(v) for v in rep["schematic_parity"] if v.get("excluded")])
    return res


def refilled_board(run: Run, src_root: Path, pcb: Path, tag: str, out: Path, *,
                   strict_evidence: bool = False) -> Path:
    """`pcb` with its zones refilled under the rule files of the run tree `src_root`, as the normal DRC refills them
    (kicad-cli pcb drc --refill-zones --save-board on a scratch copy, <run>/scratch/strict-drc/<tag>/)."""
    spcb = _scratch_tree(run, src_root, tag) / f"{run.meta['project_name']}.kicad_pcb"
    copy_file(pcb, spcb)
    raw = fresh_output(out / f"refill-{tag}.raw.json", run.path)
    rc, _, err, _ = run_cmd([KICAD_CLI, "pcb", "drc", "--refill-zones", "--save-board", "--format", "json",
                             *(["--severity-all", "--severity-exclusions", "--schematic-parity"] if strict_evidence else []),
                             "--units", "mm", "--output", raw, spcb], timeout=1800, log=out / f"refill-{tag}.log")
    if not raw.exists() or (not strict_evidence and rc != 0):
        die(f"zone refill failed (rc={rc}): {err.strip()[:400]}")
    if strict_evidence:
        completed_drc_report(raw, rc)
    return spcb


def _strict_name(strict_evidence: bool) -> str:
    return "strict-drc-work-manual" if strict_evidence else "strict-drc-work"


def _strict_key(inputs: dict, checks, strict_evidence: bool) -> str:
    evidence = f":{MANUAL_DRC_EVIDENCE}" if strict_evidence else ""
    return check_key(inputs, f"{STRICT_CACHE}{evidence}:work:raise:{','.join(checks)}")


def saved_strict(run: Run, inputs: dict) -> tuple[str, dict | None]:
    """(state, result) of the stored strict DRC of work for the DRC inputs `inputs`; read only. The result with
    schematic parity is preferred. Whether it is current is judged with the checks it raised itself: an edit copy
    that ignores one more check than work raises more, which makes its result no older."""
    state = "not_run"
    for strict_evidence in (True, False):
        name = _strict_name(strict_evidence)
        hit = read_json(run.reports / f"{name}.json")
        if hit is None:
            continue
        state = "stale"
        if (isinstance(hit, dict) and isinstance(hit.get("kicad_version"), str) and isinstance(hit.get("raised"), list)
                and all(isinstance(k, str) for k in hit["raised"])
                and cached(run, name, _strict_key(inputs, sorted(hit["raised"]), strict_evidence))):
            return "current", hit
    return state, None


def strict_baseline(run: Run, raise_also=None, *, strict_evidence: bool = False, force: bool = False) -> dict:
    """strict_drc of the current work board with the checks `raise_also` (default strict_raise(run)) raised too,
    cached in reports/ until any DRC input (check_inputs) or that set of checks changes, or `force`."""
    pf = run.project_files("work")
    checks = sorted(strict_raise(run) if raise_also is None else raise_also)
    inputs = run_manifest(run, "drc")
    key, cache_name = _strict_key(inputs, checks, strict_evidence), _strict_name(strict_evidence)
    if hit := None if force else cached(run, cache_name, key):
        if not strict_evidence or (hit.get("evidence") == MANUAL_DRC_EVIDENCE
                                   and isinstance(hit.get("parity"), list)):
            return hit
    res = strict_drc(run, run.tree("work"), pf["pcb"], "work", run.reports, raise_also=checks,
                     **({"strict_evidence": True} if strict_evidence else {}))
    store_checked(run, cache_name, key, res, inputs)
    return res


def _violation_key(v: dict) -> tuple:
    """A violation's check and items (KIIDs), never its description: KiCad localises those."""
    return v["type"], tuple(sorted(i.get("uuid") or "" for i in v["items"]))


def strict_start(run: Run, strict: dict | None = None) -> dict | None:
    """The strict DRC of the unmodified copy, kept in reports/strict-drc-baseline.json because the result of work/ is
    replaced after every change. With `strict`, a result just made for work/, it is recorded first while the DRC
    inputs of work/ still equal those of original/."""
    path = run.reports / "strict-drc-baseline.json"
    if strict is not None:
        inputs = run_manifest(run, "drc")
        if saved_strict(run, inputs)[1] == strict and same_inputs(inputs, run_manifest(run, "drc", "original")):
            write_json(path, strict)
    try:
        saved = read_json(path)
    except (ValueError, RecursionError):
        return None
    lists = ("violations", "excluded", "parity", "parity_excluded", "unconnected")
    return saved if isinstance(saved, dict) and all(isinstance(saved.get(k), list) for k in lists) else None


def strict_changes(start: dict, strict: dict) -> tuple[Counter, Counter]:
    """(new, gone) of two strict DRC results, counted by check and items. An excluded violation is not gone, nor is
    schematic parity when `strict` was made without it."""
    def keys(s, *names):
        return Counter(_violation_key(v) for name in names for v in s.get(name, []))
    found = ("violations", "parity") if "parity" in strict else ("violations",)
    everything = ("violations", "parity", "excluded", "parity_excluded")
    return keys(strict, *found) - keys(start, *everything), keys(start, *found) - keys(strict, *everything)


def since_start(start: dict, strict: dict) -> dict:
    """What strict DRC finds in work/ now and did not in the unmodified copy (`new`), and the reverse (`gone`), as
    strict_changes counts it. KiCad may name other items for the same open connection, so those are only counted."""
    def by_type(found):
        return dict(sorted(Counter(k[0] for k in found.elements()).items()))
    new, gone = strict_changes(start, strict)
    return {"new_by_type": by_type(new), "gone_by_type": by_type(gone),
            "unconnected_before": len(start["unconnected"]), "unconnected_now": len(strict["unconnected"]),
            **({} if "parity" in strict else {"not_compared": "schematic parity"}),
            **({"kicad_versions": {"now": strict["kicad_version"], "before": start.get("kicad_version")}}
               if strict["kicad_version"] != start.get("kicad_version") else {})}  # which may explain the difference


def _xy(item: dict):
    p = item.get("pos")
    if isinstance(p, dict) and all(isinstance(p.get(k), (int, float)) and not isinstance(p.get(k), bool)
                                   for k in ("x", "y")):
        return p["x"], p["y"]
    return None


def _moved_together(old: dict, new: dict, moves: dict) -> bool:
    """Whether the items of violation `new` moved as one rigid body since `old`, the same violation (check and
    items) of the baseline: every item's change is only a move (copper_changes "moves") and one rigid motion
    (_rigid) takes their positions in the DRC JSON of `old` to those of `new`."""
    ids = [i.get("uuid") for i in new["items"]]
    if not ids or any(u not in moves for u in ids):
        return False
    before = {i.get("uuid"): _xy(i) for i in old["items"]}
    pairs = [(before.get(u), _xy(i)) for u, i in zip(ids, new["items"])]
    return all(p is not None and q is not None for p, q in pairs) and _rigid(pairs, [moves[u] for u in ids])


def _mm(number: str) -> float:
    return float(number.replace(",", ".").replace("/", "."))


def _same_numbers(old: dict, new: dict, number: str = _NUMBER) -> bool:
    """Whether KiCad names the same numbers (measured value, limit) in both violations."""
    a, b = ([_mm(n) for n in re.findall(number, v["description"])] for v in (old, new))
    return len(a) == len(b) and all(abs(x - y) <= MEASURED_TOL for x, y in zip(a, b))


def _recheck(old: dict, new: dict, changes: dict, several: bool) -> dict | None:
    """Why the known violation `new` (`old` in the baseline) needs another look: which of its items changed and how,
    and what KiCad measured before and after. None when it is proved unchanged. `several`: this check names these
    items more than once, so which of them became which is a guess."""
    how, artwork, before = changes["how"], changes["artwork"], defaultdict(list)
    for item in old["items"]:
        before[item.get("uuid")].append(_xy(item))
    touched, known = {}, bool(new["items"])
    for item in new["items"]:
        uid, now = item.get("uuid"), _xy(item)
        if not uid or uid == _NIL_UUID:
            known = False
            continue
        kinds, was = how.get(uid, []), before[uid]
        if not kinds and now and was and all(p and math.dist(p, now) > RIGID_TOL_MM for p in was):
            kinds = ["moved"]  # an item the facts do not hold
        if drawn := ["unknown"] if artwork is None else artwork.get(uid):
            kinds = list(dict.fromkeys([*("paste/mask" if k == "paste/mask only" else k for k in kinds), *drawn]))
            kinds = ["paste/mask only"] if kinds == ["paste/mask"] else kinds
        if kinds:
            touched[uid] = kinds
    only_moved = (all(_PLACEMENT.issuperset(kinds) for kinds in touched.values())
                  and _moved_together(old, new, changes["moves"]))
    if known and _same_numbers(old, new) and (not touched or only_moved):
        return None
    a, b = ((_mm(m[1]), _mm(m[2])) if (m := _MEASURED.search(v["description"])) else None for v in (old, new))
    effect = "uncertain"
    if a and b and known and not several and abs(a[0] - b[0]) <= MEASURED_TOL and max(a[1], b[1]) > 0:
        further = abs(b[1] - b[0]) - abs(a[1] - a[0])  # from the limit
        effect = "equal" if abs(further) <= MEASURED_TOL else "worse" if further > 0 else "better"
    return {"changed": touched, "effect": effect,
            **({"measured_mm": [a and a[1], b and b[1]]} if a or b else {}),
            **({"limit_mm": [a[0], b[0]]} if a and b and abs(a[0] - b[0]) > MEASURED_TOL else {}),
            **({} if known else {"identity": "unresolved"})}


def review_classes(base: list, cand: list, changes: dict, excluded_base=(), excluded_cand=()) -> dict:
    """What became of each violation between two DRC results: {"new", "recheck", "unchanged", "resolved"} ->
    [(violation, details)]. `changes`: "moves", "how" and "artwork" of copper_changes.

    new: no such check and items in `base`, excluded ones included. recheck: known, but an item it involves changed, or
    nothing proves that its effect did not (_recheck gives the details). unchanged: known, with the same numbers, and
    its items in place or moved as one rigid body and drawn as before, as far as the facts show (item_changes,
    artwork_changes; an item they do not hold, such as a drawing of the board itself, by its position). resolved: gone
    from `cand`; an exclusion resolves nothing. Violations of one check on the same items pair by the numbers KiCad
    names, then in order.
    """
    def by_key(violations):
        found = defaultdict(list)
        for v in violations:
            found[_violation_key(v)].append(v)
        return found
    olds, hidden, now_hidden = by_key(base), by_key(excluded_base), by_key(excluded_cand)
    out = {"new": [], "recheck": [], "unchanged": [], "resolved": []}
    for key, news in by_key(cand).items():
        pool = olds[key]
        several, pairs, left = max(len(pool), len(news)) > 1, [], []
        for v in news:
            n = next((n for n, old in enumerate(pool) if _same_numbers(old, v)), None)
            left.append(v) if n is None else pairs.append((pool.pop(n), v))
        pairs += [(pool.pop(0) if pool else None, v) for v in left]
        for old, v in pairs:
            was_excluded = old is None and bool(hidden[key])
            old = hidden[key].pop(0) if was_excluded else old
            why = old and _recheck(old, v, changes, several)
            if was_excluded:
                why = {**(why or {"changed": {}, "effect": "equal"}), "excluded_before": True}
            out["new" if old is None else "recheck" if why else "unchanged"].append((v, why or {}))
    for key, pool in olds.items():
        out["resolved"] += [(v, {}) for v in pool[len(now_hidden[key]):]]
    order = ("worse", "uncertain", "better", "equal")
    out["recheck"].sort(key=lambda row: (order.index(row[1]["effect"]), row[0]["type"]))
    return out


def _statuses(classes: dict) -> dict:
    """id() of each violation the review_classes `classes` hold -> (class, details). The gate also asks about some that
    are proved unchanged there (it pairs repeated violations in order, not by their numbers, and counts copies that
    share a KIID as changed): those are to recheck."""
    recheck = "recheck", {"changed": {}, "effect": "uncertain"}
    return {id(v): recheck if kind == "unchanged" else (kind, why) for kind, rows in classes.items() for v, why in rows}


def violation_row(v: dict, details: dict | None = None) -> dict:
    """A violation as reports list it."""
    return {"check": v["type"], "severity": v["severity"], "description": v["description"],
            "items": [{"uuid": i["uuid"], "description": i["description"], "position": i["pos"]} for i in v["items"]],
            **(details or {})}


def strict_findings(base: dict, cand: dict, copper_ids: set, moves: dict | None = None,
                    other_ids=frozenset(), how: dict | None = None, artwork: dict | None = None) -> dict:
    """New strict violations of the checks the candidate's strict run raised (the gate raises the same set,
    strict_raise, in both runs): those on copper the candidate added or changed (blocking) and the rest
    (diagnostics). Checks no side ignores are the normal DRC's job.

    A violation the baseline has too (same check, same items) stays old while none of its items changed. One
    that involves a changed item (copper_ids: copper; other_ids: other items, such as footprints) is new unless
    all of its items moved as one rigid body (_moved_together, `moves` from copper_changes): an NPTH moved into
    a track it already came too close to is new, overlaid switches moved together keep their old violations.
    These lists therefore mix findings that did not exist with known ones to look at again; `breakdown` tells them
    apart (review_classes, for the raised checks; `how` and `artwork` from copper_changes, None: not known), and
    `new_blocking_status` says new or recheck for each of `new_blocking`.
    """
    raised, moves, changed = set(cand["raised"]), moves or {}, set(copper_ids) | set(other_ids)
    olds = defaultdict(list)
    for v in base["violations"]:
        olds[_violation_key(v)].append(v)
    blocking, other = [], []
    for v in cand["violations"]:
        same = olds.get(_violation_key(v), [])
        involved = any(i.get("uuid") in changed for i in v["items"])
        twin = next((n for n, old in enumerate(same) if not involved or _moved_together(old, v, moves)), None)
        if twin is not None:
            same.pop(twin)
        elif v["type"] in raised:
            on_copper = (not NON_COPPER_CHECKS.search(v["type"])
                         and any(i.get("uuid") in copper_ids for i in v["items"]))
            (blocking if on_copper else other).append(v)
    classes = review_classes(
        *([v for v in found if v["type"] in raised] for found in (base["violations"], cand["violations"])),
        {"moves": moves, "how": dict.fromkeys(changed, ["unknown"]) if how is None else how, "artwork": artwork},
        base.get("excluded", ()), cand.get("excluded", ()))
    status = _statuses(classes)

    def by_type(violations):
        return dict(sorted(Counter(v["type"] for v in violations).items()))
    return {"raised": sorted(raised), "not_raised": sorted(set(base["not_raised"]) | set(cand["not_raised"])),
            "new_blocking": blocking, "new_other": other, "new_by_type": by_type(blocking + other),
            "new_blocking_status": [status[id(v)][0] for v in blocking],
            "breakdown": {"by_type": {k: by_type(v for v, _ in rows) for k, rows in classes.items()},
                          **{k: [violation_row(*row) for row in classes[k]] for k in ("new", "recheck", "resolved")}}}


def excluded_changes(base: dict, cand: dict, base_facts: dict, cand_facts: dict, changes: dict) -> list[dict]:
    """Excluded violations of the strict run `cand` that `base` has not excluded, or whose items changed relative to
    each other or numbers (measured value, limit) changed: [{text, violation, before}].

    A violation is the same one when every item is unchanged or only moved, all of them as one rigid body by their
    positions in the DRC JSON, and the numbers KiCad measured are equal. The facts do not know every item: silkscreen,
    courtyards and Edge.Cuts are judged by position and measured number alone, so one that was only reshaped goes
    unnoticed where KiCad names no number. A zone that was only refilled counts as in place.
    """
    zones = {z["id"]: _zone_sig(z) for z in base_facts["zones"]}
    in_place = {z["id"] for z in cand_facts["zones"] if zones.get(z["id"]) == _zone_sig(z)}
    moves, vias = changes["moves"], {v["id"] for v in cand_facts["vias"]}
    reshaped = (changes["ids"] | set(changes["footprints"])) - in_place - set(moves)
    known = (set(_item_points(cand_facts)) | in_place) - vias  # items that would show a turn

    def items(v):
        return sorted(((i.get("uuid") or "", _xy(i)) for i in v["items"]), key=str)

    def same(old, new):
        before, after = items(old), items(new)
        if any(u in reshaped for u, _ in after) or any(p is None for _, p in before + after):
            return False
        # 0,25 and 0/25 stay two numbers here, so that in such a language a rounding difference is asked about too.
        return (_same_numbers(old, new, r"\d+(?:\.\d+)?")
                and _rigid([(p, q) for (_, p), (_, q) in zip(before, after)],
                           [moves.get(u, (0.0, False) if u in known else None) for u, _ in after]))
    olds = defaultdict(list)
    for v in base["excluded"]:
        olds[_violation_key(v)].append(v)
    left, out = [], []
    for v in cand["excluded"]:
        pool = olds[_violation_key(v)]
        n = next((n for n, old in enumerate(pool) if same(old, v)), None)
        left.append(v) if n is None else pool.pop(n)
    for v in left:
        pool = olds[_violation_key(v)]
        before = pool.pop(0) if pool else None
        out.append({"text": ("excluded violation whose items or numbers changed: " if before else
                             "excluded violation the current board does not have excluded: ") + _describe(v)
                            + (f"; before: {before['description']}" if before else ""),
                    "violation": v, "before": before})
    return out


def manual_strict_findings(ordinary_base: dict, ordinary_cand: dict, strict_base: dict,
                           strict_cand: dict, changes: dict, cand_facts: dict, allow_open=(), *,
                           unchanged_inputs: bool = False) -> dict:
    """Judge all new identities with the gate's existing rigid-movement semantics.

    Each reason carries `status`: new, recheck (known, with the details of _recheck) or uncertain (an open connection
    where others were open before: KiCad may name other ends of the same one). `breakdown` counts them per source and
    alone takes the artwork into account."""
    allowed = sorted(set(allow_open))
    unknown = [n for n in allowed if not n or any(c in n for c in "*?[]") or n not in cand_facts["nets"]]
    if unknown:
        die(f"--allow-open requires exact current candidate net names (no wildcards); invalid: {unknown}")
    items = defaultdict(list)
    for item in (cand_facts["tracks"] + cand_facts["vias"] + cand_facts["zones"]
                 + [p for f in cand_facts["footprints"] for p in f["pads"]]):
        if item.get("id"):
            items[item["id"]].append(item.get("net"))
    reasons, exempt, breakdown = [], [], defaultdict(Counter)

    def new(base, cand):
        known = [v for v in base if v["items"] and all(
            i.get("uuid") and i["uuid"] != _NIL_UUID for i in v["items"])]
        found = strict_findings(
            {"violations": known, "not_raised": []},
            {"violations": cand, "raised": sorted({v["type"] for v in cand}), "not_raised": []},
            changes["ids"], changes["moves"], set(changes["footprints"]))
        return found["new_blocking"] + found["new_other"]

    def open_net(v):
        if v["type"] != "unconnected_items" or len(v["items"]) < 2:
            return None
        nets = [items.get(i.get("uuid"), []) for i in v["items"]]
        if (all(i.get("uuid") and i["uuid"] != _NIL_UUID for i in v["items"])
                and all(len(ns) == 1 and ns[0] and ns[0] in cand_facts["nets"] for ns in nets)):
            same = {ns[0] for ns in nets}
            if len(same) == 1:
                return next(iter(same))
        return None

    def open_counts(rows):
        counts = Counter()
        for v in rows:
            net = open_net(v)
            if net is None:
                return None
            counts[(v["type"], v.get("severity"), net)] += 1
        return counts

    def collect(source, before, after, opens=False, excluded=((), ())):
        if opens and unchanged_inputs:
            counts = open_counts(before)
            # KiCad can pick either track UUID at one shared ratsnest anchor.
            if counts is not None and counts == open_counts(after):
                breakdown[source]["unchanged"] += len(after)
                return
        def review(changes):
            classes = review_classes(before, after, changes, *excluded)
            if opens and before:
                classes["uncertain"], classes["new"] = classes["new"], []
                classes["resolved"] = classes["resolved"][:max(0, len(before) - len(after))]
            return classes
        breakdown[source].update({k: len(rows) for k, rows in review(changes).items()})
        status = _statuses(review({**changes, "artwork": {}}))
        for v in new(before, after):
            net = open_net(v) if opens else None
            kind, why = status[id(v)]
            record = {"source": source, "violation": v, "status": kind, **why}
            if net in allowed:
                exempt.append({**record, "net": net})
            else:
                reasons.append(record)

    def ordinary(source, key, opens=False):
        def found(raw, excluded):
            return [_brief(v) for v in raw.get(key, []) if bool(v.get("excluded")) == excluded]
        collect(source, found(ordinary_base, False), found(ordinary_cand, False), opens,
                (found(ordinary_base, True), found(ordinary_cand, True)))

    def strict(source, key, opens=False, excluded="excluded"):
        collect(source, strict_base[key], strict_cand[key], opens, (strict_base[excluded], strict_cand[excluded]))

    ordinary("ordinary", "violations")
    ordinary("ordinary", "unconnected_items", True)
    ordinary("parity", "schematic_parity")
    strict("strict", "violations")
    strict("strict", "unconnected", True)
    strict("raised_parity", "parity", excluded="parity_excluded")
    return {"enabled": True, "allow_open": allowed, "reasons": reasons, "allowed_open": exempt,
            "breakdown": {source: {k: n[k] for k in ("new", "recheck", "uncertain", "unchanged", "resolved")}
                          for source, n in breakdown.items()}}


# --------------------------------------------------------------------------
# rule changes judged by effect: strict DRC of one board under two sets of rule files
# --------------------------------------------------------------------------

def _same_file(a: Path, b: Path) -> bool:
    if a.is_file() and b.is_file():
        return a.read_bytes() == b.read_bytes()
    return a.is_file() == b.is_file()


def _same_drc_inputs(run: Run, cand_root: Path, cand_pcb: Path) -> bool:
    """Whether the candidate's DRC reads exactly what work's does, libraries included (check_inputs.same_inputs)."""
    return same_inputs(run_manifest(run, "drc"), manifest(run, "drc", cand_root, pcb=cand_pcb))


def _content_key(parts: list, extra: str) -> str:
    """Cache key over `extra` and the content of each (role, file); a missing file counts."""
    h = hashlib.sha256(extra.encode())
    for role, p in parts:
        h.update(f"\0{role}\0{p.name}\0{sha256_file(p) if p.is_file() else '-'}".encode())
    return h.hexdigest()


def hidden_violations(base: dict, cand: dict, kept=None) -> list:
    """Violations and unconnected items that are errors in the strict run `base` and missing, excluded or of lower
    severity in `cand`, a strict run of the same board under other rule files (matched by check and items, as
    often as they occur). kept(v): whether an excluded one is still the violation an exclusion of the original
    project names (rule_effect); those are not hidden."""
    pool = defaultdict(list)
    for v in cand["violations"] + cand.get("unconnected", []):
        pool[_violation_key(v)].append(SEVERITY_RANK.get(v.get("severity"), 0))
    for v in cand.get("excluded", []):
        pool[_violation_key(v)].append(-1)
    hidden = []
    for v in base["violations"] + base.get("unconnected", []):
        if v.get("severity") != "error":
            continue
        ranks = pool.get(_violation_key(v))
        best = max(ranks) if ranks else None
        if best is not None:
            ranks.remove(best)
            if best >= SEVERITY_RANK["error"]:
                continue
        how = ("missing" if best is None else "excluded" if best < 0
               else next(k for k, r in SEVERITY_RANK.items() if r == best))
        if how == "excluded" and kept is not None and kept(v):
            continue
        hidden.append(dict(v, under_candidate=how))
    return hidden


def _anchor_of(type_: str, uuids) -> tuple:
    """A violation or exclusion by check and item KIIDs alone (no position, no empty or nil KIIDs)."""
    return type_, tuple(sorted(u for u in uuids if u and u != _NIL_UUID))


def _exclusion_anchors(pro: Path) -> set:
    """_anchor_of every DRC exclusion of a .kicad_pro (rules._anchor reads the "type|x|y|uuid|..." keys)."""
    entries = _section(_section(_project_data(pro), "board"), "design_settings").get("drc_exclusions")
    anchors = set()
    for key, _comment in _exclusion_entries(entries if isinstance(entries, list) else []):
        if (a := _anchor(key)) is not None:
            anchors.add(_anchor_of(*a))
    return anchors


def _item_points(facts: dict) -> dict:
    """KIID -> the points that place an item: a track's ends (and arc mid), a via's, pad's or footprint's position."""
    pts = {t["id"]: _track_points(t) for t in facts["tracks"]}
    pts.update({v["id"]: [v["pos"]] for v in facts["vias"]})
    for f in facts["footprints"]:
        pts[f["id"]] = [f["pos"]]
        pts.update({p["id"]: [p["pos"]] for p in f["pads"]})
    return pts


def _kept_shape(ids: list, base: dict, cand: dict, changes: dict) -> bool:
    """Whether the items `ids` (KIIDs) of board facts `base` are in `cand` unchanged or moved as one rigid body
    (_rigid), so a violation between them is still the same one; a single item may move in any way. Reshaped,
    resized or unknown items (zones carry no position) are not."""
    bp, cp = _item_points(base), _item_points(cand)
    if not ids or any(u not in bp or u not in cp for u in ids):
        return False
    changed, vias = changes["ids"] | set(changes["footprints"]), {v["id"] for v in cand["vias"]}
    motions = []
    for u in ids:
        if u in changes["moves"]:
            motions.append(changes["moves"][u])
        elif u in changed:
            return False
        else:
            motions.append(None if u in vias else (0.0, False))
    return len(ids) == 1 or _rigid([pq for u in ids for pq in zip(bp[u], cp[u])], motions)


def _override(f: dict | None, p: dict | None) -> tuple:
    """(source, mm) of the clearance override KiCad applies to pad `p` of footprint `f`: the pad's own, else its
    footprint's; (None, None) when neither has one."""
    if p is not None and p.get("clearance") is not None:
        return "pad", p["clearance"]
    if f is not None and f.get("clearance") is not None:
        return "footprint", f["clearance"]
    return None, None


def _custom_clearance_rules(dru: Path) -> bool:
    """Whether a .kicad_dru has a custom clearance or hole_clearance constraint."""
    return dru.is_file() and bool(_CLEARANCE_RULE.search(dru.read_text(encoding="utf-8", errors="replace")))


def _pad_label(f: dict, p: dict) -> str:
    """R1.2, or for an unnumbered pad (an NPTH hole, say) SW1 at x, y."""
    return f"{f['ref']}.{p['number']}" if p.get("number") else f"{f['ref']} at {p['pos'][0]:g}, {p['pos'][1]:g}"


def _pair_left(olds: list, news: list, keys) -> dict:
    """{new item id: old item} for items without a KIID match: paired by each key function in turn, where its value
    names exactly one item left on each side."""
    pairs: dict = {}
    for key in keys:
        ob, nb = defaultdict(list), defaultdict(list)
        for o in olds:
            ob[key(o)].append(o)
        for n in news:
            nb[key(n)].append(n)
        for k, ns in nb.items():
            if len(ns) == 1 and len(ob.get(k, ())) == 1:
                pairs[ns[0]["id"]] = ob[k][0]
        done = {o["id"] for o in pairs.values()}
        olds, news = [o for o in olds if o["id"] not in done], [n for n in news if n["id"] not in pairs]
    return pairs


def _counterparts(orig: dict, cand: dict) -> tuple:
    """The original item behind each footprint, pad and copper zone of `cand`: the one with its KIID, else, for an
    item deleted and placed again under a new KIID, the one left over with the same identity (_pair_left): a
    footprint by reference, then by footprint ID, side and position (placed again under another reference); a pad
    of a footprint with a counterpart by number, form and position, then form and
    position (renumbered in place), then number and form, then number; a zone by net, layers and name, then net
    and layers. Returns ({footprint id: original footprint}, {pad id: (original footprint, original pad)},
    {zone id: original zone})."""
    ofps, cfp_ids = {f["id"]: f for f in orig["footprints"]}, {f["id"] for f in cand["footprints"]}
    fps = {f["id"]: ofps[f["id"]] for f in cand["footprints"] if f["id"] in ofps}
    fps.update(_pair_left([f for f in orig["footprints"] if f["id"] not in cfp_ids],
                          [f for f in cand["footprints"] if f["id"] not in ofps],
                          [lambda f: f["ref"], lambda f: (f["fpid"], f["layer"], tuple(f["pos"]))]))
    opads = {p["id"]: (f, p) for f in orig["footprints"] for p in f["pads"]}
    cpad_ids = {p["id"] for f in cand["footprints"] for p in f["pads"]}
    pads = {}
    for f in cand["footprints"]:
        pads.update({p["id"]: opads[p["id"]] for p in f["pads"] if p["id"] in opads})
        if (of := fps.get(f["id"])) is not None:
            left = _pair_left([p for p in of["pads"] if p["id"] not in cpad_ids],
                              [p for p in f["pads"] if p["id"] not in opads],
                              [lambda p: (p["number"], _pad_form(p), tuple(p["pos"])),
                               lambda p: (_pad_form(p), tuple(p["pos"])),
                               lambda p: (p["number"], _pad_form(p)), lambda p: p["number"]])
            pads.update({pid: (of, op) for pid, op in left.items()})
    ozones, cz_ids = {z["id"]: z for z in orig["zones"]}, {z["id"] for z in cand["zones"]}
    zones = {z["id"]: ozones[z["id"]] for z in cand["zones"] if z["id"] in ozones}
    zones.update(_pair_left([z for z in orig["zones"] if z["id"] not in cz_ids and not z["keepout"]],
                            [z for z in cand["zones"] if z["id"] not in ozones and not z["keepout"]],
                            [lambda z: (z["net"], tuple(z["layers"]), z["name"]),
                             lambda z: (z["net"], tuple(z["layers"]))]))
    return fps, pads, zones


def override_relaxations(orig: dict, cand: dict, custom_rules: bool = False) -> dict:
    """Clearance settings in the board file against the original board, item by item (_counterparts: by KIID, else
    by identity for an item deleted and placed again) (AGENTS.md rule 3, like a lowered minimum in the rule files):
    a relaxation where the clearance KiCad enforces on an item goes down.

    Pads (checked with kicad-cli 10.0.7): a pad's own clearance override, else its footprint's, takes precedence
    over the net class and custom rule clearances of both items of a pair, floored only by the board minimum, and
    sets their hole clearance too, floored by the board minimum hole clearance. So an override added or lowered is
    a relaxation (even one above the pad's net class: it replaces a larger net class or rule of the other item),
    and a removed one hands the pad back to its net class and the board minimum hole clearance: a relaxation when
    it was above either, a tightening when below both.
    Zones: KiCad enforces the larger of the zone clearance and the net class clearance, so a lowered zone clearance
    is a relaxation only as far as it was above the net class's.
    A custom clearance rule replaces net class and zone clearances (a zone clearance of 0.5 mm under a 0.1 mm zone
    rule passed 0.2 mm), so with one in the original's or the tree's .kicad_dru (custom_rules) removed overrides and
    zone clearance changes are only listed as changes, and rule_effect judges them by effect. Net class clearance
    and board minimum come from `cand` on both sides: changing those is a rule file change.
    An original item kai finds no counterpart for (_counterparts) cannot be judged by effect either, as nothing
    carries its setting over: a pad override whose removal would relax (above the net class or the board minimum
    hole clearance; any one under custom rules) is a relaxation while the footprint's counterpart has new pads, or
    new footprints share its reference; a zone clearance above its net class's is one while a new zone of its net
    on one of its layers enforces less. Otherwise the pad or zone went with its copper: only a change; a footprint
    gone whole, with no new one of its reference, is not even that.
    Returns `relaxed` and `changed` descriptions and `restore`: the original's setting of each item of `cand`
    whose own setting differs ({"pads"|"footprints"|"zones": {KIID of cand: mm or None}}), for that judgement.
    """
    def show(v) -> str:
        return "none" if v is None else f"{v:g} mm"

    bmin, hmin = cand.get("min_clearance") or 0.0, cand.get("min_hole_clearance") or 0.0
    floor = min(bmin, hmin)  # an override at or below it changes no limit
    by_effect = "; custom clearance rules decide, judged by effect"
    relaxed, changed = {}, {}  # description -> None: ordered, each once (a footprint's override reaches every pad)
    restore = {"pads": {}, "footprints": {}, "zones": {}}
    fps_of, pads_of, zones_of = _counterparts(orig, cand)
    for f in cand["footprints"]:
        if (of := fps_of.get(f["id"])) is not None and of.get("clearance") != f.get("clearance"):
            restore["footprints"][f["id"]] = of.get("clearance")
        for p in f["pads"]:
            of, op = pads_of.get(p["id"], (None, None))
            if op is not None and op.get("clearance") != p.get("clearance"):
                restore["pads"][p["id"]] = op.get("clearance")
            (src0, old), (src1, new) = (_override(of, op) if op is not None else (None, None)), _override(f, p)
            if old == new:
                continue
            what = f"pad {_pad_label(f, p)}" if "pad" in (src0, src1) else f"footprint {f['ref']}"
            if new is None:
                nc = p["netclass_clearance"]
                bucket, extra = ((changed, by_effect) if custom_rules else
                                 (relaxed if max(old, bmin) > max(nc, bmin) or old > hmin else changed,
                                  f"; net class clearance {show(nc)}, board minimum hole clearance {show(hmin)}"))
                bucket[f"clearance override removed on {what}: {show(old)} -> none{extra} (board file)"] = None
            elif old is None or max(new, floor) < max(old, floor):
                relaxed[f"clearance override {'added' if old is None else 'lowered'} on {what}: "
                        f"{show(old)} -> {show(new)} (board file)"] = None
            else:
                kind = "raised" if new > old else f"lowered (at or below the board minimums, {show(floor)})"
                changed[f"clearance override {kind} on {what}: {show(old)} -> {show(new)} (board file)"] = None
    paired = {op["id"] for _, op in pads_of.values()}
    cand_fp = {of["id"]: f for f in cand["footprints"] if (of := fps_of.get(f["id"])) is not None}
    new_refs = {f["ref"] for f in cand["footprints"] if f["id"] not in fps_of}
    for of in orig["footprints"]:
        twin = cand_fp.get(of["id"])
        if twin is None and of["ref"] not in new_refs:
            continue  # the footprint is gone with all its copper
        # what its pads could have gone to: new pads of its counterpart, or new footprints of its reference
        among = (f"new footprints named {of['ref']}" if twin is None else "footprint's new pads"
                 if any(p["id"] not in pads_of for p in twin["pads"]) else None)
        for op in of["pads"]:
            src, old = _override(of, op)
            if old is None or op["id"] in paired:
                continue
            nc = op.get("netclass_clearance") or 0.0
            what = f"pad {_pad_label(of, op)}" + ("" if src == "pad" else " (its footprint's)")
            if among and (custom_rules or max(old, bmin) > max(nc, bmin) or old > hmin):
                relaxed[f"clearance override {show(old)} on {what} has no counterpart that kai can tell apart from "
                        f"the {among}, so it cannot be judged: keep the original or carry the override over "
                        "(board file)"] = None
            else:
                changed[f"{what} removed with its clearance override {show(old)} (board file)"] = None
    for z in cand["zones"]:
        oz = zones_of.get(z["id"])
        if z["keepout"] or oz is None or oz["keepout"] or oz.get("clearance") == z.get("clearance"):
            continue
        old, new, nc = oz["clearance"], z["clearance"], z["netclass_clearance"]
        restore["zones"][z["id"]] = old
        bucket, extra = ((changed, by_effect) if custom_rules else
                         (relaxed if max(new, nc, bmin) < max(old, nc, bmin) else changed,
                          f"; net class clearance {show(nc)}"))
        what = f"zone {z['name'] or z['id']} ({z['net'] or 'no net'}, {', '.join(z['layers'])})"
        bucket[f"zone clearance {'lowered' if new < old else 'raised'} on {what}: {show(old)} -> {show(new)}"
               f"{extra} (board file)"] = None
    paired_z = {oz["id"] for oz in zones_of.values()}
    new_zones = [z for z in cand["zones"] if not z["keepout"] and z["id"] not in zones_of]
    for oz in orig["zones"]:
        if oz["keepout"] or oz["id"] in paired_z or oz.get("clearance") is None:
            continue
        nc = oz.get("netclass_clearance") or 0.0
        enforced = max(oz["clearance"], nc, bmin)
        if enforced <= max(nc, bmin):
            continue  # it set no clearance above its net class's
        what = f"zone {oz['name'] or oz['id']} ({oz['net'] or 'no net'}, {', '.join(oz['layers'])})"
        # a new zone of its net on one of its layers that enforces less could have taken its place
        weaker = [z for z in new_zones if z["net"] == oz["net"] and set(z["layers"]) & set(oz["layers"])
                  and max(z.get("clearance") or 0.0, z.get("netclass_clearance") or 0.0, bmin) < enforced]
        if weaker:
            names = ", ".join(z["name"] or z["id"] for z in weaker)
            relaxed[f"zone clearance {show(oz['clearance'])} of {what} has no counterpart that kai can tell apart "
                    f"from the net's new zones, and {names} on its layers enforce less, so it cannot be judged: "
                    "keep the original zone or carry the clearance over (board file)"] = None
        else:
            changed[f"{what} removed with its clearance {show(oz['clearance'])}; no new zone of the net on its "
                    "layers enforces less (board file)"] = None
    return {"relaxed": list(relaxed), "changed": list(changed), "restore": restore}


def restored_clearances(run: Run, pcb: Path, restore: dict, out: Path, tag: str) -> Path:
    """A copy of `pcb` beside it whose items carry the clearance settings `restore` (override_relaxations: the
    original board's), its stored zone fills kept (kicad_ops set-clearances): the same copper under the original
    board's clearance overrides and zone clearances."""
    spec = out / f"clearances-{tag}.json"
    write_json(spec, restore)
    from .kicad_backend import get_backend
    dst = fresh_output(pcb.with_name(f"{pcb.stem}-original-clearances.kicad_pcb"), run.path)
    res = get_backend().set_clearances(pcb, spec, dst, timeout=600, log=out / f"clearances-{tag}.log", runner=run_cmd)
    if res.returncode != 0 or not dst.is_file():
        die(f"restoring the original board's clearance settings failed (rc={res.returncode}): "
            f"{(res.stderr or res.stdout).strip()[-400:]}")
    return dst


def rule_effect(run: Run, src_root: Path, pcb: Path, out: Path, tag: str, *, facts: dict | None = None,
                strict_evidence: bool = False) -> dict:
    """Relaxations of AGENTS.md rule 3 on the board `pcb` against the active rule baseline (latest verified
    rules-baseline, else original/) and the original board's clearance settings; `relaxed` names them
    ("rule change hides hole_clearance ×1", "clearance override removed on pad R1.2: ...").

    Board file, by setting: clearance overrides of pads and footprints and zone clearances against the original
    board, by KIID (override_relaxations: an enforced clearance gone down).
    By effect: when the .kicad_pro/.kicad_dru of the run tree `src_root` differ from the active rule baseline's,
    or the board's clearance settings from the original board's, the board's zones are refilled once under the
    tree's rules and the board's own settings, as the normal DRC refills them, and that same copper is judged by
    strict DRC twice: under the baseline's rule files with the original board's clearance settings put back
    (stored fills kept), and under the tree's rule files as it is, with every check either side ignores raised to
    error in both (a check the baseline ignores and the tree sets to warning is no relaxation). Every violation
    or unconnected item that is an error in the first and missing, excluded or of lower severity in the second is
    hidden, except an excluded one that an exclusion of the baseline names too (same check and items) and whose
    items are unchanged or moved as one rigid body since the original board, or whose one item moved: KiCad
    matches exclusions by position, so moved items need re-anchored exclusions. This also decides the settings
    whose enforced clearance custom rules make unknown.
    Cached in <out> by the content of the board, the original board, the active rule baseline and the tree's
    other DRC inputs, so `edit --apply` reuses the runs of its `--check`. facts: board facts of `pcb`, when at
    hand.
    """
    try:
        base_rules = rule_baseline(run)
    except RuleBaselineError as exc:
        msg = str(exc)
        return {"skipped": msg, "relaxed": [msg], "errors": [msg]}
    baseline_tag = (base_rules[0].parent.name
                    if base_rules[0].parent.parent == run.path / RULES_BASELINE_DIR else None)
    cand_rules = _rule_files(run, src_root)
    orig_pcb = run.project_files("original")["pcb"]
    parts = ([("board", pcb), ("original-board", orig_pcb)] + [("original", p) for p in base_rules]
             )
    evidence = f":{MANUAL_DRC_EVIDENCE}" if strict_evidence else ""
    base_key = f":baseline-{baseline_tag}" if baseline_tag else ""
    tree_inputs = manifest(run, "drc", src_root, pcb=pcb)
    key = _content_key(parts, f"{STRICT_CACHE}{evidence}{base_key}:rule-effect:facts-{FACTS_SCHEMA}:"
                              f"{digest(tree_inputs)}")
    cache = out / f"rule-effect-{tag}.json"
    hit = read_record(cache)
    if isinstance(hit, dict) and hit.get("key") == key:
        return hit["result"]
    orig_facts = cand_facts = None
    overrides = {"skipped": "the original project has no PCB", "relaxed": [], "changed": [], "restore": {}}
    if orig_pcb.is_file():
        orig_facts = board_facts(orig_pcb, out / f"facts-{tag}-original.json")
        cand_facts = facts or board_facts(pcb, out / f"facts-{tag}-board.json")
        overrides = override_relaxations(orig_facts, cand_facts,
                                         any(_custom_clearance_rules(r[1]) for r in (base_rules, cand_rules)))
    rules_differ = not all(_same_file(a, b) for a, b in zip(base_rules, cand_rules))
    settings_differ = any(overrides["restore"].values())
    if not rules_differ and not settings_differ:
        skipped = (f"the rule files are identical to rules baseline {baseline_tag} and the board's clearance "
                   "settings are identical to the original's" if baseline_tag
                   else "the rule files and the board's clearance settings are identical to the original's")
        res = {"skipped": skipped, "relaxed": overrides["relaxed"], "local_overrides": overrides}
    else:
        filled = refilled_board(run, src_root, pcb, f"rules-{tag}-fill", out,
                                **({"strict_evidence": True} if strict_evidence else {}))
        judged = restored_clearances(run, filled, overrides["restore"], out, tag) if settings_differ else filled
        both = ignored_checks(base_rules[0]) | ignored_checks(cand_rules[0])
        runs = {side: strict_drc(run, src_root, board, f"rules-{tag}-{side}", out, rules=rules, refill=False,
                                 raise_also=both, **({"strict_evidence": True} if strict_evidence else {}))
                for side, board, rules in (("original", judged, base_rules), ("candidate", filled, cand_rules))}
        anchors = _exclusion_anchors(base_rules[0])
        changes = copper_changes(orig_facts, cand_facts) if orig_facts is not None else None

        def kept(v: dict) -> bool:
            ids = [i.get("uuid") for i in v["items"]]
            return (changes is not None and _anchor_of(v["type"], ids) in anchors
                    and _kept_shape(ids, orig_facts, cand_facts, changes))
        hidden = hidden_violations(runs["original"], runs["candidate"], kept)
        by_type = dict(sorted(Counter(v["type"] for v in hidden).items()))
        cause = ("rule change" if not settings_differ else "clearance setting change" if not rules_differ
                 else "rule or clearance setting change")
        res = {"relaxed": [f"{cause} hides {t} ×{n}" for t, n in by_type.items()] + overrides["relaxed"],
               "hidden_by_type": by_type, "hidden": hidden[:50], "raised_in_both": sorted(both),
               "original_clearances_restored": settings_differ,
               "not_raised": {side: r["not_raised"] for side, r in runs.items()}, "local_overrides": overrides,
               "seconds": round(sum(r["seconds"] for r in runs.values()), 1)}
    write_json(cache, {"key": key, "result": res})
    return res


def _describe(v: dict) -> str:
    return f"{v['type']}: {v['description']} [{' / '.join(i['description'] for i in v['items'][:2])}]"


# --------------------------------------------------------------------------
# the gate
# --------------------------------------------------------------------------

def acceptance_gate(run: Run, out: Path, *, cand_pcb: Path | None, cand_root: Path | None = None,
                    cand_ev: dict | None = None, integrity: dict | None = None, targets: set | None = None,
                    base_facts: dict | None = None, cand_facts: dict | None = None,
                    strict: bool = False, allow_open=()) -> dict:
    """Judge a change before it replaces work/: {"blocking", "regressions", "route_findings", "diagnostics", ...}.

    route_findings: the routing policy's findings on a change that brings project files (cand_root; module
    docstring); on any other change they are blocking reasons.
    board_findings: rule areas that restrict less and pad lands that lose copper against work (board_findings.py),
    and new or changed violations under a DRC exclusion (excluded_changes), likewise.

    cand_pcb: the board that would replace work's PCB (None: the change has no board).
    cand_root: a copy of the run tree (work/ layout) whose project files are adopted with the board, as
        edit copies are, so their rules and cand_pcb's clearance settings are judged against the original
        project's (rule_effect: by text, by setting, and by effect on cand_pcb when either differs); None when
        only the board is adopted (routing candidates) and work's rules apply.
    cand_ev: the candidate's DRC evaluation (drc, netclass_width_violations) when already computed.
    integrity: board.integrity of a routed candidate.
    targets: nets the candidate was asked to re-route, whose arcs may go; None for manual changes, whose
        lost arcs are only reported.
    base_facts / cand_facts: facts of work's PCB and cand_pcb from the current kicad_ops, when at hand.
    Writes <out>/acceptance.json (and <out>/route-checks.json when the routing policy asks for checks).
    """
    out.mkdir(parents=True, exist_ok=True)
    if allow_open and not strict:
        die("--allow-open requires --strict")
    strict_manual = strict
    blocking, diag = [], {}
    res = {"blocking": blocking, "regressions": [], "route_findings": [], "board_findings": [], "diagnostics": diag}
    if integrity is not None and not integrity.get("ok"):
        blocking.append(f"integrity: {[i['type'] for i in integrity.get('issues', [])]}")
    pf = run.project_files("work")
    if cand_pcb is not None:
        base_facts = base_facts or board_facts(pf["pcb"], out / "facts-base.json")
        cand_facts = cand_facts or board_facts(cand_pcb, out / "facts-candidate.json")
    if cand_root is not None:
        rules = diag["rules"] = project_rule_changes(run, cand_root)
        if cand_pcb is not None:
            diag["rule_effect"] = rule_effect(run, cand_root, cand_pcb, out, "edit", facts=cand_facts,
                                              **({"strict_evidence": True} if strict_manual else {}))
            rules["relaxed"] = rules["relaxed"] + diag["rule_effect"]["relaxed"]
        if rules["relaxed"]:
            blocking.append("project rules relaxed (AGENTS.md rule 3; approval does not override this): "
                            + "; ".join(rules["relaxed"]))
    if cand_pcb is not None:
        res["cand_pcb"], res["cand_pcb_sha256"] = str(cand_pcb), sha256_file(cand_pcb)
        base_rec = baseline_record(run)
        base_ev = base_rec["evaluation"]
        if cand_ev is None or strict_manual:
            pro = cand_root / run.meta["project_rel_dir"] / pf["pro"].name if cand_root else pf["pro"]
            drc = run_drc(cand_pcb, out, "candidate", **({"strict_evidence": True} if strict_manual else {}))
            cand_ev = {"drc": {k: drc[k] for k in EVAL_KEYS},
                       "netclass_width_violations": len(compute_metrics(cand_facts, pro)["netclass_width_violations"])}
        res["base_ev"], res["cand_ev"] = base_ev, cand_ev
        res["regressions"] = drc_regressions(base_ev, cand_ev)

        changes = copper_changes(base_facts, cand_facts)
        style = style_gate_check(run_style(run), cand_facts, base_facts)
        diag["style"] = style["diagnostics"]
        blocking += style["blocking"]
        diag["changed_copper"] = {"tracks": len(changes["tracks"]), "vias": len(changes["vias"]),
                                  "pads": len(changes["pads"]), "zone_fills": len(changes["fills"])}
        cont = diag["containment"] = containment(cand_facts, changes)
        if cont["outside"]:
            nets = sorted({o["net"] for o in cont["outside"]})
            blocking.append(f"copper outside the board outline: {len(cont['outside'])} new or changed item(s) on "
                            f"nets {nets[:10]}: " + "; ".join(f"{o['what']} ({o['outside_mm2']:g} mm2 outside)"
                                                              for o in cont["outside"][:5]))
        if cont["unverifiable"]:
            blocking.append(f"no valid board outline (Edge.Cuts): {cont['unverifiable']} new or changed copper "
                            "item(s) cannot be checked against it")
        elif base_facts.get("has_board_outline") and not cand_facts.get("has_board_outline"):
            blocking.append("the change removes or breaks the board outline (Edge.Cuts): its copper cannot be "
                            "checked against it")

        board = diag["board_changes"] = board_changes(base_facts, cand_facts)
        if cand_root is None:
            blocking += ["board restriction or pad copper lost (only the user can accept it, through kai edit "
                         f"--apply): {f}" for f in board["findings"]]
        else:
            res["board_findings"] = board["findings"]

        lost = lost_arcs(base_facts, cand_facts)
        diag["arcs"] = {"lost": lost, "targets": None if targets is None else sorted(targets)}
        if targets is not None and (kept := {n: k for n, k in lost.items() if n not in targets}):
            blocking.append(f"arcs lost on nets the candidate was not asked to re-route: {kept}")

        checks = strict_raise(run, cand_root)
        strict_base = strict_baseline(run, checks, **({"strict_evidence": True} if strict_manual else {}))
        strict_cand = strict_drc(run, cand_root or run.tree("work"), cand_pcb, "candidate", out, raise_also=checks,
                                 **({"strict_evidence": True} if strict_manual else {}))
        strict = diag["strict_drc"] = strict_findings(
            strict_base, strict_cand,
            changes["ids"], changes["moves"], set(changes["footprints"]), changes["how"], changes["artwork"])
        start = strict_start(run)
        strict.update(baseline=WORK_RESULT.format(_strict_name(strict_manual)),
                      since_start=since_start(start, strict_cand) if start else None,
                      since_start_baseline=START_RESULT if start else None)
        if strict["not_raised"]:
            blocking.append(f"strict DRC could not raise the ignored checks {strict['not_raised']}; "
                            "the candidate cannot be checked against them")
        if strict["new_blocking"]:
            found = {word: [v for v, s in zip(strict["new_blocking"], strict["new_blocking_status"]) if s == status]
                     for status, word in STATUS_WORDS.items()}
            blocking.append(
                "strict DRC (checks the original project, work or the candidate ignores) on added or changed copper: "
                + ", ".join(f"{len(vs)} {word} {dict(Counter(v['type'] for v in vs))}" for word, vs in found.items() if vs)
                + ": " + "; ".join([f"{word}: {_describe(v)}" for word, vs in found.items() for v in vs][:3]))

        excluded = diag["excluded_changes"] = excluded_changes(strict_base, strict_cand, base_facts, cand_facts, changes)
        if cand_root is None:
            blocking += [f"{e['text']} (only the user can accept it, through kai edit --apply)" for e in excluded]
        else:
            res["board_findings"] = res["board_findings"] + [e["text"] for e in excluded]

        from . import pcb_route_checks  # imported here: it reaches kailib.edit, which imports this module
        route = pcb_route_checks.route_checks(run, out, cand_pcb=cand_pcb)
        diag["route_policy"] = route["diagnostics"]
        blocking += route["blocking"]
        if cand_root is None:  # adopted automatically: no approval exists that could take a finding
            blocking += [f"routing policy (kai accept/optimize never adopt this; an unavoidable case is the user's "
                         f"decision through kai edit --apply): {f}" for f in route["findings"]]
        else:
            res["route_findings"] = route["findings"]
        if strict_manual:
            # Summaries discard KIIDs; the raw report behind base_ev retains parity and item identities.
            ordinary_base = baseline_drc(run, base_rec)
            if ordinary_base is None:
                run_drc(pf["pcb"], out, "strict-manual-work", strict_evidence=True)
                ordinary_base = read_json(out / "drc-strict-manual-work.raw.json")
            unchanged = diag["drc_inputs_unchanged"] = (
                not changes["ids"] and not changes["footprints"]
                and _same_drc_inputs(run, cand_root or run.tree("work"), cand_pcb))
            manual = res["strict"] = manual_strict_findings(
                ordinary_base, read_json(out / "drc-candidate.raw.json"),
                strict_base, strict_cand, changes, cand_facts, allow_open, unchanged_inputs=unchanged)
            manual["reasons"] += [{"source": "routing_policy", "finding": f} for f in route["findings"]]
            manual["reasons"] += [{"source": "board_changes", "finding": f} for f in res["board_findings"]]
            blocking += [f"strict manual {r['source']}, {STATUS_WORDS[r['status']]}: {_describe(r['violation'])}"
                         if "violation" in r else f"strict manual {r['source']}: {r['finding']}"
                         for r in manual["reasons"]]
    elif strict_manual:
        res["strict"] = {"enabled": True, "allow_open": sorted(set(allow_open)),
                         "allowed_open": [], "reasons": [{"source": "board", "finding": "no board to verify"}]}
        blocking.append("strict manual: no board to verify")
    write_json(out / "acceptance.json", res)
    return res


def gate_summary(res: dict) -> dict:
    """Short form of an acceptance_gate result for command output."""
    d = res["diagnostics"]
    s = {"blocking": res["blocking"], "regressions": res["regressions"]}
    if "containment" in d:
        s["copper_outside"] = len(d["containment"]["outside"])
    if "strict_drc" in d:
        s["strict_drc_raised"] = d["strict_drc"]["raised"]
        s["strict_drc_new"] = d["strict_drc"]["new_by_type"]
        s["strict_drc_review"] = {k: sum(n.values()) for k, n in d["strict_drc"]["breakdown"]["by_type"].items()}
    if (d.get("style") or {}).get("new_by_kind"):
        s["style_new"] = d["style"]["new_by_kind"]
    if d.get("arcs", {}).get("lost"):
        s["arcs_lost"] = d["arcs"]["lost"]
    if d.get("rules", {}).get("changed"):
        s["rule_changes"] = d["rules"]["changed"]
    if d.get("rule_effect", {}).get("hidden_by_type"):
        s["rules_hide"] = d["rule_effect"]["hidden_by_type"]
    if d.get("route_policy", {}).get("checked"):
        s["route_policy"] = {k: v for k, v in d["route_policy"].items() if k not in ("schema", "checked")}
    if res["route_findings"]:
        s["route_findings"] = res["route_findings"]
    if res["board_findings"]:
        s["board_findings"] = res["board_findings"]
    return s
