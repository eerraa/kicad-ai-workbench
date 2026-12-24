"""Copper on no-connect nets or without a net: joined tabs, leftover tracks, vias and fills, for review (diagnostic).

Public API (CLI: kai pcb nc-copper):
  nc_copper(geometry, *, fills, out_dir=None, budgets=Budgets()) -> P1 result envelope, kai.pcb-nc-copper-result/1

Inputs, validation, refusals and fill states are pcb_query's; pieces, contact distance and joints through plating are
pcb_connectivity's, applied across nets. NC copper is copper whose net has no name or is named "unconnected-...".
A component is what physically touches it, directly or through more of the same: NC copper, and copper of a named net
that reaches no pad of that net.

components lists every one with a track, a via, a zone fill, or copper artwork on a pad or on connected copper:
  pads, tracks (with length_mm), vias, zones and copper_graphics by UUID, layers, nets, track_mm and window (its bounds
  with WINDOW_MARGIN around them, for kai pcb render)
  isolated   it touches no copper that is connected to a pad of a named net; else joined_to names that copper
Pads without such copper are only counted, as is artwork (logos, copper text) that touches neither. Copper of a named
net that reaches no pad and no NC copper is an island of pcb_connectivity, not listed here.

out_dir receives highlight.json for pcb_render: the listed items and a labelled box around each component.
The result is for review only. It authorises no removal and says nothing about solder strength.
"""
from __future__ import annotations

from collections import defaultdict
import math

import shapely
from shapely.strtree import STRtree

from .pcb_assign import _unconnected
from .pcb_connectivity import _analyse, _pieces
from .pcb_contract import ContractError
from .pcb_path import WINDOW_MARGIN
from .pcb_query import COPPER_KINDS, FILL_STATES, Budgets, check_budgets, execute, load, resolve
from .pcb_render import write_highlight


VERSION = "kai.pcb-nc-copper-result/1"
NOT_ASSESSED = ("review only: nothing here authorises removing copper",
                "solder joint strength and what the copper holds mechanically: not assessed",
                "whether a no-connect pin should be connected: the schematic and the datasheet decide")


def _contacts(pieces, others, tolerance, clock):
    """[(index in pieces, index in others)] of the pieces that touch on a layer."""
    out, layers = [], defaultdict(list)
    for k, piece in enumerate(others):
        layers[piece[3]].append(k)
    trees = {layer: STRtree([others[k][4] for k in found]) for layer, found in layers.items()}
    for i, piece in enumerate(pieces):
        near = trees[piece[3]].query(piece[4], predicate="dwithin", distance=2 * tolerance) if piece[3] in trees else []
        clock.charge_pairs(len(near) + 1)
        out += [(i, layers[piece[3]][k]) for k in near]
    return out


