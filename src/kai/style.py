"""Routing style: the track shapes a run's profile allows, checked on board facts (kicad_ops facts).

A profile `style` such as {"angle": 90, "fillet_radius_mm": 0.25} defines what the tracks of a board may be:
- straight segments only at multiples of `angle` (90: 0/90 degrees; 45: also the diagonals);
- arcs only as tangent fillets of 90-degree corners: a 90-degree sweep whose two ends run at a multiple of
  `angle` and continue tangentially into another track of the same net and layer;
- exception: a segment ending at the position of a pad (same net, on its layer) of a footprint turned by a
  non-multiple of 45 degrees may run at the footprint's angle plus a multiple of `angle`.
`fillet_radius_mm` is the default radius of `kai fillet`. No style (the default profile) means no shape rule.
Track ends join when their coordinates are equal to the nanometre (KiCad's unit; facts keep 6 mm decimals).
Facts written by a kai older than arc mid points have arcs without "mid": their shape is unknown, so they are
reported as `arc_unknown` (not judged) with a warning naming the board and how to refresh the facts.
"""
from __future__ import annotations

import math
import sys
from collections import Counter

from .core import die

STYLE_KEYS = ("angle", "fillet_radius_mm")
ANGLES = (45, 90)
# A straight segment is on the grid when its end lies within this distance (mm) of the line through its start at
# the nearest allowed angle: Specctra 0.1 um SES round-trip rounding (70.71 nm) plus nm margin (< 100 nm unit).
SEGMENT_TOL_MM = 8e-5
# Footprint rotations are recorded to 1e-4 degrees: a pad-entry segment may deviate this much from the angle.
PAD_ENTRY_TOL_DEG = 0.01
# Sweep and tangency tolerance of fillet arcs (their ends and mid point are rounded to the nanometre).
ARC_TOL_DEG = 0.5
# Two tracks meeting at a point turn there when their directions differ by more than this (jog count).
JOG_TOL_DEG = 0.5


def parse_style(value, where: str) -> dict | None:
    """A profile's `style` checked: None (no style) or {"angle": 45|90, "fillet_radius_mm": float|None}."""
    if value is None:
        return None
    radius = value.get("fillet_radius_mm") if isinstance(value, dict) else None
    if (not isinstance(value, dict) or set(value) - set(STYLE_KEYS) or value.get("angle") not in ANGLES
            or not (radius is None or (isinstance(radius, (int, float)) and not isinstance(radius, bool)
                                       and radius > 0))):
        die(f"{where}: style must be {{\"angle\": 45 or 90, \"fillet_radius_mm\": a positive number (optional)}}, "
            f"got {value!r}")
    return {"angle": int(value["angle"]), "fillet_radius_mm": None if radius is None else float(radius)}


def describe(style: dict) -> str:
    grid = "0/90°" if style["angle"] == 90 else "0/45/90°"
    fillet = f", default fillet radius {style['fillet_radius_mm']:g} mm" if style.get("fillet_radius_mm") else ""
    return f"{grid} segments, arcs only as tangent 90° corner fillets{fillet}"


def _nm(p) -> tuple[int, int]:
    return round(p[0] * 1e6), round(p[1] * 1e6)


def _deg(v) -> float:
    return math.degrees(math.atan2(v[1], v[0]))


def _gap(a: float, b: float) -> float:
    """Smallest angle (degrees) between two directions."""
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _off_grid(direction: float, base: float, step: float) -> float:
    """Degrees from `direction` to the nearest of base + k * step."""
    d = (direction - base) % step
    return min(d, step - d)


def _unit(dx: float, dy: float):
    n = math.hypot(dx, dy)
    return (dx / n, dy / n) if n else None


def arc_geometry(t: dict) -> dict | None:
    """Centre, radius, sweep (degrees) and the directions pointing into the arc at its start and end; None when
    start, mid and end are collinear or coincide."""
    (ax, ay), (mx, my), (bx, by) = t["start"], t["mid"], t["end"]
    d = 2 * (ax * (my - by) + mx * (by - ay) + bx * (ay - my))
    if abs(d) < 1e-12:
        return None
    a2, m2, b2 = ax * ax + ay * ay, mx * mx + my * my, bx * bx + by * by
    cx = (a2 * (my - by) + m2 * (by - ay) + b2 * (ay - my)) / d
    cy = (a2 * (bx - mx) + m2 * (ax - bx) + b2 * (mx - ax)) / d
    sa, sm, sb = (math.degrees(math.atan2(y - cy, x - cx)) for x, y in ((ax, ay), (mx, my), (bx, by)))
    ccw, mid = (sb - sa) % 360.0, (sm - sa) % 360.0
    sweep = ccw if mid < ccw else 360.0 - ccw

    def into(px, py):  # tangent at an end, oriented towards the mid point
        tx, ty = -(py - cy), px - cx
        if tx * (mx - px) + ty * (my - py) < 0:
            tx, ty = -tx, -ty
        return _deg((tx, ty))
    return {"centre": (cx, cy), "radius": math.hypot(ax - cx, ay - cy), "sweep": sweep,
            "into_start": into(ax, ay), "into_end": into(bx, by)}


