"""Bends, reversals, fold-backs and collinear overlaps involving changed copper (diagnostic; P5).

Public API (CLI wiring belongs to P10):
  bends(base, new, *, base_fills, new_fills, style=None, budgets=Budgets())
      -> P1 result envelope, schema_version kai.pcb-bends/1

base/new are inputs as pcb_diff.diff takes them; the changed copper is P4's selection
(pcb_diff.changed_copper of diff(base, new, ...), kai.pcb-changed-copper/1): the tracks added or modified
in place, by exact UUID, net- and width-aware; reidentified copper (same geometry, new UUID) is
unchanged. A refused or incomplete diff refuses this call with the diff's completeness and errors.

Joint and angle semantics are style.py's (shared helpers, not a copy): track ends join when equal to
the nanometre; the direction at an end points into the track (arcs: their tangent). At every joint with
an end of a changed track, each pair of ends has an interior angle (0 = the second track runs back over
the first, 180 = straight on) and a turn of 180 - interior:
  reversal    interior <= style.JOG_TOL_DEG (a zero-degree reversal);
  fold_back   reversal < interior < 90 - JOG_TOL_DEG (an acute turn);
  corner      a joint of exactly two ends turning by more than JOG_TOL_DEG and not acute (the direction
              changes that style.jogs counts).
collinear_overlaps: same-net, same-layer straight segments, at least one changed, lying on one line (each
end of either within the recorded extraction tolerance of the other's line) whose extents overlap by
more than that tolerance; "direction" says whether they run the same way. jogs: style.jogs per net of a
changed track, base and new. With a profile style ({"angle": 45|90, ...}) style.check's violations
that name a changed track are listed. Diagnostic only; nothing here is a gate.
"""
from __future__ import annotations

from collections import defaultdict
from itertools import combinations
import math

from .pcb_contract import ContractError
from .pcb_diff import changed_copper, diff
from .pcb_query import FILL_STATES, Budgets, check_budgets, check_input_size, execute, load, refuse_like
from .style import ANGLES, JOG_TOL_DEG, STYLE_KEYS, _ends, _gap, check, jogs


VERSION = "kai.pcb-bends/1"


def _facts(geometry):
    """The kai facts fields style.py reads, from canonical geometry."""
    pads = defaultdict(list)
    for p in geometry["pads"]:
        pads[p["footprint"].lower()].append({"net": p["net"], "layers": p["layers"], "pos": p["pos"]})
    return {"board": "canonical geometry", "tracks": geometry["tracks"],
            "footprints": [{"rot": fp["rotation"], "pads": pads[fp["id"].lower()]} for fp in geometry["footprints"]]}


def _check_style(style):
    if style is None:
        return None
    radius = style.get("fillet_radius_mm") if isinstance(style, dict) else None
    if (not isinstance(style, dict) or set(style) - set(STYLE_KEYS) or style.get("angle") not in ANGLES
            or isinstance(style.get("angle"), bool)
            or not (radius is None
                    or (isinstance(radius, (int, float)) and not isinstance(radius, bool) and radius > 0))):
        raise ContractError("/parameters/style", "expected null or {\"angle\": 45|90, \"fillet_radius_mm\": > 0}")
    return {"angle": int(style["angle"]), "fillet_radius_mm": radius}


def _collinear(a, b, tolerance):
    """Overlap length (mm) and direction of two segments on one line, or None."""
    (ax, ay), (bx, by) = a["start"], a["end"]
    length = math.hypot(bx - ax, by - ay)
    ux, uy = (bx - ax) / length, (by - ay) / length
    def off(p, s, u):
        return abs((p[0] - s[0]) * u[1] - (p[1] - s[1]) * u[0])
    (cx, cy), (dx, dy) = b["start"], b["end"]
    other = math.hypot(dx - cx, dy - cy)
    vx, vy = (dx - cx) / other, (dy - cy) / other
    if max(off(b["start"], a["start"], (ux, uy)), off(b["end"], a["start"], (ux, uy)),
           off(a["start"], b["start"], (vx, vy)), off(a["end"], b["start"], (vx, vy))) > tolerance:
        return None
    t0, t1 = sorted(((cx - ax) * ux + (cy - ay) * uy, (dx - ax) * ux + (dy - ay) * uy))
    overlap = min(length, t1) - max(0.0, t0)
    if overlap <= tolerance:
        return None
    return overlap, "same" if ux * vx + uy * vy > 0 else "opposite"