def nc_copper(geometry, *, fills, out_dir=None, budgets=Budgets()) -> dict:
    """The components of NC copper beyond bare pads (module docstring); diagnostic only."""
    if fills not in FILL_STATES:
        raise ContractError("/parameters/fills", "expected 'saved' or 'refilled'")
    parameters = {"fills": fills, "budgets": check_budgets(budgets)}

    def compute(clock, hashes, warnings):
        g = load(geometry, "geometry", COPPER_KINDS, hashes, budgets)
        tolerance, order = g["provenance"]["tolerance"], g["layers"]
        sides, refs = resolve(g, fills, "geometry"), {fp["id"].lower(): fp["ref"] for fp in g["footprints"]}
        free = {net for net in g["nets"] if _unconnected(net)}
        pieces = _pieces(sides, free, tolerance, budgets, True)
        named = _pieces(sides, set(g["nets"]) - free, tolerance, budgets, True)
        owner, nets = {}, set()  # node of a touched named net -> its component; those nets
        joined, loose = defaultdict(dict), set()  # node -> connected copper on it; nodes of the padless named copper
        added = pieces
        while added:  # padless copper that joins can touch copper of further nets
            contacts, before = _contacts(added, named, tolerance, clock), set(loose)
            for net in sorted({named[k][2]["net"] for _, k in contacts} - nets):
                nets.add(net)
                for component in _analyse([p for p in named if p[2]["net"] == net], tolerance, clock, refs, order)[0]:
                    owner.update(dict.fromkeys(component["_nodes"], component))
            for i, k in contacts:
                node, kind, item, layer, *_ = named[k]
                if owner[node]["pads"]:
                    joined[added[i][0]][(kind, item["id"], layer)] = {"kind": kind, "id": item["id"],
                                                                      "net": item["net"], "layer": layer}
                else:
                    loose |= owner[node]["_nodes"]
            added = [p for p in named if p[0] in loose - before]
            pieces = pieces + added
        shapes = defaultdict(list)
        for piece in pieces:
            shapes[piece[0]].append(piece[4])
        rows, bare, artwork = [], 0, 0
        for c in _analyse(pieces, tolerance, clock, refs, order)[0]:
            clock.check()
            nodes = sorted(c["_nodes"])
            touched = {key: row for n in nodes for key, row in joined[n].items()}
            if not (c["tracks"] or c["vias"] or c["zones"] or c["copper_graphics"] and (c["pads"] or touched)):
                bare, artwork = bare + len(c["pads"]), artwork + (not c["pads"])
                continue
            x0, y0, x1, y1 = shapely.total_bounds([s for n in nodes for s in shapes[n]]).tolist()
            item = {kind: {i["id"]: i for i, _ in sides[kind].values()} for kind in COPPER_KINDS}
            row = {"isolated": not touched, "layers": c["layers"],
                   "pads": [{**p, "net": item["pads"][p["id"]]["net"], "pos": item["pads"][p["id"]]["pos"]}
                            for p in c["pads"]],
                   "tracks": [{**{k: item["tracks"][u][k] for k in ("id", "kind", "net", "layer", "start", "end",
                                                                    "width")},
                               "length_mm": item["tracks"][u]["length"]} for u in c["tracks"]],
                   "vias": [{k: item["vias"][u][k] for k in ("id", "net", "pos", "layers", "diameter", "drill")}
                            for u in c["vias"]],
                   "zones": [{**z, "net": item["zones"][z["id"]]["net"],
                              "area_mm2": shapes[("zones", z["id"].lower(), z["layer"], z["polygon"])][0].area}
                             for z in c["zones"]],
                   "copper_graphics": [{**a, "net": item["copper_graphics"][a["id"]]["net"]}
                                       for a in c["copper_graphics"]],
                   "joined_to": [touched[key] for key in sorted(touched)],
                   "window": [x0 - WINDOW_MARGIN, y0 - WINDOW_MARGIN, x1 + WINDOW_MARGIN, y1 + WINDOW_MARGIN]}
            row["nets"] = sorted({r["net"] for key in COPPER_KINDS for r in row[key]})
            row["track_mm"] = math.fsum(t["length_mm"] for t in row["tracks"])
            rows.append(row)
        data = {"tolerance": tolerance, "fills": fills, "components": rows,
                "listing": [_line(i, row) for i, row in enumerate(rows, 1)] or [
                    "no copper beyond the pads on a no-connect net or without a net"
                    + (f", except {artwork} pieces of artwork that touch no pad and no connected copper" if artwork
                       else "")],
                "summary": {"components": len(rows), "isolated": sum(r["isolated"] for r in rows),
                            "track_mm": math.fsum(r["track_mm"] for r in rows),
                            "vias": sum(len(r["vias"]) for r in rows),
                            "pads_without_extra_copper": bare, "artwork_only": artwork},
                "not_assessed": list(NOT_ASSESSED)}
        if out_dir is not None and rows:
            boxes = [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]
                     for x0, y0, x1, y1 in (r["window"] for r in rows)]
            data["files"] = [write_highlight(out_dir, {
                "ids": sorted({r["id"] for row in rows for key in COPPER_KINDS for r in row[key]}), "polylines": boxes,
                "labels": [f"NC copper {i}" for i in range(1, len(rows) + 1)]})]
        return data
    return execute(VERSION, __file__, parameters, budgets, compute)


def _line(number, row):
    parts = [", ".join(f"{p['ref']}.{p['number'] or '-'} {p['id']}" for p in row["pads"]) or "no pad"]
    if row["tracks"]:
        parts.append(f"tracks {row['track_mm']:.4f} mm: " + ", ".join(
            f"{t['id']} {t['layer']} {t['length_mm']:.4f} mm" for t in row["tracks"]))
    parts += [f"via {v['id']} {'-'.join((v['layers'][0], v['layers'][-1]))}" for v in row["vias"]]
    parts += [f"zone {z['id']} {z['layer']} {z['area_mm2']:.4f} mm2" for z in row["zones"]]
    parts += [f"graphic {a['id']} {a['layer']}" for a in row["copper_graphics"]]
    state = "isolated" if row["isolated"] else "NOT isolated, joined to " + ", ".join(
        f"{j['kind']} {j['id']} of {j['net']!r}" for j in row["joined_to"])
    return f"NC copper {number}: {state}; " + "; ".join(parts)