NO_MID_HINT = ("their shape is not judged (style kind arc_unknown) and their ends count for no jog; "
               "`kai reevaluate <run> <candidate>` rewrites a candidate's facts")


def _no_mid(t: dict) -> bool:
    return t.get("kind") == "arc" and "mid" not in t


def _warn_no_mid(facts: dict) -> None:
    n = sum(1 for t in facts["tracks"] if _no_mid(t))
    if n:
        print(f"kai: WARNING: {n} arc(s) in the board facts of {facts.get('board') or '<unknown board>'} have no mid "
              f"point (an older kai wrote these facts): {NO_MID_HINT}", file=sys.stderr)


def _ends(facts: dict) -> dict:
    """(net, layer, x_nm, y_nm) -> [(track, direction pointing into the track from that end)] for every track
    end; zero-length segments, degenerate arcs and arcs without a mid point have no known direction and are left
    out."""
    ends: dict = {}
    for t in facts["tracks"]:
        if _no_mid(t):
            continue
        if t.get("kind") == "arc":
            g = arc_geometry(t)
            if g is None:
                continue
            dirs = (g["into_start"], g["into_end"])
        else:
            u = _unit(t["end"][0] - t["start"][0], t["end"][1] - t["start"][1])
            if u is None:
                continue
            dirs = (_deg(u), _deg((-u[0], -u[1])))
        for p, d in zip((t["start"], t["end"]), dirs):
            ends.setdefault((t["net"], t["layer"], *_nm(p)), []).append((t, d))
    return ends


def _rotated_pads(facts: dict) -> dict:
    """(net, layer, x_nm, y_nm) -> rotation of the footprint, for pads of footprints turned by a non-multiple of
    45 degrees."""
    out = {}
    for f in facts["footprints"]:
        if _off_grid(f["rot"], 0.0, 45.0) <= PAD_ENTRY_TOL_DEG:
            continue
        for p in f["pads"]:
            for layer in (p.get("layers") or ()) if p["net"] else ():
                out[(p["net"], layer, *_nm(p["pos"]))] = f["rot"]
    return out


def _where(t: dict) -> str:
    return (f"{t.get('kind', 'segment')} {t['net'] or '<no net>'} {t['layer']} "
            f"({t['start'][0]:g}, {t['start'][1]:g})-({t['end'][0]:g}, {t['end'][1]:g})")


def _geometry(t: dict) -> tuple:
    """A track's place and form, whatever its KIID and direction (routers churn KIIDs; copper_changes compares
    geometry too). Width is left out: it does not change a track's shape under the style."""
    return (t.get("kind", "segment"), t["net"], t["layer"], tuple(sorted((_nm(t["start"]), _nm(t["end"])))),
            _nm(t["mid"]) if t.get("mid") else None)


def _violations(style: dict, facts: dict) -> tuple[list, int, int]:
    """[(track, violation)] of every track the style does not allow, the fillet count and the pad entries used."""
    step = float(style["angle"])
    ends, rotated = _ends(facts), _rotated_pads(facts)
    found, fillets, pad_entries = [], 0, 0
    for t in facts["tracks"]:
        if _no_mid(t):
            found.append((t, {"id": t["id"], "ids": [t["id"]], "net": t["net"], "layer": t["layer"],
                              "kind": "arc_unknown", "what": _where(t),
                              "detail": f"no mid point in the facts of {facts.get('board') or '<unknown board>'}: "
                                        + NO_MID_HINT}))
            continue
        if t.get("kind") == "arc":
            g = arc_geometry(t)
            problems, joined = [], []
            if g is None:
                problems.append("start, mid and end are collinear")
            else:
                if abs(g["sweep"] - 90.0) > ARC_TOL_DEG:
                    problems.append(f"sweeps {g['sweep']:.1f}°, not 90°")
                for name, p, into in (("start", t["start"], g["into_start"]), ("end", t["end"], g["into_end"])):
                    if _off_grid(into, 0.0, step) > ARC_TOL_DEG:
                        problems.append(f"runs at {into % 360:.1f}° at its {name}")
                    others = [(o, d) for o, d in ends.get((t["net"], t["layer"], *_nm(p)), []) if o is not t]
                    joined += [o["id"] for o, _ in others]
                    if not any(_gap(d, into + 180.0) <= ARC_TOL_DEG for _, d in others):
                        problems.append(f"no track continues it tangentially at its {name}")
            if problems:
                found.append((t, {"id": t["id"], "ids": [t["id"], *joined], "net": t["net"], "layer": t["layer"],
                                  "kind": "arc_not_fillet", "what": _where(t), "detail": "; ".join(problems)}))
            else:
                fillets += 1
            continue
        dx, dy = t["end"][0] - t["start"][0], t["end"][1] - t["start"][1]
        length = math.hypot(dx, dy)
        if not length:
            continue
        direction = _deg((dx, dy))
        if length * math.sin(math.radians(_off_grid(direction, 0.0, step))) <= SEGMENT_TOL_MM:
            continue
        rots = [rotated[k] for k in ((t["net"], t["layer"], *_nm(p)) for p in (t["start"], t["end"])) if k in rotated]
        if any(_off_grid(direction, rot, step) <= PAD_ENTRY_TOL_DEG for rot in rots):
            pad_entries += 1
            continue
        found.append((t, {"id": t["id"], "ids": [t["id"]], "net": t["net"], "layer": t["layer"],
                          "kind": "segment_off_angle", "what": _where(t),
                          "detail": f"runs at {direction % 180:.2f}°, not a multiple of {style['angle']}°"
                                    + (f" (nor of the footprint's {rots[0]:g}° at its pad)" if rots else "")}))
    return found, fillets, pad_entries


