"""Fillet 90-degree track corners with tangent arcs (`kai fillet`). Run with KiCad 10's bundled python.

    python fillet_ops.py --board IN --out OUT --radius R [--min-radius M] [--skip-nets FILE] [--angle 45|90]
                         [--keep-sharp FILE]

A corner is a point where exactly two straight segments (no arc, no third track) of one net and layer meet at
90 degrees. A corner is filleted when both segments have the same width, neither is locked, its net is not in
--skip-nets (a JSON list: the critical nets), both legs run on the --angle grid (the run style's: a fillet
between legs off it would end off it too, which the style forbids) and no via or pad of its net lies at the
corner: both legs are
shortened and a tangent arc of centreline radius R joins their new ends. The radius shrinks to fit short legs: a
leg whose other end is a corner too gives each corner half of its length, any other leg keeps a stub of
LEG_STUB_NM so the arc never takes over its far end (whatever sits there would no longer meet a straight
track); a corner that would get less than --min-radius is left sharp. Corners are also left sharp where an arc
end would lie on a via or pad of the net, or where the arc's copper would come closer to a pad, via or track of
another net on its layer (or to an arc made here) than the larger of the two items' own clearances (netclass and
local clearances; board edges, holes, keepouts and custom rules are left to the DRC rounds of `kai fillet`).
Corners listed in --keep-sharp (a JSON list of the "corner" keys this script printed: a fillet there made a new
DRC violation) are left sharp but keep their share of a leg two corners share, so the other fillets keep their
radius. A leg two fillets use up is removed, and the two arcs meet directly.

Zone fills are not touched: the board is saved with its stored fills (the DRC that judges the result refills in
memory). Prints one JSON line with the counts of corners filleted, shrunk and left sharp by reason, and per
fillet its corner key and the KIIDs of its arc and legs.
"""
import argparse
import json
import math
import sys
from collections import Counter, defaultdict

import pcbnew

import os as _kai_os, sys as _kai_sys
_KAI_PKG_PARENT = _kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.abspath(__file__))))
if _KAI_PKG_PARENT not in _kai_sys.path:
    _kai_sys.path.insert(0, _KAI_PKG_PARENT)
from kai.kicad_backend import swig_runtime

swig_runtime.configure_headless()
emit = swig_runtime.emit


RIGHT_ANGLE_TOL_DEG = 0.05
LEG_STUB_NM = 1000
CONSUMED_NM = 2  # a leg this short after the move is used up by the two fillets at its ends
# A leg is on the angle grid when its far end lies within this distance of the grid line through the corner:
# kailib.style.SEGMENT_TOL_MM, so a leg kept here passes the style check.
GRID_TOL_NM = 80


def _key(item):
    return item.m_Uuid.AsString()


def _on_grid(ux, uy, length, step):
    d = math.degrees(math.atan2(uy, ux)) % step
    return length * math.sin(math.radians(min(d, step - d))) <= GRID_TOL_NM


def _bbox(item):
    b = item.GetBoundingBox()
    return b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom()