def bends(base, new, *, base_fills, new_fills, style=None, budgets=Budgets()) -> dict:
    """Bend diagnostics of the tracks changed from base to new (module docstring)."""
    for name, value in (("base_fills", base_fills), ("new_fills", new_fills)):
        if value not in FILL_STATES:
            raise ContractError("/parameters/" + name, "expected 'saved' or 'refilled'")
    style = _check_style(style)
    parameters = {"base_fills": base_fills, "new_fills": new_fills, "style": style, "budgets": check_budgets(budgets)}

    def compute(clock, hashes, warnings):
        for role, value in (("base", base), ("new", new)):
            check_input_size(value, role, budgets)
        result = diff(base, new, base_fills=base_fills, new_fills=new_fills)
        hashes.update(result["input_hashes"])
        if not result["ok"]:
            refuse_like(result)
        selection = changed_copper(result)
        geometries = {}
        for role, value in (("base", base), ("new", new)):
            geometries[role] = load(value, role, ("tracks", "pads", "footprints"), {}, budgets)
        tolerance = selection["tolerance"]
        changed = sorted({e["id"].lower() for cls in ("added", "modified") for e in selection[cls]
                          if e["kind"] == "tracks"})
        changed_set = set(changed)
        tracks = geometries["new"]["tracks"]
        found = {"corners": [], "reversals": [], "fold_backs": []}
        for (net, layer, x, y), meeting in sorted(_ends(_facts(geometries["new"])).items(),
                                                  key=lambda kv: (kv[0][0], kv[0][1], kv[0][2], kv[0][3])):
            ids = [t["id"].lower() for t, _ in meeting]
            if len(meeting) < 2 or not changed_set & set(ids):
                continue
            clock.charge_pairs(len(meeting) * (len(meeting) - 1) // 2)
            for (ta, da), (tb, db) in combinations(meeting, 2):
                pair = sorted((ta["id"], tb["id"]))
                if not changed_set & {ta["id"].lower(), tb["id"].lower()}:
                    continue
                interior = _gap(da, db)
                entry = {"net": net, "layer": layer, "pos": [x / 1e6, y / 1e6], "tracks": pair,
                         "changed": sorted(i for i in pair if i.lower() in changed_set),
                         "interior_deg": round(interior, 6), "turn_deg": round(180.0 - interior, 6),
                         "joint_ends": len(meeting)}
                if interior <= JOG_TOL_DEG:
                    found["reversals"].append(entry)
                elif interior < 90.0 - JOG_TOL_DEG:
                    found["fold_backs"].append(entry)
                elif len(meeting) == 2 and 180.0 - interior > JOG_TOL_DEG:
                    found["corners"].append(entry)
        overlaps = []
        groups = defaultdict(list)
        for t in tracks:
            if t["kind"] == "segment":
                groups[(t["net"], t["layer"])].append(t)
        for (net, layer), members in sorted(groups.items()):
            members = sorted(members, key=lambda t: t["id"].lower())
            if not changed_set & {t["id"].lower() for t in members}:
                continue
            clock.charge_pairs(len(members) * (len(members) - 1) // 2)
            for a, b in combinations(members, 2):
                if not changed_set & {a["id"].lower(), b["id"].lower()}:
                    continue
                hit = _collinear(a, b, tolerance)
                if hit:
                    pair = [a["id"], b["id"]]
                    overlaps.append({"net": net, "layer": layer, "tracks": pair,
                                     "changed": [i for i in pair if i.lower() in changed_set],
                                     "overlap_mm": hit[0], "direction": hit[1]})
        nets = sorted({t["net"] for t in tracks if t["id"].lower() in changed_set})
        counted = {role: jogs(_facts(geometries[role])) for role in ("base", "new")}
        style_data = None
        if style is not None:
            report = check(style, _facts(geometries["new"]))
            hits = [v for v in report["violations"] if changed_set & {i.lower() for i in v["ids"]}]
            style_data = {"angle": style["angle"], "violations": hits,
                          "by_kind": {k: sum(1 for v in hits if v["kind"] == k)
                                      for k in sorted({v["kind"] for v in hits})}}
        return {"tolerance": tolerance, "fills": selection["fills"], "changed_tracks": changed,
                "classification": result["data"]["classification"], **found, "collinear_overlaps": overlaps,
                "jogs": {n: {"base": counted["base"][n], "new": counted["new"][n]} for n in nets if n},
                "style": style_data,
                "counts": {k: len(v) for k, v in (*found.items(), ("collinear_overlaps", overlaps))}}

    return execute(VERSION, __file__, parameters, budgets, compute)