def check(style: dict, facts: dict) -> dict:
    """Every track of `facts` that the style does not allow.

    violations: [{"id", "ids" (the track and, for an arc, the tracks joined at its ends: a change to any of them
    can make or break the fillet), "net", "layer", "kind": "segment_off_angle" | "arc_not_fillet" |
    "arc_unknown" (an arc without a mid point: facts of an older kai, not judged), "what", "detail"}]; also counts
    of fillets and of pad-entry exceptions used."""
    _warn_no_mid(facts)
    found, fillets, pad_entries = _violations(style, facts)
    violations = [v for _, v in found]
    return {"angle": style["angle"], "violations": violations,
            "by_kind": dict(sorted(Counter(v["kind"] for v in violations).items())),
            "fillets": fillets, "pad_entries": pad_entries}


def gate_check(style: dict | None, cand_facts: dict, base_facts: dict) -> dict:
    """Style part of the acceptance gate: {"blocking": [...], "diagnostics": {...}}.

    Only runs whose profile defines a style are judged. A violation blocks when the base board's own style check
    (`base_facts`: the board the candidate would replace) has no violation of the same kind on a track of the
    same geometry (_geometry: net, layer, ends, mid; never KIIDs, which routers churn); the base's violations
    stay diagnostics. So an unchanged fillet whose leg moved away (a loose arc) blocks, and an old non-fillet arc
    whose leg was only shortened at its far end does not."""
    if style is None:
        return {"blocking": [], "diagnostics": {"style": None}}
    found, fillets, pad_entries = _violations(style, cand_facts)
    olds = Counter((v["kind"], _geometry(t)) for t, v in _violations(style, base_facts)[0])
    new, old = [], []
    for t, v in found:
        key = (v["kind"], _geometry(t))
        if olds[key]:
            olds[key] -= 1
            old.append(v)
        else:
            new.append(v)
    diag = {"style": style, "rule": describe(style), "fillets": fillets, "pad_entries": pad_entries,
            "new_by_kind": dict(sorted(Counter(v["kind"] for v in new).items())), "new": new[:50],
            "existing_by_kind": dict(sorted(Counter(v["kind"] for v in old).items())), "existing": old[:50]}
    blocking = []
    if new:
        blocking.append(f"routing style of the run profile ({describe(style)}): {len(new)} violation(s) the current "
                        f"board does not have {diag['new_by_kind']}: "
                        + "; ".join(f"{v['what']}: {v['detail']}" for v in new[:3]))
    return {"blocking": blocking, "diagnostics": diag}


def jogs(facts: dict) -> Counter:
    """net -> direction changes of its copper: every arc, plus every point where exactly two tracks of the net and
    layer meet without continuing straight or tangentially (a fillet is one jog, like the sharp corner it
    replaces; a curve of many arcs is many). Ends of arcs without a mid point (older facts) count for no jog."""
    _warn_no_mid(facts)
    out: Counter = Counter()
    for t in facts["tracks"]:
        if t.get("kind") == "arc" and t["net"]:
            out[t["net"]] += 1
    for (net, *_), meeting in _ends(facts).items():
        if net and len(meeting) == 2 and _gap(meeting[0][1], meeting[1][1] + 180.0) > JOG_TOL_DEG:
            out[net] += 1
    return out