def _overlap(a, b, grow):
    return a[0] - grow <= b[2] and b[0] - grow <= a[2] and a[1] - grow <= b[3] and b[1] - grow <= a[3]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--board", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--radius", type=float, required=True, help="centreline radius, mm")
    ap.add_argument("--min-radius", type=float, default=0.05, help="smallest radius a short leg may shrink to, mm")
    ap.add_argument("--skip-nets", help="JSON list of net names never to fillet (critical nets)")
    ap.add_argument("--angle", type=float, choices=(45.0, 90.0),
                    help="the style's angle grid: corners with a leg off it are left sharp (default: no grid)")
    ap.add_argument("--keep-sharp", help="JSON list of corner keys to leave sharp (new DRC violations)")
    a = ap.parse_args(argv)
    board = swig_runtime.load_board(pcbnew, a.board)
    skip = set(json.load(open(a.skip_nets, encoding="utf-8"))) if a.skip_nets else set()
    keep = {tuple(k) for k in json.load(open(a.keep_sharp, encoding="utf-8"))} if a.keep_sharp else set()
    tracks = list(board.GetTracks())
    vias = [t for t in tracks if t.GetClass() == "PCB_VIA"]
    pads = [p for fp in board.GetFootprints() for p in fp.Pads()]
    copper_by_net = defaultdict(list)  # netcode -> vias and pads (same-net checks)
    for item in vias + pads:
        copper_by_net[item.GetNetCode()].append(item)

    def on_net_copper(pt, net, layer):
        return any(c.IsOnLayer(layer) and c.HitTest(pt) for c in copper_by_net[net])

    ends = defaultdict(list)  # (netcode, layer, x, y) -> [(track or arc, which end)]
    for t in tracks:
        if t.GetClass() != "PCB_VIA":
            for which, pt in (("start", t.GetStart()), ("end", t.GetEnd())):
                ends[(t.GetNetCode(), t.GetLayer(), pt.x, pt.y)].append((t, which))

    sharp, corners, other_bends, n90 = Counter(), [], 0, 0
    for (net, layer, x, y), meeting in ends.items():
        if net <= 0 or len(meeting) != 2 or any(t.GetClass() != "PCB_TRACK" for t, _ in meeting):
            continue
        legs = []
        for s, which in meeting:
            o = s.GetEnd() if which == "start" else s.GetStart()
            n = math.hypot(o.x - x, o.y - y)
            if n == 0:
                break
            legs.append((s, which, (o.x - x) / n, (o.y - y) / n, n))
        if len(legs) != 2:
            continue
        turn = math.degrees(math.acos(max(-1.0, min(1.0, legs[0][2] * legs[1][2] + legs[0][3] * legs[1][3]))))
        if abs(turn - 90.0) > RIGHT_ANGLE_TOL_DEG:
            other_bends += turn < 180.0 - RIGHT_ANGLE_TOL_DEG
            continue
        n90 += 1
        s1, s2 = legs[0][0], legs[1][0]
        reason = ("critical_net" if s1.GetNetname() in skip
                  else "off_angle" if a.angle and not all(_on_grid(ux, uy, n, a.angle) for *_, ux, uy, n in legs)
                  else "width_differs" if s1.GetWidth() != s2.GetWidth()
                  else "locked_track" if s1.IsLocked() or s2.IsLocked()
                  else "corner_on_via_or_pad" if on_net_copper(pcbnew.VECTOR2I(x, y), net, layer) else None)
        if reason:
            sharp[reason] += 1
        else:
            corners.append((x, y, net, layer, legs))

    shared = Counter(_key(s) for *_, legs in corners for s, *_rest in legs)
    others = defaultdict(list)  # layer -> [(bbox, netcode, item, own clearance)] of other copper

    def other_copper(layer):
        if layer not in others:
            items = [t for t in tracks if t.IsOnLayer(layer)] + [p for p in pads if p.IsOnLayer(layer)]
            others[layer] = [(_bbox(i), i.GetNetCode(), i, i.GetOwnClearance(layer)) for i in items]
        return others[layer]

    r_nm, min_nm = pcbnew.FromMM(a.radius), pcbnew.FromMM(a.min_radius)
    moves, arcs, used = {}, [], []
    for x, y, net, layer, legs in corners:
        corner = [legs[0][0].GetNetname(), board.GetLayerName(layer), x, y]
        if tuple(corner) in keep:  # still counted in `shared` above: its neighbours keep their radius
            sharp["drc_violation"] += 1
            continue
        t = min([r_nm] + [n / 2 if shared[_key(s)] == 2 else n - LEG_STUB_NM for s, _w, _ux, _uy, n in legs])
        if t < min_nm:
            sharp["short_legs"] += 1
            continue
        (s1, w1, ux1, uy1, _), (s2, w2, ux2, uy2, _) = legs
        A = pcbnew.VECTOR2I(int(round(x + ux1 * t)), int(round(y + uy1 * t)))
        B = pcbnew.VECTOR2I(int(round(x + ux2 * t)), int(round(y + uy2 * t)))
        if on_net_copper(A, net, layer) or on_net_copper(B, net, layer):
            sharp["arc_end_on_via_or_pad"] += 1
            continue
        bx, by = ux1 + ux2, uy1 + uy2
        bn = math.hypot(bx, by)
        k = t * (math.sqrt(2.0) - 1.0)  # corner to arc mid point, along the bisector
        arc = pcbnew.PCB_ARC(board)
        arc.SetStart(A)
        arc.SetMid(pcbnew.VECTOR2I(int(round(x + bx / bn * k)), int(round(y + by / bn * k))))
        arc.SetEnd(B)
        arc.SetWidth(s1.GetWidth())
        arc.SetLayer(layer)
        arc.SetNet(s1.GetNet())
        shape, box, clr = arc.GetEffectiveShape(layer), _bbox(arc), arc.GetOwnClearance(layer)
        if any(n != net and _overlap(box, b, max(clr, c)) and shape.Collide(i.GetEffectiveShape(layer), max(clr, c))
               for b, n, i, c in other_copper(layer)):
            sharp["clearance"] += 1
            continue
        others[layer].append((box, net, arc, clr))
        moves[(_key(s1), w1)] = (s1, w1, A)
        moves[(_key(s2), w2)] = (s2, w2, B)
        arcs.append((arc, (s1, w1), (s2, w2), corner))
        used.append(t)
    for s, which, p in moves.values():
        s.SetStart(p) if which == "start" else s.SetEnd(p)
    consumed = {}
    for s, _w, _p in moves.values():
        if math.hypot(s.GetEnd().x - s.GetStart().x, s.GetEnd().y - s.GetStart().y) <= CONSUMED_NM:
            s.SetEnd(s.GetStart())  # the two arcs meeting here share one point
            consumed[_key(s)] = s
    filleted = []
    for arc, (s1, w1), (s2, w2), corner in arcs:
        arc.SetStart(s1.GetStart() if w1 == "start" else s1.GetEnd())
        arc.SetEnd(s2.GetStart() if w2 == "start" else s2.GetEnd())
        board.Add(arc)
        filleted.append({"corner": corner, "ids": [_key(arc), _key(s1), _key(s2)]})
    consumed_count = len(consumed)
    for s in consumed.values():
        swig_runtime.delete_item(board, s)
    consumed.clear()
    if not swig_runtime.save_board(pcbnew, a.out, board, skip_settings=True):  # skip settings: the project file is never rewritten
        print("fillet: SaveBoard failed", file=sys.stderr)
        return 2
    emit({"radius_mm": a.radius, "min_radius_mm": a.min_radius, "corners_90": n90,
          "filleted": len(arcs), "radius_shrunk": sum(1 for t in used if t < r_nm),
          "smallest_radius_mm": round(pcbnew.ToMM(min(used)), 6) if used else None,
          "left_sharp": dict(sorted(sharp.items())), "left_sharp_total": sum(sharp.values()),
          "consumed_legs_removed": consumed_count, "other_bends": other_bends,
          "filleted_corners": filleted})
    return 0


if __name__ == "__main__":
    sys.exit(main())
